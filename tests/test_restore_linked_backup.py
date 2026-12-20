"""Restoring a backup that is still a hard link to the live DLL.

updater.create_backup(link=True) makes the .dlsss backup a hard link. If the
app dies before the new DLL is swapped in, the two names keep sharing one file.
Restoring must then succeed without copying (a copy onto itself raises
SameFileError) and still record the restore.
"""

import os
from types import SimpleNamespace

import anyio
import pytest

from dlss_updater import backup_manager
from dlss_updater import updater


def test_restore_of_still_linked_backup_records_without_copying(tmp_path, monkeypatch):
    dll = tmp_path / "nvngx_dlss.dll"
    dll.write_bytes(b"original")
    backup = dll.with_suffix(".dlsss")
    try:
        os.link(dll, backup)
    except OSError:
        pytest.skip("hard links unsupported on this filesystem")

    calls: dict[str, object] = {}

    async def fake_game_dll(path):
        return SimpleNamespace(id=11, dll_path=str(dll))

    async def fake_update_version(game_dll_id, version):
        calls["version"] = (game_dll_id, version)

    async def fake_mark_restored(backup_id):
        calls["restored"] = backup_id

    async def fake_version(path):
        return "1.0.0.0"

    async def boom(*_a, **_k):
        raise AssertionError("must not copy a file onto itself")

    db = backup_manager.db_manager
    monkeypatch.setattr(db, "get_game_dll_by_path", fake_game_dll)
    monkeypatch.setattr(db, "update_game_dll_version", fake_update_version)
    monkeypatch.setattr(db, "mark_backup_restored", fake_mark_restored)
    monkeypatch.setattr(updater, "get_dll_version_async", fake_version)
    monkeypatch.setattr(backup_manager, "async_copy2", boom)

    record = SimpleNamespace(
        id=5, was_added=False, backup_path=str(backup), original_version="1.0.0.0"
    )
    ok, _msg = anyio.run(
        lambda: backup_manager.restore_dll_from_backup(5, prefetched=record)  # ty: ignore[invalid-argument-type]
    )

    assert ok
    assert calls == {"version": (11, "1.0.0.0"), "restored": 5}
    assert dll.read_bytes() == b"original"
