import os
import anyio
import threading
import sys
from pathlib import Path
from dlss_updater.logger import setup_logger
from dlss_updater.config import config_manager, Concurrency
from dlss_updater.concurrency_limiters import io_heavy, thread_io
from dlss_updater.models import ProcessedDLLResult
from dlss_updater.platform_utils import IS_WINDOWS, IS_LINUX

# Only import ctypes on Windows (not available/needed on Linux for our use case)
if IS_WINDOWS:
    import ctypes


logger = setup_logger()

# Per-directory probe cache for find_game_root()'s generic fallback.
#
# The generic branch walks up to max_depth levels, and at each level probes the
# directory (one scandir answers the .exe + subdir probes). During a scan the
# same directories are probed repeatedly (many DLLs share ancestor dirs), so the
# indicator count is memoized per directory. Lock-guarded + FIFO-bounded to stay
# correct and memory-stable on the free-threaded (GIL-disabled) build — the same
# pattern used by the version caches (no functools.lru_cache on shared state).
_game_root_probe_cache: dict = {}
_game_root_probe_cache_lock = threading.Lock()
_GAME_ROOT_PROBE_CACHE_MAX = 512
_CASE_INSENSITIVE_FS = os.name == "nt"


def _game_root_indicator_count(current: Path) -> int:
    """Count strong game-root indicators in ``current`` (memoized per dir).

    Returns the number of "this looks like a game root" signals present in the
    directory: at least one .exe, a bin/Binaries dir, an engine/Engine dir, a
    data/Data dir, or a Content dir. Results are cached per directory path for
    the free-threaded build under a bounded, lock-guarded dict.
    """
    key = str(current)
    with _game_root_probe_cache_lock:
        cached = _game_root_probe_cache.get(key)
    if cached is not None:
        return cached

    # ONE directory listing answers every probe (was a glob("*.exe") plus up to
    # seven exists() calls). Name matching follows the filesystem's case rules
    # like the old glob/exists did: case-insensitive on Windows, exact on Linux.
    try:
        with os.scandir(current) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        names = []

    if _CASE_INSENSITIVE_FS:
        names_set = {n.lower() for n in names}
        has_exe = any(n.endswith(".exe") for n in names_set)
        has_bin = "bin" in names_set or "binaries" in names_set
        has_engine = "engine" in names_set
        has_data = "data" in names_set
        has_content = "content" in names_set
    else:
        names_set = set(names)
        has_exe = any(n.endswith(".exe") for n in names)
        has_bin = "bin" in names_set or "Binaries" in names_set
        has_engine = "engine" in names_set or "Engine" in names_set
        has_data = "data" in names_set or "Data" in names_set
        has_content = "Content" in names_set

    count = sum([has_exe, has_bin, has_engine, has_data, has_content])

    with _game_root_probe_cache_lock:
        _game_root_probe_cache[key] = count
        if len(_game_root_probe_cache) > _GAME_ROOT_PROBE_CACHE_MAX:
            # Remove oldest entries (simple FIFO - remove first half)
            keys_to_remove = list(_game_root_probe_cache.keys())[: _GAME_ROOT_PROBE_CACHE_MAX // 2]
            for k in keys_to_remove:
                del _game_root_probe_cache[k]
    return count


def process_single_dll_thread_safe(dll_path, launcher, progress_tracker):
    """Thread-safe version of process_single_dll"""
    try:
        result = process_single_dll(dll_path, launcher)
        progress_tracker.increment(f"{dll_path.name} from {launcher}")
        return result
    except Exception as e:
        logger.error(f"Error processing {dll_path}: {e}")
        return ProcessedDLLResult(success=False, dll_type=str(e))


async def process_single_dll_with_backup(dll_path, launcher, backup_path, progress_tracker):
    """Process a single DLL with pre-created backup (async version)"""
    try:
        # Get DLL type and other info
        dll_name = dll_path.name.lower()
        dll_type = DLL_TYPE_MAP.get(dll_name, "Unknown DLL type")

        logger.info(f"Processing {dll_type}: {dll_path}")

        # Check version and other logic
        game_name = extract_game_name(str(dll_path), launcher)
        if "warframe" in game_name.lower():
            return None

        # Check if whitelisted (using async/await properly)
        whitelisted = await is_whitelisted(str(dll_path))

        if whitelisted:
            logger.debug(f"Game {game_name} is in whitelist")
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        # Update DLL with pre-created backup
        if dll_name in config.LATEST_DLL_PATHS:
            latest_dll_path = config.LATEST_DLL_PATHS[dll_name]
            # Pass the backup path to update_dll
            from dlss_updater.updater import update_dll_with_backup

            # Run file I/O in a bounded I/O worker thread to avoid blocking
            result = await anyio.to_thread.run_sync(
                update_dll_with_backup,
                str(dll_path), latest_dll_path, backup_path,
                limiter=thread_io
            )

            progress_tracker.increment(f"{dll_path.name} from {launcher}")
            return result

        return ProcessedDLLResult(success=False, dll_type=dll_type)
    except Exception as e:
        logger.error(f"Error processing DLL {dll_path}: {e}")
        return ProcessedDLLResult(success=False, dll_type="Error")


# Locked-file retry policy for process_dlls_parallel(): same total patience as
# the old per-file loop (3 checks, 2s apart) but spent once per batch, async.
LOCKED_RETRY_ROUNDS = 2
LOCKED_RETRY_DELAY_S = 2.0


async def process_dlls_parallel(dll_tasks, max_workers=None, progress_callback=None, scope=None):
    """Process DLLs using anyio with progress tracking (maximum hardware utilization)

    Args:
        scope: Optional UpdateScope threaded down to process_single_dll for
            each task. None preserves the historical behaviour of reading
            saved Update Preferences.
    """
    # Bound concurrency with the shared io_heavy limiter by default; honour an
    # explicit max_workers override with a one-off CapacityLimiter.
    limiter = io_heavy if max_workers is None else anyio.CapacityLimiter(max_workers)

    results = {
        "updated_games": [],
        "skipped_games": [],
        "successful_backups": [],
        "errors": [],
    }

    # Create progress tracker
    total_dlls = len(dll_tasks)
    completed = 0
    completed_lock = anyio.Lock()

    async def update_progress():
        nonlocal completed
        async with completed_lock:
            completed += 1
            if progress_callback:
                # Call with (current, total, message) signature for async_updater compatibility
                progress_callback(completed, total_dlls, f"Processing DLL {completed}/{total_dlls}")
                logger.info(f"Progress: {completed}/{total_dlls}")
                # Yield control to event loop to allow UI updates to process
                await anyio.sleep(0)

    async def process_with_progress(dll_path, launcher):
        """Process single DLL and update progress"""
        try:
            result = await process_single_dll(dll_path, launcher, scope)
            await update_progress()
            return result, dll_path, launcher
        except Exception as e:
            logger.error(f"Error processing {dll_path}: {e}")
            await update_progress()
            return ProcessedDLLResult(success=False, dll_type=str(e)), dll_path, launcher

    # Process all DLLs concurrently with an anyio task group, bounded by `limiter`.
    # Results/errors are stored by index into pre-sized lists to preserve ordering.
    task_results = [None] * len(dll_tasks)
    task_errors = [None] * len(dll_tasks)

    async def process_with_limiter(index, dll_path, launcher):
        async with limiter:
            try:
                task_results[index] = await process_with_progress(dll_path, launcher)
            except Exception as e:
                task_errors[index] = e

    async with anyio.create_task_group() as tg:
        for index, (dll_path, launcher) in enumerate(dll_tasks):
            tg.start_soon(process_with_limiter, index, dll_path, launcher)

    # Deferred retry of locked targets. update_dll() fails fast on a file held
    # by another process instead of sleeping on its worker thread, so every
    # other DLL finishes first; the locked ones are retried here in rounds,
    # waiting with anyio.sleep() - no thread and no limiter slot held while
    # waiting, and all locked files share one wait instead of 6s each.
    # Progress was already counted on the first attempt, so retries skip it.
    async def retry_locked(index, dll_path, launcher):
        async with limiter:
            try:
                result = await process_single_dll(dll_path, launcher, scope)
            except Exception as e:
                logger.error(f"Error retrying {dll_path}: {e}")
                result = ProcessedDLLResult(success=False, dll_type=str(e))
            task_results[index] = (result, dll_path, launcher)

    for attempt in range(1, LOCKED_RETRY_ROUNDS + 1):
        locked = [
            index
            for index, entry in enumerate(task_results)
            if entry is not None and entry[0] is not None and getattr(entry[0], "locked", False)
        ]
        if not locked:
            break
        logger.info(
            f"{len(locked)} DLL(s) in use; retrying in {LOCKED_RETRY_DELAY_S:g}s "
            f"(round {attempt}/{LOCKED_RETRY_ROUNDS})"
        )
        await anyio.sleep(LOCKED_RETRY_DELAY_S)
        async with anyio.create_task_group() as tg:
            for index in locked:
                _, dll_path, launcher = task_results[index]
                tg.start_soon(retry_locked, index, dll_path, launcher)

    # Process results
    for index in range(len(dll_tasks)):
        if task_errors[index] is not None:
            logger.error(f"Task error: {task_errors[index]}")
            results["errors"].append(("Unknown", "Unknown", str(task_errors[index])))
            continue

        result, dll_path, launcher = task_results[index]
        if result:
            # result is now a ProcessedDLLResult object
            if result.success:
                results["updated_games"].append(
                    (str(dll_path), launcher, result.dll_type)
                )
                if result.backup_path:
                    results["successful_backups"].append(
                        (str(dll_path), result.backup_path)
                    )
            else:
                # skip_reason says WHY (file in use, file gone); fall back to
                # the DLL type label only when the updater had nothing better.
                reason = result.skip_reason or (
                    result.dll_type if isinstance(result.dll_type, str) else "Update failed"
                )
                results["skipped_games"].append(
                    (str(dll_path), launcher, reason, result.dll_type)
                )

    return results


def process_single_dll_with_progress(dll_path, launcher, progress_callback):
    """Process a single DLL and update progress"""
    try:
        result = process_single_dll(dll_path, launcher)
        progress_callback()  # Update progress after processing
        return result
    except Exception as e:
        logger.error(f"Error processing {dll_path}: {e}")
        progress_callback()  # Update progress even on error
        return ProcessedDLLResult(success=False, dll_type=str(e))


def aggregate_dll_tasks(all_dll_paths):
    """Flatten all DLLs into a single list with launcher info"""
    dll_tasks = []
    for launcher, dll_paths in all_dll_paths.items():
        for dll_path in dll_paths:
            try:
                dll_path = Path(dll_path) if isinstance(dll_path, str) else dll_path
                dll_tasks.append((dll_path, launcher))
            except Exception as e:
                logger.error(f"Error processing path {dll_path}: {e}")
    return dll_tasks


try:
    # Import directly from modules to avoid circular dependency through __init__.py
    from dlss_updater.updater import update_dll
    from dlss_updater.whitelist import is_whitelisted
    from dlss_updater.version import __version__
    from dlss_updater import config  # Import module, not variable
    from dlss_updater.constants import DLL_TYPE_MAP
    # Note: find_dlls import moved to function level to avoid circular dependency
except ImportError as e:
    logger.error(f"Error importing dlss_updater modules: {e}")
    logger.error("Current sys.path:")
    for path in sys.path:
        logger.error(path)
    logger.error("\nCurrent directory contents:")
    for item in os.listdir():
        logger.error(item)
    logger.error("\ndlss_updater directory contents:")
    try:
        for item in os.listdir("dlss_updater"):
            logger.error(item)
    except FileNotFoundError:
        logger.error("dlss_updater directory not found")
    sys.exit(1)


def find_file_in_directory(directory, filename):
    for root, _, files in os.walk(directory):
        if filename in files:
            return str(Path(root) / filename)
    return None


def check_update_completion():
    update_log_path = Path(sys.executable).parent / "update_log.txt"
    if update_log_path.exists():
        with open(update_log_path, "r") as f:
            logger.info(f"Update completed: {f.read()}")
        update_log_path.unlink()


def check_update_error():
    error_log_path = Path(sys.executable).parent / "update_error_log.txt"
    if error_log_path.exists():
        with open(error_log_path, "r") as f:
            logger.error(f"Update error occurred: {f.read()}")
        error_log_path.unlink()


def check_dependencies():
    # Skip check in frozen/bundled environments (PyInstaller, flet pack, etc.)
    # Dependencies are bundled with the executable
    if getattr(sys, 'frozen', False):
        return True

    try:
        from importlib.metadata import distributions

        required = {"pefile", "psutil"}
        installed = set()
        for dist in distributions():
            name = dist.metadata.get("Name")
            if name:
                installed.add(name.lower())
        missing = required - installed
        if missing:
            logger.info(f"Missing dependencies: {', '.join(missing)}")
            return False
        return True
    except ImportError:
        logger.error("Unable to check dependencies. Proceeding anyway.")
        return True


def run_as_admin():
    """
    Request elevated privileges with proper process management (Windows only).
    Uses ShellExecuteExW to get a process handle and wait for the elevated
    process to start before the original process exits.
    Linux does not support elevation - Flatpak sandboxing handles permissions.
    """
    if IS_WINDOWS:
        from ctypes import wintypes

        # SHELLEXECUTEINFO structure for ShellExecuteExW
        class SHELLEXECUTEINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", wintypes.ULONG),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIconOrMonitor", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        SEE_MASK_NOCLOSEPROCESS = 0x00000040
        SW_SHOWNORMAL = 1

        script = Path(sys.argv[0]).resolve()
        params = " ".join([str(script)] + sys.argv[1:])
        logger.info("Re-running script with admin privileges...")

        sei = SHELLEXECUTEINFO()
        sei.cbSize = ctypes.sizeof(sei)
        sei.fMask = SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = "runas"
        sei.lpFile = sys.executable
        sei.lpParameters = params
        sei.nShow = SW_SHOWNORMAL

        if ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
            # Wait briefly for elevated process to start (2 seconds max)
            if sei.hProcess:
                ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 2000)
                ctypes.windll.kernel32.CloseHandle(sei.hProcess)
            logger.info("Elevated process started successfully")
        else:
            logger.error("Failed to start elevated process")

    elif IS_LINUX:
        # Linux: No elevation support - Flatpak handles filesystem permissions
        logger.warning("Admin elevation not supported on Linux Flatpak")


