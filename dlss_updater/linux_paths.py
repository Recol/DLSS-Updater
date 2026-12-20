"""
Linux Path Detection Module
Handles Steam, Proton, and Wine path detection on Linux for game DLL scanning.
Also provides Flatpak sandbox detection for permission handling.
"""

import logging
import os
from pathlib import Path
from typing import Any

import anyio

from dlss_updater.concurrency_limiters import thread_io

logger = logging.getLogger("DLSSUpdater")


def is_flatpak() -> bool:
    """
    Check if the application is running inside a Flatpak sandbox.

    Flatpak creates /.flatpak-info file inside the sandbox container.
    This is the standard way to detect Flatpak runtime.

    Returns:
        True if running in Flatpak sandbox, False otherwise.
    """
    return os.path.exists("/.flatpak-info")


# App ID used by the Flathub distribution. The direct-download bundle from
# GitHub releases keeps the historical dashed ID (io.github.recol.dlss-updater);
# Flathub requires the underscore form that maps to the GitHub repo.
FLATHUB_APP_ID = "io.github.recol.dlss_updater"


def is_flathub() -> bool:
    """
    Check if this is the Flathub-distributed build (as opposed to the
    .flatpak bundle attached to GitHub releases).

    Flatpak exports the sandbox's app ID in FLATPAK_ID; the two distribution
    channels use different IDs, so this distinguishes them at runtime.
    """
    return os.environ.get("FLATPAK_ID") == FLATHUB_APP_ID


def get_flatpak_override_command(path: str | Path) -> str:
    """
    Generate the flatpak override command for granting filesystem access.

    Args:
        path: The filesystem path to grant access to.

    Returns:
        The flatpak override command string that users can run.
    """
    app_id = os.environ.get("FLATPAK_ID", "io.github.recol.dlss-updater")
    return f"flatpak override --user --filesystem={path} {app_id}"

# System-level path prefixes that typically require root access
SYSTEM_PATH_PREFIXES = ('/usr/', '/opt/', '/lib/', '/var/')

# Common Linux Steam installation paths
STEAM_PATHS = [
    Path.home() / ".steam" / "steam",
    Path.home() / ".steam" / "debian-installation",
    Path.home() / ".local" / "share" / "Steam",
    Path("/usr/share/steam"),
    # Flatpak Steam
    Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
]

# Common Wine prefix locations
WINE_PREFIX_PATHS = [
    Path.home() / ".wine",
    Path.home() / ".local" / "share" / "wine",
]

# Lutris game locations
LUTRIS_PATHS = [
    Path.home() / "Games",
    Path.home() / ".local" / "share" / "lutris" / "runners" / "wine",
]


def is_system_path(path: Path) -> bool:
    """
    Check if a path is a system-level installation (requires root).

    System paths include:
    - /usr/share/* - System-wide packages
    - /opt/* - Optional software packages
    - /lib/* - System libraries
    - /var/* - Variable data

    Args:
        path: Path to check

    Returns:
        True if this is a system-level path
    """
    path_str = str(path)
    return any(path_str.startswith(prefix) for prefix in SYSTEM_PATH_PREFIXES)


def can_write_path(path: Path) -> bool:
    """
    Check if current user has write permission to a path.

    Args:
        path: Path to check

    Returns:
        True if writable, False otherwise
    """
    try:
        if path.is_dir():
            return os.access(path, os.W_OK)
        elif path.exists():
            return os.access(path.parent, os.W_OK)
        else:
            # Check parent for non-existent paths
            parent = path.parent
            while not parent.exists() and parent != parent.parent:
                parent = parent.parent
            return os.access(parent, os.W_OK) if parent.exists() else False
    except (OSError, PermissionError):
        return False


async def can_write_path_async(path: Path) -> bool:
    """Async version of can_write_path."""
    return await anyio.to_thread.run_sync(can_write_path, path, limiter=thread_io)


async def filter_accessible_paths(
    paths: list[Path],
    collect_skipped: bool = True
) -> tuple[list[Path], list[dict[str, str]]]:
    """
    Filter paths to only those accessible by current user.

    Args:
        paths: List of paths to check
        collect_skipped: Whether to collect info about skipped paths

    Returns:
        Tuple of (accessible_paths, skipped_info)
        skipped_info contains dicts with 'path', 'reason' keys
    """
    # One worker-thread hop for the whole list (was one awaited hop per path).
    return await anyio.to_thread.run_sync(
        _filter_accessible_paths_sync, list(paths), collect_skipped, limiter=thread_io
    )


