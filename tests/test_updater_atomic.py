"""Atomic DLL replacement, hard-linked backups and the version cache."""
import os
import shutil
from pathlib import Path

import pytest

import dlss_updater.updater as updater
from dlss_updater.high_performance_updater import DLLTask, HighPerformanceUpdateManager, SourceDLLMemoryCache


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def _temps(directory: Path) -> list[str]:
    return [p.name for p in directory.iterdir() if p.name.endswith(".dlssu-tmp")]


# --- replace_file_atomically -------------------------------------------------

def test_replace_puts_new_bytes_in_place_and_leaves_no_temp(tmp_path):
    src = _write(tmp_path / "src.dll", b"NEW" * 1000)
    dst = _write(tmp_path / "game.dll", b"OLD")

    updater.replace_file_atomically(src, dst)

    assert dst.read_bytes() == b"NEW" * 1000
    assert _temps(tmp_path) == []


def test_copy_failure_leaves_target_untouched_and_cleans_temp(tmp_path, monkeypatch):
    src = _write(tmp_path / "src.dll", b"NEW")
    dst = _write(tmp_path / "game.dll", b"OLD")

    def broken_copy(s, d, *a, **k):
        Path(d).write_bytes(b"partial")  # a half-written temp
        raise OSError("disk full")

    monkeypatch.setattr(updater.shutil, "copy2", broken_copy)

    with pytest.raises(OSError):
        updater.replace_file_atomically(src, dst)

    assert dst.read_bytes() == b"OLD"
    assert _temps(tmp_path) == []


def test_rename_failure_leaves_target_untouched_and_cleans_temp(tmp_path, monkeypatch):
    src = _write(tmp_path / "src.dll", b"NEW")
    dst = _write(tmp_path / "game.dll", b"OLD")

    def broken_replace(a, b):
        raise PermissionError("in use")

    monkeypatch.setattr(updater.os, "replace", broken_replace)

    with pytest.raises(PermissionError):
        updater.replace_file_atomically(src, dst)

    assert dst.read_bytes() == b"OLD"
    assert _temps(tmp_path) == []


# --- hard-linked backups ------------------------------------------------------

def _no_metadata(monkeypatch):
    import dlss_updater.backup_manager as bm

    monkeypatch.setattr(bm, "record_backup_metadata_sync", lambda *a, **k: None)


def test_linked_backup_keeps_old_bytes_after_replace(tmp_path, monkeypatch):
    _no_metadata(monkeypatch)
    src = _write(tmp_path / "src.dll", b"NEW")
    dst = _write(tmp_path / "game.dll", b"OLD")

    backup = updater.create_backup(dst, link=True)
    assert backup is not None and backup.read_bytes() == b"OLD"

    updater.replace_file_atomically(src, dst)

    assert dst.read_bytes() == b"NEW"
    assert backup.read_bytes() == b"OLD"
    assert not os.path.samefile(dst, backup)


def test_link_failure_falls_back_to_copy(tmp_path, monkeypatch):
    _no_metadata(monkeypatch)
    dst = _write(tmp_path / "game.dll", b"OLD")

    def no_links(a, b):
        raise OSError("hard links not supported")

    monkeypatch.setattr(updater.os, "link", no_links)

    backup = updater.create_backup(dst, link=True)
    assert backup is not None and backup.read_bytes() == b"OLD"
    assert not os.path.samefile(dst, backup)


def test_detach_gives_an_unreplaced_backup_its_own_copy(tmp_path, monkeypatch):
    _no_metadata(monkeypatch)
    dst = _write(tmp_path / "game.dll", b"OLD")
    backup = updater.create_backup(dst, link=True)
    assert os.path.samefile(dst, backup)

    updater.detach_backup(dst, backup)

    assert not os.path.samefile(dst, backup)
    assert backup.read_bytes() == b"OLD"
    # An in-place write to the game's DLL no longer reaches the backup.
    dst.write_bytes(b"PATCHED")
    assert backup.read_bytes() == b"OLD"


def test_failed_update_keeps_original_and_detaches_backup(tmp_path, monkeypatch):
    _no_metadata(monkeypatch)
    (tmp_path / "latest").mkdir()
    latest = _write(tmp_path / "latest" / "nvngx_dlss.dll", b"NEW")
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    target = _write(game_dir / "nvngx_dlss.dll", b"OLD")

    monkeypatch.setattr(updater, "get_dll_versions_parallel", lambda a, b: ("310.1.0.0", "310.9.0.0"))
    monkeypatch.setattr(updater, "is_known_bad_dll", lambda *a: False)
    monkeypatch.setattr(updater, "is_file_in_use", lambda p: False)
    monkeypatch.setattr(updater.config_manager, "get_backup_preference", lambda: True)

    real_copy2 = shutil.copy2

    def copy2_failing_for_latest(s, d, *a, **k):
        if Path(s) == latest.resolve():
            raise OSError("read error")
        return real_copy2(s, d, *a, **k)

    monkeypatch.setattr(updater.shutil, "copy2", copy2_failing_for_latest)

    result = updater.update_dll(str(target), str(latest))

    assert result.success is False
    assert target.read_bytes() == b"OLD"
    backup = target.with_suffix(".dlsss")
    assert backup.read_bytes() == b"OLD"
    assert not os.path.samefile(target, backup)
    assert _temps(game_dir) == []