def is_admin():
    """
    Check if running with elevated privileges (Windows only).
    On Windows: Checks IsUserAnAdmin().
    On Linux: Always returns False (elevation not supported with Flatpak).
    """
    if IS_WINDOWS:
        try:
            return ctypes.windll.shell32.IsUserAnAdmin()
        except Exception:
            return False
    # Linux: Always False - Flatpak sandboxing handles permissions
    return False


def find_game_root(dll_path: Path, launcher: str) -> Path:
    """
    Find the game root directory by walking upward from DLL location

    Handles cases where DLLs are in subdirectories:
    - Arc Raiders/bin/nvngx_dlss.dll → Arc Raiders/
    - Arc Raiders/engine/nvngx_dlss.dll → Arc Raiders/
    - Arc Raiders/plugins/nvngx_dlss.dll → Arc Raiders/

    Args:
        dll_path: Path to the DLL file
        launcher: Launcher name (Steam, Epic Games Launcher, etc.)

    Returns:
        Path to the game root directory
    """
    current = dll_path.parent

    # For Steam: Always use steamapps/common/<GameName>
    if launcher == "Steam":
        parts = current.parts
        try:
            if "common" in parts:
                common_idx = parts.index("common")
                if common_idx + 1 < len(parts):
                    # Return one level after "common" - the game root
                    game_root_parts = parts[:common_idx + 2]
                    return Path(*game_root_parts)
        except (ValueError, IndexError):
            pass

    # For Epic Games: Always use Epic Games/<GameName>
    if launcher == "Epic Games Launcher":
        parts = current.parts
        try:
            if "Epic Games" in parts:
                epic_idx = parts.index("Epic Games")
                if epic_idx + 1 < len(parts):
                    return Path(*parts[:epic_idx + 2])
        except (ValueError, IndexError):
            pass

    # For EA: Always use EA Games/<GameName>
    if launcher == "EA Launcher":
        parts = current.parts
        try:
            if "EA Games" in parts:
                ea_idx = parts.index("EA Games")
                if ea_idx + 1 < len(parts):
                    return Path(*parts[:ea_idx + 2])
        except (ValueError, IndexError):
            pass

    # For Ubisoft: Use games/<GameName>
    if launcher == "Ubisoft Launcher":
        parts = current.parts
        try:
            if "games" in parts:
                games_idx = parts.index("games")
                if games_idx + 1 < len(parts):
                    return Path(*parts[:games_idx + 2])
        except (ValueError, IndexError):
            pass

    # For GOG: Use GOG Galaxy/Games/<GameName> or GOG Galaxy/<GameName>
    if launcher == "GOG Launcher":
        parts = current.parts
        try:
            if "GOG Galaxy" in parts:
                gog_idx = parts.index("GOG Galaxy")
                if "Games" in parts:
                    games_idx = parts.index("Games")
                    if games_idx + 1 < len(parts):
                        return Path(*parts[:games_idx + 2])
                elif gog_idx + 1 < len(parts):
                    return Path(*parts[:gog_idx + 2])
        except (ValueError, IndexError):
            pass

    # For Battle.net: Use Battle.net/<GameName>
    if launcher == "Battle.net Launcher":
        parts = current.parts
        try:
            if "Battle.net" in parts:
                bnet_idx = parts.index("Battle.net")
                if bnet_idx + 1 < len(parts):
                    return Path(*parts[:bnet_idx + 2])
        except (ValueError, IndexError):
            pass

    # For other launchers: Walk up with stricter heuristics
    max_depth = 5  # Increased from 3 for better detection
    for _ in range(max_depth):
        # Count strong indicators (glob + exists probes are memoized per dir)
        # If we have 2+ indicators, this is likely the root
        if _game_root_indicator_count(current) >= 2:
            return current

        # Move up one level
        if current.parent == current:  # Reached filesystem root
            break
        current = current.parent

    # Fallback: return parent of dll_path (original behavior)
    return dll_path.parent


