import os
import threading
from pathlib import Path
from typing import Any
from .config import LauncherPathName, config_manager, Concurrency
from .constants import DLL_GROUPS
from .utils import find_game_root
from .vdf_parser import VDFParser
from .platform_utils import IS_WINDOWS, IS_LINUX
import asyncio
import anyio
from dlss_updater.concurrency_limiters import thread_cpu, thread_io, io_heavy
from dlss_updater.logger import setup_logger
from dlss_updater.task_registry import register_task
import sys

# Check if running on free-threaded Python (GIL disabled)
try:
    GIL_DISABLED = not sys._is_gil_enabled()
except AttributeError:
    GIL_DISABLED = False

logger = setup_logger()

# Log scanner configuration at module load
if GIL_DISABLED:
    logger.info("Scanner: Using parallel os.scandir() with GIL disabled (true parallelism)")
else:
    logger.info("Scanner: Using parallel os.scandir() with GIL enabled (I/O parallelism)")


def _scan_dir_entries(directory: str, dll_names_lower: frozenset) -> tuple[list[str], list[str]]:
    """One ``os.scandir`` of ``directory``: (matching DLL files, subdirs to walk).

    Subdirectories named in _SKIP_DIRECTORIES are pruned; symlinks are never
    followed. An unreadable directory yields two empty lists.
    """
    found: list[str] = []
    subdirs: list[str] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    name_lower = entry.name.lower()
                    if entry.is_file(follow_symlinks=False):
                        if name_lower in dll_names_lower:
                            found.append(entry.path)
                    elif entry.is_dir(follow_symlinks=False):
                        if name_lower not in _SKIP_DIRECTORIES:
                            subdirs.append(entry.path)
                except OSError:
                    continue
    except OSError as e:
        logger.debug(f"Cannot access {directory}: {e}")
    return found, subdirs


def _scandir_walk_sync(root_path: str, dll_names_lower: frozenset) -> list[str]:
    """Walk ``root_path`` (iteratively, on the calling thread) for DLLs.

    Plain synchronous function: run it on a worker thread. Parallelism comes
    from the async caller fanning subtrees out (see _scandir_walk_async), NOT
    from a thread pool created inside the worker - that nested pool used to
    multiply every thread_io slot into a full pool of its own.
    """
    results: list[str] = []
    stack = [root_path]
    while stack:
        found, subdirs = _scan_dir_entries(stack.pop(), dll_names_lower)
        results.extend(found)
        stack.extend(subdirs)
    return results


def _parallel_scandir_walk(root_path: str, dll_names_lower: frozenset, max_workers: int | None = None) -> list[str]:
    """Synchronous walk of ``root_path`` for DLLs (kept for sync callers).

    ``max_workers`` is ignored and kept only for API compatibility; async code
    should use :func:`_scandir_walk_async`, which parallelises across subtrees
    on the shared ``thread_io`` limiter.
    """
    return _scandir_walk_sync(root_path, dll_names_lower)


async def _scandir_walk_async(root_path: str, dll_names_lower: frozenset) -> list[str]:
    """Parallel DLL walk of ``root_path``.

    Lists the root on one worker, then walks each top-level subtree as its own
    ``thread_io`` job from a single task group - bounded, true OS-thread
    parallelism (free-threaded build) with no nested executors. Results are
    collected in top-level-directory order.
    """
    found, top_level_dirs = await anyio.to_thread.run_sync(
        _scan_dir_entries, root_path, dll_names_lower, limiter=thread_io
    )
    if not top_level_dirs:
        return found

    sub_results: list[list[str] | None] = [None] * len(top_level_dirs)

    async def _walk(i: int, directory: str) -> None:
        try:
            sub_results[i] = await anyio.to_thread.run_sync(
                _scandir_walk_sync, directory, dll_names_lower, limiter=thread_io
            )
        except Exception as e:
            logger.warning(f"Unexpected error scanning {directory}: {e}", exc_info=True)

    async with anyio.create_task_group() as tg:
        for i, directory in enumerate(top_level_dirs):
            tg.start_soon(_walk, i, directory)

    results = list(found)
    for sub in sub_results:
        if sub:
            results.extend(sub)
    return results


# Thread-safe lock for scanner globals (Python 3.14 free-threading)
_scanner_lock = threading.Lock()

# Pre-computed frozen set of DLL names for O(1) lookup (populated at scan time)
# Note: frozenset is immutable, but the variable itself can be reassigned
# We use _scanner_lock to protect updates in free-threaded Python
_dll_names_lower: frozenset = frozenset()

def _update_dll_names_lower(dll_names: list[str]) -> frozenset:
    """Thread-safe update of global DLL names (called once per scan).

    This function ensures that the global _dll_names_lower is updated atomically
    in a free-threaded Python environment. Since frozenset is immutable, the
    only race condition is during reassignment.

    Args:
        dll_names: List of DLL names to convert to lowercase frozenset

    Returns:
        The new frozenset (also assigned to global)
    """
    global _dll_names_lower
    new_set = frozenset(d.lower() for d in dll_names)
    with _scanner_lock:
        _dll_names_lower = new_set
    return new_set


def _get_dll_names_lower() -> frozenset:
    """Thread-safe read of global DLL names.

    Returns:
        Current frozenset of lowercase DLL names
    """
    with _scanner_lock:
        return _dll_names_lower


async def _safe_progress_callback(progress_callback, current: int, total: int, message: str) -> None:
    """Progress callback wrapper (no-op when no callback is given).

    Every call site awaits it sequentially from the scan coroutine, so no lock
    is needed - and a threading.Lock held across an ``await`` (as this used to
    do) would block the event-loop thread if it were ever contended.

    Args:
        progress_callback: The async callback function (or None)
        current: Current progress value
        total: Total progress value
        message: Progress message
    """
    if progress_callback:
        await progress_callback(current, total, message)


# Directories to skip during scanning (common non-game folders)
_SKIP_DIRECTORIES: frozenset = frozenset({
    '__pycache__', '.git', '.svn', '.hg', 'node_modules',
    'logs', 'log', 'saves', 'save', 'screenshots', 'crash',
    'crashdumps', 'dumps', 'temp', 'tmp', 'cache', '.cache',
    'shader_cache', 'shadercache', 'gpucache', 'webcache'
})


def get_steam_install_path():
    """
    Get Steam install path, auto-detecting from registry (Windows) or
    common paths (Linux) if not configured.
    """
    try:
        # Check for configured paths first (works on both platforms)
        existing_paths = config_manager.get_launcher_paths(LauncherPathName.STEAM)
        if existing_paths:
            # Return first path (main Steam installation)
            path = existing_paths[0]
            # Remove steamapps/common if it exists (handle both path separators)
            path = path.replace("\\steamapps\\common", "").replace("/steamapps/common", "")
            logger.debug(f"Using configured Steam path: {path}")
            return path

        if IS_WINDOWS:
            # Windows: Use registry detection
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"
            )
            value, _ = winreg.QueryValueEx(key, "InstallPath")
            config_manager.add_launcher_path(LauncherPathName.STEAM, str(value))
            return value

        elif IS_LINUX:
            # Linux: Check common Steam installation paths
            from dlss_updater.linux_paths import get_linux_steam_path_sync
            steam_path = get_linux_steam_path_sync()
            if steam_path:
                config_manager.add_launcher_path(LauncherPathName.STEAM, str(steam_path))
                return str(steam_path)
            return None

    except (FileNotFoundError, ImportError) as e:
        logger.debug(f"Could not find Steam install path: {e}")
        return None


