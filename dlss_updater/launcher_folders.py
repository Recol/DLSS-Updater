"""
Which folders each launcher scans, and where they came from.

Steam keeps its own list of library folders (``libraryfolders.vdf``), so for
Steam that list is read live on every call and is never copied into the config.
``config.launcher_paths`` only holds folders the user added on top of it, and
``config.excluded_steam_libraries`` the libraries they switched off. Every other
launcher has user-added folders only.

Games in a switched-off library or a removed folder keep their database rows, so
their backups stay restorable; ``hidden_game_filter()`` is what hides them.

Everything here does filesystem (and on Windows registry) probes: call it on a
worker thread.
"""

import os
from collections.abc import Callable, Iterable
from enum import StrEnum
from pathlib import Path

import msgspec

from dlss_updater.config import LauncherPathName, config_manager
from dlss_updater.logger import setup_logger
from dlss_updater.vdf_parser import VDFParser

logger = setup_logger()

# Launcher names used in scan results and in the ``games.launcher`` column.
LAUNCHER_DB_NAMES = {
    LauncherPathName.STEAM: "Steam",
    LauncherPathName.EA: "EA Launcher",
    LauncherPathName.UBISOFT: "Ubisoft Launcher",
    LauncherPathName.EPIC: "Epic Games Launcher",
    LauncherPathName.GOG: "GOG Launcher",
    LauncherPathName.BATTLENET: "Battle.net Launcher",
    LauncherPathName.XBOX: "Xbox Launcher",
    LauncherPathName.CUSTOM1: "Custom Folder 1",
    LauncherPathName.CUSTOM2: "Custom Folder 2",
    LauncherPathName.CUSTOM3: "Custom Folder 3",
    LauncherPathName.CUSTOM4: "Custom Folder 4",
}


class LauncherFolder(msgspec.Struct, frozen=True):
    """One folder a launcher scans (or would scan, if switched off)."""

    path: str
    found_by_steam: bool = False
    available: bool = True
    excluded: bool = False

    @property
    def games_root(self) -> str:
        """Directory the folder's games live under."""
        return str(Path(self.path) / "steamapps") if self.found_by_steam else self.path


class AddFolderResult(StrEnum):
    ADDED = "added"
    DUPLICATE = "duplicate"
    # Steam already lists this library, so there is nothing to add.
    ALREADY_IN_STEAM = "already_in_steam"
    # It is a library the user had switched off; adding it switches it back on.
    SWITCHED_ON = "switched_on"


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(path))


def _identities(path: str | Path) -> set[str]:
    """The path as written, and with symlinks resolved.

    On Linux ``~/.steam/steam`` is commonly a symlink to
    ``~/.local/share/Steam``; both spellings name one library (#240).
    """
    try:
        return {_norm(path), _norm(os.path.realpath(path))}
    except OSError:
        return {_norm(path)}


def _is_under(path: str, root: str) -> bool:
    """Whether normalised ``path`` is ``root`` or inside it."""
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def steam_library_root(path: str | Path) -> Path:
    """``X/steamapps/common`` or ``X/steamapps`` -> ``X``; anything else unchanged."""
    path = Path(path)
    if path.name.lower() == "common" and path.parent.name.lower() == "steamapps":
        return path.parent.parent
    if path.name.lower() == "steamapps":
        return path.parent
    return path


def count_games_in_folder(folder: LauncherFolder, game_paths: Iterable[str]) -> int:
    root = _norm(folder.games_root)
    return sum(1 for path in game_paths if _is_under(_norm(path), root))


# ---------------------------------------------------------------------------
# Steam
# ---------------------------------------------------------------------------

def _default_steam_root() -> Path | None:
    """The Steam install found by the registry (Windows) or known paths (Linux)."""
    from dlss_updater.platform_utils import IS_WINDOWS

    if IS_WINDOWS:
        from dlss_updater.scanner import auto_detect_launcher_path

        detected = auto_detect_launcher_path(LauncherPathName.STEAM)
        root = steam_library_root(detected) if detected else None
    else:
        from dlss_updater.linux_paths import get_linux_steam_path_sync

        root = get_linux_steam_path_sync()
    return root if root is not None and root.is_dir() else None


def steam_install_roots() -> list[Path]:
    """Every Steam install, the detected one first.

    A user-added folder counts as an install when it holds Steam's library list,
    which covers portable copies the registry doesn't know about. The order the
    user added folders in never matters.
    """
    roots: list[Path] = []
    seen: set[str] = set()

    def add(root: Path) -> None:
        ids = _identities(root)
        if seen.isdisjoint(ids):
            roots.append(root)
        seen.update(ids)

    default = _default_steam_root()
    if default is not None:
        add(default)
    for path in config_manager.get_launcher_paths(LauncherPathName.STEAM):
        root = steam_library_root(path)
        if (root / "steamapps" / "libraryfolders.vdf").is_file():
            add(root)
    return roots


def steam_libraries() -> list[Path]:
    """Every library folder Steam knows about, available or not."""
    libraries: list[Path] = []
    seen: set[str] = set()
    for root in steam_install_roots():
        listed = VDFParser.library_roots_sync(root / "steamapps" / "libraryfolders.vdf")
        if (root / "steamapps").is_dir():
            listed.append(root)  # older files don't list the install itself
        for library in listed:
            ids = _identities(library)
            if seen.isdisjoint(ids):
                libraries.append(library)
            seen.update(ids)
    return libraries