def get_dll_technology_group(dll_name):
    """
    Get the technology group (DLSS, Streamline, etc.) for a DLL filename

    Args:
        dll_name: DLL filename (lowercase)

    Returns:
        Technology group name or None if not found
    """
    from dlss_updater.constants import DLL_GROUPS

    for group_name, dll_list in DLL_GROUPS.items():
        if dll_name in [dll.lower() for dll in dll_list]:
            return group_name
    return None


def is_dll_update_enabled(dll_name, scope=None):
    """
    Check if updates are enabled for this DLL type

    Args:
        dll_name: DLL filename (lowercase)
        scope: Optional UpdateScope for this run. When None, the user's saved
            Update Preferences are read, which is the historical behaviour.

    Returns:
        True if updates are enabled, False otherwise
    """
    if scope is not None:
        from dlss_updater.update_scope import allows

        return allows(scope, dll_name)

    # Get the technology group for this DLL
    tech_group = get_dll_technology_group(dll_name)

    if tech_group is None:
        logger.warning(f"Unknown DLL type: {dll_name}, skipping")
        return False

    # Check if this technology is enabled in preferences
    is_enabled = config_manager.get_update_preference(tech_group)

    if not is_enabled:
        logger.info(f"Skipping {dll_name} - {tech_group} updates are disabled in preferences")
        return False

    # Pre-release components need a SECOND, explicit opt-in on top of their
    # technology toggle. Enabling "FSR" must not silently enrol the user in
    # replacing a component AMD itself ships as a preview (see PREVIEW_DLLS).
    from dlss_updater.constants import PREVIEW_DLL_PREFERENCE

    preview_pref = PREVIEW_DLL_PREFERENCE.get(dll_name)
    if preview_pref is not None and not config_manager.get_update_preference(preview_pref):
        logger.info(
            f"Skipping {dll_name} - pre-release component, and the "
            f"'{preview_pref}' opt-in is off (this is the recommended setting)"
        )
        return False

    return True


