"""
GPU Detection Module
Provides async-safe NVIDIA GPU detection and architecture identification.

Uses nvidia-ml-py (NVML bindings) for accurate GPU information.
Gracefully falls back when NVML is unavailable (no NVIDIA GPU, driver issues).

Thread-safe for Python 3.14 free-threading.
"""

import logging
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import anyio

from dlss_updater.concurrency_limiters import thread_io
from dlss_updater.platform_utils import IS_WINDOWS, IS_LINUX

if TYPE_CHECKING:
    from dlss_updater.models import GPUInfo

logger = logging.getLogger("DLSSUpdater")

# Thread-safety lock for NVML operations
_nvml_lock = threading.Lock()
_nvml_initialized = False

# SM Version to Architecture mapping
# Based on NVIDIA CUDA Compute Capability documentation
COMPUTE_CAP_TO_ARCH: dict[tuple[int, int], str] = {
    (7, 5): "Turing",       # RTX 20xx (e.g., RTX 2080)
    (8, 0): "Ampere",       # A100 datacenter
    (8, 6): "Ampere",       # RTX 30xx (e.g., RTX 3080)
    (8, 7): "Ampere",       # RTX 30xx Mobile
    (8, 9): "Ada",          # RTX 40xx (e.g., RTX 4090)
    (10, 0): "Blackwell",   # RTX 50xx (estimated)
}


def _get_architecture_from_sm(major: int, minor: int) -> str:
    """
    Convert CUDA SM version to architecture name.

    Args:
        major: SM major version (e.g., 8 for SM 8.6)
        minor: SM minor version (e.g., 6 for SM 8.6)

    Returns:
        Architecture name string (e.g., "Ampere")
    """
    # Direct lookup
    arch = COMPUTE_CAP_TO_ARCH.get((major, minor))
    if arch:
        return arch

    # Fallback for future architectures
    sm = major * 10 + minor
    if sm >= 100:
        return "Blackwell"
    elif sm >= 89:
        return "Ada"
    elif sm >= 80:
        return "Ampere"
    elif sm >= 75:
        return "Turing"

    return "Unknown"


async def detect_nvidia_gpu() -> "GPUInfo | None":
    """
    Detect NVIDIA GPU and return architecture information.

    Returns:
        GPUInfo struct with GPU details, or None if no NVIDIA GPU found.

    Uses asyncio.to_thread() to avoid blocking the event loop.
    Thread-safe for concurrent calls.
    """
    return await anyio.to_thread.run_sync(_detect_nvidia_gpu_sync, limiter=thread_io)


def _detect_nvidia_gpu_sync() -> "GPUInfo | None":
    """
    Synchronous GPU detection (runs in thread pool).

    Uses NVML to query:
    - GPU name
    - Compute capability (SM version)
    - VRAM size
    - Driver version
    """
    global _nvml_initialized

    from dlss_updater.models import GPUInfo

    try:
        import pynvml
    except ImportError:
        logger.warning("nvidia-ml-py not installed - GPU detection unavailable")
        return None

    with _nvml_lock:
        try:
            if not _nvml_initialized:
                pynvml.nvmlInit()
                _nvml_initialized = True

            # Get device count
            device_count = pynvml.nvmlDeviceGetCount()
            if device_count == 0:
                logger.info("No NVIDIA GPUs detected")
                return None

            # Get first GPU (primary display adapter)
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)

            # Query GPU properties
            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode("utf-8")

            # Get compute capability (SM version)
            major, minor = pynvml.nvmlDeviceGetCudaComputeCapability(handle)

            # Get VRAM
            memory_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
            vram_mb = memory_info.total // (1024 * 1024)

            # Get driver version
            driver_version = pynvml.nvmlSystemGetDriverVersion()
            if isinstance(driver_version, bytes):
                driver_version = driver_version.decode("utf-8")

            # Determine architecture
            architecture = _get_architecture_from_sm(major, minor)

            logger.info(
                f"Detected GPU: {name} ({architecture}, SM {major}.{minor}), "
                f"VRAM: {vram_mb}MB, Driver: {driver_version}"
            )

            return GPUInfo(
                name=name,
                architecture=architecture,
                sm_version_major=major,
                sm_version_minor=minor,
                vram_mb=vram_mb,
                driver_version=driver_version,
                detection_method="nvml",
            )

        except pynvml.NVMLError as e:
            logger.error(f"NVML error during GPU detection: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error during GPU detection: {e}", exc_info=True)
            return None