def get_steam_manual_paths() -> list[Path]:
    """
    Get manually configured Steam paths (sub-folders).

    These are additional paths beyond the auto-detected Steam libraries.
    Returns paths with steamapps/common appended if they don't have it.
    """
    manual_paths = []
    configured_paths = config_manager.get_launcher_paths(LauncherPathName.STEAM)

    for path_str in configured_paths:
        path = Path(path_str)
        # Check if this is a Steam root (has steamapps/common)
        common_path = path / "steamapps" / "common"
        if common_path.exists():
            manual_paths.append(common_path)
        # Or if path itself exists (user specified a custom games directory)
        elif path.exists():
            manual_paths.append(path)

    return manual_paths


def get_steam_libraries(steam_path):
    logger.debug(f"Looking for Steam libraries in: {steam_path}")
    library_folders_path = Path(steam_path) / "steamapps" / "libraryfolders.vdf"
    logger.debug(f"Checking libraryfolders.vdf at: {library_folders_path}")

    if not library_folders_path.exists():
        default_path = Path(steam_path) / "steamapps" / "common"
        logger.debug(
            f"libraryfolders.vdf not found, using default path: {default_path}"
        )
        return [default_path]

    libraries = []
    with library_folders_path.open("r", encoding="utf-8") as file:
        lines = file.readlines()
        for line in lines:
            if "path" in line:
                path = line.split('"')[3]
                library_path = Path(path) / "steamapps" / "common"
                logger.debug(f"Found Steam library: {library_path}")
                libraries.append(library_path)

    logger.debug(f"Found total Steam libraries: {len(libraries)}")
    for lib in libraries:
        logger.debug(f"Steam library path: {lib}")
    return libraries


async def _find_dlls_unfiltered(library_paths, launcher_name, dll_names) -> list[str]:
    """Every matching DLL under ``library_paths`` (no whitelist filtering).

    Each library is walked by _scandir_walk_async (its top-level subtrees fan
    out over the shared thread_io limiter) and all libraries run concurrently
    from one task group. Results are index-keyed so ordering across library
    paths is preserved regardless of completion order; per-library errors are
    logged and skipped.
    """
    logger.debug(f"Searching for DLLs in {launcher_name}")

    # Pre-compute lowercase DLL names for O(1) lookup
    dll_names_lower = frozenset(d.lower() for d in dll_names)

    library_paths = list(library_paths)
    lib_results: list[list[str] | None] = [None] * len(library_paths)

    async def _scan_worker(i: int, library_path) -> None:
        logger.debug(f"Scanning directory: {library_path}")
        try:
            lib_results[i] = await _scandir_walk_async(str(library_path), dll_names_lower)
        except Exception as e:
            logger.error(f"Error scanning {library_path}: {e}")

    async with anyio.create_task_group() as tg:
        for i, library_path in enumerate(library_paths):
            tg.start_soon(_scan_worker, i, library_path)

    potential_dlls: list[str] = []
    for lib_dlls in lib_results:
        if lib_dlls:
            potential_dlls.extend(lib_dlls)
    return potential_dlls


async def _filter_whitelisted(dll_paths: list[str], launcher_name: str) -> list[str]:
    """Drop DLLs belonging to whitelisted games (one batch lookup)."""
    if not dll_paths:
        return []
    from .whitelist import check_whitelist_batch

    whitelist_results = await check_whitelist_batch(dll_paths)
    kept = []
    for dll_path in dll_paths:
        if not whitelist_results.get(dll_path, True):  # Default to True if error
            logger.debug(f"Found non-whitelisted DLL in {launcher_name}: {dll_path}")
            kept.append(dll_path)
        else:
            logger.debug(f"Skipped whitelisted game in {launcher_name}: {dll_path}")
    return kept


async def find_dlls(library_paths, launcher_name, dll_names):
    """Find DLLs from a filtered list of DLL names using batch whitelist checking"""
    potential_dlls = await _find_dlls_unfiltered(library_paths, launcher_name, dll_names)
    dll_paths = await _filter_whitelisted(potential_dlls, launcher_name)
    logger.debug(f"Found {len(dll_paths)} DLLs in {launcher_name}")
    return dll_paths


def get_user_input(prompt):
    user_input = input(prompt).strip()
    return None if user_input.lower() in ["n/a", ""] else user_input


async def _existing_paths(paths: list[str]) -> list[Path]:
    """``[Path(p) for p in paths if Path(p).exists()]`` on one worker thread."""
    if not paths:
        return []

    def _filter() -> list[Path]:
        return [Path(p) for p in paths if Path(p).exists()]

    return await anyio.to_thread.run_sync(_filter, limiter=thread_io)


async def get_ea_games():
    """Get all configured EA game paths (multi-path support)."""
    return await _existing_paths(config_manager.get_launcher_paths(LauncherPathName.EA))


def get_ubisoft_install_path():
    """
    Get Ubisoft install path from registry (auto-detection for first path).
    Only available on Windows - returns None on Linux.
    """
    try:
        # Check if we already have configured paths (works on both platforms)
        existing_paths = config_manager.get_launcher_paths(LauncherPathName.UBISOFT)
        if existing_paths:
            return existing_paths[0]  # Return first path for backward compat

        # Registry detection only available on Windows
        if not IS_WINDOWS:
            return None

        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Ubisoft\Launcher"
        )
        value, _ = winreg.QueryValueEx(key, "InstallDir")
        config_manager.add_launcher_path(LauncherPathName.UBISOFT, str(value))
        return value
    except (FileNotFoundError, ImportError):
        return None


# =============================================================================
# UNIFIED LAUNCHER PATH AUTO-DETECTION
# =============================================================================
# Registry paths and value keys for each launcher

_LAUNCHER_REGISTRY_INFO: dict = {
    LauncherPathName.STEAM: {
        "registry_path": r"SOFTWARE\WOW6432Node\Valve\Steam",
        "value_key": "InstallPath",
        "games_subdir": "steamapps\\common",
    },
    LauncherPathName.EA: {
        "registry_path": r"SOFTWARE\WOW6432Node\Electronic Arts\EA Desktop",
        "value_key": "InstallLocation",
        "games_subdir": None,
    },
    LauncherPathName.EPIC: {
        "registry_path": r"com.epicgames.launcher\DefaultIcon",
        "value_key": "",  # Empty string = default value
        "games_subdir": None,
        "hive": "HKCR",  # Use HKEY_CLASSES_ROOT instead of HKLM
        "parse_exe_path": True,  # Parse exe path to get Epic Games folder
    },
    LauncherPathName.UBISOFT: {
        "registry_path": r"SOFTWARE\WOW6432Node\Ubisoft\Launcher",
        "value_key": "InstallDir",
        "games_subdir": "games",
    },
    LauncherPathName.GOG: {
        "registry_path": r"SOFTWARE\WOW6432Node\GOG.com\GalaxyClient\\paths",
        "value_key": "client",
        "games_subdir": "Games",
    },
    LauncherPathName.BATTLENET: {
        "registry_path": r"SOFTWARE\WOW6432Node\Blizzard Entertainment\\Battle.net",
        "value_key": "InstallPath",
        "games_subdir": None,
    },
    # Xbox uses WindowsApps folder, no registry detection available
    LauncherPathName.XBOX: None,
    # Custom folders don't have registry detection
    LauncherPathName.CUSTOM1: None,
    LauncherPathName.CUSTOM2: None,
    LauncherPathName.CUSTOM3: None,
    LauncherPathName.CUSTOM4: None,
}


