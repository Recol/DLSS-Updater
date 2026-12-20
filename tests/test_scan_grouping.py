"""Scanner grouping helpers keep their old results after the perf rewrite:
the single-pass subdirectory merge, the scandir-based game-root probe and the
executor-free parallel walk."""

import os
import random
from pathlib import Path

import anyio
import pytest

import dlss_updater.utils as utils
from dlss_updater.scanner import (
    _merge_subdirectory_games,
    _scandir_walk_async,
    _scandir_walk_sync,
)

SEP = os.sep


def _old_merge(games_dict):
    """The previous O(n^2) implementation, verbatim in behaviour."""
    games_dict = {k: list(v) for k, v in games_dict.items()}
    sorted_paths = sorted(games_dict.keys(), key=len)
    paths_to_remove = set()
    for i, path1 in enumerate(sorted_paths):
        if path1 in paths_to_remove:
            continue
        path1_lower = path1.lower()
        for path2 in sorted_paths[i + 1:]:
            if path2 in paths_to_remove:
                continue
            if path2.lower().startswith(path1_lower + os.sep):
                games_dict[path1].extend(games_dict[path2])
                paths_to_remove.add(path2)
    for path in paths_to_remove:
        del games_dict[path]
    return games_dict


def _j(*parts):
    return SEP.join(parts)


def test_merge_handles_names_that_sort_between_a_parent_and_its_children():
    games = {
        _j("D:", "Games", "a"): ["a.dll"],
        _j("D:", "Games", "a b"): ["ab.dll"],      # ' ' sorts before the separator
        _j("D:", "Games", "a", "c"): ["ac.dll"],
        _j("D:", "Games", "A", "c", "d"): ["acd.dll"],  # case-insensitive
        _j("D:", "Games", "a-b", "x"): ["abx.dll"],
    }
    merged, count = _merge_subdirectory_games(games)

    assert count == 2
    assert list(merged) == [_j("D:", "Games", "a"), _j("D:", "Games", "a b"), _j("D:", "Games", "a-b", "x")]
    assert sorted(merged[_j("D:", "Games", "a")]) == ["a.dll", "ac.dll", "acd.dll"]
    assert games[_j("D:", "Games", "a")] == ["a.dll"], "input is not mutated"


def test_merge_matches_the_old_algorithm_on_random_trees():
    rng = random.Random(1234)
    names = ["a", "A", "a b", "a-b", "ab", "b", "Bin", "bin", "x.y", "a!"]
    for _ in range(300):
        games = {}
        for _ in range(rng.randint(0, 12)):
            depth = rng.randint(1, 4)
            path = _j("C:", *(rng.choice(names) for _ in range(depth)))
            games.setdefault(path, []).append(f"{path}{SEP}nvngx_dlss.dll")
        expected = _old_merge(games)
        merged, count = _merge_subdirectory_games(games)
        assert list(merged) == list(expected)
        assert {k: sorted(v) for k, v in merged.items()} == {k: sorted(v) for k, v in expected.items()}
        assert count == len(games) - len(expected)


def _old_indicator_count(current: Path) -> int:
    has_exe = any(current.glob("*.exe"))
    has_bin = (current / "bin").exists() or (current / "Binaries").exists()
    has_engine = (current / "engine").exists() or (current / "Engine").exists()
    has_data = (current / "data").exists() or (current / "Data").exists()
    has_content = (current / "Content").exists()
    return sum([has_exe, has_bin, has_engine, has_data, has_content])


LAYOUTS = [
    [],
    ["game.exe"],
    ["game.exe", "bin/"],
    ["GAME.EXE", "Binaries/"],
    ["engine/", "Data/"],
    ["Engine/", "data/", "Content/"],
    ["content/", "BIN/"],
    ["readme.txt", "bin.exe/"],
    ["launcher.exe", "data"],  # a FILE named data still counts (exists())
    ["binaries/", "ENGINE/", "DATA/", "x.exe", "CONTENT/"],
]


@pytest.mark.parametrize("layout", LAYOUTS, ids=lambda l: "+".join(l) or "empty")
def test_game_root_probe_matches_glob_and_exists(tmp_path, layout):
    root = tmp_path / "root"
    root.mkdir()
    for item in layout:
        if item.endswith("/"):
            (root / item[:-1]).mkdir()
        else:
            (root / item).write_bytes(b"")

    assert utils._game_root_indicator_count(root) == _old_indicator_count(root)


def test_game_root_probe_of_a_missing_dir_is_zero(tmp_path):
    assert utils._game_root_indicator_count(tmp_path / "missing") == 0


def test_find_game_root_generic_walks_up_to_the_indicated_root(tmp_path):
    game = tmp_path / "My Game"
    (game / "Engine" / "Plugins" / "DLSS").mkdir(parents=True)
    (game / "Content").mkdir()
    (game / "MyGame.exe").write_bytes(b"")
    dll = game / "Engine" / "Plugins" / "DLSS" / "nvngx_dlss.dll"
    dll.write_bytes(b"MZ")

    assert utils.find_game_root(dll, "Custom Folder 1") == game


@pytest.fixture
def tree(tmp_path):
    files = [
        "a/nvngx_dlss.dll",
        "a/deep/er/NVNGX_DLSS.DLL",
        "b/other.dll",
        "b/x/libxess.dll",
        "logs/nvngx_dlss.dll",          # pruned dir
        "c/Cache/libxess.dll",          # pruned dir (case-insensitive)
        "nvngx_dlss.dll",               # root-level file
    ]
    for rel in files:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")
    return tmp_path


def test_parallel_walk_matches_the_sync_walk_and_prunes(tree):
    names = frozenset({"nvngx_dlss.dll", "libxess.dll"})
    found_sync = sorted(_scandir_walk_sync(str(tree), names))
    found_async = sorted(anyio.run(_scandir_walk_async, str(tree), names))

    expected = sorted(str(tree / rel) for rel in (
        "a/nvngx_dlss.dll", "a/deep/er/NVNGX_DLSS.DLL", "b/x/libxess.dll", "nvngx_dlss.dll",
    ))
    assert [os.path.normcase(p) for p in found_sync] == [os.path.normcase(p) for p in expected]
    assert found_async == found_sync