def extract_game_name(dll_path, launcher_name):
    parts = Path(dll_path).parts
    try:
        if "steamapps" in parts:
            return parts[parts.index("steamapps") + 2]
        elif "EA Games" in parts:
            return parts[parts.index("EA Games") + 1]
        elif "Ubisoft Game Launcher" in parts:
            return parts[parts.index("games") + 1]
        elif "Epic Games" in parts:
            epic_idx = parts.index("Epic Games")
            if epic_idx + 1 < len(parts):
                return parts[epic_idx + 1]
            return parts[-2]  # Fallback for non-standard paths
        elif "GOG Galaxy" in parts:
            gog_index = parts.index("GOG Galaxy")
            if "Games" in parts:
                # Pattern: D:\GOG Galaxy\Games\<GameName>\...
                return parts[parts.index("Games") + 1]
            else:
                # Pattern: D:\GOG Galaxy\<GameName>\...
                if gog_index + 1 < len(parts):
                    return parts[gog_index + 1]
        elif "Battle.net" in parts:
            return parts[parts.index("Battle.net") + 1]
        elif "Custom Folder" in launcher_name:
            # For custom folders, try to get parent directory name
            return parts[-2]
        else:
            # If we can't determine the game name, use the parent directory name
            return parts[-2]
    except (ValueError, IndexError) as e:
        logger.error(
            f"Error extracting game name for {dll_path} in {launcher_name}: {e}"
        )
        return "Unknown Game"