def _filter_accessible_paths_sync(
    paths: list[Path],
    collect_skipped: bool = True
) -> tuple[list[Path], list[dict[str, str]]]:
    """Synchronous core of :func:`filter_accessible_paths`."""
    accessible: list[Path] = []
    skipped: list[dict[str, str]] = []

    for path in paths:
        if can_write_path(path):
            accessible.append(path)
        elif collect_skipped:
            is_sys = is_system_path(path)
            reason = "System path (requires root)" if is_sys else "Permission denied"
            skipped.append({
                'path': str(path),
                'reason': reason
            })
            logger.debug(f"Skipping inaccessible path: {path} ({reason})")

    return accessible, skipped


def get_linux_steam_path_sync() -> Path | None:
    """
    Detect native Steam installation on Linux (synchronous version).

    Returns:
        Path to Steam installation or None if not found.
    """
    for steam_path in STEAM_PATHS:
        if steam_path.exists() and steam_path.is_dir():
            logger.debug(f"Found Steam at: {steam_path}")
            return steam_path
    return None


async def get_linux_steam_path() -> Path | None:
    """
    Detect native Steam installation on Linux.

    Returns:
        Path to Steam installation or None if not found.
    """
    return await anyio.to_thread.run_sync(get_linux_steam_path_sync, limiter=thread_io)


async def get_linux_steam_libraries(steam_path: Path) -> list[Path]:
    """
    Get all Steam library folders on Linux.
    Parses libraryfolders.vdf (same format as Windows).

    Args:
        steam_path: Path to Steam installation.

    Returns:
        List of paths to steamapps/common directories.
    """
    libraries = await anyio.to_thread.run_sync(
        _linux_steam_libraries_sync, steam_path, limiter=thread_io
    )
    logger.info(f"Found {len(libraries)} Steam libraries on Linux")
    return libraries


def _linux_steam_libraries_sync(steam_path: Path) -> list[Path]:
    """Synchronous core of :func:`get_linux_steam_libraries`."""
    library_file = steam_path / "steamapps" / "libraryfolders.vdf"

    def _parse_libraries() -> list[Path]:
        result = []
        if not library_file.exists():
            return result

        try:
            with library_file.open("r", encoding="utf-8") as f:
                content = f.read()
                # Parse VDF format - look for "path" entries
                for line in content.split("\n"):
                    line = line.strip()
                    if '"path"' in line:
                        # Extract path value from: "path"		"C:\\SteamLibrary"
                        parts = line.split('"')
                        if len(parts) >= 4:
                            path = parts[3]
                            # Handle both Windows and Linux paths
                            path = path.replace("\\\\", "/").replace("\\", "/")
                            common_path = Path(path) / "steamapps" / "common"
                            if common_path.exists():
                                result.append(common_path)
        except Exception as e:
            logger.warning(f"Error parsing libraryfolders.vdf: {e}")

        return result

    libraries = _parse_libraries()

    # Always include default library
    default_lib = steam_path / "steamapps" / "common"
    if default_lib.exists() and default_lib not in libraries:
        libraries.insert(0, default_lib)
    return libraries


async def get_proton_prefixes(steam_path: Path) -> list[Path]:
    """
    Find all Proton prefix directories (Windows compatibility layers).

    Proton prefixes are stored at:
    ~/.steam/steam/steamapps/compatdata/<appid>/pfx/

    Each prefix contains a full Windows-like directory structure with DLLs.

    Args:
        steam_path: Path to Steam installation.

    Returns:
        List of paths to Proton prefix drive_c directories.
    """
    prefixes = await anyio.to_thread.run_sync(
        _proton_prefixes_sync, steam_path, limiter=thread_io
    )
    logger.info(f"Found {len(prefixes)} Proton prefixes")
    return prefixes


def _proton_prefixes_sync(steam_path: Path) -> list[Path]:
    """Synchronous core of :func:`get_proton_prefixes`."""
    compatdata_base = steam_path / "steamapps" / "compatdata"

    if not compatdata_base.exists():
        return []

    def _find_prefixes() -> list[Path]:
        result = []
        try:
            for app_dir in compatdata_base.iterdir():
                if app_dir.is_dir():
                    pfx_path = app_dir / "pfx"
                    if pfx_path.exists():
                        # Proton prefix has drive_c with Windows structure
                        drive_c = pfx_path / "drive_c"
                        if drive_c.exists():
                            result.append(drive_c)
        except PermissionError as e:
            logger.warning(f"Permission denied accessing {compatdata_base}: {e}")
        except Exception as e:
            logger.warning(f"Error scanning Proton prefixes: {e}")
        return result

    return _find_prefixes()


