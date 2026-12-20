import os
import shutil
import threading
import sys
import logging
import uuid
import anyio
from .concurrency_limiters import thread_cpu, thread_io
from pathlib import Path
import stat
import psutil
from packaging import version
from .logger import setup_logger
from .constants import DLL_TYPE_MAP
from .config import config_manager
from .dll_repository import is_known_bad_dll
from .models import ProcessedDLLResult

logger = setup_logger()

# Check if running on free-threaded Python (GIL disabled)
try:
    GIL_DISABLED = not sys._is_gil_enabled()
except AttributeError:
    GIL_DISABLED = False

# Thread-safety locks for free-threading (Python 3.14+)
_dll_version_cache_lock = threading.Lock()
_parse_version_cache_lock = threading.Lock()

# Shown to the user when the DLL a stored record points at is gone. A game
# patch that relocates its DLLs is the common cause (issue #281), so the text
# names the remedy rather than just the condition.
MISSING_TARGET_REASON = (
    "File no longer exists - the game may have been patched. Run a rescan."
)

# Shown when the target stays locked (usually because the game is running)
# after process_dlls_parallel()'s deferred retry rounds.
FILE_IN_USE_REASON = "File is in use - close the game and try again."


def _locked_result(dll_path, dll_type: str) -> ProcessedDLLResult:
    """Fail fast on a locked target. Never sleep here: these functions run on
    bounded I/O worker threads, and a sleeping retry loop pinned one thread
    per locked file. The async caller owns retrying (without a thread)."""
    logger.info(f"{dll_path} is in use; deferring to the caller's retry")
    return ProcessedDLLResult(
        success=False, dll_type=dll_type, skip_reason=FILE_IN_USE_REASON, locked=True
    )


def shutdown_version_executor():
    """
    No-op retained for API stability.

    The dedicated version-extraction ThreadPoolExecutor was removed: it nested
    inside the anyio thread limiters (thread_cpu/thread_io) and oversubscribed
    them - a sync ``update_dll`` already runs on a bounded thread_io worker and
    would then block that slot on ``future.result()`` waiting for executor
    threads. Version extraction now goes through ``get_dll_version`` directly
    (see ``get_dll_versions_parallel``), so there is no longer a pool to shut
    down. Shutdown callers can keep invoking this safely.
    """
    return None


def get_dll_versions_parallel(dll_path1, dll_path2):
    """
    Extract versions from two DLLs.

    Both extractions go through ``get_dll_version``, which caches results on
    ``(path, mtime)`` behind a lock-guarded FIFO cache, so back-to-back calls
    are cheap (the second unique parse is the only real cost, and repeats are
    served from cache). This previously fanned out to a dedicated
    ThreadPoolExecutor, but that nested pool oversubscribed the anyio thread
    limiters: sync callers already run on a bounded worker thread and would
    block it on ``future.result()``. We therefore extract sequentially here;
    async callers that want true parallelism should use
    ``get_dll_version_async(..., limiter=thread_cpu)`` instead.

    Returns:
        Tuple of (version1, version2)
    """
    return get_dll_version(dll_path1), get_dll_version(dll_path2)

# Cache for DLL version extraction (key: (path, mtime) for cache invalidation)
_dll_version_cache: dict = {}

# Thread-safe cache for parse_version (replaces @lru_cache)
_parse_version_cache: dict = {}


def normalize_version_string(version_str: str | None) -> str | None:
    """
    Normalize version string to dot-separated format.

    PE files often return versions in comma-separated format (e.g., "310,4,0,0")
    but LATEST_DLL_VERSIONS uses dot format (e.g., "310.4.0.0"). This function
    normalizes all versions to dot format at extraction time for consistent display
    and comparison.

    Args:
        version_str: Raw version string from PE file or None

    Returns:
        Normalized version string with dots, or None if input is None/empty

    Examples:
        >>> normalize_version_string("310,4,0,0")
        '310.4.0.0'
        >>> normalize_version_string("3.1.0.0")
        '3.1.0.0'
        >>> normalize_version_string("  3, 10, 5, 0  ")
        '3.10.5.0'
    """
    if not version_str:
        return None
    # Replace commas with dots and remove extra whitespace
    normalized = version_str.replace(",", ".").replace(" ", "").strip()
    return normalized if normalized else None


def parse_version(version_string):
    """
    Parse a version string into a format that can be compared.
    Handles both dot and comma-separated versions.

    Thread-safe cache implementation for free-threading (Python 3.14+).
    """
    if not version_string:
        return version.parse("0.0.0")

    # Check cache first (thread-safe read)
    with _parse_version_cache_lock:
        if version_string in _parse_version_cache:
            return _parse_version_cache[version_string]

    # Not in cache, compute the result
    # Replace commas with dots
    cleaned_version = version_string.replace(",", ".")

    # Split by dots and take the first three components to standardize format
    components = cleaned_version.split(".")
    if len(components) >= 3:
        # Use the first three components for comparison
        standardized_version = ".".join(components[:3])
    else:
        # If less than three components, use what we have
        standardized_version = cleaned_version

    try:
        result = version.parse(standardized_version)
    except Exception as e:
        logger.error(f"Error parsing version '{version_string}': {e}")
        # Return a very low version to encourage updates when parsing fails
        result = version.parse("0.0.0")

    # Cache the result (thread-safe write)
    with _parse_version_cache_lock:
        _parse_version_cache[version_string] = result
        # Limit cache size
        if len(_parse_version_cache) > 256:
            # Remove oldest entries (simple FIFO - remove first 128)
            keys_to_remove = list(_parse_version_cache.keys())[:128]
            for key in keys_to_remove:
                del _parse_version_cache[key]

    return result


