"""Database performance-pass contract (Dec 2026).

Covers the methods other streams code against:
  * DLL fingerprints (file_mtime_ns, file_size) stored by the upserts and read
    back by get_dll_fingerprints_sync;
  * batch_refresh_dll_versions_sync only PE-parses files whose fingerprint
    changed, and keeps the missing-file semantics of the per-game refresh;
  * replace_steam_apps reloads the app list in one transaction with a working
    FTS index and the sync triggers restored;
  * get_backups_by_ids_sync / record_backup_sync;
  * the thread-local connection registry closed by close().

Every test runs against a temp DB (the real one is never touched).
"""

import sqlite3
import threading

import anyio
import pytest

from dlss_updater import updater
from dlss_updater.database import db_manager
from dlss_updater.services import backup_service


@pytest.fixture
def temp_db(tmp_path):
    orig_path = db_manager.db_path
    orig_local = db_manager._thread_local

    db_manager.db_path = tmp_path / "games.db"
    db_manager._thread_local = threading.local()
    db_manager._create_schema()
    try:
        yield db_manager.db_path
    finally:
        try:
            db_manager._close_thread_connection()
        except Exception:
            pass
        db_manager.db_path = orig_path
        db_manager._thread_local = orig_local


def _add_game(name: str = "Game", path: str | None = None) -> int:
    games = db_manager._batch_upsert_games(
        [{"name": name, "path": path or f"C:/games/{name}", "launcher": "Steam"}]
    )
    return next(iter(games.values())).id


def _dll(game_id: int, path: str, version: str | None = "1.0", **extra) -> dict:
    return {
        "game_id": game_id,
        "dll_type": "DLSS DLL",
        "dll_filename": "nvngx_dlss.dll",
        "dll_path": path,
        "current_version": version,
        **extra,
    }


# --------------------------------------------------------------------------- #
# Fingerprints
# --------------------------------------------------------------------------- #

def test_fingerprints_round_trip(temp_db):
    gid = _add_game()
    db_manager._batch_upsert_dlls([
        _dll(gid, "C:/g/a.dll", "1.0", file_mtime_ns=123456789, file_size=4096),
        _dll(gid, "C:/g/b.dll", "2.0"),  # no fingerprint keys at all
    ])

    fps = db_manager.get_dll_fingerprints_sync(["C:/g/a.dll", "C:/g/b.dll", "C:/g/none.dll"])

    assert fps == {
        "C:/g/a.dll": (123456789, 4096, "1.0"),
        "C:/g/b.dll": (None, None, "2.0"),
    }
    assert db_manager.get_dll_fingerprints_sync([]) == {}


def test_upsert_without_fingerprint_resets_it(temp_db):
    gid = _add_game()
    db_manager._batch_upsert_dlls([_dll(gid, "C:/g/a.dll", "1.0", file_mtime_ns=1, file_size=2)])
    db_manager._batch_upsert_dlls([_dll(gid, "C:/g/a.dll", "1.1")])

    assert db_manager.get_dll_fingerprints_sync(["C:/g/a.dll"])["C:/g/a.dll"] == (None, None, "1.1")


def test_fingerprints_handle_more_paths_than_the_parameter_limit(temp_db):
    gid = _add_game()
    paths = [f"C:/g/{i}.dll" for i in range(40_000)]  # > SQLite's 32766 bound-param cap
    db_manager._batch_upsert_dlls([_dll(gid, p) for p in paths[:10]])

    assert len(db_manager.get_dll_fingerprints_sync(paths)) == 10


def test_update_game_dll_version_clears_fingerprint(temp_db):
    gid = _add_game()
    db_manager._batch_upsert_dlls([_dll(gid, "C:/g/a.dll", "1.0", file_mtime_ns=1, file_size=2)])
    dll_id = db_manager._get_dlls_for_game(gid)[0].id

    db_manager._update_game_dll_version(dll_id, "9.9")

    assert db_manager.get_dll_fingerprints_sync(["C:/g/a.dll"])["C:/g/a.dll"] == (None, None, "9.9")