async def get_wine_prefixes() -> list[Path]:
    """
    Find Wine prefixes for non-Steam Windows launchers (Lutris, etc.).

    Wine prefixes typically at:
    - ~/.wine/drive_c/
    - Custom locations from Lutris/PlayOnLinux

    Returns:
        List of paths to Wine prefix drive_c directories.
    """
    prefixes = await anyio.to_thread.run_sync(_wine_prefixes_sync, limiter=thread_io)
    logger.info(f"Found {len(prefixes)} Wine prefixes")
    return prefixes


def _wine_prefixes_sync() -> list[Path]:
    """Synchronous core of :func:`get_wine_prefixes`."""

    def _find_wine_prefixes() -> list[Path]:
        result = []

        # Standard Wine prefixes
        for wine_base in WINE_PREFIX_PATHS:
            drive_c = wine_base / "drive_c"
            if drive_c.exists():
                result.append(drive_c)
                logger.debug(f"Found Wine prefix: {drive_c}")

        # Lutris prefixes (games installed via Lutris)
        for lutris_path in LUTRIS_PATHS:
            if lutris_path.exists():
                try:
                    for game_dir in lutris_path.iterdir():
                        if game_dir.is_dir():
                            # Lutris often stores prefixes in game folders
                            drive_c = game_dir / "drive_c"
                            if drive_c.exists():
                                result.append(drive_c)
                                logger.debug(f"Found Lutris prefix: {drive_c}")
                            # Also check for prefix subdirectory
                            prefix_drive_c = game_dir / "prefix" / "drive_c"
                            if prefix_drive_c.exists():
                                result.append(prefix_drive_c)
                                logger.debug(f"Found Lutris prefix: {prefix_drive_c}")
                except PermissionError:
                    continue
                except Exception as e:
                    logger.warning(f"Error scanning Lutris path {lutris_path}: {e}")

        return result

    return _find_wine_prefixes()


async def scan_proton_games(prefix: Path) -> list[Path]:
    """
    Scan a Proton/Wine prefix for game directories containing DLLs.

    Typical game locations in Wine prefix:
    - drive_c/Program Files/
    - drive_c/Program Files (x86)/
    - drive_c/Games/
    - drive_c/GOG Games/

    Args:
        prefix: Path to Wine/Proton drive_c directory.

    Returns:
        List of game directory paths.
    """
    return await anyio.to_thread.run_sync(_prefix_games_sync, prefix, limiter=thread_io)


def _prefix_games_sync(prefix: Path) -> list[Path]:
    """Synchronous core of :func:`scan_proton_games`."""

    def _find_games() -> list[Path]:
        result = []
        search_dirs = [
            prefix / "Program Files",
            prefix / "Program Files (x86)",
            prefix / "Games",
            prefix / "GOG Games",
            prefix / "users" / "steamuser" / "Desktop",  # Some games install here
        ]

        for search_dir in search_dirs:
            if search_dir.exists():
                try:
                    for item in search_dir.iterdir():
                        if item.is_dir():
                            result.append(item)
                except PermissionError:
                    continue
                except Exception as e:
                    logger.warning(f"Error scanning {search_dir}: {e}")

        return result

    return _find_games()