async def update_dlss_versions(dll_dict=None, settings=None, progress_callback=None, scope=None):
    """
    Update DLSS versions across all games (fully async version)

    Args:
        dll_dict: Pre-scanned dictionary of DLLs, or None to scan
        settings: Update settings
        progress_callback: Progress callback function
        scope: Optional UpdateScope for this run, threaded down to
            process_single_dll for each DLL. None preserves the historical
            behaviour of reading saved Update Preferences per DLL.

    Returns:
        Dict with updated_games, skipped_games, successful_backups, errors
    """
    logger.info(f"DLSS Updater version {__version__}")
    logger.info(f"LATEST_DLL_PATHS status: {len(config.LATEST_DLL_PATHS)} DLLs available")
    if len(config.LATEST_DLL_PATHS) == 0:
        logger.error("CRITICAL: LATEST_DLL_PATHS is empty! DLL cache may not be initialized.")
        logger.error("Please check for errors during 'Initializing DLL cache' at startup.")

    updated_games = []
    skipped_games = []
    successful_backups = []

    try:
        # Remove auto-update check - now handled manually through GUI
        logger.info("Starting DLL update process...")

        # If dll_dict not provided, scan for DLLs
        if dll_dict is None:
            logger.info("Starting DLL search...")
            try:
                # Lazy import to avoid circular dependency (scanner imports from utils)
                from dlss_updater.scanner import find_all_dlls
                # Use the async version of find_all_dlls
                all_dll_paths = await find_all_dlls()
                logger.info("DLL search completed.")
            except Exception as e:
                logger.error(f"Error finding DLLs: {e}")
                import traceback

                trace = traceback.format_exc()
                logger.error(trace)
                return {
                    "updated_games": [],
                    "skipped_games": [],
                    "successful_backups": [],
                    "errors": [{"message": str(e), "traceback": trace}]
                }
        else:
            # Use provided dll_dict
            logger.info("Using pre-scanned DLL dictionary...")
            all_dll_paths = dll_dict

        # Aggregate all DLL tasks
        dll_tasks = aggregate_dll_tasks(all_dll_paths)

        if dll_tasks:
            logger.info(f"\nFound {len(dll_tasks)} DLLs to process.")
            logger.info("Processing DLLs in parallel...")

            # Determine optimal concurrency - scale with hardware
            max_workers = min(len(dll_tasks), Concurrency.IO_HEAVY)
            logger.info(f"Using {max_workers} parallel workers (IO_HEAVY={Concurrency.IO_HEAVY})")

            # Process all DLLs in parallel with progress callback (now async)
            results = await process_dlls_parallel(dll_tasks, max_workers, progress_callback, scope)

            # Extract results
            updated_games = results["updated_games"]
            skipped_games = results["skipped_games"]
            successful_backups = results["successful_backups"]

            # Handle any errors that occurred
            for dll_path, launcher, error in results["errors"]:
                game_name = extract_game_name(dll_path, launcher)
                logger.error(f"Failed to process {game_name}: {error}")
                skipped_games.append((dll_path, launcher, f"Error: {error}", "Unknown"))

            # Display summary after processing
            if updated_games:
                logger.info("\nGames updated successfully:")
                for dll_path, launcher, dll_type in updated_games:
                    game_name = extract_game_name(dll_path, launcher)
                    logger.info(f" - {game_name} - {launcher} ({dll_type})")
            else:
                logger.info("\nNo games were updated.")

            if successful_backups:
                logger.info("\nSuccessful backups:")
                for dll_path, backup_path in successful_backups:
                    game_name = extract_game_name(dll_path, "Unknown")
                    dll_type = DLL_TYPE_MAP.get(
                        Path(dll_path).name.lower(), "Unknown DLL type"
                    )
                    logger.info(f" - {game_name}: {backup_path} ({dll_type})")
            else:
                logger.info("\nNo backups were created.")

            if skipped_games:
                logger.info("\nGames skipped:")
                for dll_path, launcher, reason, dll_type in skipped_games:
                    game_name = extract_game_name(dll_path, launcher)
                    logger.info(
                        f" - {game_name} - {launcher} ({dll_type}) (Reason: {reason})"
                    )
        else:
            logger.info("No DLLs were found or processed.")

        # Return dict format for async_updater compatibility
        return {
            "updated_games": updated_games,
            "skipped_games": skipped_games,
            "successful_backups": successful_backups,
            "errors": []  # Errors are already merged into skipped_games
        }

    except Exception as e:
        import traceback

        trace = traceback.format_exc()
        logger.error(f"Critical error in update process: {e}")
        logger.error(f"Traceback:\n{trace}")
        # Return dict format for consistency
        return {
            "updated_games": [],
            "skipped_games": [],
            "successful_backups": [],
            "errors": [{"message": str(e), "traceback": trace}]
        }