# --------------------------------------------------------------------------- #
# Batch refresh skip logic
# --------------------------------------------------------------------------- #

@pytest.fixture
def counted_version(monkeypatch):
    """Replace the PE parse with a counter returning '<n>.0' per call."""
    calls: list[str] = []
    lock = threading.Lock()

    def fake_get_dll_version(path):
        with lock:
            calls.append(str(path))
            return f"{len(calls)}.0"

    monkeypatch.setattr(updater, "get_dll_version", fake_get_dll_version)
    return calls


def test_batch_refresh_parses_only_changed_files(temp_db, tmp_path, counted_version):
    gid_a = _add_game("A")
    gid_b = _add_game("B")
    gid_empty = _add_game("Empty")

    files = []
    for i in range(5):  # >= 4 reads also exercises the thread-pool path
        f = tmp_path / f"dll{i}.dll"
        f.write_bytes(b"x" * (100 + i))
        files.append(f)
    missing = tmp_path / "gone.dll"

    db_manager._batch_upsert_dlls(
        [_dll(gid_a, str(f), "0.1") for f in files[:3]]
        + [_dll(gid_b, str(f), "0.1") for f in files[3:]]
        + [_dll(gid_b, str(missing), "0.5")]
    )

    # First refresh: no fingerprints stored, every existing file is parsed;
    # the missing file keeps its stored version and is not parsed.
    first = db_manager.batch_refresh_dll_versions_sync([gid_a, gid_b, gid_empty])
    assert len(counted_version) == 5
    assert str(missing) not in counted_version
    assert first[gid_empty] == []
    assert len(first[gid_a]) == 3 and len(first[gid_b]) == 3
    by_path = {d.dll_path: d.current_version for d in first[gid_b]}
    assert by_path[str(missing)] == "0.5"
    assert all(d.current_version != "0.1" for d in first[gid_a])

    # Second refresh: nothing changed on disk -> zero parses, same versions.
    counted_version.clear()
    second = db_manager.batch_refresh_dll_versions_sync([gid_a, gid_b])
    assert counted_version == []
    assert [d.current_version for d in second[gid_a]] == [d.current_version for d in first[gid_a]]

    # Touch one file (size changes) -> exactly that one is parsed again.
    files[1].write_bytes(b"y" * 999)
    third = db_manager.batch_refresh_dll_versions_sync([gid_a])
    assert counted_version == [str(files[1])]
    assert {d.dll_path: d.current_version for d in third[gid_a]}[str(files[1])] == "1.0"


def test_single_game_refresh_uses_fingerprint_skip(temp_db, tmp_path, counted_version):
    gid = _add_game()
    f = tmp_path / "a.dll"
    f.write_bytes(b"abc")
    db_manager._batch_upsert_dlls([_dll(gid, str(f), "0.1")])

    assert [d.current_version for d in db_manager._refresh_dll_versions_for_game(gid)] == ["1.0"]
    assert [d.current_version for d in db_manager._refresh_dll_versions_for_game(gid)] == ["1.0"]
    assert len(counted_version) == 1


def test_refresh_keeps_stored_version_when_parse_fails(temp_db, tmp_path, monkeypatch):
    gid = _add_game()
    f = tmp_path / "a.dll"
    f.write_bytes(b"abc")
    db_manager._batch_upsert_dlls([_dll(gid, str(f), "0.7")])
    monkeypatch.setattr(updater, "get_dll_version", lambda _p: None)

    refreshed = db_manager.batch_refresh_dll_versions_sync([gid])

    assert [d.current_version for d in refreshed[gid]] == ["0.7"]
    # No fingerprint stored for an unreadable file, so it is retried next time.
    assert db_manager.get_dll_fingerprints_sync([str(f)])[str(f)][:2] == (None, None)