_DLL_VERSION_CACHE_MAX = 4096
_MISSING = object()


def _pefile_file_version(dll_path) -> str | None:
    """Read the StringFileInfo FileVersion with pefile (portable, pure Python).

    Mirrors the historical behaviour exactly: every StringTable is visited and
    the LAST FileVersion seen wins; the value is normalised to dot form.
    """
    import pefile  # Deferred import for faster startup

    pe = None
    try:
        # Pass the path (not data=): pefile mmaps it instead of reading
        # 20-70MB into the Python heap.
        pe = pefile.PE(str(dll_path), fast_load=True)
        # Only parse the resource directory (where version info lives)
        pe.parse_data_directories(
            directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_RESOURCE']]
        )

        version_str = None
        if hasattr(pe, 'FileInfo') and pe.FileInfo:
            for fileinfo in pe.FileInfo:
                for entry in fileinfo:
                    if hasattr(entry, "StringTable"):
                        for st in entry.StringTable:
                            for key, value in st.entries.items():
                                if key == b"FileVersion":
                                    raw_version = value.decode("utf-8").strip()
                                    version_str = normalize_version_string(raw_version)
                                    break
        return version_str
    finally:
        # CRITICAL: Close PE object to release mmap and file handle
        if pe is not None:
            pe.close()


# --- Windows fast path -------------------------------------------------------
# version.dll maps only the resource section through the loader instead of
# parsing the PE in Python. It is used only when it is unambiguous (exactly one
# translation, and that translation's FileVersion string exists); anything else
# returns None and the caller falls back to pefile, which is the reference.
_win_version_api = None
_win_version_api_lock = threading.Lock()


def _load_win_version_api():
    global _win_version_api
    if _win_version_api is not None:
        return _win_version_api or None
    with _win_version_api_lock:
        if _win_version_api is None:
            try:
                import ctypes
                from ctypes import wintypes

                lib = ctypes.WinDLL("version", use_last_error=True)
                size_fn = lib.GetFileVersionInfoSizeExW
                size_fn.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
                size_fn.restype = wintypes.DWORD
                info_fn = lib.GetFileVersionInfoExW
                info_fn.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.DWORD,
                                    wintypes.DWORD, ctypes.c_void_p]
                info_fn.restype = wintypes.BOOL
                query_fn = lib.VerQueryValueW
                query_fn.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                     ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
                query_fn.restype = wintypes.BOOL
                _win_version_api = (ctypes, wintypes, size_fn, info_fn, query_fn)
            except Exception as e:  # pragma: no cover - non-Windows / stripped system
                logger.debug(f"version.dll unavailable, using pefile only: {e}")
                _win_version_api = False
    return _win_version_api or None


# FILE_VER_GET_NEUTRAL: binary info from the language-neutral file. Game DLLs
# never have MUI satellites, so this only matters for system files.
_FILE_VER_GET_NEUTRAL = 0x02


def _win_file_version(path_str: str) -> str | None:
    """FileVersion via GetFileVersionInfoExW/VerQueryValueW, or None if unsure."""
    api = _load_win_version_api()
    if api is None:
        return None
    ctypes, wintypes, size_fn, info_fn, query_fn = api

    handle = wintypes.DWORD(0)
    size = size_fn(_FILE_VER_GET_NEUTRAL, path_str, ctypes.byref(handle))
    if not size:
        return None
    buf = ctypes.create_string_buffer(size)
    if not info_fn(_FILE_VER_GET_NEUTRAL, path_str, 0, size, buf):
        return None

    ptr = ctypes.c_void_p()
    length = wintypes.UINT(0)
    if not query_fn(buf, "\\VarFileInfo\\Translation", ctypes.byref(ptr), ctypes.byref(length)):
        return None
    # Each translation is a (WORD lang, WORD codepage) pair. More than one
    # means several StringTables, where pefile's "last one wins" rule could
    # pick a different table than we would - let pefile decide.
    if length.value != 4 or not ptr.value:
        return None
    lang, codepage = ctypes.cast(ptr, ctypes.POINTER(wintypes.WORD * 2)).contents

    sub_block = f"\\StringFileInfo\\{lang:04x}{codepage:04x}\\FileVersion"
    ptr = ctypes.c_void_p()
    length = wintypes.UINT(0)
    if not query_fn(buf, sub_block, ctypes.byref(ptr), ctypes.byref(length)):
        return None
    if not ptr.value or not length.value:
        return None
    raw = ctypes.wstring_at(ptr.value)
    return normalize_version_string(raw.strip())


_USE_WIN_VERSION_API = sys.platform == "win32"