def test_successful_update_replaces_and_backs_up(tmp_path, monkeypatch):
    _no_metadata(monkeypatch)
    (tmp_path / "latest").mkdir()
    latest = _write(tmp_path / "latest" / "nvngx_dlss.dll", b"NEW")
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    target = _write(game_dir / "nvngx_dlss.dll", b"OLD")

    monkeypatch.setattr(updater, "get_dll_versions_parallel", lambda a, b: ("310.1.0.0", "310.9.0.0"))
    monkeypatch.setattr(updater, "get_dll_version", lambda p: "310.9.0.0")
    monkeypatch.setattr(updater, "is_known_bad_dll", lambda *a: False)
    monkeypatch.setattr(updater, "is_file_in_use", lambda p: False)
    monkeypatch.setattr(updater, "record_update_history_sync", lambda *a: None)
    monkeypatch.setattr(updater.config_manager, "get_backup_preference", lambda: True)
    import dlss_updater.backup_manager as bm
    monkeypatch.setattr(bm, "record_post_update_version_sync", lambda *a: None)

    result = updater.update_dll(str(target), str(latest))

    assert result.success is True
    assert target.read_bytes() == b"NEW"
    assert target.with_suffix(".dlsss").read_bytes() == b"OLD"
    assert _temps(game_dir) == []


# --- high-performance Phase 2 -------------------------------------------------

def test_hp_phase2_copy_failure_leaves_target_intact(tmp_path, monkeypatch):
    import dlss_updater.high_performance_updater as hp

    src = _write(tmp_path / "nvngx_dlss_src.dll", b"NEW")
    target = _write(tmp_path / "nvngx_dlss.dll", b"OLD")

    manager = HighPerformanceUpdateManager()
    manager._source_cache = SourceDLLMemoryCache()
    manager._source_cache.load_source("nvngx_dlss.dll", str(src))

    monkeypatch.setattr(hp, "is_file_in_use", lambda p: False)
    monkeypatch.setattr(hp, "is_known_bad_dll", lambda *a: False)

    def broken_copy(s, d, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(updater.shutil, "copy2", broken_copy)

    task = DLLTask(str(target), "nvngx_dlss.dll", existing_version="310.1.0.0", latest_version="310.9.0.0")
    result = manager._apply_single_update(task)

    assert result["success"] is False
    assert target.read_bytes() == b"OLD"
    assert _temps(tmp_path) == []
    assert manager._source_cache.stats.cache_hits == 1


# --- version cache ------------------------------------------------------------

def test_version_cache_is_keyed_on_mtime_and_size(tmp_path, monkeypatch):
    dll = _write(tmp_path / "x.dll", b"A" * 10)
    calls = []

    def fake_parse(path):
        calls.append(path)
        return f"1.0.0.{len(calls)}"

    monkeypatch.setattr(updater, "_win_file_version", lambda p: None)
    monkeypatch.setattr(updater, "_pefile_file_version", fake_parse)
    monkeypatch.setattr(updater, "_dll_version_cache", {})

    assert updater.get_dll_version(dll) == "1.0.0.1"
    assert updater.get_dll_version(dll) == "1.0.0.1"
    assert len(calls) == 1

    # Same mtime, different size: must re-parse.
    st = dll.stat()
    dll.write_bytes(b"B" * 20)
    os.utime(dll, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert updater.get_dll_version(dll) == "1.0.0.2"
    assert len(calls) == 2


def test_version_cache_evicts_beyond_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "_win_file_version", lambda p: None)
    monkeypatch.setattr(updater, "_pefile_file_version", lambda p: "1.0")
    monkeypatch.setattr(updater, "_dll_version_cache", {})
    monkeypatch.setattr(updater, "_DLL_VERSION_CACHE_MAX", 8)

    for i in range(20):
        updater.get_dll_version(_write(tmp_path / f"{i}.dll", b"x"))

    assert len(updater._dll_version_cache) <= 8


def test_windows_fast_path_falls_back_to_pefile(tmp_path, monkeypatch):
    dll = _write(tmp_path / "x.dll", b"x")
    monkeypatch.setattr(updater, "_USE_WIN_VERSION_API", True)
    monkeypatch.setattr(updater, "_win_file_version", lambda p: None)
    monkeypatch.setattr(updater, "_pefile_file_version", lambda p: "2.0.0.0")
    monkeypatch.setattr(updater, "_dll_version_cache", {})

    assert updater.get_dll_version(dll) == "2.0.0.0"