async def get_all_linux_game_paths() -> dict[str, Any]:
    """
    Get all game paths on Linux for scanning.

    Returns:
        Dict with:
        - 'steam_native': Native Steam library paths (steamapps/common)
        - 'proton': Proton prefix game directories
        - 'wine': Wine prefix game directories
        - 'skipped_paths': List of paths skipped due to permissions
    """
    result: dict[str, Any] = {
        'steam_native': [],
        'proton': [],
        'wine': [],
        'skipped_paths': [],
    }

    all_skipped: list[dict[str, str]] = []

    # Native Steam
    steam_path = await get_linux_steam_path()
    if steam_path:
        steam_libs = await get_linux_steam_libraries(steam_path)
        # Filter Steam libraries for accessibility
        result['steam_native'], steam_skipped = await filter_accessible_paths(steam_libs)
        all_skipped.extend(steam_skipped)

        # Proton games within Steam — scan every prefix in PARALLEL.
        # scan_proton_games already offloads its synchronous directory walk to a
        # worker thread via anyio.to_thread.run_sync(..., limiter=thread_io); we
        # fan the per-prefix calls out across an anyio task group so multiple
        # prefixes are walked concurrently instead of one-at-a-time. Results are
        # stored index-keyed to keep the aggregated order deterministic.
        proton_prefixes = await get_proton_prefixes(steam_path)
        proton_results: list[list[Path] | None] = [None] * len(proton_prefixes)

        async def _scan_proton_prefix(i: int, prefix: Path) -> None:
            try:
                proton_results[i] = await scan_proton_games(prefix)
            except Exception as e:
                logger.warning(f"Error scanning Proton prefix {prefix}: {e}")

        async with anyio.create_task_group() as tg:
            for i, prefix in enumerate(proton_prefixes):
                tg.start_soon(_scan_proton_prefix, i, prefix)

        proton_games: list[Path] = []
        for games in proton_results:
            if games:
                proton_games.extend(games)
        # Filter Proton games for accessibility
        result['proton'], proton_skipped = await filter_accessible_paths(proton_games)
        all_skipped.extend(proton_skipped)

    # Non-Steam Wine games — same parallel fan-out across Wine prefixes.
    wine_prefixes = await get_wine_prefixes()
    wine_results: list[list[Path] | None] = [None] * len(wine_prefixes)

    async def _scan_wine_prefix(i: int, prefix: Path) -> None:
        try:
            wine_results[i] = await scan_proton_games(prefix)
        except Exception as e:
            logger.warning(f"Error scanning Wine prefix {prefix}: {e}")

    async with anyio.create_task_group() as tg:
        for i, prefix in enumerate(wine_prefixes):
            tg.start_soon(_scan_wine_prefix, i, prefix)

    wine_games: list[Path] = []
    for games in wine_results:
        if games:
            wine_games.extend(games)
    # Filter Wine games for accessibility
    result['wine'], wine_skipped = await filter_accessible_paths(wine_games)
    all_skipped.extend(wine_skipped)

    result['skipped_paths'] = all_skipped

    total = len(result['steam_native']) + len(result['proton']) + len(result['wine'])
    logger.info(f"Found {total} total Linux game paths "
                f"({len(result['steam_native'])} Steam, "
                f"{len(result['proton'])} Proton, "
                f"{len(result['wine'])} Wine)")

    if all_skipped:
        logger.warning(f"Skipped {len(all_skipped)} inaccessible paths (use flatpak override to grant access)")

    return result


def collect_linux_skipped_paths_sync() -> list[dict[str, str]]:
    """The ``skipped_paths`` list of :func:`get_all_linux_game_paths`, alone.

    Same paths, same order, same reasons - but computed in ONE synchronous pass
    (run it on a single worker thread) without building the accessible-path
    lists nobody reads. The scanner only ever wanted this list, and used to get
    it by re-running the whole async discovery after the scan, with a thread
    hop per Proton prefix and per path.
    """
    skipped: list[dict[str, str]] = []

    steam_path = get_linux_steam_path_sync()
    if steam_path:
        skipped.extend(_filter_accessible_paths_sync(_linux_steam_libraries_sync(steam_path))[1])

        proton_games: list[Path] = []
        for prefix in _proton_prefixes_sync(steam_path):
            try:
                proton_games.extend(_prefix_games_sync(prefix))
            except Exception as e:
                logger.warning(f"Error scanning Proton prefix {prefix}: {e}")
        skipped.extend(_filter_accessible_paths_sync(proton_games)[1])

    wine_games: list[Path] = []
    for prefix in _wine_prefixes_sync():
        try:
            wine_games.extend(_prefix_games_sync(prefix))
        except Exception as e:
            logger.warning(f"Error scanning Wine prefix {prefix}: {e}")
    skipped.extend(_filter_accessible_paths_sync(wine_games)[1])

    if skipped:
        logger.warning(f"Skipped {len(skipped)} inaccessible paths (use flatpak override to grant access)")
    return skipped


async def collect_linux_skipped_paths() -> list[dict[str, str]]:
    """Async wrapper: :func:`collect_linux_skipped_paths_sync` on one worker."""
    return await anyio.to_thread.run_sync(collect_linux_skipped_paths_sync, limiter=thread_io)