async def is_nvidia_gpu_present() -> bool:
    """
    Quick check if any NVIDIA GPU is present.

    Returns:
        True if NVIDIA GPU detected, False otherwise.

    Faster than full detection - use for feature flag checks.
    """
    return await anyio.to_thread.run_sync(_is_nvidia_gpu_present_sync, limiter=thread_io)


def _is_nvidia_gpu_present_sync() -> bool:
    """Synchronous check for NVIDIA GPU presence."""
    global _nvml_initialized

    try:
        import pynvml
    except ImportError:
        return False

    with _nvml_lock:
        try:
            if not _nvml_initialized:
                pynvml.nvmlInit()
                _nvml_initialized = True

            device_count = pynvml.nvmlDeviceGetCount()
            return device_count > 0

        except Exception:
            return False


# =============================================================================
# Linux GPU vendor detection (sysfs PCI ids) — used by the Proton upscaler
# panel to gate NVIDIA/AMD/Intel sections and pick FSR4 RDNA3 vs RDNA4 mode.
# =============================================================================

# PCI vendor ids
_PCI_VENDOR_NVIDIA = 0x10DE
_PCI_VENDOR_AMD = 0x1002
_PCI_VENDOR_INTEL = 0x8086

# Known AMD RDNA3 iGPU device ids (fall outside the discrete Navi3x range).
# Best-effort: misclassification is recoverable via the panel's manual
# GPU-generation override.
_AMD_RDNA3_IGPU_IDS = {0x15BF, 0x15C8, 0x150E, 0x1586}

# Navi 33 (RX 7600M XT) sits inside the Navi 2x block below, so it has to be
# picked out before the range check. Ids checked against pci.ids, 2026-10-28.
_AMD_RDNA3_IN_NAVI2X_RANGE = {0x73F0}

# Discrete RDNA2 (Navi 21/22/23 in 0x73A0-0x73FF, Navi 24 in 0x7420-0x743F).
# RDNA2 *iGPUs* (Rembrandt, Raphael, Van Gogh, Mendocino) are deliberately not
# included: AMD's FSR 4.1.2 support list names RX 6000 discrete GPUs and the
# Ryzen Z2 A only, so those iGPUs stay "other".
_AMD_NAVI2X_RANGES = ((0x73A0, 0x73FF), (0x7420, 0x743F))


class LinuxGPU(NamedTuple):
    """A GPU found via /sys/class/drm PCI ids."""
    vendor: str          # "nvidia" | "amd" | "intel" | "unknown"
    vendor_id: int
    device_id: int
    amd_generation: str | None  # "rdna4" | "rdna3" | "rdna2" | "other" (AMD only)


def classify_pci_gpu(vendor_id: int, device_id: int) -> LinuxGPU:
    """
    Classify a PCI (vendor, device) id pair into vendor + AMD generation.

    AMD generation uses device-id ranges: Navi 4x (RDNA4, FSR4 FP8-capable)
    sits in 0x7500-0x75FF, Navi 3x (RDNA3, FSR4 via FP16 path) in
    0x7440-0x74FF, plus the known RDNA3 iGPU ids above. Discrete Navi 2x
    (RDNA2) is 0x73A0-0x73FF and 0x7420-0x743F — the latter is Navi 24
    (RX 6400/6500 XT), which used to be misread as RDNA3.
    """
    if vendor_id == _PCI_VENDOR_NVIDIA:
        return LinuxGPU("nvidia", vendor_id, device_id, None)
    if vendor_id == _PCI_VENDOR_AMD:
        if 0x7500 <= device_id <= 0x75FF:
            gen = "rdna4"
        elif device_id in _AMD_RDNA3_IN_NAVI2X_RANGE or device_id in _AMD_RDNA3_IGPU_IDS:
            gen = "rdna3"
        elif any(lo <= device_id <= hi for lo, hi in _AMD_NAVI2X_RANGES):
            gen = "rdna2"
        elif 0x7400 <= device_id <= 0x74FF:
            gen = "rdna3"
        else:
            gen = "other"
        return LinuxGPU("amd", vendor_id, device_id, gen)
    if vendor_id == _PCI_VENDOR_INTEL:
        return LinuxGPU("intel", vendor_id, device_id, None)
    return LinuxGPU("unknown", vendor_id, device_id, None)