def auto_detect_launcher_path(launcher: LauncherPathName) -> str | None:
    """
    Auto-detect launcher installation path from Windows registry.

    This unified function handles registry-based path detection for all supported
    launchers. It queries the Windows registry for the launcher's installation
    path and optionally appends the games subdirectory.

    Args:
        launcher: The launcher to detect (LauncherPathName enum)

    Returns:
        The detected path string if found, or None if:
        - The launcher is not installed
        - The launcher doesn't support registry detection (Xbox, Custom folders)
        - Running on a non-Windows platform
        - Any registry access error occurs

    Example:
        >>> path = auto_detect_launcher_path(LauncherPathName.STEAM)
        >>> if path:
        ...     print(f"Steam found at: {path}")

    Note:
        This function does NOT automatically add paths to config_manager.
        The caller is responsible for that if desired.
    """
    # Registry detection only available on Windows
    if not IS_WINDOWS:
        logger.debug(f"Auto-detection not available on Linux for {launcher.name}")
        return None

    # Get registry info for this launcher
    registry_info = _LAUNCHER_REGISTRY_INFO.get(launcher)

    # Return None for launchers without registry detection
    if registry_info is None:
        logger.debug(f"No registry detection available for {launcher.name}")
        return None

    try:
        # Import winreg at function level to avoid import errors on non-Windows
        import winreg

        registry_path = registry_info["registry_path"]
        value_key = registry_info["value_key"]
        games_subdir = registry_info.get("games_subdir")
        hive = registry_info.get("hive", "HKLM")  # Default to HKEY_LOCAL_MACHINE
        parse_exe_path = registry_info.get("parse_exe_path", False)

        # Determine which registry hive to use
        if hive == "HKCR":
            registry_hive = winreg.HKEY_CLASSES_ROOT
            hive_name = "HKCR"
        else:
            registry_hive = winreg.HKEY_LOCAL_MACHINE
            hive_name = "HKLM"

        logger.debug(f"Attempting registry detection for {launcher.name}")
        logger.debug(f"  Registry path: {hive_name}\\{registry_path}")
        logger.debug(f"  Value key: {value_key if value_key else '(Default)'}")

        # Open the registry key
        key = winreg.OpenKey(
            registry_hive,
            registry_path
        )

        try:
            # Query the value (empty string = default value)
            value, _ = winreg.QueryValueEx(key, value_key)

            if value:
                value_str = str(value)

                # Special handling for exe paths (e.g., Epic Games DefaultIcon)
                # Value format: "C:\...\EpicGamesLauncher.exe,0"
                if parse_exe_path:
                    # Remove trailing ",0" or similar if present
                    if "," in value_str:
                        value_str = value_str.rsplit(",", 1)[0]

                    # Extract the base launcher folder (e.g., "Epic Games")
                    # From: C:\Program Files\Epic Games\Launcher\Portal\Binaries\Win64\EpicGamesLauncher.exe
                    # To:   C:\Program Files\Epic Games
                    path_parts = Path(value_str).parts
                    for i, part in enumerate(path_parts):
                        if "Epic Games" in part:
                            detected_path = str(Path(*path_parts[:i+1]))
                            logger.info(f"Auto-detected {launcher.name} path (from exe): {detected_path}")
                            return detected_path

                    # Fallback: couldn't find Epic Games folder
                    logger.debug(f"Could not extract Epic Games folder from: {value_str}")
                    return None

                # Standard path handling
                if games_subdir:
                    detected_path = str(Path(value_str) / games_subdir)
                else:
                    detected_path = value_str

                logger.info(f"Auto-detected {launcher.name} path: {detected_path}")
                return detected_path
            else:
                logger.debug(f"Registry value for {launcher.name} is empty")
                return None

        finally:
            winreg.CloseKey(key)

    except FileNotFoundError:
        # Registry key or value doesn't exist - launcher not installed
        logger.debug(f"{launcher.name} not found in registry (not installed)")
        return None

    except PermissionError as e:
        # Access denied to registry key
        logger.warning(f"Permission denied accessing registry for {launcher.name}: {e}")
        return None

    except ImportError:
        # winreg not available (non-Windows platform)
        logger.debug(f"winreg not available - running on non-Windows platform")
        return None

    except OSError as e:
        # Other OS-level errors (e.g., registry corruption)
        logger.warning(f"OS error detecting {launcher.name} path: {e}")
        return None

    except Exception as e:
        # Catch-all for unexpected errors
        logger.error(f"Unexpected error detecting {launcher.name} path: {e}")
        return None


def auto_detect_steam_library_paths() -> list[str]:
    """
    Auto-detect all Steam library paths by reading libraryfolders.vdf.

    Unlike auto_detect_launcher_path (which only returns the primary install),
    this reads Steam's libraryfolders.vdf to discover all library folders
    across multiple drives.

    Returns:
        List of steamapps/common paths for all discovered libraries.
        Empty list if Steam is not installed or detection fails.
    """
    # Determine the Steam install root (cross-platform).
    if IS_WINDOWS:
        # Windows: derive root from the registry-detected install path.
        primary = auto_detect_launcher_path(LauncherPathName.STEAM)
        if not primary:
            return []
        # primary is e.g. "C:\Program Files (x86)\Steam\steamapps\common"
        steam_root = primary.replace("\\steamapps\\common", "").replace("/steamapps/common", "")
    else:
        # Linux: registry detection is unavailable, so probe common install
        # locations (native + Flatpak Steam) instead (Issue #228).
        from dlss_updater.linux_paths import get_linux_steam_path_sync

        steam_path = get_linux_steam_path_sync()
        if not steam_path:
            return []
        steam_root = str(steam_path)

    # Use existing get_steam_libraries to parse libraryfolders.vdf
    libraries = get_steam_libraries(steam_root)

    # get_steam_libraries returns Path objects of steamapps/common dirs
    paths = []
    for lib_path in libraries:
        path_str = str(lib_path)
        if Path(path_str).exists():
            paths.append(path_str)
            logger.debug(f"Auto-detected Steam library: {path_str}")
        else:
            logger.debug(f"Steam library path does not exist, skipping: {path_str}")

    if not paths:
        # Fallback to the default steamapps/common under the Steam root
        fallback = str(Path(steam_root) / "steamapps" / "common")
        if Path(fallback).exists():
            paths = [fallback]

    logger.info(f"Auto-detected {len(paths)} Steam library path(s)")
    return paths