# --------------------------------------------------------------------------- #
# Steam app list replace
# --------------------------------------------------------------------------- #

def _app(appid: int, name: str) -> tuple[int, str, str, str]:
    norm = name.lower()
    return (appid, name, norm.replace(" ", ""), norm)


def test_replace_steam_apps_rebuilds_fts_and_dedupes(temp_db):
    db_manager._upsert_steam_apps([_app(1, "Old Game"), _app(2, "Another Old")])

    stored = db_manager.replace_steam_apps_sync([
        _app(10, "Cyber Punk"),
        _app(11, "Half Life"),
        _app(10, "Cyberpunk 2077"),  # duplicate appid: last one wins
    ])

    assert stored == 2
    assert db_manager._get_steam_apps_count() == 2
    assert db_manager._search_steam_app("cyberpunk", 10) == [(10, "Cyberpunk 2077")]
    assert db_manager._search_steam_app("half", 10) == [(11, "Half Life")]
    assert db_manager._search_steam_app("old", 10) == []  # old rows gone from FTS too

    # Sync triggers were recreated: a normal upsert is indexed again.
    db_manager._upsert_steam_apps([_app(12, "Portal Two")])
    assert db_manager._search_steam_app("portal", 10) == [(12, "Portal Two")]

    conn = sqlite3.connect(temp_db)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        integrity = conn.execute(
            "INSERT INTO steam_apps_fts(steam_apps_fts, rank) VALUES('integrity-check', 1)"
        )
    finally:
        conn.close()
    assert {"steam_apps_ai", "steam_apps_ad", "steam_apps_au"} <= names
    assert integrity is not None  # raises SQLITE_CORRUPT_VTAB if the index is out of sync


def test_v1_fts_index_migrates_to_prefix_index(temp_db):
    """A v1 install (FTS without prefix indexes) is rebuilt once at startup."""
    conn = sqlite3.connect(temp_db)
    try:
        for trigger in ("steam_apps_ai", "steam_apps_ad", "steam_apps_au"):
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute("DROP TABLE steam_apps_fts")
        conn.execute(
            "CREATE VIRTUAL TABLE steam_apps_fts USING fts5("
            "name, name_search, content='steam_apps', content_rowid='appid')"
        )
        conn.executemany(
            "INSERT INTO steam_apps(appid, name, name_normalized, name_search) VALUES (?, ?, ?, ?)",
            [_app(20, "Stalker Two"), _app(21, "Starfield")],
        )
        conn.execute("INSERT INTO steam_apps_fts(steam_apps_fts) VALUES('rebuild')")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()

    db_manager._create_schema()

    conn = sqlite3.connect(temp_db)
    try:
        fts_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'steam_apps_fts'"
        ).fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.execute("INSERT INTO steam_apps_fts(steam_apps_fts, rank) VALUES('integrity-check', 1)")
    finally:
        conn.close()

    assert "prefix='2 3'" in fts_sql
    assert version == db_manager.STEAM_FTS_SCHEMA_VERSION == 2
    assert sorted(db_manager._search_steam_app("st", 10)) == [(20, "Stalker Two"), (21, "Starfield")]
    assert sorted(db_manager._search_steam_app("sta", 10)) == [(20, "Stalker Two"), (21, "Starfield")]
    assert db_manager._search_steam_app("stal", 10) == [(20, "Stalker Two")]
    assert db_manager._search_steam_app("stalker tw", 10) == [(20, "Stalker Two")]


def test_replace_steam_apps_with_empty_input_keeps_existing_list(temp_db):
    db_manager._upsert_steam_apps([_app(1, "Keep Me")])

    assert anyio.run(db_manager.replace_steam_apps, []) == 0
    assert db_manager._get_steam_apps_count() == 1


# --------------------------------------------------------------------------- #
# Backups
# --------------------------------------------------------------------------- #