def _detect_linux_gpus_sync() -> list[LinuxGPU]:
    """Enumerate GPUs from /sys/class/drm/card*/device/{vendor,device}."""
    if not IS_LINUX:
        return []

    gpus: list[LinuxGPU] = []
    seen: set[tuple[int, int]] = set()
    drm_root = Path("/sys/class/drm")

    try:
        cards = sorted(
            p for p in drm_root.iterdir()
            if re.fullmatch(r"card\d+", p.name)
        )
    except OSError:
        return []

    for card in cards:
        try:
            vendor_id = int((card / "device" / "vendor").read_text().strip(), 16)
            device_id = int((card / "device" / "device").read_text().strip(), 16)
        except (OSError, ValueError):
            continue
        if (vendor_id, device_id) in seen:
            continue
        seen.add((vendor_id, device_id))
        gpus.append(classify_pci_gpu(vendor_id, device_id))

    logger.debug(f"Linux sysfs GPUs: {gpus}")
    return gpus


async def detect_linux_gpus() -> list[LinuxGPU]:
    """Async wrapper for sysfs GPU enumeration (empty list off-Linux)."""
    return await anyio.to_thread.run_sync(_detect_linux_gpus_sync, limiter=thread_io)


def pick_primary_gpu(gpus: list[LinuxGPU]) -> LinuxGPU | None:
    """
    Pick the GPU most relevant for upscaler configuration: a discrete
    NVIDIA/AMD card over an iGPU, Intel last (hybrid laptops usually render
    games on the dGPU).
    """
    def rank(gpu: LinuxGPU) -> int:
        if gpu.vendor == "nvidia":
            return 0
        if gpu.vendor == "amd":
            return {"rdna4": 1, "rdna3": 2, "rdna2": 3}.get(gpu.amd_generation or "", 4)
        if gpu.vendor == "intel":
            return 5
        return 6

    return min(gpus, key=rank) if gpus else None


# =============================================================================
# Cross-platform PCI GPU enumeration + FSR 4 capability
# =============================================================================
#
# classify_pci_gpu() is pure logic over (vendor id, device id) and is therefore
# platform-agnostic; only the *enumeration* differs. Linux reads sysfs; Windows
# reads the display-adapter class key, whose MatchingDeviceId values look like
# "pci\ven_1002&dev_744c&subsys_...". winreg is stdlib, so this adds no
# dependency and no subprocess.

# Alias: the NamedTuple predates Windows support and kept its original name for
# compatibility. New code should prefer PCIGPU, which is what it actually is.
PCIGPU = LinuxGPU

_WINDOWS_DISPLAY_CLASS_GUID = "{4d36e968-e325-11ce-bfc1-08002be10318}"
_MATCHING_DEVICE_ID_RE = re.compile(
    r"pci\\ven_([0-9a-f]{4})&dev_([0-9a-f]{4})", re.IGNORECASE
)

# AMD generations that can run the FSR 4 upscaler. RDNA 4 runs the FP8 path;
# RDNA 3 gained support in FSR Upscaling 4.1.1, and discrete RDNA 2 (RX 6000) in
# 4.1.2 (FidelityFX SDK 2.4.0). AMD states the new hardware support ships in the
# SDK DLLs and needs no particular driver, and the FSR 4 install always writes
# our cached 4.1.2+ upscaler, so RDNA 2 is safe to include. Everything else —
# RDNA 1 and older, RDNA 2 iGPUs (see _AMD_NAVI2X_RANGES), and every non-AMD
# vendor — cannot run FSR 4, so installing the FSR 4 DLL set over a working
# FSR 3.1 game there removes upscaling rather than upgrading it.
FSR4_CAPABLE_AMD_GENERATIONS = frozenset({"rdna2", "rdna3", "rdna4"})


