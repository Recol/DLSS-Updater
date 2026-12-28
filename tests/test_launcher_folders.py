"""Steam library discovery, switching libraries off, and unlimited folders (#370)."""

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import anyio
import flet as ft
import pytest

from dlss_updater import config as config_mod
from dlss_updater import launcher_folders as lf
from dlss_updater import scanner
from dlss_updater.config import AppConfig, LauncherPathName
from dlss_updater.database import DatabaseManager, db_manager
from dlss_updater.launcher_folders import AddFolderResult, LauncherFolder
from dlss_updater.models import GameCardData
from dlss_updater.ui_flet.components.launcher_card import (
    LauncherCard,
    display_folder_path,
    summarize_folders,
)
from dlss_updater.ui_flet.panels.launcher_games_panel import LauncherGamesPanel

STEAM = LauncherPathName.STEAM


@pytest.fixture
def cfg(monkeypatch):
    """The real ConfigManager on an in-memory config that is never written."""
    manager = config_mod.config_manager
    monkeypatch.setattr(manager, "_config", AppConfig())
    monkeypatch.setattr(manager, "_write_config", lambda _cfg: None)
    return manager


@pytest.fixture
def drives(tmp_path, monkeypatch, cfg):
    """Seven Steam libraries, one game each; the first is the Steam install."""
    roots = [tmp_path / f"drive{i}" / ("Steam" if i == 0 else "SteamLibrary") for i in range(7)]
    for i, root in enumerate(roots):
        game = root / "steamapps" / "common" / f"Game{i}"
        game.mkdir(parents=True)
        (game / "nvngx_dlss.dll").write_bytes(b"x")
        (root / "steamapps" / f"appmanifest_{100 + i}.acf").write_text(
            f'"AppState"\n{{\n"appid" "{100 + i}"\n"name" "Game{i}"\n"installdir" "Game{i}"\n}}\n'
        )
    entries = "".join(
        '"{}"\n{{\n"path" "{}"\n"label" "my path"\n}}\n'.format(i, str(r).replace("\\", "\\\\"))
        for i, r in enumerate(roots)
    )
    (roots[0] / "steamapps" / "libraryfolders.vdf").write_text(
        f'"libraryfolders"\n{{\n{entries}}}\n'
    )
    monkeypatch.setattr(lf, "_default_steam_root", lambda: roots[0])
    return roots


def _common(root: Path) -> str:
    return str(root / "steamapps" / "common")


def _scan() -> set[str]:
    async def run():
        libraries, extra, is_excluded = scanner._steam_scan_folders()
        dlls = await scanner.scan_steam_fast(libraries, extra, ["nvngx_dlss.dll"])
        return [d for d in dlls if is_excluded is None or not is_excluded(d)]

    return {Path(d).parent.name for d in anyio.run(run)}


ALL = {f"Game{i}" for i in range(7)}


def test_no_folder_limit(cfg, tmp_path):
    for i in range(12):
        assert cfg.add_launcher_path(LauncherPathName.EPIC, str(tmp_path / str(i)))
    assert len(cfg.get_launcher_paths(LauncherPathName.EPIC)) == 12


@pytest.mark.parametrize("order", [[], [0, 1, 2, 3, 4], [1, 0, 2, 3, 4], [1, 2, 3, 4, 5]])
def test_every_library_is_scanned_whatever_the_config_holds(drives, cfg, order):
    cfg.set_launcher_paths(STEAM, [_common(drives[i]) for i in order])
    assert _scan() == ALL
    folders = lf.get_launcher_folders(STEAM)
    assert len(folders) == 7 and all(f.found_by_steam for f in folders)


def test_portable_install_is_found_from_an_added_folder(drives, cfg, monkeypatch):
    monkeypatch.setattr(lf, "_default_steam_root", lambda: None)
    assert lf.get_launcher_folders(STEAM) == []
    cfg.set_launcher_paths(STEAM, [_common(drives[1]), str(drives[0])])
    assert _scan() == ALL


def test_switched_off_library_is_not_scanned(drives):
    lf.set_steam_library_excluded(str(drives[3]), True)
    assert _scan() == ALL - {"Game3"}
    lf.set_steam_library_excluded(str(drives[3]), False)
    assert _scan() == ALL


def test_switched_off_library_stays_off_inside_an_added_parent(drives, cfg):
    cfg.set_launcher_paths(STEAM, [str(drives[3].parent)])
    lf.set_steam_library_excluded(str(drives[3]), True)
    assert _scan() == ALL - {"Game3"}


