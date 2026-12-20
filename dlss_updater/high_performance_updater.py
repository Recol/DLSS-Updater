"""
High-Performance DLL Update Pipeline

This module implements a batched, parallel update pipeline. It provides:

1. MemoryPressureMonitor - Adaptive memory management based on system RAM usage
2. SourceDLLMemoryCache - Registry of the source DLL files to copy from
3. BackupManifest - Atomic batch backup tracking with rollback support
4. HighPerformanceUpdateManager - 4-phase pipeline orchestration

The 4-phase pipeline:
- Phase 0: Register the source DLLs
- Phase 1: Create all backups in parallel (hard links where the volume allows,
  so no DLL data is copied; see updater.create_backup)
- Phase 2: Copy each source beside its target and atomically rename it in
- Phase 3: Verify updates and cleanup resources

Thread-safety: All classes use threading.Lock for Python 3.14 free-threading
compatibility where the GIL may be disabled. No lock is held across I/O.

Performance characteristics:
- Kernel-side file copies (CopyFile2 / copy_file_range) - no DLL bytes pass
  through the Python heap, and writers never wait on each other
- Backups by hard link cost a metadata write instead of a full copy
- Every target is replaced by rename, so a failed write never leaves a
  half-written DLL behind
"""

import asyncio
import inspect
import os
import shutil
import stat
import sys
import threading
import time
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Callable, Any

import anyio
import psutil

from .config import LATEST_DLL_PATHS
from .concurrency_limiters import thread_cpu, thread_io
from .constants import DLL_TYPE_MAP
from .logger import setup_logger
from .models import (
    BackupEntry,
    BatchUpdateResult,
    CacheStats,
    MemoryStatus,
)
from .dll_repository import is_known_bad_dll
from .updater import (
    create_backup,
    get_dll_version,
    detach_backup,
    is_file_in_use,
    parse_version,
    remove_read_only,
    replace_file_atomically,
    restore_permissions,
)
from .task_registry import register_task

logger = setup_logger()

# =============================================================================
# Check for free-threaded Python (GIL disabled)
# =============================================================================
try:
    GIL_DISABLED = not sys._is_gil_enabled()
except AttributeError:
    GIL_DISABLED = False


# =============================================================================
# Custom Exceptions
# =============================================================================


class MemoryPressureError(Exception):
    """
    Raised when memory pressure exceeds critical threshold (>90%).

    This signals the caller to fall back to standard (non-cached) update mode
    to prevent out-of-memory conditions.
    """

    def __init__(self, message: str, percent_used: float):
        super().__init__(message)
        self.percent_used = percent_used


class BackupFailedError(Exception):
    """
    Raised when backup creation fails for any DLL in the batch.

    Batch operations should abort and cleanup partial backups when this occurs.
    """

    def __init__(self, message: str, failed_path: str, partial_backups: list[str]):
        super().__init__(message)
        self.failed_path = failed_path
        self.partial_backups = partial_backups


class UpdateAbortedError(Exception):
    """
    Raised when update pipeline is aborted due to critical errors.
    """
    pass


# =============================================================================
# Memory Pressure Levels
# =============================================================================


class MemoryPressureLevel(Enum):
    """
    Memory pressure levels that determine caching strategy.

    AGGRESSIVE: < 60% used - Load all source DLLs into memory
    NORMAL: 60-80% used - Load source DLLs on-demand
    CONSERVATIVE: 80-90% used - Limit cache size
    CRITICAL: > 90% used - Fallback to standard mode (no caching)
    """
    AGGRESSIVE = auto()    # < 60% - full caching
    NORMAL = auto()        # 60-80% - on-demand caching
    CONSERVATIVE = auto()  # 80-90% - limited caching
    CRITICAL = auto()      # > 90% - no caching, fallback mode


# =============================================================================
# MemoryPressureMonitor
# =============================================================================