def _detect_windows_gpus_sync() -> list[PCIGPU]:
    """Enumerate GPUs from the Windows display-adapter class key."""
    if not IS_WINDOWS:
        return []

    import winreg

    gpus: list[PCIGPU] = []
    seen: set[tuple[int, int]] = set()
    key_path = rf"SYSTEM\CurrentControlSet\Control\Class\{_WINDOWS_DISPLAY_CLASS_GUID}"

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as class_key:
            index = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(class_key, index)
                except OSError:
                    break  # No more subkeys
                index += 1

                # Only the numbered instance keys ("0000", "0001", ...) describe
                # adapters; siblings like "Configuration" do not.
                if not subkey_name.isdigit():
                    continue

                try:
                    with winreg.OpenKey(class_key, subkey_name) as adapter:
                        matching_id, _ = winreg.QueryValueEx(adapter, "MatchingDeviceId")
                except OSError:
                    continue

                match = _MATCHING_DEVICE_ID_RE.search(str(matching_id))
                if not match:
                    continue

                vendor_id = int(match.group(1), 16)
                device_id = int(match.group(2), 16)
                if (vendor_id, device_id) in seen:
                    continue
                seen.add((vendor_id, device_id))
                gpus.append(classify_pci_gpu(vendor_id, device_id))
    except OSError as e:
        logger.debug(f"Windows GPU registry enumeration failed: {e}")
        return []

    logger.debug(f"Windows registry GPUs: {gpus}")
    return gpus


def detect_gpus_sync() -> list[PCIGPU]:
    """Enumerate GPUs on whichever platform we're running on."""
    if IS_WINDOWS:
        return _detect_windows_gpus_sync()
    if IS_LINUX:
        return _detect_linux_gpus_sync()
    return []


def gpu_supports_fsr4(gpu: PCIGPU) -> bool:
    """True if this GPU can actually run the FSR 4 upscaler."""
    return (
        gpu.vendor == "amd"
        and (gpu.amd_generation or "") in FSR4_CAPABLE_AMD_GENERATIONS
    )


# The installed GPUs do not change while the app runs, and enumeration hits the
# registry (Windows) or sysfs (Linux). Computed once per process under a lock so
# concurrent first callers on the free-threaded build enumerate only once, and
# the INFO verdict is logged once rather than per DLL / per game.
_fsr4_capable: bool | None = None
_fsr4_lock = threading.Lock()


def _compute_system_supports_fsr4() -> bool:
    gpus = detect_gpus_sync()
    if not gpus:
        logger.info("No GPUs enumerated - treating system as not FSR 4 capable")
        return False

    capable = [g for g in gpus if gpu_supports_fsr4(g)]
    if capable:
        logger.info(f"FSR 4 capable GPU detected: {capable[0]}")
        return True

    logger.info(
        "No FSR 4 capable GPU (RX 6000 or newer) detected - FSR 4 DLLs will not be added to games "
        f"that lack them (found: {[g.vendor for g in gpus]})"
    )
    return False


def system_supports_fsr4_sync() -> bool:
    """
    True if ANY installed GPU can run FSR 4. Memoized for the process lifetime.

    Used to gate *installing new* FidelityFX DLLs into a game that ships only
    FSR 3.1: on hardware that cannot run FSR 4 this would swap working
    upscaling for none at all. Replacing DLLs a game already has is unaffected.

    Deliberately fails CLOSED — if enumeration returns nothing (unsupported
    platform, registry unreadable, sysfs absent) this returns False and the
    caller keeps today's replace-only behaviour. An enumeration that RAISES is
    not memoized, so a transient failure is retried on the next call.
    """
    global _fsr4_capable
    cached = _fsr4_capable
    if cached is not None:
        return cached
    with _fsr4_lock:
        if _fsr4_capable is None:
            _fsr4_capable = _compute_system_supports_fsr4()
        return _fsr4_capable


def _reset_fsr4_cache() -> None:
    """Forget the memoized FSR 4 verdict (tests)."""
    global _fsr4_capable
    with _fsr4_lock:
        _fsr4_capable = None


async def system_supports_fsr4() -> bool:
    """Async wrapper for :func:`system_supports_fsr4_sync`."""
    return await anyio.to_thread.run_sync(system_supports_fsr4_sync, limiter=thread_io)


async def cleanup_nvml() -> None:
    """
    Cleanup NVML resources on application exit.

    Should be called during application shutdown.
    """

    def _shutdown():
        global _nvml_initialized
        with _nvml_lock:
            if _nvml_initialized:
                try:
                    import pynvml
                    pynvml.nvmlShutdown()
                    _nvml_initialized = False
                    logger.debug("NVML shutdown complete")
                except Exception as e:
                    logger.warning(f"NVML shutdown error: {e}")

    await anyio.to_thread.run_sync(_shutdown, limiter=thread_io)