async def auto_detect_all_launcher_paths() -> dict[LauncherPathName, str | None]:
    """
    Auto-detect paths for all launchers that support registry detection.

    This async function runs registry detection for all launchers in parallel
    using a thread pool, since registry access is I/O-bound.

    Returns:
        Dict mapping LauncherPathName to detected path (or None if not found)

    Example:
        >>> paths = await auto_detect_all_launcher_paths()
        >>> for launcher, path in paths.items():
        ...     if path:
        ...         print(f"{launcher.name}: {path}")
    """
    results: dict[LauncherPathName, str | None] = {}

    # Get all launchers that support registry detection
    detectable_launchers = [
        launcher for launcher, info in _LAUNCHER_REGISTRY_INFO.items()
        if info is not None
    ]

    if not detectable_launchers:
        return results

    # Run detection in parallel using thread pool (registry I/O is blocking)
    detect_results: list[tuple[LauncherPathName, str | None] | None] = [None] * len(detectable_launchers)
    detect_errors: list[Exception | None] = [None] * len(detectable_launchers)

    async def detect_single(i: int, launcher: LauncherPathName) -> None:
        try:
            path = await anyio.to_thread.run_sync(
                auto_detect_launcher_path, launcher, limiter=thread_io
            )
            detect_results[i] = (launcher, path)
        except Exception as e:
            detect_errors[i] = e

    async with anyio.create_task_group() as tg:
        for i, launcher in enumerate(detectable_launchers):
            tg.start_soon(detect_single, i, launcher)

    for i, result in enumerate(detect_results):
        if detect_errors[i] is not None:
            logger.error(f"Error in parallel launcher detection: {detect_errors[i]}")
            continue
        launcher, path = result
        results[launcher] = path

    # Add None entries for non-detectable launchers
    for launcher, info in _LAUNCHER_REGISTRY_INFO.items():
        if info is None:
            results[launcher] = None

    logger.info(f"Auto-detection complete: {sum(1 for p in results.values() if p)} launchers found")
    return results


async def get_ubisoft_games():
    """Get all configured Ubisoft game paths (multi-path support)."""
    ubisoft_paths = config_manager.get_launcher_paths(LauncherPathName.UBISOFT)

    def _valid() -> list[Path]:
        valid_paths = []
        for ubisoft_path in ubisoft_paths:
            # Try with /games subdirectory first (standard Ubisoft layout)
            games_path = Path(ubisoft_path) / "games"
            if games_path.exists():
                valid_paths.append(games_path)
            # Also check the path directly (for custom sub-folders)
            elif Path(ubisoft_path).exists():
                valid_paths.append(Path(ubisoft_path))
        return valid_paths

    if not ubisoft_paths:
        return []
    return await anyio.to_thread.run_sync(_valid, limiter=thread_io)


async def get_epic_games():
    """Get all configured Epic game paths (multi-path support)."""
    return await _existing_paths(config_manager.get_launcher_paths(LauncherPathName.EPIC))


async def get_gog_games():
    """Get all configured GOG game paths (multi-path support)."""
    return await _existing_paths(config_manager.get_launcher_paths(LauncherPathName.GOG))


async def get_battlenet_games():
    """Get all configured Battle.net game paths (multi-path support)."""
    return await _existing_paths(config_manager.get_launcher_paths(LauncherPathName.BATTLENET))


async def get_xbox_games():
    """Get all configured Xbox game paths (multi-path support)."""
    return await _existing_paths(config_manager.get_launcher_paths(LauncherPathName.XBOX))


async def get_custom_folder(folder_num):
    """Get all configured paths for a custom folder (multi-path support)."""
    launcher = getattr(LauncherPathName, f"CUSTOM{folder_num}")
    return await _existing_paths(config_manager.get_launcher_paths(launcher))


async def scan_game_for_dlls(game_path: Path, dll_names_lower: frozenset) -> list[str]:
    """
    Scan a single game directory for DLLs using optimized os.scandir().

    This is MUCH faster than os.walk() because:
    - Uses os.scandir() which avoids extra stat() calls
    - Uses frozenset for O(1) membership testing
    - Skips known non-game directories
    - Runs in thread pool to avoid blocking event loop

    Args:
        game_path: Path to the game directory
        dll_names_lower: Frozenset of lowercase DLL names to search for

    Returns:
        List of found DLL paths
    """
    return await anyio.to_thread.run_sync(
        _scandir_walk_sync, str(game_path), dll_names_lower, limiter=thread_io
    )


async def scan_games_for_dlls_parallel(
    games: list[dict[str, Any]],
    dll_names_lower: frozenset,
    max_concurrent: int | None = None
) -> dict[str, list[str]]:
    """
    Scan multiple game directories for DLLs in parallel with maximum concurrency.

    Args:
        games: List of game dicts with 'path' key
        dll_names_lower: Frozenset of lowercase DLL names
        max_concurrent: Maximum concurrent scans (default: IO_HEAVY from Concurrency)

    Returns:
        Dict mapping game path string to list of found DLLs
    """
    # max_concurrent retained for API compatibility; concurrency is now bounded
    # by the shared io_heavy limiter (sized from Concurrency.IO_HEAVY).
    results = {}
    games = list(games)
    scan_results: list[tuple[str, list[str], dict[str, Any]] | None] = [None] * len(games)
    scan_errors: list[Exception | None] = [None] * len(games)

    async def scan_with_limit(i: int, game: dict[str, Any]) -> None:
        async with io_heavy:
            try:
                game_path = game['path']
                dlls = await scan_game_for_dlls(game_path, dll_names_lower)
                scan_results[i] = (str(game_path), dlls, game)
            except Exception as e:
                scan_errors[i] = e

    async with anyio.create_task_group() as tg:
        for i, g in enumerate(games):
            tg.start_soon(scan_with_limit, i, g)

    for i, result in enumerate(scan_results):
        if scan_errors[i] is not None:
            logger.error(f"Error in parallel scan: {scan_errors[i]}")
            continue
        if result is None:
            continue
        path_str, dlls, game = result
        if dlls:
            results[path_str] = {
                'dlls': dlls,
                'game': game
            }

    return results


async def enumerate_steam_games_fast(steam_path: str) -> list[dict[str, Any]]:
    """
    Enumerate Steam games using appmanifest files (FAST).

    This is MUCH faster than walking entire Steam libraries because:
    - Only parses small manifest files (~1KB each)
    - O(n) where n = installed games, not total files
    - No directory traversal needed for enumeration

    Args:
        steam_path: Steam installation path

    Returns:
        List of game dicts with: app_id, name, path, steamapps_dir
    """
    try:
        games = await VDFParser.enumerate_steam_games(Path(steam_path))
        logger.info(f"Fast enumeration found {len(games)} Steam games via appmanifest")
        return games
    except Exception as e:
        logger.error(f"Error in fast Steam enumeration: {e}")
        return []


def _steam_dir_key(path) -> str:
    """Lookup key for a Steam game dir in the scan's app-ID map."""
    return str(Path(path)).lower()


def _unique_manual_steam_paths(steam_libraries: list[Path]) -> list[Path]:
    """Configured Steam paths not already covered by the auto-detected libraries.

    Synchronous (exists()/resolve() probes) - run on a worker thread.
    Resolves symlinks/case before comparing: on Linux, Steam's default install
    (~/.steam/steam) is commonly a symlink to ~/.local/share/Steam, and
    comparing raw strings would treat them as two different libraries (#240).
    """
    manual_paths = get_steam_manual_paths()
    if not manual_paths:
        return []

    def _resolved_lower(path: Path) -> str:
        try:
            return str(path.resolve()).lower()
        except OSError:
            return str(path).lower()

    auto_detected_libs = {_resolved_lower(lib) for lib in steam_libraries}

    unique_manual_paths = []
    for manual_path in manual_paths:
        manual_str = _resolved_lower(manual_path)
        is_duplicate = any(
            manual_str.startswith(auto_lib) or auto_lib.startswith(manual_str)
            for auto_lib in auto_detected_libs
        )
        if not is_duplicate:
            unique_manual_paths.append(manual_path)
    return unique_manual_paths