def test_exclusion_does_not_match_a_sibling_with_the_same_prefix(drives):
    lf.set_steam_library_excluded(str(drives[3]), True)
    is_excluded = lf.steam_exclusion_filter()
    assert is_excluded is not None
    assert is_excluded(_common(drives[3]))
    assert not is_excluded(str(drives[3]) + "2/steamapps/common/Game")


def test_unplugged_library_is_listed_but_not_scanned(drives):
    drives[6].rename(drives[6].with_name("gone"))
    folders = {f.path: f for f in lf.get_launcher_folders(STEAM)}
    assert not folders[str(drives[6])].available
    assert _scan() == ALL - {"Game6"}


def test_add_folder_results(drives, cfg, tmp_path):
    other = tmp_path / "Other"
    other.mkdir()
    assert lf.add_launcher_folder(STEAM, _common(drives[6])) == AddFolderResult.ALREADY_IN_STEAM
    assert lf.add_launcher_folder(STEAM, str(other)) == AddFolderResult.ADDED
    assert lf.add_launcher_folder(STEAM, str(other)) == AddFolderResult.DUPLICATE
    lf.set_steam_library_excluded(str(drives[6]), True)
    assert lf.add_launcher_folder(STEAM, str(drives[6])) == AddFolderResult.SWITCHED_ON
    assert cfg.get_excluded_steam_libraries() == []
    assert cfg.get_launcher_paths(STEAM) == [str(other)]


def test_old_libraryfolders_format(tmp_path):
    from dlss_updater.vdf_parser import VDFParser

    vdf = tmp_path / "libraryfolders.vdf"
    vdf.write_text('"LibraryFolders"\n{\n"ContentStatsID" "-42"\n"1" "/games/lib"\n}\n')
    assert VDFParser.library_roots_sync(vdf) == [Path("/games/lib")]
    assert VDFParser.library_roots_sync(tmp_path / "missing.vdf") == []


def test_database_hides_switched_off_games_but_keeps_rows(drives, tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "games.db")
    conn.execute(
        "CREATE TABLE games (id INTEGER PRIMARY KEY, name, path, launcher, steam_app_id, "
        "last_scanned DEFAULT CURRENT_TIMESTAMP, created_at DEFAULT CURRENT_TIMESTAMP, "
        "resolution_source, override_steam_app_id, display_name_override)"
    )
    conn.executemany(
        "INSERT INTO games (name, path, launcher) VALUES (?, ?, ?)",
        [(f"Game{i}", str(Path(_common(drives[i])) / f"Game{i}"), "Steam") for i in range(7)]
        + [("Other", str(Path(_common(drives[3])) / "Other"), "Custom Folder 1")],
    )
    monkeypatch.setattr(DatabaseManager, "_get_thread_connection", lambda self: conn)

    lf.set_steam_library_excluded(str(drives[3]), True)
    games = db_manager._get_all_games_by_launcher()
    assert {g.name for g in games["Steam"]} == ALL - {"Game3"}
    assert [g.name for g in games["Custom Folder 1"]] == ["Other"]
    assert db_manager._get_game_count() == 7
    assert [g.name for g in db_manager._search_games("Game3", None, 10)] == []

    lf.set_steam_library_excluded(str(drives[3]), False)
    assert db_manager._get_game_count() == 8
    conn.close()


def test_summary_and_display_path():
    lib = LauncherFolder(path="a", found_by_steam=True)
    assert summarize_folders([]) == "No folders set up"
    assert summarize_folders([lib]) == "1 library"
    assert summarize_folders(
        [lib, lib, LauncherFolder(path="b", found_by_steam=True, excluded=True),
         LauncherFolder(path="c", available=False)]
    ) == "2 libraries · 1 folder · 1 off · 1 unavailable"
    root = Path("Games") / "SteamLibrary"
    assert display_folder_path(str(root / "steamapps" / "common")) == str(root)


class _Page:
    def __init__(self):
        self.shown = []
        self.theme_mode = ft.ThemeMode.DARK

    def show_dialog(self, dialog):
        self.shown.append(dialog)


def _controls(control):
    """Every control below ``control``, depth first."""
    yield control
    children = list(getattr(control, "controls", None) or [])
    content = getattr(control, "content", None)
    if isinstance(content, ft.Control):
        children.append(content)
    for child in children:
        yield from _controls(child)