async def process_single_dll(dll_path, launcher, scope=None):
    """Process a single DLL file (async version)

    Args:
        dll_path: Path to the DLL to process
        launcher: Launcher name the DLL was found under
        scope: Optional UpdateScope for this run. When None, the user's saved
            Update Preferences are read, which is the historical behaviour.
    """
    try:
        # Get the lowercase filename for consistency
        dll_name = dll_path.name.lower()

        # Check if updates are enabled for this DLL type
        if not is_dll_update_enabled(dll_name, scope):
            dll_type = DLL_TYPE_MAP.get(dll_name, "Unknown DLL type")
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        # Directly check for known DLL types to avoid case sensitivity issues
        if "nvngx_dlss.dll" == dll_name:
            dll_type = "DLSS DLL"
        elif "nvngx_dlssg.dll" == dll_name:
            dll_type = "DLSS Frame Generation DLL"
        elif "nvngx_dlssd.dll" == dll_name:
            dll_type = "DLSS Ray Reconstruction DLL"
        elif "nvngx_dlssnr.dll" == dll_name:
            dll_type = "DLSS Neural Rendering DLL"
        elif "libxess.dll" == dll_name:
            dll_type = "XeSS DLL"
        elif "libxess_dx11.dll" == dll_name:
            dll_type = "XeSS DX11 DLL"
        elif "dstorage.dll" == dll_name:
            dll_type = "DirectStorage DLL"
        elif "dstoragecore.dll" == dll_name:
            dll_type = "DirectStorage Core DLL"
        # Add Streamline SDK DLL type detection
        elif "sl.common.dll" == dll_name:
            dll_type = "Streamline Shared Library DLL"
        elif "sl.dlss.dll" == dll_name:
            dll_type = "Streamline DLSS Super Resolution DLL"
        elif "sl.dlss_g.dll" == dll_name:
            dll_type = "Streamline DLSS Frame Generation DLL"
        elif "sl.interposer.dll" == dll_name:
            dll_type = "Streamline Graphics API Interception DLL"
        elif "sl.pcl.dll" == dll_name:
            dll_type = "Streamline Parameter/Platform Configuration DLL"
        elif "sl.reflex.dll" == dll_name:
            dll_type = "Streamline Reflex Low-Latency DLL"
        elif "amd_fidelityfx_vk.dll" == dll_name:
            dll_type = "AMD FidelityFX Super Resolution (FSR) Vulkan DLL"
        elif "amd_fidelityfx_dx12.dll" == dll_name:
            dll_type = "AMD FidelityFX Super Resolution (FSR) DirectX 12 DLL"
        else:
            dll_type = "Unknown DLL type"

        logger.info(f" - {dll_type}: {dll_path}")

        game_name = extract_game_name(str(dll_path), launcher)
        if "warframe" in game_name.lower():
            return None

        # Check if whitelisted (now using async/await properly)
        whitelisted = await is_whitelisted(str(dll_path))

        if whitelisted:
            logger.debug(
                f"Game {game_name} is in whitelist, checking if it's on skip list..."
            )
            return ProcessedDLLResult(success=False, dll_type=dll_type)

        if dll_name in config.LATEST_DLL_PATHS:
            latest_dll_path = config.LATEST_DLL_PATHS[dll_name]
            logger.debug(f"Found {dll_name} in LATEST_DLL_PATHS, latest_dll_path: {latest_dll_path}")
            # Run file I/O in a bounded I/O worker thread to avoid blocking
            return await anyio.to_thread.run_sync(update_dll, str(dll_path), latest_dll_path, limiter=thread_io)

        logger.debug(f"DLL {dll_name} not in LATEST_DLL_PATHS (available: {list(config.LATEST_DLL_PATHS.keys())[:5]}...)")
        return ProcessedDLLResult(success=False, dll_type=dll_type)
    except Exception as e:
        logger.error(f"Error processing DLL {dll_path}: {e}")
        return ProcessedDLLResult(success=False, dll_type="Error")


def display_update_summary(updated_games, skipped_games, successful_backups):
    """Display a summary of the update process"""
    logger.info("\nSummary:")
    if not (updated_games or skipped_games or successful_backups):
        logger.info("No DLLs were found or processed.")
        return

    if updated_games:
        logger.info("\nGames updated successfully:")
        for dll_path, launcher, dll_type in updated_games:
            game_name = extract_game_name(dll_path, launcher)
            logger.info(f" - {game_name} - {launcher} ({dll_type})")
    else:
        logger.info("\nNo games were updated.")

    if successful_backups:
        logger.info("\nSuccessful backups:")
        for dll_path, backup_path in successful_backups:
            game_name = extract_game_name(dll_path, "Unknown")
            dll_type = DLL_TYPE_MAP.get(Path(dll_path).name.lower(), "Unknown DLL type")
            logger.info(f" - {game_name}: {backup_path} ({dll_type})")
    else:
        logger.info("\nNo backups were created.")

    if skipped_games:
        logger.info("\nGames skipped:")
        for dll_path, launcher, reason, dll_type in skipped_games:
            game_name = extract_game_name(dll_path, launcher)
            logger.info(f" - {game_name} - {launcher} ({dll_type}) (Reason: {reason})")