async def scan_steam_fast(
    steam_path: str,
    dll_names: list[str],
    app_id_map: dict[str, int] | None = None,
) -> list[str]:
    """
    Optimized Steam scanning using appmanifest enumeration + targeted scanning.

    Performance improvement:
    - Old: Walk entire Steam library (millions of files)
    - New: Parse manifests (hundreds of small files) + scan only game folders

    Also merges auto-detected Steam libraries with manually configured paths.
    The result is NOT whitelist-filtered; the caller filters it once.

    Args:
        steam_path: Steam installation path
        dll_names: List of DLL names to search for
        app_id_map: Optional dict filled with ``{_steam_dir_key(game dir):
            app_id}`` for every enumerated game, so app-ID resolution can reuse
            the manifests parsed here instead of re-reading them per game.

    Returns:
        List of found DLL paths
    """
    dll_names_lower = frozenset(d.lower() for d in dll_names)
    all_dlls = []

    # Step 1: Enumerate installed games via appmanifest (fast) - auto-detection
    games = await enumerate_steam_games_fast(steam_path)

    if app_id_map is not None:
        for game in games:
            if game.get('app_id'):
                app_id_map.setdefault(_steam_dir_key(game['path']), game['app_id'])

    # libraryfolders.vdf is read ONCE and used for both the fallback scan and
    # the manual-path de-duplication below (it used to be read twice).
    steam_libraries: list[Path] = []
    if steam_path:
        steam_libraries = await anyio.to_thread.run_sync(
            get_steam_libraries, steam_path, limiter=thread_io
        )

    if games:
        # Step 2: Scan game directories in parallel
        logger.info(f"Scanning {len(games)} Steam game directories for DLLs...")
        scan_results = await scan_games_for_dlls_parallel(games, dll_names_lower)

        # Collect all DLLs
        for path_str, data in scan_results.items():
            all_dlls.extend(data['dlls'])

        logger.info(f"Found {len(all_dlls)} DLLs in {len(scan_results)} Steam games (auto-detected)")
    else:
        logger.warning("No Steam games found via appmanifest, using library scan")
        # Fallback to legacy scanning
        all_dlls = await scan_steam_libraries_parallel(steam_libraries, dll_names)

    # Step 3: Also scan manually configured Steam paths (sub-folders) that the
    # auto-detected libraries don't already cover.
    unique_manual_paths = await anyio.to_thread.run_sync(
        _unique_manual_steam_paths, steam_libraries, limiter=thread_io
    )

    if unique_manual_paths:
        logger.info(f"Scanning {len(unique_manual_paths)} additional manual Steam paths...")
        # Unfiltered: find_all_dlls whitelist-filters the whole Steam result
        # once (filtering here too checked every manual-path DLL twice).
        manual_dlls = await _find_dlls_unfiltered(unique_manual_paths, "Steam (Manual)", dll_names)
        all_dlls.extend(manual_dlls)
        logger.info(f"Found {len(manual_dlls)} DLLs in manual Steam paths")

    # Remove duplicates from all_dlls
    seen = set()
    unique_dlls = []
    for dll in all_dlls:
        dll_lower = str(dll).lower()
        if dll_lower not in seen:
            seen.add(dll_lower)
            unique_dlls.append(dll)

    logger.info(f"Total Steam DLLs found: {len(unique_dlls)}")
    return unique_dlls


def dll_names_to_scan() -> list[str]:
    """Every DLL name a scan searches for.

    Unconditional across technology groups — scope is applied at update time,
    so narrowing or widening a run never needs a rescan.

    Pre-release components are the one exception: a DLL in PREVIEW_DLL_PREFERENCE
    is skipped unless its own opt-in is enabled. Enabling "FSR" must not make the
    app go looking for a DLL AMD ships as a preview (constants.py:77-87).
    """
    from .constants import PREVIEW_DLL_PREFERENCE

    names = []
    for group_dlls in DLL_GROUPS.values():
        for dll in group_dlls:
            preview_pref = PREVIEW_DLL_PREFERENCE.get(dll.lower())
            if preview_pref and not config_manager.get_update_preference(preview_pref):
                continue
            names.append(dll)
    return names


def _merge_subdirectory_games(games_dict: dict[str, list]) -> tuple[dict[str, list], int]:
    """Fold game entries nested under another entry into their topmost ancestor.

    Catches DLLs in subdirectories that find_game_root's pattern matching
    didn't attribute to the real root (custom folders). Comparison is
    case-insensitive on ``os.sep`` boundaries.

    Sorting keys with the separator mapped to ``"\\x00"`` (below every other
    character) makes every descendant of a path sort IMMEDIATELY after it, so
    one pass with a single "current root" replaces the old O(n^2) pairwise
    prefix scan. Surviving keys keep their original order; each root's DLL list
    is extended with its descendants' DLLs.

    Returns (merged dict, number of entries folded away).
    """
    if len(games_dict) < 2:
        return games_dict, 0

    def sort_key(path: str) -> str:
        return path.lower().replace(os.sep, "\x00")

    merged_into: dict[str, str] = {}
    root: str | None = None
    root_key = ""
    root_prefix = ""
    # sorted() is stable, so case-variant twins (equal keys) keep insertion
    # order and the first one stays the root, as in the old length-sorted scan.
    for path in sorted(games_dict, key=sort_key):
        key = sort_key(path)
        if root is not None and key.startswith(root_prefix):
            merged_into[path] = root
        elif root is not None and key == root_key:
            continue  # case-variant twin of the root: survives, isn't a new root
        else:
            root = path
            root_key = key
            root_prefix = key + "\x00"

    if not merged_into:
        return games_dict, 0

    result: dict[str, list] = {}
    for path, dlls in games_dict.items():
        if path not in merged_into:
            result[path] = list(dlls)
    for path, target in merged_into.items():
        result[target].extend(games_dict[path])
        logger.debug(f"Merged subdir {path} into {target}")
    return result, len(merged_into)


def _group_dlls_by_game_sync(all_dll_paths: dict[str, list]) -> dict[str, dict[str, list]]:
    """Phase 1 of recording: ``{launcher: {game_dir: [dll paths]}}``.

    Synchronous (find_game_root probes directories, resolve() canonicalises
    paths) - run the whole phase on ONE worker thread rather than on the event
    loop. resolve() results are cached per unique game directory for the pass.
    """
    all_games_dict: dict[str, dict[str, list]] = {}
    resolve_cache: dict[str, str] = {}
    for launcher, dll_paths in all_dll_paths.items():
        games_dict: dict[str, list] = {}
        normalized_to_original: dict[str, str] = {}

        for dll_path in dll_paths:
            game_dir = find_game_root(Path(dll_path), launcher)
            game_dir_key = str(game_dir)
            game_dir_normalized = resolve_cache.get(game_dir_key)
            if game_dir_normalized is None:
                game_dir_normalized = str(game_dir.resolve()).lower()
                resolve_cache[game_dir_key] = game_dir_normalized

            if game_dir_normalized not in games_dict:
                games_dict[game_dir_normalized] = []
                normalized_to_original[game_dir_normalized] = game_dir_key

            games_dict[game_dir_normalized].append(dll_path)

        games_dict_original = {
            normalized_to_original[norm_path]: dlls
            for norm_path, dlls in games_dict.items()
        }

        # Phase 1b: merge games with overlapping paths (handles custom folders)
        merged, merged_count = _merge_subdirectory_games(games_dict_original)
        if merged_count:
            logger.info(f"Merged {merged_count} duplicate game entries for {launcher}")
        all_games_dict[launcher] = merged
    return all_games_dict