def test_card_and_panel_follow_a_library_being_switched_off(drives):
    toggled = []

    async def on_toggled(path, enabled):
        toggled.append((path, enabled))

    async def scenario():
        page = _Page()
        logger = SimpleNamespace(info=lambda *a: None, error=lambda *a: None)
        card = LauncherCard(
            name="Steam Games", launcher_enum=STEAM, icon=ft.Icons.GAMEPAD, is_custom=False,
            on_reset=on_toggled, on_add_subfolder=on_toggled, page=page, logger=logger,
            on_library_toggled=on_toggled,
        )
        await card.set_games([
            GameCardData(name=f"Game{i}", path=str(Path(_common(r)) / f"Game{i}"), dlls=[])
            for i, r in enumerate(drives)
        ])
        await card.refresh_folders()
        assert card.path_text.value == "7 libraries"
        assert card.games_count == 7

        panel = LauncherGamesPanel(page, logger, card.name, card.brand_color, card)
        card._panel = panel
        root = panel.build()
        assert panel.show_footer is False
        switches = [c for c in _controls(root) if isinstance(c, ft.Switch)]
        assert [s.value for s in switches] == [True] * 7

        await switches[3].on_change(SimpleNamespace(control=SimpleNamespace(value=False)))

        assert card.path_text.value == "6 libraries · 1 off"
        assert card.games_count == 6
        assert str(drives[3]) not in card.current_paths
        assert [c.value for c in _controls(root) if isinstance(c, ft.Switch)].count(False) == 1
        texts = [c.value for c in _controls(root) if isinstance(c, ft.Text)]
        assert "Games (6)" in texts and "Off - not scanned or updated" in texts
        await panel.on_close()
        assert card._panel is None
        card._unregister_theme_aware()

    anyio.run(scenario)
    assert toggled == [(str(drives[3]), False)]


# ==================== Removed folders ====================

EPIC = LauncherPathName.EPIC


def _hidden(path, launcher="Epic Games Launcher") -> bool:
    is_hidden = lf.hidden_game_filter()
    return is_hidden is not None and is_hidden(launcher, str(path))


def test_removed_folder_hides_its_games_until_it_is_added_back(cfg, tmp_path):
    folder, game = tmp_path / "Games", tmp_path / "Games" / "Foo"
    assert lf.hidden_game_filter() is None
    lf.add_launcher_folder(EPIC, str(folder))
    assert not _hidden(game)

    lf.remove_launcher_folders(EPIC, [str(folder)])
    assert cfg.get_launcher_paths(EPIC) == []
    assert _hidden(game)
    assert not _hidden(tmp_path / "Games2" / "Foo")
    # Another launcher's game in the same place is not affected.
    assert not _hidden(game, "GOG Launcher")

    lf.add_launcher_folder(EPIC, str(folder))
    assert not _hidden(game)


def test_a_configured_folder_wins_over_a_removed_one(cfg, tmp_path):
    lf.add_launcher_folder(EPIC, str(tmp_path / "Games"))
    lf.add_launcher_folder(EPIC, str(tmp_path / "Games" / "Kept"))
    lf.remove_launcher_folders(EPIC, [str(tmp_path / "Games")])
    assert _hidden(tmp_path / "Games" / "Foo")
    assert not _hidden(tmp_path / "Games" / "Kept" / "Foo")
    # A folder inside a game's own directory keeps that game.
    lf.add_launcher_folder(EPIC, str(tmp_path / "Games" / "Bar" / "bin"))
    assert not _hidden(tmp_path / "Games" / "Bar")
    # So does a parent of the removed one.
    lf.add_launcher_folder(EPIC, str(tmp_path))
    assert not _hidden(tmp_path / "Games" / "Foo")


def test_clearing_steam_folders_never_hides_steams_own_libraries(drives, cfg, tmp_path):
    cfg.set_launcher_paths(STEAM, [_common(drives[1]), str(tmp_path / "Extra")])
    lf.remove_launcher_folders(STEAM)
    assert _hidden(tmp_path / "Extra" / "Foo", "Steam")
    assert not _hidden(Path(_common(drives[1])) / "Game1", "Steam")


def test_removed_folders_survive_a_config_round_trip(cfg, tmp_path):
    import msgspec

    lf.remove_launcher_folders(EPIC, [str(tmp_path)])
    decoded = msgspec.toml.decode(msgspec.toml.encode(cfg._config), type=AppConfig)
    assert decoded.removed_folders == {str(EPIC): [str(tmp_path)]}