class MemoryPressureMonitor:
    """
    Monitor system memory pressure and provide adaptive caching recommendations.

    Uses psutil.virtual_memory() to track RAM usage and provides:
    - Current memory status
    - Recommended cache sizes based on available memory
    - Allocation permission checks

    Thread-safe for Python 3.14 free-threading compatibility.

    Thresholds:
    - AGGRESSIVE (< 60% used): Load all source DLLs into cache
    - NORMAL (60-80% used): Load source DLLs on-demand
    - CONSERVATIVE (80-90% used): Limit cache size to 256MB
    - CRITICAL (> 90% used): No caching, raise MemoryPressureError

    Example:
        monitor = MemoryPressureMonitor()
        status = monitor.get_memory_status()
        if status.can_use_aggressive_mode:
            # Load all DLLs into cache
            pass
        elif not monitor.can_allocate(file_size):
            raise MemoryPressureError("Not enough memory", status.percent_used)
    """

    # Memory pressure thresholds (percentage of total RAM used)
    THRESHOLD_AGGRESSIVE = 60.0    # < 60% - full caching
    THRESHOLD_NORMAL = 80.0        # 60-80% - on-demand caching
    THRESHOLD_CONSERVATIVE = 90.0  # 80-90% - limited caching
    # > 90% = CRITICAL - no caching

    # Cache size limits by pressure level (MB)
    CACHE_LIMIT_AGGRESSIVE = 1024   # 1GB max cache
    CACHE_LIMIT_NORMAL = 512        # 512MB max cache
    CACHE_LIMIT_CONSERVATIVE = 256  # 256MB max cache
    CACHE_LIMIT_CRITICAL = 0        # No caching

    # Minimum free memory to maintain (MB) - safety buffer
    MIN_FREE_MEMORY_MB = 512

    def __init__(self):
        """Initialize the memory pressure monitor."""
        self._lock = threading.Lock()
        self._last_check_time: float = 0.0
        self._cached_status: MemoryStatus | None = None
        self._cache_ttl_seconds: float = 1.0  # Cache status for 1 second

    def get_pressure_level(self) -> MemoryPressureLevel:
        """
        Get current memory pressure level.

        Returns:
            MemoryPressureLevel enum value based on current RAM usage
        """
        mem = psutil.virtual_memory()
        percent_used = mem.percent

        if percent_used < self.THRESHOLD_AGGRESSIVE:
            return MemoryPressureLevel.AGGRESSIVE
        elif percent_used < self.THRESHOLD_NORMAL:
            return MemoryPressureLevel.NORMAL
        elif percent_used < self.THRESHOLD_CONSERVATIVE:
            return MemoryPressureLevel.CONSERVATIVE
        else:
            return MemoryPressureLevel.CRITICAL

    def get_memory_status(self) -> MemoryStatus:
        """
        Get current memory status with caching recommendations.

        Uses a short TTL cache (1 second) to avoid excessive psutil calls
        during rapid sequential checks.

        Returns:
            MemoryStatus with current usage and recommendations
        """
        current_time = time.monotonic()

        with self._lock:
            # Return cached status if still valid
            if (self._cached_status is not None and
                current_time - self._last_check_time < self._cache_ttl_seconds):
                return self._cached_status

            # Get fresh memory info
            mem = psutil.virtual_memory()
            pressure_level = self.get_pressure_level()

            # Calculate recommended cache size based on pressure level
            if pressure_level == MemoryPressureLevel.AGGRESSIVE:
                recommended_cache_mb = self.CACHE_LIMIT_AGGRESSIVE
            elif pressure_level == MemoryPressureLevel.NORMAL:
                recommended_cache_mb = self.CACHE_LIMIT_NORMAL
            elif pressure_level == MemoryPressureLevel.CONSERVATIVE:
                recommended_cache_mb = self.CACHE_LIMIT_CONSERVATIVE
            else:
                recommended_cache_mb = self.CACHE_LIMIT_CRITICAL

            # Create status object
            status = MemoryStatus(
                total_bytes=mem.total,
                available_bytes=mem.available,
                percent_used=mem.percent,
                can_use_aggressive_mode=(pressure_level == MemoryPressureLevel.AGGRESSIVE),
                recommended_cache_mb=recommended_cache_mb
            )

            # Cache the result
            self._cached_status = status
            self._last_check_time = current_time

            return status

    def can_allocate(self, bytes_needed: int) -> bool:
        """
        Check if it's safe to allocate the specified amount of memory.

        Considers:
        - Current available memory
        - Minimum safety buffer (512MB)
        - Current memory pressure level

        Args:
            bytes_needed: Number of bytes to potentially allocate

        Returns:
            True if allocation is safe, False otherwise
        """
        status = self.get_memory_status()

        # Never allocate in critical mode
        pressure_level = self.get_pressure_level()
        if pressure_level == MemoryPressureLevel.CRITICAL:
            return False

        # Ensure minimum safety buffer remains
        min_free_bytes = self.MIN_FREE_MEMORY_MB * 1024 * 1024
        available_for_cache = status.available_bytes - min_free_bytes

        return bytes_needed <= available_for_cache

    def get_recommended_cache_size_mb(self) -> int:
        """
        Get recommended maximum cache size in megabytes.

        Returns:
            Maximum recommended cache size in MB based on current memory pressure
        """
        return self.get_memory_status().recommended_cache_mb

    def check_critical_and_raise(self) -> None:
        """
        Check memory pressure and raise MemoryPressureError if critical.

        Call this at key points in the update pipeline to abort early
        if memory pressure becomes critical.

        Raises:
            MemoryPressureError: If memory pressure exceeds 90%
        """
        status = self.get_memory_status()
        if self.get_pressure_level() == MemoryPressureLevel.CRITICAL:
            raise MemoryPressureError(
                f"Memory pressure critical: {status.percent_used:.1f}% used. "
                f"Falling back to standard update mode.",
                status.percent_used
            )


# =============================================================================
# SourceDLLMemoryCache
# =============================================================================


class SourceDLLMemoryCache:
    """
    Registry of the source DLLs a batch update copies from.

    This used to memory-map every source DLL and hand each worker a full
    ``bytes`` copy of it (``mm.read()``, up to ~70MB per target) under a global
    lock, which both serialised Phase 2 and multiplied memory by the number of
    concurrent writers. Phase 2 now copies the cached source FILE straight to a
    temp file beside each target (``shutil.copy2`` - CopyFile2 on Windows,
    copy_file_range/sendfile on Linux) and renames it into place, so the OS page
    cache does the sharing and nothing is held here but paths and sizes.

    The class name and stats are kept for the pipeline's logging. The lock only
    guards the small dicts and counters - no I/O ever happens under it.

    Thread-safe for Python 3.14 free-threading compatibility.
    """

    def __init__(self, memory_monitor: MemoryPressureMonitor | None = None):
        """
        Initialize the source DLL registry.

        Args:
            memory_monitor: Accepted for API compatibility; nothing is mapped
                into memory any more, so it is no longer consulted.
        """
        self._lock = threading.Lock()
        self._paths: dict[str, str] = {}  # dll_name -> source path
        self._sizes: dict[str, int] = {}  # dll_name -> size in bytes
        self._memory_monitor = memory_monitor
        self._hits = 0
        self._misses = 0

    def load_source(self, dll_name: str, dll_path: str) -> bool:
        """
        Register a source DLL (validates it exists and records its size).

        Returns:
            True if registered, False if the file is missing/unreadable
        """
        try:
            size = os.stat(dll_path).st_size
        except OSError as e:
            logger.warning(f"[CACHE] Source DLL not available: {dll_path} ({e})")
            return False

        with self._lock:
            self._paths[dll_name] = str(dll_path)
            self._sizes[dll_name] = size
        logger.debug(f"[CACHE] Registered {dll_name} ({size / (1024*1024):.2f}MB)")
        return True

    def load_all_sources(self, dll_paths_dict: dict[str, str]) -> int:
        """
        Register multiple source DLLs.

        Args:
            dll_paths_dict: Dictionary mapping DLL names to file paths

        Returns:
            Number of DLLs successfully registered
        """
        loaded_count = 0

        for dll_name, dll_path in dll_paths_dict.items():
            if dll_path and self.load_source(dll_name, dll_path):
                loaded_count += 1

        logger.info(
            f"[CACHE] Registered {loaded_count}/{len(dll_paths_dict)} source DLLs "
            f"({self.total_size_bytes / (1024*1024):.1f}MB total)"
        )
        return loaded_count

    def get_source_path(self, dll_name: str) -> str | None:
        """
        Path of a registered source DLL, or None (counted as a miss).

        Only a dict lookup and a counter bump happen under the lock; the copy
        that follows runs outside it, fully parallel.
        """
        with self._lock:
            path = self._paths.get(dll_name)
            if path is None:
                self._misses += 1
            else:
                self._hits += 1
            return path

    def is_cached(self, dll_name: str) -> bool:
        """Check if a DLL is registered."""
        with self._lock:
            return dll_name in self._paths

    def release(self, dll_name: str) -> bool:
        """Forget a single registered DLL. Returns False if it wasn't registered."""
        with self._lock:
            if dll_name not in self._paths:
                return False
            del self._paths[dll_name]
            self._sizes.pop(dll_name, None)
            return True

    def release_all(self) -> None:
        """Forget every registered DLL (nothing to unmap or close)."""
        with self._lock:
            self._paths.clear()
            self._sizes.clear()

    @property
    def total_size_bytes(self) -> int:
        """Total size of all registered DLLs in bytes."""
        with self._lock:
            return sum(self._sizes.values())

    @property
    def stats(self) -> CacheStats:
        """Get current cache statistics."""
        with self._lock:
            return CacheStats(
                dlls_cached=len(self._paths),
                total_size_bytes=sum(self._sizes.values()),
                cache_hits=self._hits,
                cache_misses=self._misses,
            )