def _fingerprint_and_version(dll_path: str, fingerprint) -> tuple[str | None, int | None, int | None, bool]:
    """(version, mtime_ns, size, reused) for one DLL - runs on a worker thread.

    When the file's (st_mtime_ns, st_size) match the row stored by the previous
    scan and that row has a version, the stored version is reused and the PE
    parse is skipped entirely. Otherwise the version is read from the file.
    """
    from . import updater

    try:
        st = os.stat(dll_path)
        mtime_ns: int | None = st.st_mtime_ns
        size: int | None = st.st_size
    except OSError:
        mtime_ns = size = None

    if fingerprint is not None and mtime_ns is not None:
        stored_mtime, stored_size, stored_version = fingerprint
        if stored_version is not None and stored_mtime == mtime_ns and stored_size == size:
            return stored_version, mtime_ns, size, True

    return updater.get_dll_version(dll_path), mtime_ns, size, False


async def _extract_dll_records(extract_specs: list[tuple[str, str, int]]) -> tuple[list[dict], int, int]:
    """Phase 4 of recording: DLL rows (with versions) for every (game, dll).

    Fetches the stored fingerprints for every DLL in ONE batch query, then
    stats each DLL on a worker and only PE-parses the ones that changed.

    Returns (records, number with a version, number whose version was reused).
    """
    from dlss_updater.database import db_manager
    from dlss_updater.constants import DLL_TYPE_MAP

    fingerprints: dict = {}
    if extract_specs:
        try:
            fingerprints = await anyio.to_thread.run_sync(
                db_manager.get_dll_fingerprints_sync,
                [str(dll_path) for _, dll_path, _ in extract_specs],
                limiter=thread_io,
            )
        except Exception as e:
            logger.warning(f"Could not load DLL fingerprints, re-reading every version: {e}")
            fingerprints = {}

    dll_results: list = [None] * len(extract_specs)
    dll_errors: list = [None] * len(extract_specs)

    # The io_heavy gate (sized from Concurrency.IO_HEAVY) bounds how many
    # extractions are in flight; each dispatches the stat + (maybe) CPU-bound
    # PE parse to a worker via the thread_cpu limiter.
    async def extract_with_limit(i, dll_path, game_id):
        async with io_heavy:
            try:
                dll_path_str = str(dll_path)
                dll_filename = Path(dll_path_str).name
                version, mtime_ns, size, reused = await anyio.to_thread.run_sync(
                    _fingerprint_and_version, dll_path_str, fingerprints.get(dll_path_str),
                    limiter=thread_cpu,
                )
                dll_results[i] = ({
                    'game_id': game_id,
                    'dll_type': DLL_TYPE_MAP.get(dll_filename.lower(), "Unknown"),
                    'dll_filename': dll_filename,
                    'dll_path': dll_path_str,
                    'current_version': version,
                    'file_mtime_ns': mtime_ns,
                    'file_size': size,
                }, reused)
            except Exception as e:
                dll_errors[i] = e

    async with anyio.create_task_group() as tg:
        for i, (_game_path, dll_path, game_id) in enumerate(extract_specs):
            tg.start_soon(extract_with_limit, i, dll_path, game_id)

    records: list[dict] = []
    with_versions = 0
    reused_count = 0
    for i, result in enumerate(dll_results):
        if dll_errors[i] is not None:
            logger.error(f"Error extracting DLL info: {dll_errors[i]}")
            continue
        if result is None:
            continue
        record, reused = result
        records.append(record)
        if record.get('current_version'):
            with_versions += 1
        if reused:
            reused_count += 1
    return records, with_versions, reused_count