def get_dll_version(dll_path):
    """
    Extract the FileVersion string from a DLL.

    Results are cached on ``(path, st_mtime_ns, st_size)`` - a replaced file
    always differs in at least one of those - so repeat lookups cost one
    ``stat()``. Cache hits are lock-free; only inserts/evictions take the lock.

    On Windows the version.dll API is tried first and pefile is the fallback
    (and the reference: the fast path declines whenever it could disagree).
    Linux always uses pefile.

    Thread-safe for free-threading (Python 3.14+).
    """
    try:
        path_str = str(dll_path)
        st = os.stat(path_str)
        cache_key = (path_str, st.st_mtime_ns, st.st_size)

        cached = _dll_version_cache.get(cache_key, _MISSING)
        if cached is not _MISSING:
            # Refresh recency when the lock is free (LRU-ish); never wait for it.
            if _dll_version_cache_lock.acquire(blocking=False):
                try:
                    if cache_key in _dll_version_cache:
                        _dll_version_cache[cache_key] = _dll_version_cache.pop(cache_key)
                finally:
                    _dll_version_cache_lock.release()
            return cached

        version_str = None
        if _USE_WIN_VERSION_API:
            try:
                version_str = _win_file_version(path_str)
            except Exception as e:
                logger.debug(f"version.dll lookup failed for {path_str}: {e}")
                version_str = None
        if version_str is None:
            version_str = _pefile_file_version(path_str)

        with _dll_version_cache_lock:
            _dll_version_cache[cache_key] = version_str
            if len(_dll_version_cache) > _DLL_VERSION_CACHE_MAX:
                # Evict the least recently used quarter (dict order = recency).
                evict = len(_dll_version_cache) - (_DLL_VERSION_CACHE_MAX * 3) // 4
                for key in list(_dll_version_cache.keys())[:evict]:
                    del _dll_version_cache[key]

        return version_str

    except Exception as e:
        logger.error(f"Error reading version from {dll_path}: {e}")
    return None


async def get_dll_version_async(dll_path):
    """
    Async wrapper for get_dll_version.
    Runs PE parsing in a bounded worker thread (thread_cpu, CPU-bound PE parse)
    to avoid blocking the event loop.
    """
    return await anyio.to_thread.run_sync(get_dll_version, dll_path, limiter=thread_cpu)


def remove_read_only(file_path):
    if not os.access(file_path, os.W_OK):
        logger.info(f"Removing read-only attribute from {file_path}")
        os.chmod(file_path, stat.S_IWRITE)


def restore_permissions(file_path, original_permissions):
    os.chmod(file_path, original_permissions)


def _remove_quietly(path) -> None:
    """Best-effort delete (clearing read-only first); never raises."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f"Could not remove temporary file {path}: {e}")


def _sibling_temp(path: Path) -> Path:
    """A unique temp name next to ``path`` (same directory => same volume, so
    os.replace is a metadata-only rename). Unique per call so two workers that
    target the same file can never write into each other's temp."""
    return path.with_name(f"{path.name}.{uuid.uuid4().hex[:12]}.dlssu-tmp")


def replace_file_atomically(source_path, target_path, original_permissions: int | None = None) -> None:
    """Put a copy of ``source_path`` at ``target_path`` atomically.

    The bytes go to a sibling temp file first (shutil.copy2 - CopyFile2 on
    Windows, copy_file_range/sendfile on Linux, so no Python-side buffering),
    then ``os.replace`` swaps it in. Until that rename the target is never
    touched, so any failure leaves the original DLL exactly as it was; the temp
    file is removed on every failure path. Raises on failure.

    ``original_permissions`` (an ``st_mode``) is re-applied to the new file
    best-effort: by then the new DLL is in place, so a chmod failure is logged
    rather than treated as a failed update.

    The caller must have cleared a read-only attribute on the target first
    (``remove_read_only``): Windows refuses to replace a read-only file.
    """
    target = Path(target_path)
    tmp = _sibling_temp(target)
    try:
        shutil.copy2(source_path, tmp)
        os.replace(tmp, target)
    except BaseException:
        _remove_quietly(tmp)
        raise
    if original_permissions is not None:
        try:
            restore_permissions(target, original_permissions)
        except OSError as e:
            logger.warning(f"Could not restore permissions on {target}: {e}")


def _same_file(a, b) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def detach_backup(target_path, backup_path) -> None:
    """Give a hard-linked backup its own copy if the update never replaced the target.

    ``create_backup(..., link=True)`` makes the backup a hard link: zero bytes
    copied, and correct as soon as ``replace_file_atomically`` swaps a new file
    in under the target's name (the link then holds the only copy of the old
    data). If the update is skipped or fails before that swap, both names still
    share one file - a later in-place write to the game's DLL would silently
    change the "backup", and restoring would copy a file onto itself. This
    breaks the link by writing a real copy over the backup name. No-op when the
    two are already separate files or either is missing. Never raises.
    """
    if not backup_path:
        return
    backup = Path(backup_path)
    if not _same_file(target_path, backup):
        return
    tmp = _sibling_temp(backup)
    shared_mode = None
    try:
        shutil.copy2(target_path, tmp)
        # copy2 carries a read-only attribute across; a copy backup is always
        # writable, so match that.
        os.chmod(tmp, stat.S_IWRITE | stat.S_IREAD)
        # Windows will not replace a read-only name. The attribute is shared
        # with the live DLL, so clear it for the swap and put it back after.
        mode = os.stat(backup).st_mode
        if not mode & stat.S_IWRITE:
            shared_mode = mode
            os.chmod(backup, stat.S_IWRITE | stat.S_IREAD)
        os.replace(tmp, backup)
        logger.debug(f"[BACKUP] Detached hard-linked backup {backup.name}")
    except Exception as e:
        _remove_quietly(tmp)
        logger.warning(f"[BACKUP] Could not detach hard-linked backup {backup}: {e}")
    finally:
        if shared_mode is not None:
            try:
                os.chmod(target_path, shared_mode)
            except OSError:
                pass