# =============================================================================
# BackupManifest
# =============================================================================


class BackupManifest:
    """
    Track all backups created during a batch update operation.

    Provides:
    - Thread-safe backup registration
    - Batch verification of all backups
    - Atomic rollback of all backups on failure

    Thread-safe for Python 3.14 free-threading compatibility.

    Example:
        manifest = BackupManifest()

        # During backup phase
        manifest.add_backup(original_path, backup_path, size)

        # Before update phase - verify all backups
        success, errors = manifest.verify_all()
        if not success:
            manifest.rollback_all()
            raise BackupFailedError(...)

        # After successful update
        manifest.clear()
    """

    def __init__(self):
        """Initialize the backup manifest."""
        self._lock = threading.Lock()
        self._entries: list[BackupEntry] = []

    def add_backup(
        self,
        original_path: str,
        backup_path: str,
        size: int
    ) -> None:
        """
        Add a backup entry to the manifest.

        Args:
            original_path: Path to the original DLL file
            backup_path: Path to the backup file
            size: Size of the backup file in bytes
        """
        with self._lock:
            entry = BackupEntry(
                original_path=str(original_path),
                backup_path=str(backup_path),
                original_size=size,
                verified=False
            )
            self._entries.append(entry)
            logger.debug(f"[MANIFEST] Added backup: {Path(original_path).name}")

    def get_entries(self) -> list[BackupEntry]:
        """
        Get all backup entries.

        Returns:
            Copy of the entries list (thread-safe)
        """
        with self._lock:
            return list(self._entries)

    def get_backup_path(self, original_path: str) -> str | None:
        """
        Get the backup path for an original file.

        Args:
            original_path: Path to the original file

        Returns:
            Backup path if found, None otherwise
        """
        normalized = str(Path(original_path).resolve())

        with self._lock:
            for entry in self._entries:
                if str(Path(entry.original_path).resolve()) == normalized:
                    return entry.backup_path
        return None

    def verify_all(self) -> tuple[bool, list[str]]:
        """
        Verify all backups in the manifest.

        Checks:
        - Backup file exists
        - Backup file size matches expected size
        - Backup file is readable

        Returns:
            Tuple of (all_valid: bool, error_messages: list[str])
        """
        errors: list[str] = []

        with self._lock:
            for i, entry in enumerate(self._entries):
                backup_path = Path(entry.backup_path)

                if not backup_path.exists():
                    errors.append(f"Backup not found: {backup_path}")
                    continue

                try:
                    actual_size = backup_path.stat().st_size
                    if actual_size != entry.original_size:
                        errors.append(
                            f"Size mismatch for {backup_path.name}: "
                            f"expected {entry.original_size}, got {actual_size}"
                        )
                        continue

                    # Verify readable
                    if not os.access(backup_path, os.R_OK):
                        errors.append(f"Backup not readable: {backup_path}")
                        continue

                    # Mark as verified
                    self._entries[i] = BackupEntry(
                        original_path=entry.original_path,
                        backup_path=entry.backup_path,
                        original_size=entry.original_size,
                        verified=True
                    )

                except Exception as e:
                    errors.append(f"Error verifying {backup_path}: {e}")

        all_valid = len(errors) == 0

        if all_valid:
            logger.info(f"[MANIFEST] All {len(self._entries)} backups verified")
        else:
            logger.error(f"[MANIFEST] Backup verification failed: {len(errors)} errors")
            for error in errors:
                logger.error(f"  - {error}")

        return all_valid, errors

    def rollback_all(self) -> dict[str, Any]:
        """
        Rollback all backups by restoring original files.

        This is called when the update operation fails and we need to
        restore all DLLs to their original state.

        Returns:
            Dict with 'success_count', 'failure_count', and 'errors' keys
        """
        results = {
            "success_count": 0,
            "failure_count": 0,
            "errors": []
        }

        with self._lock:
            for entry in self._entries:
                try:
                    original_path = Path(entry.original_path)
                    backup_path = Path(entry.backup_path)

                    if not backup_path.exists():
                        results["errors"].append(
                            f"Backup not found for rollback: {backup_path}"
                        )
                        results["failure_count"] += 1
                        continue

                    # A hard-linked backup that still IS the original means the
                    # target was never replaced: nothing to restore.
                    try:
                        if original_path.exists() and os.path.samefile(original_path, backup_path):
                            results["success_count"] += 1
                            continue
                    except OSError:
                        pass

                    # Remove any partial update
                    if original_path.exists():
                        try:
                            os.chmod(original_path, stat.S_IWRITE)
                            os.remove(original_path)
                        except Exception:
                            pass

                    # Restore from backup
                    shutil.copy2(backup_path, original_path)

                    logger.info(f"[ROLLBACK] Restored {original_path.name}")
                    results["success_count"] += 1

                except Exception as e:
                    error_msg = f"Failed to rollback {entry.original_path}: {e}"
                    logger.error(f"[ROLLBACK] {error_msg}")
                    results["errors"].append(error_msg)
                    results["failure_count"] += 1

        logger.info(
            f"[ROLLBACK] Complete: {results['success_count']} succeeded, "
            f"{results['failure_count']} failed"
        )
        return results

    def cleanup_backups(self) -> int:
        """
        Delete all backup files after successful update.

        Note: This should only be called after a successful update.
        The backup metadata is retained in the database for restore capability.

        Returns:
            Number of backup files deleted
        """
        deleted_count = 0

        with self._lock:
            for entry in self._entries:
                try:
                    backup_path = Path(entry.backup_path)
                    if backup_path.exists():
                        os.remove(backup_path)
                        deleted_count += 1
                except Exception as e:
                    logger.warning(f"[MANIFEST] Failed to delete backup {entry.backup_path}: {e}")

        logger.debug(f"[MANIFEST] Cleaned up {deleted_count} backup files")
        return deleted_count

    def clear(self) -> None:
        """Clear all entries from the manifest."""
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        """Number of entries in the manifest."""
        with self._lock:
            return len(self._entries)