def test_record_backup_sync_retires_previous_backup(temp_db):
    gid = _add_game()
    db_manager._batch_upsert_dlls([_dll(gid, "C:/g/a.dll")])

    first = db_manager.record_backup_sync("C:/g/a.dll", "C:/g/a.dlsss", "1.0", 10)
    second = db_manager.record_backup_sync("C:/g/a.dll", "C:/g/a2.dlsss", "1.1", 20)

    assert first and second and first != second
    oldest = db_manager._get_backup_by_id(first)
    newest = db_manager._get_backup_by_id(second)
    assert oldest is not None and newest is not None
    assert oldest.is_active is False
    assert newest.is_active is True
    assert (newest.original_version, newest.backup_size, newest.backup_path) == ("1.1", 20, "C:/g/a2.dlsss")
    assert not db_manager._get_thread_connection().in_transaction


def test_record_backup_sync_without_dll_row_writes_nothing(temp_db):
    assert db_manager.record_backup_sync("C:/nowhere.dll", "C:/nowhere.dlsss", "1", 1) is None
    assert db_manager.get_backup_summary_stats_sync() == (0, 0)
    assert not db_manager._get_thread_connection().in_transaction


def test_get_backups_by_ids_matches_single_lookup(temp_db):
    gid = _add_game()
    db_manager._batch_upsert_dlls([_dll(gid, "C:/g/a.dll"), _dll(gid, "C:/g/b.dll")])
    recorded = [
        db_manager.record_backup_sync("C:/g/a.dll", "C:/g/a.dlsss", "1.0", 10),
        db_manager.record_backup_sync("C:/g/b.dll", "C:/g/b.dlsss", "2.0", 20),
    ]
    ids = [backup_id for backup_id in recorded if backup_id is not None]
    assert len(ids) == 2
    # An orphan: its game_dlls row no longer exists.
    conn = sqlite3.connect(temp_db)
    conn.execute(
        "INSERT INTO dll_backups (game_dll_id, backup_path, backup_size) "
        "VALUES (99999, 'C:/steamapps/common/Lost Game/nvngx_dlss.dlsss', 5)"
    )
    orphan_id: int = conn.execute("SELECT MAX(id) FROM dll_backups").fetchone()[0]
    conn.commit()
    conn.close()
    ids.append(orphan_id)

    batch = db_manager.get_backups_by_ids_sync(ids + [123456])

    assert set(batch) == set(ids)
    for backup_id in ids:
        assert batch[backup_id] == db_manager._get_backup_by_id(backup_id)
    assert batch[orphan_id].game_name == "Lost Game"


def test_backup_overview_is_consistent(temp_db):
    gid = _add_game()
    db_manager._batch_upsert_dlls([_dll(gid, "C:/g/a.dll")])
    db_manager.record_backup_sync("C:/g/a.dll", "C:/g/a.dlsss", "1.0", 10)

    overview = backup_service.get_backup_overview_sync()

    assert overview.is_consistent()
    assert overview.total_count == 1
    assert not db_manager._get_thread_connection().in_transaction


# --------------------------------------------------------------------------- #
# Search history + connection lifecycle
# --------------------------------------------------------------------------- #

def test_search_history_dedup_is_case_insensitive(temp_db):
    db_manager._add_search_history("Cyberpunk", None, 1)
    db_manager._add_search_history("CYBERPUNK", None, 2)

    history = db_manager._get_search_history(10)

    assert [h["query"] for h in history] == ["CYBERPUNK"]


def test_close_releases_every_thread_connection_and_stays_usable(temp_db):
    _add_game()

    def worker():
        assert db_manager._get_game_count() == 1

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    anyio.run(db_manager.close)

    with db_manager._conn_registry_lock:
        assert db_manager._conn_registry == {}
    # Any thread may keep using the manager: a fresh connection is opened.
    assert db_manager._get_game_count() == 1