def _debug_log_locking_process(file_path):
    """
    Best-effort diagnostic: name the process holding ``file_path`` open.

    Only ever called when DEBUG logging is enabled - enumerating every process
    on the system and its open handles is extremely expensive on Windows, so we
    refuse to pay that cost just to populate a log line at INFO/higher.
    """
    try:
        target = str(file_path)
        for proc in psutil.process_iter(["pid", "name", "open_files"]):
            try:
                for f in proc.open_files():
                    if f.path == target:
                        logger.debug(
                            f"File {file_path} is in use by process {proc.name()} (PID: {proc.pid})"
                        )
                        return
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except Exception:
        # Diagnostics must never break the update path
        pass


def is_file_in_use(file_path, timeout=5):
    """
    Check if a file is in use by another process.

    A failed *exclusive* open with PermissionError already proves the file is
    locked, so we return True immediately instead of scanning every process on
    the system (which the previous implementation did per-DLL, retried, purely
    to build a log message). The expensive process enumeration now runs only
    when DEBUG logging is enabled, and never as a retry.

    Args:
        file_path: Path to the file to check
        timeout: Retained for API stability with existing call sites; callers
            perform their own retry/backoff around this check.

    Returns:
        True if file is in use, False otherwise
    """
    try:
        with open(file_path, "rb"):
            return False
    except FileNotFoundError:
        # File vanished between the caller's existence check and this open
        # (e.g. a duplicate scan entry already moved/replaced it). It can't
        # be "in use" if it no longer exists.
        return False
    except PermissionError:
        # Locked - the failed exclusive open is proof enough. Only spend cycles
        # identifying the offending process when someone is watching DEBUG logs.
        if logger.isEnabledFor(logging.DEBUG):
            _debug_log_locking_process(file_path)
        return True


async def is_file_in_use_async(file_path, timeout=5):
    """
    Async version of is_file_in_use.

    A failed exclusive open with PermissionError already proves the file is
    locked, so we return True immediately. The per-process handle enumeration
    (extremely expensive on Windows) runs only when DEBUG logging is enabled,
    dispatched to a bounded I/O worker so it never blocks the event loop.
    """
    try:
        # Quick test - try to open for reading
        with open(file_path, "rb"):
            return False
    except FileNotFoundError:
        # File vanished between the caller's existence check and this open
        # (e.g. a duplicate scan entry already moved/replaced it). It can't
        # be "in use" if it no longer exists.
        return False
    except PermissionError:
        # Locked. Only identify the offending process for DEBUG diagnostics.
        if logger.isEnabledFor(logging.DEBUG):
            await anyio.to_thread.run_sync(
                _debug_log_locking_process, file_path, limiter=thread_io
            )
        return True


def normalize_path(path):
    return str(Path(path).resolve())


def record_update_history_sync(dll_path, from_version, to_version, success):
    """Record update history in database.

    Calls the database's private sync methods directly rather than going
    through the async wrappers. This function runs on a worker thread already
    dispatched via anyio.to_thread.run_sync(..., limiter=thread_io) (see
    high_performance_updater.py's _apply_single_update); the async wrappers
    (get_game_dll_by_path/record_update_history) internally do another
    `await anyio.to_thread.run_sync(..., limiter=thread_io)` against the SAME
    shared limiter. Previously this function wrapped those async calls in a
    nested asyncio.run(), which deadlocked: the nested loop's attempt to
    acquire thread_io never completes (CapacityLimiter isn't safe to reuse
    across independent event loop instances), permanently holding the outer
    worker's slot and starving every other queued update once the limiter's
    capacity was exhausted this way.
    """
    try:
        from dlss_updater.database import db_manager

        game_dll = db_manager._get_game_dll_by_path(str(dll_path))
        if game_dll:
            db_manager._record_update_history({
                'game_dll_id': game_dll.id,
                'from_version': from_version,
                'to_version': to_version,
                'success': success
            })
            logger.debug(f"Recorded update history for {dll_path.name}")
    except Exception as e:
        logger.warning(f"Failed to record update history: {e}")
        # Don't fail update if history recording fails


def _has_free_space(directory, required: int) -> bool:
    """Disk-space pre-flight. An unreadable free-space figure is not fatal."""
    try:
        free = shutil.disk_usage(directory).free
    except Exception as e:
        logger.warning(f"[BACKUP] Could not check disk space: {e}")
        return True
    if free < required:
        logger.error(
            f"[BACKUP] Insufficient disk space. "
            f"Available: {free / (1024**2):.1f}MB, "
            f"Required: {required / (1024**2):.1f}MB"
        )
        return False
    logger.debug(f"[BACKUP] Disk space check passed. Available: {free / (1024**2):.1f}MB")
    return True