# =============================================================================
# HighPerformanceUpdateManager
# =============================================================================


@dataclass
class DLLTask:
    """Represents a single DLL update task."""
    target_path: str
    source_dll_name: str
    game_name: str = "Unknown Game"
    dll_type: str = "Unknown"

    # Versions extracted during the pre-filter phase (_check_needs_update) and
    # reused by _apply_single_update so Phase 2 does not re-parse the same PE
    # files. Remain None when the filter phase never reached extraction (e.g. a
    # task included on error); Phase 2 falls back to extracting in that case.
    existing_version: str | None = None
    latest_version: str | None = None

    def __post_init__(self):
        if not self.dll_type or self.dll_type == "Unknown":
            self.dll_type = DLL_TYPE_MAP.get(
                Path(self.target_path).name.lower(),
                "Unknown DLL type"
            )
        # Try to extract game name from path if not provided
        if self.game_name == "Unknown Game":
            try:
                parts = Path(self.target_path).parts
                if "steamapps" in parts:
                    idx = parts.index("steamapps")
                    if idx + 2 < len(parts):
                        self.game_name = parts[idx + 2]
                elif "EA Games" in parts:
                    self.game_name = parts[parts.index("EA Games") + 1]
                elif "Epic Games" in parts:
                    idx = parts.index("Epic Games")
                    if idx + 1 < len(parts):
                        self.game_name = parts[idx + 1]
                elif "GOG Galaxy" in parts:
                    idx = parts.index("GOG Galaxy")
                    if "Games" in parts:
                        self.game_name = parts[parts.index("Games") + 1]
                    elif idx + 1 < len(parts):
                        self.game_name = parts[idx + 1]
                elif len(parts) >= 2:
                    self.game_name = parts[-2]
            except Exception:
                pass