async def find_all_dlls(progress_callback=None):
    """
    Find all DLLs across configured launchers

    Args:
        progress_callback: Optional callback(current, total, message) for progress updates
    """
    logger.info("Starting find_all_dlls function")

    # Report initialization (using thread-safe wrapper for free-threaded Python)
    await _safe_progress_callback(progress_callback, 0, 100, "Initializing scan...")

    all_dll_paths = {
        "Steam": [],
        "EA Launcher": [],
        "Ubisoft Launcher": [],
        "Epic Games Launcher": [],
        "GOG Launcher": [],
        "Battle.net Launcher": [],
        "Xbox Launcher": [],
        "Custom Folder 1": [],
        "Custom Folder 2": [],
        "Custom Folder 3": [],
        "Custom Folder 4": [],
        "_skipped_paths": [],  # Paths skipped due to permissions (Linux)
    }

    dll_names = dll_names_to_scan()

    # Skip if no technologies selected
    if not dll_names:
        logger.info("No technologies selected for update, skipping scan")
        await _safe_progress_callback(progress_callback, 100, 100, "No technologies selected")
        return all_dll_paths

    # Report preparation complete
    await _safe_progress_callback(progress_callback, 5, 100, "Preparing to scan launchers...")

    # Fresh manifest memo per scan (games may have been installed/removed).
    from dlss_updater.steam_integration import clear_manifest_memo
    clear_manifest_memo()

    # {_steam_dir_key(game dir): app_id} from the Steam enumeration, filled by
    # scan_steam_fast and used as tier 1 of app-ID resolution below.
    steam_app_id_map: dict[str, int] = {}

    # Linux: the permission-skipped paths report is independent of the scan, so
    # compute it concurrently on one worker instead of re-running the whole
    # Linux path discovery after the scan finished.
    skipped_task = None
    if IS_LINUX:
        from dlss_updater.linux_paths import collect_linux_skipped_paths
        skipped_task = register_task(
            asyncio.create_task(collect_linux_skipped_paths()), "scan_linux_skipped_paths"
        )

    # Define async functions for each launcher
    async def scan_steam():
        # Registry / filesystem probe - keep it off the event loop.
        steam_path = await anyio.to_thread.run_sync(get_steam_install_path, limiter=thread_io)
        if steam_path:
            # Use optimized appmanifest-based scanning (FAST)
            all_steam_dlls = await scan_steam_fast(steam_path, dll_names, steam_app_id_map)
            # Whitelist-filter the whole Steam result exactly once.
            return await _filter_whitelisted(all_steam_dlls, "Steam")
        return []

    async def scan_ea():
        ea_games = await get_ea_games()
        if ea_games:
            return await find_dlls(ea_games, "EA Launcher", dll_names)
        return []

    async def scan_ubisoft():
        # Try auto-detection first if no paths configured (registry read: off
        # the event loop). This will auto-add the path if found in registry.
        await anyio.to_thread.run_sync(get_ubisoft_install_path, limiter=thread_io)
        ubisoft_games = await get_ubisoft_games()
        if ubisoft_games:
            return await find_dlls(ubisoft_games, "Ubisoft Launcher", dll_names)
        return []

    async def scan_epic():
        epic_games = await get_epic_games()
        if epic_games:
            return await find_dlls(epic_games, "Epic Games Launcher", dll_names)
        return []

    async def scan_gog():
        gog_games = await get_gog_games()
        if gog_games:
            return await find_dlls(gog_games, "GOG Launcher", dll_names)
        return []

    async def scan_battlenet():
        battlenet_games = await get_battlenet_games()
        if battlenet_games:
            return await find_dlls(battlenet_games, "Battle.net Launcher", dll_names)
        return []

    async def scan_xbox():
        xbox_games = await get_xbox_games()
        if xbox_games:
            return await find_dlls(xbox_games, "Xbox Launcher", dll_names)
        return []

    async def scan_custom(folder_num):
        custom_folder = await get_custom_folder(folder_num)
        if custom_folder:
            return await find_dlls(
                custom_folder, f"Custom Folder {folder_num}", dll_names
            )
        return []

    # Create tasks for all launchers and register them for shutdown tracking
    # This ensures tasks are cancelled gracefully during application shutdown.
    #
    # Auto-detection (get_steam_install_path / get_ubisoft_install_path inside
    # the scan_* tasks) can add_launcher_path once per detected launcher, each
    # of which would otherwise rewrite config.toml. Wrap the whole concurrent
    # scan in a single deferred_save() batch so the file is rewritten at most
    # once when detection completes, regardless of how many paths were added.
    with config_manager.deferred_save():
        tasks = {
            "Steam": register_task(asyncio.create_task(scan_steam()), "scan_steam"),
            "EA Launcher": register_task(asyncio.create_task(scan_ea()), "scan_ea"),
            "Ubisoft Launcher": register_task(asyncio.create_task(scan_ubisoft()), "scan_ubisoft"),
            "Epic Games Launcher": register_task(asyncio.create_task(scan_epic()), "scan_epic"),
            "GOG Launcher": register_task(asyncio.create_task(scan_gog()), "scan_gog"),
            "Battle.net Launcher": register_task(asyncio.create_task(scan_battlenet()), "scan_battlenet"),
            "Xbox Launcher": register_task(asyncio.create_task(scan_xbox()), "scan_xbox"),
            "Custom Folder 1": register_task(asyncio.create_task(scan_custom(1)), "scan_custom_1"),
            "Custom Folder 2": register_task(asyncio.create_task(scan_custom(2)), "scan_custom_2"),
            "Custom Folder 3": register_task(asyncio.create_task(scan_custom(3)), "scan_custom_3"),
            "Custom Folder 4": register_task(asyncio.create_task(scan_custom(4)), "scan_custom_4"),
        }

        # Report progress as each launcher FINISHES (was: awaited in dict order,
        # so one slow launcher held back every later launcher's progress).
        # Results still land in all_dll_paths' fixed key order.
        task_names: dict[asyncio.Future, str] = {task: name for name, task in tasks.items()}
        completed_count = 0
        total_launchers = len(tasks)

        # Async iteration of as_completed yields the original Task objects
        # (Python 3.13+), so each one maps straight back to its launcher.
        async for task in asyncio.as_completed(task_names):
            launcher_name = task_names[task]
            completed_count += 1
            # Calculate progress (5% base + 65% for launchers = 5-70%)
            progress_pct = int(5 + (completed_count / total_launchers) * 65)
            try:
                dlls = task.result()
                all_dll_paths[launcher_name] = dlls

                await _safe_progress_callback(
                    progress_callback,
                    progress_pct,
                    100,
                    f"Scanned {launcher_name}: {len(dlls)} DLLs found"
                )

                if dlls:
                    logger.info(f"Found {len(dlls)} DLLs in {launcher_name}")
            except Exception as e:
                logger.error(f"Error scanning {launcher_name}: {e}")
                all_dll_paths[launcher_name] = []

                # Report progress even on error
                await _safe_progress_callback(
                    progress_callback,
                    progress_pct,
                    100,
                    f"Error scanning {launcher_name}"
                )

    # Report whitelist filtering phase
    await _safe_progress_callback(progress_callback, 70, 100, "Filtering whitelisted games...")

    # Remove duplicates
    unique_dlls = set()
    for launcher in all_dll_paths:
        all_dll_paths[launcher] = [
            dll
            for dll in all_dll_paths[launcher]
            if str(dll) not in unique_dlls and not unique_dlls.add(str(dll))
        ]

    # Log summary
    total_dlls = sum(len(dlls) for dlls in all_dll_paths.values())
    logger.info(f"Scan complete. Found {total_dlls} total DLLs across all launchers")

    # Record discovered games and DLLs in database using BATCH operations
    try:
        from dlss_updater.database import db_manager
        from dlss_updater.steam_integration import (
            find_steam_app_id_by_name,
            detect_steam_app_id_from_manifest,
            find_app_id_via_api,
            find_app_id_via_store_search,
            get_steam_owned_games,
        )

        # Report database recording start
        await _safe_progress_callback(progress_callback, 75, 100, "Preparing game data...")

        logger.info("Recording scanned games in database (batch mode)...")

        # Phase 1 (+1b subdirectory merge): group DLLs by game directory, in
        # one worker-thread hop (find_game_root/resolve() hit the filesystem).
        all_games_dict = await anyio.to_thread.run_sync(
            _group_dlls_by_game_sync, all_dll_paths, limiter=thread_io
        )

        # Phase 2: Prepare game records with Steam app IDs (parallel lookup)
        await _safe_progress_callback(progress_callback, 78, 100, "Looking up Steam app IDs...")

        # Pre-fetch owned games from Steam API if credentials are configured
        _has_api_credentials = config_manager.has_steam_api_credentials()
        if _has_api_credentials:
            try:
                await get_steam_owned_games(
                    config_manager.get_steam_api_key(),
                    config_manager.get_steam_id(),
                )
                logger.info("Pre-fetched owned games from Steam API for resolution")
            except Exception as e:
                logger.warning(f"Failed to fetch owned games from Steam API: {e}")
                _has_api_credentials = False

        # Store search rate limiter (shared across all prepare_game_data calls)
        _store_search_semaphore = anyio.Semaphore(3)

        games_to_insert = []
        game_dll_mapping = {}  # Maps game path to list of DLL paths

        async def prepare_game_data(launcher: str, game_dir_str: str, game_dlls: list):
            game_dir = Path(game_dir_str)
            game_name = game_dir.name

            app_id = None
            resolution_source = None

            # Tier 1: Manifest detection (100% accurate for Steam games).
            # Enumerated games resolve from the map scan_steam_fast built from
            # the manifests it already parsed; anything else (manual Steam
            # paths) falls back to the per-library memoized manifest lookup.
            if launcher == "Steam":
                app_id = steam_app_id_map.get(_steam_dir_key(game_dir_str))
                if app_id is None:
                    app_id = await detect_steam_app_id_from_manifest(game_dir)
                if app_id:
                    resolution_source = 'manifest'

            # Tier 2: Steam API owned games (if credentials configured)
            if app_id is None and _has_api_credentials:
                app_id = await find_app_id_via_api(game_name)
                if app_id:
                    resolution_source = 'api'

            # Tier 3: Store search API (rate-limited, no auth required)
            if app_id is None:
                async with _store_search_semaphore:
                    app_id = await find_app_id_via_store_search(game_name)
                    if app_id:
                        resolution_source = 'store_search'
                        await anyio.sleep(1.5)  # Rate limit only on actual API hits

            # Tier 4: FTS5 fuzzy match (last resort)
            if app_id is None:
                app_id = await find_steam_app_id_by_name(game_name)
                if app_id:
                    resolution_source = 'fts5'

            return {
                'name': game_name,
                'path': game_dir_str,
                'launcher': launcher,
                'steam_app_id': app_id,
                'resolution_source': resolution_source,
                'dlls': game_dlls,
            }

        # Gather all game preparation specs
        prepare_specs = []
        for launcher, games_dict in all_games_dict.items():
            for game_dir_str, game_dlls in games_dict.items():
                prepare_specs.append((launcher, game_dir_str, game_dlls))

        prepared_games: list = [None] * len(prepare_specs)
        prepare_errors: list = [None] * len(prepare_specs)

        async def _run_prepare(i, launcher, game_dir_str, game_dlls):
            try:
                prepared_games[i] = await prepare_game_data(launcher, game_dir_str, game_dlls)
            except Exception as e:
                prepare_errors[i] = e

        # Execute all Steam ID lookups in parallel
        async with anyio.create_task_group() as tg:
            for i, (launcher, game_dir_str, game_dlls) in enumerate(prepare_specs):
                tg.start_soon(_run_prepare, i, launcher, game_dir_str, game_dlls)

        # Filter out exceptions and extract game data
        for i, result in enumerate(prepared_games):
            if prepare_errors[i] is not None:
                logger.error(f"Error preparing game data: {prepare_errors[i]}")
                continue
            game_dll_mapping[result['path']] = result.pop('dlls')
            games_to_insert.append(result)

        await _safe_progress_callback(progress_callback, 82, 100, f"Batch inserting {len(games_to_insert)} games...")

        # Phase 3: Batch upsert all games
        games_result = await db_manager.batch_upsert_games(games_to_insert)
        recorded_games = len(games_result)

        await _safe_progress_callback(progress_callback, 88, 100, "Extracting DLL versions...")

        # Phase 4: Prepare DLL records. Versions come from the stored row when
        # the file's (mtime, size) fingerprint is unchanged since the last
        # scan; only new/changed DLLs are PE-parsed.
        extract_specs = []
        for game_path, game in games_result.items():
            if game_path in game_dll_mapping:
                for dll_path in game_dll_mapping[game_path]:
                    extract_specs.append((game_path, dll_path, game.id))

        dlls_to_insert, dlls_with_versions, dlls_reused = await _extract_dll_records(extract_specs)
        if dlls_reused:
            logger.info(
                f"Version extraction: reused {dlls_reused}/{len(dlls_to_insert)} stored versions "
                f"(file unchanged since last scan)"
            )

        await _safe_progress_callback(progress_callback, 95, 100, f"Batch inserting {len(dlls_to_insert)} DLLs...")

        # Phase 5: Batch upsert all DLLs
        recorded_dlls = await db_manager.batch_upsert_dlls(dlls_to_insert)

        logger.info(f"Database recording complete: {recorded_games} games, {recorded_dlls} DLLs")
        logger.info(f"Version extraction: {dlls_with_versions}/{recorded_dlls} DLLs have valid versions")

        if dlls_with_versions == 0 and recorded_dlls > 0:
            logger.warning("No DLL versions extracted! Check get_dll_version() function")

        # Phase 6: Cleanup phantom games and orphan DLLs
        # This removes games that were uninstalled and DLLs that no longer exist
        await _safe_progress_callback(progress_callback, 97, 100, "Cleaning up stale data...")

        # Build sets of valid paths from the current scan
        valid_game_paths = set(games_result.keys())
        valid_dll_paths = {dll['dll_path'] for dll in dlls_to_insert}

        cleanup_results = await db_manager.perform_post_scan_cleanup(
            valid_game_paths,
            valid_dll_paths
        )

        if any(cleanup_results.values()):
            logger.info(f"Post-scan cleanup removed: "
                       f"{cleanup_results.get('phantom_games', 0)} phantom games, "
                       f"{cleanup_results.get('orphan_dlls', 0)} orphan DLLs, "
                       f"{cleanup_results.get('duplicate_games', 0)} duplicate games, "
                       f"{cleanup_results.get('duplicate_backups', 0)} duplicate backups; "
                       f"retired {cleanup_results.get('missing_dlls', 0)} relocated DLL(s) "
                       f"whose backups were kept")

        # Refresh the query planner's statistics after the bulk writes
        # (PRAGMA optimize - cheap, and a no-op when nothing changed much).
        try:
            await anyio.to_thread.run_sync(db_manager.optimize_sync, limiter=thread_io)
        except Exception as e:
            logger.debug(f"PRAGMA optimize after scan failed: {e}")

        # Force garbage collection to release pefile/mmap memory
        # Version extraction reads 50+ DLLs (20-50MB each) - need explicit cleanup
        import gc
        gc.collect()
        logger.debug("Forced garbage collection after version extraction")

        # Report completion
        await _safe_progress_callback(progress_callback, 100, 100, f"Scan complete: {recorded_games} games, {recorded_dlls} DLLs")

    except Exception as e:
        logger.error(f"Error recording games in database: {e}", exc_info=True)
        await _safe_progress_callback(progress_callback, 100, 100, "Scan complete (database recording failed)")

    # On Linux, collect any skipped paths due to permissions (computed
    # concurrently with the scan, started above)
    if skipped_task is not None:
        try:
            skipped = await skipped_task
            if skipped:
                all_dll_paths['_skipped_paths'] = skipped
                logger.info(f"Linux: {len(skipped)} paths skipped due to permissions")
        except Exception as e:
            logger.debug(f"Could not collect Linux skipped paths: {e}")

    return all_dll_paths