def create_backup(dll_path, *, link: bool = False):
    """Back ``dll_path`` up to ``<name>.dlsss`` next to it.

    ``link=True`` is for callers that will then REPLACE the target with
    ``replace_file_atomically`` (a rename over the name, never an in-place
    write): the backup is made as a hard link, which copies no data, and the
    original stays in place and untouched. Once the new DLL is renamed over the
    target, the link is the sole holder of the old bytes - a real backup. A
    caller whose update does not reach that rename must call
    ``detach_backup()`` so the two names stop sharing a file. Where hard links
    are unsupported (FAT/exFAT, some network shares) this falls back to a copy.

    The original must stay in place during backup (rather than being renamed
    away) because backup metadata is recorded by reading the original's version,
    and because the high-performance pipeline backs everything up before it
    writes anything, so a cancel between the two leaves every game intact.
    """
    dll_path = Path(dll_path)
    backup_path = dll_path.with_suffix(".dlsss")
    try:
        logger.info(f"[BACKUP] Attempting to create backup at: {backup_path}")

        # Pre-flight check 1: Verify write permission to directory (use os.access for portability)
        if not os.access(str(dll_path.parent), os.W_OK):
            logger.error(f"[BACKUP] No write permission to directory: {dll_path.parent}")
            return None

        # Pre-flight check 2: free space. A copy backup needs the DLL's size for
        # the backup plus the same again for the incoming DLL; a linked backup
        # costs nothing, so only the incoming DLL's temp file needs room.
        try:
            dll_size = dll_path.stat().st_size
        except OSError as e:
            logger.warning(f"[BACKUP] Could not stat {dll_path}: {e}")
            dll_size = 0
        if not _has_free_space(dll_path.parent, dll_size if link else dll_size * 2):
            return None

        # Remove old backup if exists
        if backup_path.exists():
            logger.info(f"[BACKUP] Previous backup exists, removing...")
            try:
                os.chmod(backup_path, stat.S_IWRITE)
                os.remove(backup_path)
                logger.info(f"[BACKUP] Successfully removed old backup")
            except Exception as e:
                logger.error(f"[BACKUP] Failed to remove old backup: {e}", exc_info=True)
                return None

        # Set directory permissions
        try:
            dir_path = backup_path.parent
            os.chmod(str(dir_path), stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except Exception as e:
            logger.warning(f"[BACKUP] Could not set directory permissions: {e}")
            # Continue anyway - not always critical

        linked = False
        if link:
            try:
                os.link(dll_path, backup_path)
                linked = True
            except OSError as e:
                # No hard links on this volume (FAT/exFAT, some shares) or the
                # link was refused: fall back to a real copy, which needs room.
                logger.debug(f"[BACKUP] Hard link unavailable ({e}); copying instead")
                if not _has_free_space(dll_path.parent, dll_size * 2):
                    return None

        if not linked:
            shutil.copy2(dll_path, backup_path)

        # Verification 1: Check backup file exists
        if not backup_path.exists():
            logger.error(f"[BACKUP] Backup file not created at {backup_path}")
            return None

        # Verification 2: Check backup file size matches original
        try:
            original_size = dll_path.stat().st_size
            backup_size = backup_path.stat().st_size

            if original_size != backup_size:
                logger.error(
                    f"[BACKUP] Size mismatch! Original: {original_size} bytes, "
                    f"Backup: {backup_size} bytes"
                )
                # Delete corrupted backup
                try:
                    backup_path.unlink()
                    logger.info(f"[BACKUP] Deleted corrupted backup file")
                except Exception:
                    pass
                return None

            logger.debug(f"[BACKUP] Size verification passed: {original_size} bytes")
        except Exception as e:
            logger.warning(f"[BACKUP] Could not verify backup size: {e}")
            # Continue anyway - file exists at least

        # Set backup file permissions. Skipped for a hard link: the mode (and
        # the Windows read-only attribute) belongs to the file, not the name, so
        # it would also change the live DLL. The update path clears read-only
        # on that shared file before replacing it, which leaves the backup
        # writable just as this chmod would.
        if not linked:
            try:
                os.chmod(backup_path, stat.S_IWRITE | stat.S_IREAD)
            except Exception as e:
                logger.warning(f"[BACKUP] Could not set backup file permissions: {e}")

        logger.info(f"[BACKUP] Successfully created and verified backup at: {backup_path}")

        # Record backup metadata in database
        try:
            from dlss_updater.backup_manager import record_backup_metadata_sync
            record_backup_metadata_sync(dll_path, backup_path)
        except Exception as e:
            logger.warning(f"[BACKUP] Failed to record backup metadata: {e}")
            # Don't fail backup creation if metadata recording fails

        return backup_path

    except PermissionError as e:
        logger.error(f"[BACKUP] Permission denied creating backup for {dll_path}: {e}")
        return None
    except OSError as e:
        logger.error(f"[BACKUP] OS error creating backup for {dll_path}: {e}")
        return None
    except Exception as e:
        logger.error(f"[BACKUP] Unexpected error creating backup for {dll_path}: {e}", exc_info=True)
        logger.error(f"[BACKUP] Error type: {type(e).__name__}")
        return None


def update_dll(dll_path, latest_dll_path):
    dll_path = Path(normalize_path(dll_path)).resolve()
    latest_dll_path = Path(normalize_path(latest_dll_path)).resolve()
    logger.info(f"Checking DLL at {dll_path}...")

    dll_type = DLL_TYPE_MAP.get(dll_path.name.lower(), "Unknown DLL type")

    # Existence is checked FIRST because the os.stat() below raises WinError
    # 2/3 on a vanished path and sits OUTSIDE the try - so the exception
    # escaped to the caller's catch-all and surfaced as "Error", instead of the
    # plain skip this function already knew how to return further down. Issue
    # #281: a game patch relocates its DLLs and every stale record retries a
    # directory that no longer exists.
    if not dll_path.exists():
        logger.info(f"Skipping {dll_path}: {MISSING_TARGET_REASON}")
        return ProcessedDLLResult(
            success=False, dll_type=dll_type, skip_reason=MISSING_TARGET_REASON
        )

    original_permissions = os.stat(dll_path).st_mode

    try:
        # Parallel version extraction (20% faster with GIL disabled)
        existing_version, latest_version = get_dll_versions_parallel(dll_path, latest_dll_path)

        if existing_version and latest_version:
            existing_parsed = parse_version(existing_version)
            latest_parsed = parse_version(latest_version)

            logger.info(
                f"Existing version: {existing_version}, Latest version: {latest_version}"
            )

            # Do not include DLSS DLLs in the update check if version < 2.0.0
            if dll_type == "DLSS DLL" and existing_parsed < parse_version("2.0.0"):
                logger.info(
                    f"Skipping update for {dll_path}: Version {existing_version} is less than 2.0.0 and cannot be updated."
                )
                return ProcessedDLLResult(success=False, dll_type=dll_type)

            if existing_parsed >= latest_parsed:
                # Known-bad builds (e.g. watermarked dev variants) report the
                # same version as the clean replacement, so replace them anyway
                if is_known_bad_dll(dll_path.name, dll_path):
                    logger.info(
                        f"{dll_path} is a known-bad build, replacing despite matching version {existing_version}"
                    )
                else:
                    logger.info(
                        f"{dll_path} is already up-to-date (version {existing_version})."
                    )
                    return ProcessedDLLResult(success=False, dll_type=dll_type)

        # Re-checked after version extraction: the guard above covers the stale
        # record, this covers the file vanishing mid-flight (game updating in
        # the background) before we touch it.
        if not dll_path.exists():
            logger.info(f"Skipping {dll_path}: {MISSING_TARGET_REASON}")
            return ProcessedDLLResult(
                success=False, dll_type=dll_type, skip_reason=MISSING_TARGET_REASON
            )

        if not latest_dll_path.exists():
            logger.error(f"Error: Latest DLL path does not exist: {latest_dll_path}")
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        if not os.access(dll_path.parent, os.W_OK):
            logger.error(
                f"Error: No write permission to the directory: {dll_path.parent}"
            )
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        # Lock check comes before the backup and the permission change, so a
        # locked target is left exactly as found and a retry doesn't leave a
        # second backup behind.
        if is_file_in_use(str(dll_path)):
            return _locked_result(dll_path, dll_type)

        backup_path = None
        if config_manager.get_backup_preference():
            backup_path = create_backup(dll_path, link=True)
            if not backup_path:
                logger.error(f"Failed to create backup for {dll_path}")
                return ProcessedDLLResult(success=False, dll_type=dll_type)
        else:
            logger.info(f"Backup creation disabled by user preference for {dll_path}")

        return _install_and_verify(
            latest_dll_path, dll_path, original_permissions, backup_path,
            existing_version, latest_version, dll_type,
        )

    except Exception as e:
        logger.error(f"Error updating {dll_path}: {e}")
        _restore_permissions_quietly(dll_path, original_permissions)
        return ProcessedDLLResult(success=False, dll_type=dll_type)


def _restore_permissions_quietly(path, mode) -> None:
    try:
        if Path(path).exists():
            restore_permissions(path, mode)
    except OSError as e:
        logger.warning(f"Could not restore permissions on {path}: {e}")


def _install_and_verify(
    latest_dll_path: Path,
    dll_path: Path,
    original_permissions: int,
    backup_path,
    existing_version,
    latest_version,
    dll_type: str,
    *,
    record_history: bool = True,
) -> ProcessedDLLResult:
    """Swap the new DLL in atomically, verify it, and record the outcome.

    Shared tail of the update functions. The target is replaced with
    ``replace_file_atomically``, so a failed write leaves the original in
    place (no restore-from-backup copy needed); the backup is detached from
    the target in that case (see ``detach_backup``).
    """
    try:
        if Path(dll_path).exists():
            remove_read_only(dll_path)
        replace_file_atomically(latest_dll_path, dll_path, original_permissions)
    except Exception as e:
        logger.error(f"File update operation failed: {e}")
        _restore_permissions_quietly(dll_path, original_permissions)
        detach_backup(dll_path, backup_path)
        return ProcessedDLLResult(success=False, backup_path=str(backup_path), dll_type=dll_type)

    # The new DLL is in place from here on: nothing below may roll it back.
    new_version = get_dll_version(dll_path)
    if new_version == latest_version:
        logger.info(
            f"Successfully updated {dll_path} from version {existing_version or 'N/A'} to {latest_version}."
        )
        if record_history:
            record_update_history_sync(dll_path, existing_version, latest_version, True)
            try:
                # Attach post-update version to the active backup for rollback detection
                from dlss_updater.backup_manager import record_post_update_version_sync
                record_post_update_version_sync(dll_path, latest_version)
            except Exception as e:
                logger.warning(f"Failed to record post-update version: {e}")
        return ProcessedDLLResult(success=True, backup_path=str(backup_path), dll_type=dll_type)

    logger.error(
        f"Version verification failed - Expected: {latest_version}, Got: {new_version}"
    )
    if record_history:
        record_update_history_sync(dll_path, existing_version, latest_version, False)
    return ProcessedDLLResult(success=False, backup_path=str(backup_path), dll_type=dll_type)


def update_dll_with_backup(dll_path, latest_dll_path, pre_created_backup_path=None):
    """Update DLL with pre-created backup path"""
    dll_path = Path(normalize_path(dll_path)).resolve()
    latest_dll_path = Path(normalize_path(latest_dll_path)).resolve()
    logger.info(f"Checking DLL at {dll_path}...")

    dll_type = DLL_TYPE_MAP.get(dll_path.name.lower(), "Unknown DLL type")

    # See update_dll(): the os.stat() below is outside the try and raises on a
    # vanished path, pre-empting the existence check further down (issue #281).
    if not dll_path.exists():
        logger.info(f"Skipping {dll_path}: {MISSING_TARGET_REASON}")
        return ProcessedDLLResult(
            success=False, dll_type=dll_type, skip_reason=MISSING_TARGET_REASON
        )

    original_permissions = os.stat(dll_path).st_mode

    try:
        # Parallel version extraction (20% faster with GIL disabled)
        existing_version, latest_version = get_dll_versions_parallel(dll_path, latest_dll_path)

        if existing_version and latest_version:
            existing_parsed = parse_version(existing_version)
            latest_parsed = parse_version(latest_version)

            logger.info(
                f"Existing version: {existing_version}, Latest version: {latest_version}"
            )
            # Do not include FG/RR DLLs in the update check
            if dll_type == "nvngx_dlss.dll" and existing_parsed < parse_version(
                "2.0.0"
            ):
                logger.info(
                    f"Skipping update for {dll_path}: Version {existing_version} is less than 2.0.0 and cannot be updated."
                )
                return ProcessedDLLResult(success=False, dll_type=dll_type)

            if existing_parsed >= latest_parsed:
                # Known-bad builds (e.g. watermarked dev variants) report the
                # same version as the clean replacement, so replace them anyway
                if is_known_bad_dll(dll_path.name, dll_path):
                    logger.info(
                        f"{dll_path} is a known-bad build, replacing despite matching version {existing_version}"
                    )
                else:
                    logger.info(
                        f"{dll_path} is already up-to-date (version {existing_version})."
                    )
                    return ProcessedDLLResult(success=False, dll_type=dll_type)

        # Re-checked after version extraction: the guard above covers the stale
        # record, this covers the file vanishing mid-flight (game updating in
        # the background) before we touch it.
        if not dll_path.exists():
            logger.info(f"Skipping {dll_path}: {MISSING_TARGET_REASON}")
            return ProcessedDLLResult(
                success=False, dll_type=dll_type, skip_reason=MISSING_TARGET_REASON
            )

        if not latest_dll_path.exists():
            logger.error(f"Error: Latest DLL path does not exist: {latest_dll_path}")
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        if not os.access(dll_path.parent, os.W_OK):
            logger.error(
                f"Error: No write permission to the directory: {dll_path.parent}"
            )
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        # Lock check before any backup (matches update_dll): a locked target is
        # left exactly as found and a retry doesn't leave a second backup.
        if is_file_in_use(str(dll_path)):
            return _locked_result(dll_path, dll_type)

        # Use pre-created backup path if provided, otherwise create backup conditionally
        backup_path = pre_created_backup_path
        if not backup_path:
            if config_manager.get_backup_preference():
                backup_path = create_backup(dll_path, link=True)
                if not backup_path:
                    logger.error(f"Failed to create backup for {dll_path}")
                    return ProcessedDLLResult(success=False, dll_type=dll_type)
            else:
                logger.info(f"Backup creation disabled by user preference for {dll_path}")
        else:
            # Validate pre-created backup exists
            backup_path = Path(backup_path)
            if not backup_path.exists():
                logger.error(f"Pre-created backup does not exist: {backup_path}")
                # Try to create a new backup if backups are enabled
                if config_manager.get_backup_preference():
                    backup_path = create_backup(dll_path, link=True)
                    if not backup_path:
                        return ProcessedDLLResult(success=False, dll_type=dll_type)
                else:
                    backup_path = None

        return _install_and_verify(
            latest_dll_path, dll_path, original_permissions, backup_path,
            existing_version, latest_version, dll_type,
        )

    except Exception as e:
        logger.error(f"Error updating {dll_path}: {e}")
        _restore_permissions_quietly(dll_path, original_permissions)
        return ProcessedDLLResult(success=False, dll_type=dll_type)


FSR_VERSION_EXEMPT_DLLS = frozenset({
    "amd_fidelityfx_loader_dx12.dll",
    "amd_fidelityfx_loader_vk.dll",
})


def validate_fsr_version(dll_version_string, min_version="3.1.0", dll_name=None):
    """
    Validate that an FSR DLL version meets minimum requirements.

    Args:
        dll_version_string: Version read from the DLL's PE resource.
        min_version: Minimum acceptable FSR feature version.
        dll_name: Filename the version came from. DLLs listed in
            FSR_VERSION_EXEMPT_DLLS carry a loader/SDK version rather than an FSR
            feature version and are accepted without comparison.

    Returns True if the version is acceptable, False otherwise.
    """
    if dll_name and dll_name.lower() in FSR_VERSION_EXEMPT_DLLS:
        logger.info(
            f"Skipping FSR minimum-version check for {dll_name} "
            f"(version {dll_version_string} is a loader/SDK version, not an FSR version)"
        )
        return True

    if not dll_version_string:
        logger.warning("No version string provided for FSR validation")
        return False

    try:
        dll_version = parse_version(dll_version_string)
        min_required = parse_version(min_version)
        
        if dll_version >= min_required:
            logger.info(f"FSR version {dll_version_string} meets minimum requirement ({min_version})")
            return True
        else:
            logger.warning(f"FSR version {dll_version_string} does not meet minimum requirement ({min_version})")
            return False
    except Exception as e:
        logger.error(f"Error validating FSR version '{dll_version_string}': {e}")
        return False


def update_fsr4_dll_with_rename(source_dll_path, target_dll_path, latest_dll_path, pre_created_backup_path=None):
    """
    Update FSR4 DLL with rename handling (amd_fidelityfx_loader_dx12.dll -> amd_fidelityfx_dx12.dll)
    
    Args:
        source_dll_path: Path where the source DLL name is stored in repository
        target_dll_path: Path where the DLL should be installed (existing FSR DLL location)  
        latest_dll_path: Path to the latest DLL file to install
        pre_created_backup_path: Optional pre-created backup path
    """
    source_dll_path = Path(normalize_path(source_dll_path)).resolve()
    target_dll_path = Path(normalize_path(target_dll_path)).resolve()
    latest_dll_path = Path(normalize_path(latest_dll_path)).resolve()
    
    source_dll_name = source_dll_path.name.lower()
    target_dll_name = target_dll_path.name.lower()
    
    logger.info(f"FSR4 rename update: {source_dll_name} -> {target_dll_name} at {target_dll_path}")

    # Get DLL type from the target name (what it will become)
    dll_type = DLL_TYPE_MAP.get(target_dll_name, "Unknown DLL type")
    original_permissions = os.stat(target_dll_path).st_mode if target_dll_path.exists() else 0o644

    try:
        # Get versions for comparison (parallel when possible)
        if target_dll_path.exists():
            # Both paths exist - use parallel extraction
            existing_version, latest_version = get_dll_versions_parallel(target_dll_path, latest_dll_path)
        else:
            # Target doesn't exist - only get latest version
            existing_version = None
            latest_version = get_dll_version(latest_dll_path)

        if not latest_version:
            logger.error(f"Could not determine version of latest FSR4 DLL: {latest_dll_path}")
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        # Validate FSR version meets minimum requirements (3.1+)
        # Measure the version against the file it came from: the loader shim is
        # exempt (see FSR_VERSION_EXEMPT_DLLS), effect DLLs are gated normally.
        if not validate_fsr_version(latest_version, "3.1.0", dll_name=source_dll_name):
            logger.error(f"FSR4 DLL version {latest_version} does not meet minimum requirement (3.1.0)")
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        if existing_version and latest_version:
            existing_parsed = parse_version(existing_version)
            latest_parsed = parse_version(latest_version)

            logger.info(f"Existing version: {existing_version}, Latest version: {latest_version}")

            if existing_parsed >= latest_parsed:
                logger.info(f"{target_dll_path} is already up-to-date (version {existing_version}).")
                return ProcessedDLLResult(success=False, dll_type=dll_type)

        if not latest_dll_path.exists():
            logger.error(f"Error: Latest DLL path does not exist: {latest_dll_path}")
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        if target_dll_path.exists() and not os.access(target_dll_path.parent, os.W_OK):
            logger.error(f"Error: No write permission to the directory: {target_dll_path.parent}")
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        # Lock check before any backup, so a locked target is left as found.
        if target_dll_path.exists() and is_file_in_use(str(target_dll_path)):
            return _locked_result(target_dll_path, dll_type)

        # Handle backup creation for target DLL (if it exists)
        backup_path = pre_created_backup_path
        if target_dll_path.exists():
            if not backup_path:
                if config_manager.get_backup_preference():
                    backup_path = create_backup(target_dll_path, link=True)
                    if not backup_path:
                        logger.error(f"Failed to create backup for {target_dll_path}")
                        return ProcessedDLLResult(success=False, dll_type=dll_type)
                else:
                    logger.info(f"Backup creation disabled by user preference for {target_dll_path}")
            else:
                # Validate pre-created backup exists
                backup_path = Path(backup_path)
                if not backup_path.exists():
                    logger.error(f"Pre-created backup does not exist: {backup_path}")
                    # Try to create a new backup if backups are enabled
                    if config_manager.get_backup_preference():
                        backup_path = create_backup(target_dll_path, link=True)
                        if not backup_path:
                            return ProcessedDLLResult(success=False, dll_type=dll_type)
                    else:
                        backup_path = None

        # Copying to the target name performs the rename; replace_file_atomically
        # also covers a target that doesn't exist yet. FSR4 renames never
        # recorded update history, so that stays off here.
        return _install_and_verify(
            latest_dll_path, target_dll_path, original_permissions, backup_path,
            existing_version, latest_version, dll_type, record_history=False,
        )

    except Exception as e:
        logger.error(f"Error updating FSR4 DLL {target_dll_path}: {e}")
        _restore_permissions_quietly(target_dll_path, original_permissions)
        return ProcessedDLLResult(success=False, dll_type=dll_type)