class HighPerformanceUpdateManager:
    """
    Orchestrates the 4-phase high-performance update pipeline.

    The pipeline phases:
    1. Phase 0 - Load Sources: Memory-map all source DLLs
    2. Phase 1 - Create Backups: Parallel backup creation for all targets
    3. Phase 2 - Parallel Updates: Write updates from cache to targets
    4. Phase 3 - Verify & Cleanup: Verify updates and release resources

    Thread-safe for Python 3.14 free-threading compatibility.

    Example:
        manager = HighPerformanceUpdateManager()

        # Prepare tasks
        tasks = [
            DLLTask(target_path="/path/to/game/nvngx_dlss.dll",
                    source_dll_name="nvngx_dlss.dll"),
            ...
        ]

        # Execute update pipeline
        result = await manager.execute(tasks, settings, progress_callback)

        if result.mode_used == "fallback":
            print("Fell back to standard mode due to memory pressure")
    """

    def __init__(self):
        """Initialize the high-performance update manager."""
        self._lock = threading.Lock()
        self._memory_monitor = MemoryPressureMonitor()
        self._source_cache: SourceDLLMemoryCache | None = None
        self._backup_manifest: BackupManifest | None = None
        self._start_time: float = 0.0
        self._peak_memory_mb: float = 0.0
        self._cancel_check: Callable[[], bool] | None = None

    def _is_cancel_requested(self) -> bool:
        """True when the caller-supplied cancel_check reports a pending cancel."""
        return self._cancel_check is not None and self._cancel_check()

    async def execute(
        self,
        dll_tasks: list[DLLTask],
        settings: dict[str, Any],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None
    ) -> BatchUpdateResult:
        """
        Execute the high-performance update pipeline.

        Args:
            dll_tasks: List of DLL update tasks to execute
            settings: Update settings (e.g., CreateBackups preference)
            progress_callback: Optional callback(current, total, message)
            cancel_check: Optional zero-arg callable polled at phase boundaries
                and before each queued DLL write. When it returns True the
                pipeline stops starting new work: not-yet-started DLLs are
                skipped with reason "Cancelled by user" while in-flight writes
                complete normally (a write is never interrupted mid-copy).

        Returns:
            BatchUpdateResult with pipeline execution results

        Raises:
            MemoryPressureError: If memory pressure exceeds critical threshold
                                (caller should fall back to standard mode)
        """
        if not dll_tasks:
            return BatchUpdateResult(
                mode_used="high_performance",
                backups_created=0,
                updates_succeeded=0,
                updates_failed=0,
                updates_skipped=0,
                memory_peak_mb=0.0,
                duration_seconds=0.0,
                errors=[]
            )

        self._start_time = time.monotonic()
        self._peak_memory_mb = 0.0
        self._cancel_check = cancel_check
        errors: list[dict[str, str]] = []
        detailed_updates: list[dict[str, str]] = []
        detailed_skipped: list[dict[str, str]] = []
        mode_used = "high_performance"

        total_steps = len(dll_tasks) * 3  # backup + update + verify
        current_step = 0

        # Progress helper for the phase helpers' callbacks. Every phase runs its
        # blocking work through anyio.to_thread.run_sync and invokes the callback
        # back on the event loop after that await returns, so this always runs
        # on the loop thread: no cross-thread scheduling and no lock needed for
        # current_step. (It used to capture the loop and call_soon_threadsafe
        # from a ThreadPoolExecutor; that branch became unreachable when the
        # phases moved to anyio.)
        def _progress_sync(message: str):
            nonlocal current_step
            current_step += 1
            if progress_callback:
                result = progress_callback(current_step, total_steps, message)
                if inspect.iscoroutine(result):
                    task = asyncio.create_task(result)
                    register_task(task, f"progress_callback_{current_step}")

        async def _progress(message: str):
            """Async progress update (for async contexts)"""
            nonlocal current_step
            current_step += 1
            if progress_callback:
                result = progress_callback(current_step, total_steps, message)
                if inspect.iscoroutine(result):
                    await result

        # Initialize components
        self._source_cache = SourceDLLMemoryCache(self._memory_monitor)
        self._backup_manifest = BackupManifest()

        # Parallelism is provided by anyio's shared worker-thread pool, bounded by
        # the module-level thread_cpu / thread_io CapacityLimiters. Each phase
        # dispatches its sync work via anyio.to_thread.run_sync inside an
        # anyio.create_task_group, which awaits all workers before returning - so
        # there is no long-lived executor object to create or shut down here.

        backups_created = 0
        updates_succeeded = 0
        updates_failed = 0
        updates_skipped = 0

        try:
            # Check initial memory status
            try:
                self._memory_monitor.check_critical_and_raise()
            except MemoryPressureError:
                mode_used = "fallback"
                raise

            # ========== PHASE 0: Load Source DLLs ==========
            await _progress("Loading source DLLs into cache...")

            try:
                loaded_count = await self._phase0_load_sources(dll_tasks)
                logger.info(f"[PHASE 0] Loaded {loaded_count} source DLLs into cache")
            except MemoryPressureError:
                mode_used = "fallback"
                raise

            # ========== PRE-FILTER: Check which DLLs need updates ==========
            await _progress("Checking versions...")

            filtered_tasks, pre_skipped = await self._filter_tasks_needing_update(
                dll_tasks,
                _progress_sync
            )
            updates_skipped += pre_skipped

            if not filtered_tasks:
                logger.info("[PRE-FILTER] No DLLs need updating")
                # Return early with all DLLs skipped
                duration = time.monotonic() - self._start_time
                return BatchUpdateResult(
                    mode_used=mode_used,
                    backups_created=0,
                    updates_succeeded=0,
                    updates_failed=0,
                    updates_skipped=updates_skipped,
                    memory_peak_mb=self._peak_memory_mb,
                    duration_seconds=duration,
                    errors=[],
                    detailed_updates=[],
                    detailed_skipped=[]
                )

            # Cancellation checkpoint: nothing has been written yet, so a cancel
            # that arrived during load/pre-filter aborts the whole run cleanly.
            if self._is_cancel_requested():
                logger.info("[PIPELINE] Cancelled before backup phase - nothing written")
                duration = time.monotonic() - self._start_time
                return BatchUpdateResult(
                    mode_used=mode_used,
                    backups_created=0,
                    updates_succeeded=0,
                    updates_failed=0,
                    updates_skipped=updates_skipped,
                    memory_peak_mb=self._peak_memory_mb,
                    duration_seconds=duration,
                    errors=[],
                    detailed_updates=[],
                    detailed_skipped=[],
                    was_cancelled=True
                )

            # Update total steps based on filtered count
            # Steps breakdown:
            #   - 3 phase-level calls (backup, update, verify)
            #   - N per-DLL backup callbacks (in _phase1_create_all_backups)
            #   - N per-DLL update callbacks (in _phase2_parallel_updates)
            create_backups = settings.get("CreateBackups", True)
            if create_backups:
                total_steps = 3 + (2 * len(filtered_tasks))  # 3 phases + N backups + N updates
            else:
                total_steps = 2 + len(filtered_tasks)  # 2 phases (no backup) + N updates
            current_step = 0

            # ========== PHASE 1: Create All Backups ==========
            if settings.get("CreateBackups", True):
                await _progress("Creating backups...")

                try:
                    backups_created = await self._phase1_create_all_backups(
                        filtered_tasks,  # Use filtered list
                        _progress_sync  # Use sync version for thread pool context
                    )
                    logger.info(f"[PHASE 1] Created {backups_created} backups")
                except BackupFailedError as e:
                    # Abort - cleanup partial backups
                    logger.error(f"[PHASE 1] Backup failed: {e}")
                    self._backup_manifest.rollback_all()
                    errors.append({
                        "phase": "backup",
                        "path": e.failed_path,
                        "error": str(e)
                    })
                    raise UpdateAbortedError(f"Backup creation failed: {e}")

            # Check memory pressure before heavy phase
            try:
                self._memory_monitor.check_critical_and_raise()
            except MemoryPressureError:
                mode_used = "fallback"
                raise

            # Cancellation checkpoint: backups exist but no target has been
            # written, so a cancel during the backup phase still aborts with
            # every game untouched (.dlsss sidecars are harmless to leave).
            if self._is_cancel_requested():
                logger.info("[PIPELINE] Cancelled after backup phase - no updates written")
                duration = time.monotonic() - self._start_time
                return BatchUpdateResult(
                    mode_used=mode_used,
                    backups_created=backups_created,
                    updates_succeeded=0,
                    updates_failed=0,
                    updates_skipped=updates_skipped,
                    memory_peak_mb=self._peak_memory_mb,
                    duration_seconds=duration,
                    errors=[],
                    detailed_updates=[],
                    detailed_skipped=[],
                    was_cancelled=True
                )

            # ========== PHASE 2: Parallel Updates ==========
            await _progress("Applying updates...")

            update_results = await self._phase2_parallel_updates(
                filtered_tasks,  # Use filtered list
                _progress_sync  # Use sync version for thread pool context
            )

            # Collect detailed results for UI display
            for result in update_results:
                if result["success"]:
                    updates_succeeded += 1
                    # Track detailed update info
                    detailed_updates.append({
                        "game_name": result.get("game_name", "Unknown Game"),
                        "dll_name": result.get("dll_name", "Unknown DLL"),
                        "dll_type": result.get("dll_type", ""),
                        "old_version": result.get("old_version", ""),
                        "new_version": result.get("new_version", "")
                    })
                elif result.get("skipped", False):
                    updates_skipped += 1
                    # Track detailed skip info
                    detailed_skipped.append({
                        "game_name": result.get("game_name", "Unknown Game"),
                        "dll_name": result.get("dll_name", "Unknown DLL"),
                        "dll_type": result.get("dll_type", ""),
                        "reason": result.get("error", "Already up-to-date")
                    })
                else:
                    updates_failed += 1
                    errors.append({
                        "phase": "update",
                        "path": result["path"],
                        "error": result.get("error", "Unknown error")
                    })

            logger.info(
                f"[PHASE 2] Updates: {updates_succeeded} succeeded, "
                f"{updates_failed} failed, {updates_skipped} skipped"
            )

            # ========== PHASE 3: Verify & Cleanup ==========
            await _progress("Verifying updates...")

            await self._phase3_verify_cleanup(update_results)

        except (MemoryPressureError, UpdateAbortedError):
            # Re-raise for caller to handle
            raise

        except Exception as e:
            logger.error(f"[PIPELINE] Unexpected error: {e}", exc_info=True)
            errors.append({
                "phase": "pipeline",
                "path": "",
                "error": str(e)
            })

        finally:
            # Always cleanup resources
            if self._source_cache:
                self._source_cache.release_all()

            # Phase 1 backups are hard links. Any target that was not replaced
            # (cancel, skip, lock, failure, abort) still shares its file with
            # its backup; give those backups their own copy. Replaced targets
            # are a cheap samefile() no-op. Shielded so a cancelled caller
            # can't leave a backup that is secretly the live DLL.
            if self._backup_manifest is not None and len(self._backup_manifest):
                entries = self._backup_manifest.get_entries()

                def _detach_all() -> None:
                    for entry in entries:
                        detach_backup(entry.original_path, entry.backup_path)

                with anyio.CancelScope(shield=True):
                    try:
                        await anyio.to_thread.run_sync(_detach_all, limiter=thread_io)
                    except Exception as e:
                        logger.warning(f"[PIPELINE] Backup detach pass failed: {e}")

            # Worker threads are awaited by each phase's anyio.create_task_group
            # before that phase returns, so no thread pool needs draining here.

            # Update peak memory
            self._update_peak_memory()

        # Calculate duration
        duration = time.monotonic() - self._start_time

        return BatchUpdateResult(
            mode_used=mode_used,
            backups_created=backups_created,
            updates_succeeded=updates_succeeded,
            updates_failed=updates_failed,
            updates_skipped=updates_skipped,
            memory_peak_mb=self._peak_memory_mb,
            duration_seconds=duration,
            errors=errors,
            detailed_updates=detailed_updates,
            detailed_skipped=detailed_skipped,
            was_cancelled=self._is_cancel_requested()
        )

    async def _phase0_load_sources(self, dll_tasks: list[DLLTask]) -> int:
        """
        Phase 0: Load all required source DLLs into memory cache.

        Identifies unique source DLLs needed and loads them into the cache.

        Args:
            dll_tasks: List of DLL update tasks

        Returns:
            Number of source DLLs loaded

        Raises:
            MemoryPressureError: If memory pressure becomes critical
        """
        # Identify unique source DLLs needed
        unique_sources: dict[str, str] = {}

        for task in dll_tasks:
            if task.source_dll_name not in unique_sources:
                source_path = LATEST_DLL_PATHS.get(task.source_dll_name)
                if source_path:
                    unique_sources[task.source_dll_name] = source_path

        logger.info(f"[PHASE 0] Loading {len(unique_sources)} unique source DLLs")

        # Load sources (run in a bounded I/O worker thread to avoid blocking)
        loaded = await anyio.to_thread.run_sync(
            self._source_cache.load_all_sources,
            unique_sources,
            limiter=thread_io
        )

        # Check memory after loading
        self._memory_monitor.check_critical_and_raise()
        self._update_peak_memory()

        return loaded

    def _check_needs_update(self, task: DLLTask) -> tuple[bool, str]:
        """
        Check if a single DLL needs updating (runs in thread pool).

        Compares existing version vs latest version to determine if update needed.

        Args:
            task: DLL update task to check

        Returns:
            Tuple of (needs_update: bool, reason: str)
        """
        target_path = Path(task.target_path)

        if not target_path.exists():
            return False, "Target not found"

        source_path = LATEST_DLL_PATHS.get(task.source_dll_name)
        if not source_path:
            return False, "No source DLL"

        existing_version = get_dll_version(target_path)
        latest_version = get_dll_version(source_path)

        # Stash on the task so _apply_single_update (Phase 2) can reuse these
        # instead of re-parsing the same PE files.
        task.existing_version = existing_version
        task.latest_version = latest_version

        if not existing_version or not latest_version:
            # Can't determine versions - include for update
            return True, "Version unknown"

        if parse_version(existing_version) >= parse_version(latest_version):
            # Known-bad builds (e.g. watermarked dev variants) report the
            # same version as the clean replacement, so replace them anyway
            if is_known_bad_dll(target_path.name, target_path):
                return True, f"Known-bad build ({existing_version}), replacing"
            return False, f"Up-to-date ({existing_version})"

        return True, f"Update available ({existing_version} -> {latest_version})"

    async def _filter_tasks_needing_update(
        self,
        dll_tasks: list[DLLTask],
        progress_callback: Callable[[str], None] | None = None
    ) -> tuple[list[DLLTask], int]:
        """
        Filter DLL tasks to only those that need updates.

        Compares existing version vs latest version for each target.
        Runs version checks in parallel using thread pool.

        Args:
            dll_tasks: All DLL update tasks
            progress_callback: Optional progress callback

        Returns:
            Tuple of (tasks_needing_update, skipped_count)
        """
        logger.info(f"[PRE-FILTER] Checking versions for {len(dll_tasks)} DLLs")

        tasks_needing_update: list[DLLTask] = []
        skipped_count = 0

        # Run version checks in parallel via bounded CPU worker threads (PE parsing).
        # Results/errors stored by index so ordering is deterministic.
        results: list[tuple[bool, str] | None] = [None] * len(dll_tasks)
        errors: list[Exception | None] = [None] * len(dll_tasks)

        async def _run_check(i: int, task: DLLTask) -> None:
            try:
                results[i] = await anyio.to_thread.run_sync(
                    self._check_needs_update, task, limiter=thread_cpu
                )
            except Exception as e:
                errors[i] = e

        async with anyio.create_task_group() as tg:
            for i, task in enumerate(dll_tasks):
                tg.start_soon(_run_check, i, task)

        # Collect results
        for i, task in enumerate(dll_tasks):
            if errors[i] is not None:
                logger.warning(f"[PRE-FILTER] Error checking {task.target_path}: {errors[i]}")
                # Include in update list on error (let Phase 2 handle it)
                tasks_needing_update.append(task)
                continue

            needs_update, reason = results[i]
            if needs_update:
                tasks_needing_update.append(task)
                logger.debug(f"[PRE-FILTER] {Path(task.target_path).name}: {reason}")
            else:
                skipped_count += 1
                logger.debug(f"[PRE-FILTER] Skipped {Path(task.target_path).name}: {reason}")

        logger.info(
            f"[PRE-FILTER] {len(tasks_needing_update)} need updates, "
            f"{skipped_count} already up-to-date"
        )
        return tasks_needing_update, skipped_count

    async def _phase1_create_all_backups(
        self,
        dll_tasks: list[DLLTask],
        progress_callback: Callable[[str], None] | None = None
    ) -> int:
        """
        Phase 1: Create backups for all target DLLs in parallel.

        Uses ThreadPoolExecutor for parallel backup creation.
        If ANY backup fails, raises BackupFailedError for rollback.

        Args:
            dll_tasks: List of DLL update tasks
            progress_callback: Optional callback for progress updates

        Returns:
            Number of backups created

        Raises:
            BackupFailedError: If any backup creation fails
        """
        logger.info(f"[PHASE 1] Creating backups for {len(dll_tasks)} DLLs")

        # Only back up targets that actually exist
        targets: list[DLLTask] = []
        for task in dll_tasks:
            if not Path(task.target_path).exists():
                logger.warning(f"[PHASE 1] Target not found, skipping: {Path(task.target_path)}")
                continue
            targets.append(task)

        # Run all backup copies in parallel via bounded I/O worker threads.
        # _create_single_backup never raises (it captures errors into its result
        # dict); wrap defensively so an unexpected raise still becomes a failure.
        results: list[dict[str, Any] | None] = [None] * len(targets)

        async def _run_backup(i: int, task: DLLTask) -> None:
            try:
                results[i] = await anyio.to_thread.run_sync(
                    self._create_single_backup, str(Path(task.target_path)), limiter=thread_io
                )
            except Exception as e:
                results[i] = {
                    "success": False,
                    "backup_path": None,
                    "original_path": task.target_path,
                    "size": 0,
                    "error": str(e),
                }

        async with anyio.create_task_group() as tg:
            for i, task in enumerate(targets):
                tg.start_soon(_run_backup, i, task)

        # Process results in order; abort on the first failure (matches prior
        # fail-fast semantics, but after all workers have already completed).
        backups_created = 0
        partial_backups: list[str] = []

        for i, task in enumerate(targets):
            result = results[i]

            if result["success"]:
                # Add to manifest
                self._backup_manifest.add_backup(
                    result["original_path"],
                    result["backup_path"],
                    result["size"]
                )
                partial_backups.append(result["backup_path"])
                backups_created += 1

                if progress_callback:
                    progress_callback(f"Backed up {Path(task.target_path).name}")
            else:
                # Backup failed - abort entire operation
                raise BackupFailedError(
                    f"Failed to create backup for {task.target_path}: {result.get('error')}",
                    task.target_path,
                    partial_backups
                )

        # Verify all backups before proceeding
        success, errors = self._backup_manifest.verify_all()
        if not success:
            raise BackupFailedError(
                f"Backup verification failed: {'; '.join(errors)}",
                "",
                partial_backups
            )

        self._update_peak_memory()
        return backups_created

    def _create_single_backup(self, target_path: str) -> dict[str, Any]:
        """
        Create a single backup (runs in thread pool).

        Args:
            target_path: Path to the DLL to back up

        Returns:
            Dict with 'success', 'backup_path', 'original_path', 'size', 'error'
        """
        try:
            path = Path(target_path)
            # Hard-linked backup (no data copied); Phase 2 renames the new DLL
            # over the target, after which the link holds the only old copy.
            backup_path = create_backup(path, link=True)

            if backup_path:
                return {
                    "success": True,
                    "backup_path": str(backup_path),
                    "original_path": target_path,
                    "size": path.stat().st_size,
                    "error": None
                }
            else:
                return {
                    "success": False,
                    "backup_path": None,
                    "original_path": target_path,
                    "size": 0,
                    "error": "create_backup returned None"
                }

        except Exception as e:
            return {
                "success": False,
                "backup_path": None,
                "original_path": target_path,
                "size": 0,
                "error": str(e)
            }

    async def _phase2_parallel_updates(
        self,
        dll_tasks: list[DLLTask],
        progress_callback: Callable[[str], None] | None = None
    ) -> list[dict[str, Any]]:
        """
        Phase 2: Apply updates in parallel from memory cache.

        Reads source data from cache and writes to all targets in parallel.
        Continues processing even if individual updates fail.

        Args:
            dll_tasks: List of DLL update tasks
            progress_callback: Optional callback for progress updates

        Returns:
            List of result dicts with 'success', 'path', 'error', 'skipped'
        """
        logger.info(f"[PHASE 2] Applying {len(dll_tasks)} updates from cache")

        # Apply all updates in parallel via bounded I/O worker threads, storing
        # results by index to preserve ordering. Continues past individual
        # failures (each is captured into its own result dict).
        results: list[dict[str, Any] | None] = [None] * len(dll_tasks)

        async def _run_update(i: int, task: DLLTask) -> None:
            try:
                result = await anyio.to_thread.run_sync(
                    self._apply_single_update, task, limiter=thread_io
                )
                results[i] = result

                if progress_callback:
                    status = "Updated" if result["success"] else (
                        "Skipped" if result.get("skipped") else "Failed"
                    )
                    progress_callback(f"{status} {Path(task.target_path).name}")

            except Exception as e:
                logger.error(f"[PHASE 2] Update error for {task.target_path}: {e}")
                results[i] = {
                    "success": False,
                    "path": task.target_path,
                    "error": str(e),
                    "skipped": False
                }

        async with anyio.create_task_group() as tg:
            for i, task in enumerate(dll_tasks):
                tg.start_soon(_run_update, i, task)

        self._update_peak_memory()
        return results

    def _apply_single_update(self, task: DLLTask) -> dict[str, Any]:
        """
        Apply a single DLL update from cache (runs in thread pool).

        Args:
            task: DLL update task

        Returns:
            Dict with 'success', 'path', 'error', 'skipped', 'game_name', 'dll_name',
            'old_version', 'new_version'
        """
        target_path = Path(task.target_path)
        dll_name = target_path.name

        # Base result dict with common fields
        def make_result(success: bool, error: str = None, skipped: bool = False,
                       old_version: str = None, new_version: str = None) -> dict[str, Any]:
            return {
                "success": success,
                "path": str(target_path),
                "error": error,
                "skipped": skipped,
                "game_name": task.game_name,
                "dll_name": dll_name,
                "dll_type": task.dll_type,
                "old_version": old_version or "",
                "new_version": new_version or ""
            }

        # Cancellation checkpoint: runs once this task acquires a worker slot,
        # so queued DLLs are skipped after a cancel while in-flight writes
        # always complete (never interrupted mid-copy).
        if self._is_cancel_requested():
            return make_result(False, "Cancelled by user", skipped=True)

        try:
            # Check if target exists
            if not target_path.exists():
                return make_result(False, "Target file not found", skipped=True)

            # Resolve the source file (registered in Phase 0; fall back to the
            # live path map for anything Phase 0 couldn't register).
            cache = self._source_cache
            source_path = cache.get_source_path(task.source_dll_name) if cache else None
            if source_path is None:
                source_path = LATEST_DLL_PATHS.get(task.source_dll_name)
                logger.debug(f"[PHASE 2] Cache miss for {task.source_dll_name}, using path map")
            if not source_path or not Path(source_path).exists():
                return make_result(False, f"Source DLL not found: {task.source_dll_name}", skipped=True)

            # Reuse versions computed in the pre-filter phase; only re-parse when
            # the task was included without a prior version check.
            existing_version = task.existing_version
            if existing_version is None:
                existing_version = get_dll_version(target_path)
            latest_version = task.latest_version
            if latest_version is None:
                latest_version = get_dll_version(source_path)

            if existing_version and latest_version:
                # Known-bad builds report the same version as the clean
                # replacement - never skip those
                if parse_version(existing_version) >= parse_version(latest_version) \
                        and not is_known_bad_dll(target_path.name, target_path):
                    return make_result(
                        False, f"Already up-to-date ({existing_version})",
                        skipped=True, old_version=existing_version, new_version=latest_version
                    )

            # Check if file is in use
            if is_file_in_use(str(target_path)):
                return make_result(
                    False, "File is in use", skipped=False,
                    old_version=existing_version, new_version=latest_version
                )

            # Copy beside the target, then rename over it: the original stays
            # intact until the atomic swap, so a failed copy needs no rollback.
            original_permissions = os.stat(target_path).st_mode
            remove_read_only(target_path)
            try:
                replace_file_atomically(source_path, target_path, original_permissions)
            except Exception:
                try:
                    restore_permissions(target_path, original_permissions)
                except OSError:
                    pass
                raise

            # Verify update
            new_version = get_dll_version(target_path)
            if new_version == latest_version:
                logger.info(
                    f"[PHASE 2] Updated {target_path.name}: "
                    f"{existing_version} -> {latest_version}"
                )

                # Record update history
                try:
                    from .updater import record_update_history_sync
                    record_update_history_sync(target_path, existing_version, latest_version, True)
                except Exception as e:
                    logger.warning(f"Failed to record update history: {e}")

                # Attach post-update version to active backup for rollback detection
                try:
                    from .backup_manager import record_post_update_version_sync
                    record_post_update_version_sync(target_path, latest_version)
                except Exception as e:
                    logger.warning(f"Failed to record post-update version: {e}")

                return make_result(
                    True, old_version=existing_version, new_version=latest_version
                )
            else:
                logger.error(
                    f"[PHASE 2] Version mismatch after update: "
                    f"expected {latest_version}, got {new_version}"
                )
                return make_result(
                    False, f"Version mismatch: expected {latest_version}, got {new_version}",
                    skipped=False, old_version=existing_version, new_version=new_version
                )

        except Exception as e:
            logger.error(f"[PHASE 2] Error updating {target_path}: {e}", exc_info=True)
            return make_result(False, str(e), skipped=False)

    async def _phase3_verify_cleanup(
        self,
        update_results: list[dict[str, Any]]
    ) -> None:
        """
        Phase 3: Verify updates and cleanup resources.

        Verifies successful updates and releases cached resources.

        Args:
            update_results: Results from Phase 2
        """
        logger.info("[PHASE 3] Verifying updates and cleaning up")

        # Count successful updates
        success_count = sum(1 for r in update_results if r["success"])

        if success_count > 0:
            logger.info(f"[PHASE 3] {success_count} updates verified successfully")

        # Release cache resources
        if self._source_cache:
            stats = self._source_cache.stats
            logger.info(
                f"[PHASE 3] Cache stats: {stats.cache_hits} hits, "
                f"{stats.cache_misses} misses, "
                f"{stats.total_size_bytes / (1024*1024):.1f}MB cached"
            )
            self._source_cache.release_all()

        self._update_peak_memory()

    def _update_peak_memory(self) -> None:
        """Update peak memory usage tracking."""
        try:
            process = psutil.Process()
            current_mb = process.memory_info().rss / (1024 * 1024)
            self._peak_memory_mb = max(self._peak_memory_mb, current_mb)
        except Exception:
            pass


