"""Steam app-ID resolution reuses parsed manifests instead of re-reading every
appmanifest once per game (was O(games x manifests))."""

import os
from pathlib import Path

import anyio
import pytest

import dlss_updater.scanner as scanner
import dlss_updater.steam_integration as steam_integration
from dlss_updater.utils import find_game_root
from dlss_updater.vdf_parser import VDFParser

GAMES = {10: "GameA", 20: "GameB", 30: "GameC"}


def _manifest(app_id: int, installdir: str) -> str:
    return (
        '"AppState"\n{\n'
        f'\t"appid"\t\t"{app_id}"\n'
        f'\t"name"\t\t"{installdir} Name"\n'
        f'\t"installdir"\t\t"{installdir}"\n'
        "}\n"
    )


@pytest.fixture
def steam_root(tmp_path):
    steamapps = tmp_path / "Steam" / "steamapps"
    for app_id, folder in GAMES.items():
        (steamapps / "common" / folder / "bin").mkdir(parents=True)
        (steamapps / f"appmanifest_{app_id}.acf").write_text(_manifest(app_id, folder), encoding="utf-8")
    (steamapps / "common" / "GameA" / "bin" / "nvngx_dlss.dll").write_bytes(b"MZ")
    # A manifest whose game isn't installed must not be enumerated.
    (steamapps / "appmanifest_99.acf").write_text(_manifest(99, "NotInstalled"), encoding="utf-8")
    steam_integration.clear_manifest_memo()
    yield tmp_path / "Steam"
    steam_integration.clear_manifest_memo()


@pytest.fixture
def parse_counter(monkeypatch):
    calls = []
    original = VDFParser._parse_vdf_content.__func__

    def counting(cls, content):
        calls.append(1)
        return original(cls, content)

    monkeypatch.setattr(VDFParser, "_parse_vdf_content", classmethod(counting))
    return calls


def test_enumeration_parses_each_manifest_once(steam_root, parse_counter):
    games = anyio.run(VDFParser.enumerate_steam_games, steam_root)

    assert {g["app_id"]: g["path"].name for g in games} == GAMES
    assert len(parse_counter) == 4  # 3 installed + 1 not installed, each once


def test_manifest_lookup_is_memoized_per_library(steam_root, parse_counter):
    common = steam_root / "steamapps" / "common"

    async def resolve_all_twice():
        out = []
        for _ in range(2):
            for folder in GAMES.values():
                out.append(await steam_integration.detect_steam_app_id_from_manifest(common / folder))
        return out

    ids = anyio.run(resolve_all_twice)

    assert ids == list(GAMES) * 2
    # The library's 4 manifests are parsed once in total - not once per game.
    assert len(parse_counter) == 4


def test_memo_rebuilds_when_the_library_changes(steam_root):
    steamapps = steam_root / "steamapps"
    common = steamapps / "common"
    assert steam_integration.detect_steam_app_id_from_manifest_sync(common / "GameD") is None

    (common / "GameD").mkdir()
    (steamapps / "appmanifest_40.acf").write_text(_manifest(40, "GameD"), encoding="utf-8")
    st = steamapps.stat()
    os.utime(steamapps, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    assert steam_integration.detect_steam_app_id_from_manifest_sync(common / "GameD") == 40


def test_scan_steam_fast_fills_the_app_id_map_tier1_reads(steam_root, monkeypatch, parse_counter):
    monkeypatch.setattr(scanner, "get_steam_manual_paths", lambda: [])
    app_id_map: dict[str, int] = {}

    dlls = anyio.run(scanner.scan_steam_fast, str(steam_root), ["nvngx_dlss.dll"], app_id_map)

    assert len(dlls) == 1
    parses_after_scan = len(parse_counter)
    # Tier 1 keys on the game root the recording phase derives from each DLL.
    game_root = find_game_root(Path(dlls[0]), "Steam")
    assert app_id_map.get(scanner._steam_dir_key(str(game_root))) == 10
    for app_id, folder in GAMES.items():
        assert app_id_map[scanner._steam_dir_key(steam_root / "steamapps" / "common" / folder)] == app_id
    # Resolving from the map parses nothing further.
    assert len(parse_counter) == parses_after_scan
