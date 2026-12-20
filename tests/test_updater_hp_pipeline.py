"""High-performance pipeline: atomic writes, linked backups, cancel safety."""
import os
from pathlib import Path

import pytest

import dlss_updater.backup_manager as backup_manager
import dlss_updater.high_performance_updater as hp
import dlss_updater.updater as updater


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    src_dir = tmp_path / "cache"
    src_dir.mkdir()
    src = src_dir / "nvngx_dlss.dll"
    src.write_bytes(b"NEW" * 100)

    targets = []
    for game in ("a", "b", "c"):
        d = tmp_path / game
        d.mkdir()
        t = d / "nvngx_dlss.dll"
        t.write_bytes(f"OLD-{game}".encode())
        targets.append(t)

    def fake_version(path):
        return "310.9.0.0" if Path(path).read_bytes().startswith(b"NEW") else "310.1.0.0"

    monkeypatch.setattr(hp, "LATEST_DLL_PATHS", {"nvngx_dlss.dll": str(src)})
    monkeypatch.setattr(hp, "get_dll_version", fake_version)
    monkeypatch.setattr(hp, "is_file_in_use", lambda p: False)
    monkeypatch.setattr(hp, "is_known_bad_dll", lambda *a: False)
    monkeypatch.setattr(updater, "record_update_history_sync", lambda *a: None)
    monkeypatch.setattr(backup_manager, "record_backup_metadata_sync", lambda *a: None)
    monkeypatch.setattr(backup_manager, "record_post_update_version_sync", lambda *a: None)
    return targets


def _tasks(targets):
    return [hp.DLLTask(str(t), "nvngx_dlss.dll", game_name=t.parent.name) for t in targets]


@pytest.mark.anyio
async def test_pipeline_replaces_every_target_and_keeps_real_backups(pipeline):
    result = await hp.execute_high_performance_update(_tasks(pipeline), {"CreateBackups": True})

    assert result.updates_succeeded == 3
    assert result.backups_created == 3
    for t in pipeline:
        backup = t.with_suffix(".dlsss")
        assert t.read_bytes() == b"NEW" * 100
        assert backup.read_bytes() == f"OLD-{t.parent.name}".encode()
        assert not os.path.samefile(t, backup)
        assert not [p for p in t.parent.iterdir() if p.name.endswith(".dlssu-tmp")]


@pytest.mark.anyio
async def test_cancel_after_backups_leaves_games_intact_and_backups_detached(pipeline):
    def cancel_once_backed_up():
        return all(t.with_suffix(".dlsss").exists() for t in pipeline)

    result = await hp.execute_high_performance_update(
        _tasks(pipeline), {"CreateBackups": True}, cancel_check=cancel_once_backed_up
    )

    assert result.was_cancelled
    assert result.updates_succeeded == 0
    for t in pipeline:
        backup = t.with_suffix(".dlsss")
        assert t.read_bytes() == f"OLD-{t.parent.name}".encode()
        # Never left as a hard link to the live DLL.
        assert not os.path.samefile(t, backup)