# =============================================================================
# Module-level convenience functions
# =============================================================================


async def execute_high_performance_update(
    dll_tasks: list[DLLTask],
    settings: dict[str, Any],
    progress_callback: Callable[[int, int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None
) -> BatchUpdateResult:
    """
    Execute a high-performance batch DLL update.

    Convenience function that creates a HighPerformanceUpdateManager
    and executes the update pipeline.

    Args:
        dll_tasks: List of DLL update tasks
        settings: Update settings
        progress_callback: Optional callback(current, total, message)
        cancel_check: Optional zero-arg callable; see HighPerformanceUpdateManager.execute

        Returns:
        BatchUpdateResult with execution results

    Raises:
        MemoryPressureError: If memory pressure exceeds critical threshold
    """
    manager = HighPerformanceUpdateManager()
    return await manager.execute(dll_tasks, settings, progress_callback, cancel_check=cancel_check)


def check_memory_for_high_performance_mode() -> tuple[bool, str]:
    """
    Check if high-performance mode can be used.

    Returns:
        Tuple of (can_use: bool, reason: str)
    """
    monitor = MemoryPressureMonitor()
    level = monitor.get_pressure_level()
    status = monitor.get_memory_status()

    if level == MemoryPressureLevel.CRITICAL:
        return False, f"Memory pressure critical ({status.percent_used:.1f}% used)"
    elif level == MemoryPressureLevel.CONSERVATIVE:
        return True, f"Memory pressure high ({status.percent_used:.1f}% used), using limited cache"
    elif level == MemoryPressureLevel.NORMAL:
        return True, f"Memory pressure normal ({status.percent_used:.1f}% used)"
    else:
        return True, f"Memory available ({status.percent_used:.1f}% used), using full cache"