def _library_containing(path: str, libraries: list[Path]) -> Path | None:
    """The library ``path`` names, or whose games folder it is inside."""
    root_ids = _identities(steam_library_root(path))
    path_ids = _identities(path)
    for library in libraries:
        if not root_ids.isdisjoint(_identities(library)):
            return library
        common_ids = _identities(library / "steamapps" / "common")
        if any(_is_under(p, c) for p in path_ids for c in common_ids):
            return library
    return None


def _excluded_ids() -> set[str]:
    ids: set[str] = set()
    for path in config_manager.get_excluded_steam_libraries():
        ids |= _identities(path)
    return ids


def steam_exclusion_filter() -> Callable[[str], bool] | None:
    """Predicate for "inside a switched-off Steam library", or None if none are off.

    The probes happen once, here; the returned predicate only compares strings.
    """
    roots = tuple(
        root + os.sep
        for path in config_manager.get_excluded_steam_libraries()
        for root in _identities(Path(path) / "steamapps")
    )
    if not roots:
        return None
    return lambda path: (_norm(path) + os.sep).startswith(roots)


# ---------------------------------------------------------------------------
# All launchers
# ---------------------------------------------------------------------------

def hidden_game_filter() -> Callable[[str, str], bool] | None:
    """Predicate ``(launcher name, path)`` for games not to list or update.

    Covers switched-off Steam libraries and removed folders; None if there are
    neither. A folder that is still configured (or listed by Steam) always wins,
    so re-adding a folder, or a parent of it, brings its games back. As with
    ``steam_exclusion_filter()``, the probes happen once, here.
    """
    excluded = steam_exclusion_filter()
    removed: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for launcher, name in LAUNCHER_DB_NAMES.items():
        gone = config_manager.get_removed_folders(launcher)
        if not gone:
            continue
        kept: list[str | Path] = list(config_manager.get_launcher_paths(launcher))
        if launcher == LauncherPathName.STEAM:
            kept.extend(library / "steamapps" for library in steam_libraries())
        removed[name] = (_prefixes(gone), _prefixes(kept))
    if excluded is None and not removed:
        return None

    def is_hidden(launcher: str, path: str) -> bool:
        if excluded is not None and launcher == "Steam" and excluded(path):
            return True
        if launcher not in removed:
            return False
        gone, kept = removed[launcher]
        prefix = _norm(path) + os.sep
        return _overlaps(prefix, gone) and not _overlaps(prefix, kept)

    return is_hidden


def _prefixes(paths: Iterable[str | Path]) -> tuple[str, ...]:
    return tuple(i.rstrip(os.sep) + os.sep for path in paths for i in _identities(path))


def _overlaps(prefix: str, roots: tuple[str, ...]) -> bool:
    """Inside one of ``roots``, or containing one (a folder added inside a game)."""
    return prefix.startswith(roots) or any(root.startswith(prefix) for root in roots)


def remove_launcher_folders(launcher: LauncherPathName, paths: list[str] | None = None) -> None:
    """Remove user-added folders (all of them by default) and hide their games."""
    if paths is None:
        paths = config_manager.get_launcher_paths(launcher)
    ids = {i for path in paths for i in _identities(path)}

    def others(existing: list[str]) -> list[str]:
        return [p for p in existing if ids.isdisjoint(_identities(p))]

    with config_manager.deferred_save():
        config_manager.set_launcher_paths(
            launcher, others(config_manager.get_launcher_paths(launcher))
        )
        config_manager.set_removed_folders(
            launcher, others(config_manager.get_removed_folders(launcher)) + list(paths)
        )


def get_launcher_folders(launcher: LauncherPathName) -> list[LauncherFolder]:
    """Every folder for ``launcher``: Steam's own libraries, then user-added ones."""
    configured = config_manager.get_launcher_paths(launcher)
    if launcher != LauncherPathName.STEAM:
        return [LauncherFolder(path=p, available=Path(p).is_dir()) for p in configured]

    excluded = _excluded_ids()
    libraries = steam_libraries()
    folders = [
        LauncherFolder(
            path=str(library),
            found_by_steam=True,
            available=(library / "steamapps").is_dir(),
            excluded=not excluded.isdisjoint(_identities(library)),
        )
        for library in libraries
    ]
    folders.extend(
        LauncherFolder(
            path=path,
            available=Path(path).is_dir(),
            excluded=not excluded.isdisjoint(_identities(steam_library_root(path))),
        )
        for path in configured
        if _library_containing(path, libraries) is None
    )
    return folders


def add_launcher_folder(launcher: LauncherPathName, path: str) -> AddFolderResult:
    """Add a user-picked folder, unless Steam's own list already covers it."""
    if launcher == LauncherPathName.STEAM:
        library = _library_containing(path, steam_libraries())
        target = library or steam_library_root(path)
        if not _excluded_ids().isdisjoint(_identities(target)):
            set_steam_library_excluded(str(target), False)
            if library is not None:
                return AddFolderResult.SWITCHED_ON
        elif library is not None:
            return AddFolderResult.ALREADY_IN_STEAM
    if config_manager.add_launcher_path(launcher, path):
        return AddFolderResult.ADDED
    return AddFolderResult.DUPLICATE


def set_steam_library_excluded(path: str, excluded: bool) -> None:
    """Switch a Steam library off (or back on)."""
    ids = _identities(path)
    kept = [
        existing
        for existing in config_manager.get_excluded_steam_libraries()
        if ids.isdisjoint(_identities(existing))
    ]
    if excluded:
        kept.append(path)
    config_manager.set_excluded_steam_libraries(kept)