def find_all_dlls_sync():
    """Synchronous wrapper for find_all_dlls to use in non-async contexts.

    Uses anyio.run() to run async code from sync contexts. This handles event
    loop creation and cleanup automatically. Must NOT be called from a thread
    while an event loop is already running elsewhere in the process (spin up
    per-thread loops races the free-threaded _asyncio module; see the 4.2.x
    "all_tasks returned a result with an exception set" bug).
    """
    try:
        return anyio.run(find_all_dlls)
    except Exception as e:
        logger.error(f"Error in find_all_dlls_sync: {e}")
        import traceback

        logger.error(traceback.format_exc())
        # Return an empty dict as fallback
        return {
            "Steam": [],
            "EA Launcher": [],
            "Ubisoft Launcher": [],
            "Epic Games Launcher": [],
            "GOG Launcher": [],
            "Battle.net Launcher": [],
            "Xbox Launcher": [],
            "Custom Folder 1": [],
            "Custom Folder 2": [],
            "Custom Folder 3": [],
            "Custom Folder 4": [],
        }


def scan_directory_for_dlls(directory, dll_names):
    """Scan a single directory for DLLs using optimized os.scandir()"""
    # Pre-compute lowercase DLL names for O(1) lookup
    dll_names_lower = frozenset(d.lower() for d in dll_names) if not isinstance(dll_names, frozenset) else dll_names

    return _scandir_walk_sync(str(directory), dll_names_lower)


async def scan_steam_libraries_parallel(library_paths, dll_names):
    """Scan multiple Steam libraries in parallel with maximum concurrency.

    Each library is walked by _scandir_walk_async (top-level subtrees fan out
    over the shared thread_io limiter) and all libraries run concurrently from
    one anyio task group. Per-library results are logged as each completes.
    """
    library_paths = list(library_paths)
    logger.info(f"Scanning {len(library_paths)} Steam libraries in parallel")
    all_dlls = []
    lib_results: list[list[str] | None] = [None] * len(library_paths)
    dll_names_lower = (
        dll_names if isinstance(dll_names, frozenset)
        else frozenset(d.lower() for d in dll_names)
    )

    async def _worker(i: int, lib_path) -> None:
        try:
            dlls = await _scandir_walk_async(str(lib_path), dll_names_lower)
            lib_results[i] = dlls
            logger.info(f"Found {len(dlls)} DLLs in {lib_path}")
        except Exception as e:
            logger.error(f"Error scanning library {lib_path}: {e}")

    async with anyio.create_task_group() as tg:
        for i, lib_path in enumerate(library_paths):
            tg.start_soon(_worker, i, lib_path)

    for dlls in lib_results:
        if dlls:
            all_dlls.extend(dlls)

    return all_dlls
