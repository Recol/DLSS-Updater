"""
Database Manager for DLSS Updater
SQLite-based persistent storage for games, DLLs, backups, and update history

Performance optimizations:
- Every query runs on an anyio worker / ThreadPoolExecutor thread through a
  reused thread-local sqlite3 connection (no per-call connect/close, statement
  cache kept warm). There is no async connection pool.
- Batch upsert operations for games and DLLs
- Variable-length IN lists are bound as ONE JSON parameter
  (``IN (SELECT value FROM json_each(?))``), so the statement text is constant
  and stays in the per-connection statement cache.
"""

import os
import sqlite3
import threading
import zlib
from collections.abc import Iterable
from pathlib import Path, PurePath
from typing import Any
from contextlib import contextmanager
from collections.abc import Generator
from datetime import UTC, datetime

import anyio
import msgspec

from dlss_updater.concurrency_limiters import thread_io
from dlss_updater.logger import setup_logger
from dlss_updater.constants import DLL_TYPE_MAP
from dlss_updater.name_normalize import (
    normalize_search_name,
    normalize_search_name_spaceless,
    prettify_display_name,
)
from dlss_updater.platform_utils import APP_CONFIG_DIR
from dlss_updater.models import (
    Game, GameDLL, DLLBackup, GameDLLBackup, GameBackupSummary, GameWithBackupCount, MergedGame,
    GameDLSSPresets
)

logger = setup_logger()


def db_timestamp(raw: str | datetime) -> datetime:
    """Convert a stored timestamp to naive **local** time.

    Every timestamp column in this schema is written by SQLite's
    ``CURRENT_TIMESTAMP`` - either named explicitly in the INSERT/UPDATE or
    supplied by the column's ``DEFAULT``. Nothing binds a Python datetime, so
    every stored value is **UTC**, and every one of them reads back as a naive
    datetime that looks local.

    Parsing those straight into the models therefore handed the whole
    application UTC values it then compared against a local ``datetime.now()``,
    adding the local UTC offset to every age and every displayed time. The
    Games header could never read fresher than "scanned 1h ago" in BST (2h in
    CEST) however recent the scan, and west of Greenwich the difference went
    negative - "scanned -300m ago" at UTC-5. Backup timestamps were displayed
    an offset out for the same reason.

    Converting here, at the single boundary where stored strings become
    datetimes, makes every model field naive local - which is what
    ``models.py``'s own ``datetime.now()`` defaults already are, and what every
    consumer already assumed.

    Deliberately not exception-tolerant: a value that will not parse is a
    corrupt row, and the previous behaviour was to raise. Callers that tolerate
    NULL keep their own guards.
    """
    value = raw if isinstance(raw, datetime) else datetime.fromisoformat(raw)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone().replace(tzinfo=None)


# Thread-safety lock for singleton pattern (free-threading Python 3.14+)
_db_manager_lock = threading.Lock()

# Rollback detection thresholds
# A (dll_filename, version) is flagged when >= THRESHOLD distinct games rolled back
# to it within WINDOW_DAYS after updating to a version newer than it.
ROLLBACK_FLAG_THRESHOLD = 2
ROLLBACK_WINDOW_DAYS = 2.0

# Shared SQLite pragmas applied to EVERY connection (thread-local and
# schema-setup). Single source of truth for connection tuning so the two paths
# can never drift apart.
#
# journal_mode=WAL is deliberately NOT here: it is a PERSISTENT database-file
# setting (it survives once written), so it is set exactly once during schema
# creation and does not need re-applying on every connection.
_CONNECTION_PRAGMAS = (
    "PRAGMA busy_timeout=5000;"     # wait up to 5s for a lock instead of instant SQLITE_BUSY
    "PRAGMA synchronous=NORMAL;"    # safe under WAL, far fewer fsyncs than FULL
    "PRAGMA cache_size=-8000;"      # 8MB page cache (negative value == KiB)
    "PRAGMA mmap_size=134217728;"   # 128MB memory-mapped I/O
    "PRAGMA temp_store=MEMORY;"     # keep temp b-trees in RAM
    "PRAGMA foreign_keys=ON;"       # enforce ON DELETE CASCADE (off by default in SQLite)
    # Bound the work ANALYZE / PRAGMA optimize may do per index (approximate
    # stats are as good as exact ones for the planner), so optimize is cheap
    # enough to run at startup and on close.
    "PRAGMA analysis_limit=400;"
)

# Statement-cache size for every connection. The default (128) is smaller than
# the number of distinct statements this module issues over a session; with the
# json_each IN-list form the statement text is constant, so a hit is reliable.
_CACHED_STATEMENTS = 256


def _json_list(values: Iterable[Any]) -> str:
    """Encode an IN-list as a JSON array TEXT parameter for ``json_each(?)``.

    Returned as ``str`` deliberately: a ``bytes`` parameter binds as a BLOB,
    and SQLite 3.45+ reads a BLOB argument to json_each as JSONB, not JSON text.
    """
    return msgspec.json.encode(list(values)).decode()


# FTS5 sync triggers for steam_apps. Shared by schema creation, the #246
# migration and replace_steam_apps (which drops them for a bulk reload and
# rebuilds the index in one pass instead of firing a trigger per row).
_STEAM_FTS_TRIGGER_NAMES = ("steam_apps_ai", "steam_apps_ad", "steam_apps_au")
_STEAM_FTS_TRIGGERS_SQL = (
    """
    CREATE TRIGGER IF NOT EXISTS steam_apps_ai AFTER INSERT ON steam_apps BEGIN
        INSERT INTO steam_apps_fts(rowid, name, name_search)
        VALUES (new.appid, new.name, new.name_search);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS steam_apps_ad AFTER DELETE ON steam_apps BEGIN
        INSERT INTO steam_apps_fts(steam_apps_fts, rowid, name, name_search)
        VALUES ('delete', old.appid, old.name, old.name_search);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS steam_apps_au AFTER UPDATE ON steam_apps BEGIN
        INSERT INTO steam_apps_fts(steam_apps_fts, rowid, name, name_search)
        VALUES ('delete', old.appid, old.name, old.name_search);
        INSERT INTO steam_apps_fts(rowid, name, name_search)
        VALUES (new.appid, new.name, new.name_search);
    END
    """,
)

# The FTS5 table definition, shared by schema creation and the migration.
# prefix='2 3' builds extra prefix indexes so the search's trailing ``word*``
# term is an index lookup for the short prefixes typed first ("st*", "sta*")
# instead of a scan over every token. Changing this layout requires bumping
# STEAM_FTS_SCHEMA_VERSION so existing installs rebuild.
_STEAM_FTS_CREATE_SQL = """
    CREATE VIRTUAL TABLE IF NOT EXISTS steam_apps_fts USING fts5(
        name,
        name_search,
        content='steam_apps',
        content_rowid='appid',
        prefix='2 3'
    )
"""


def _apply_connection_pragmas(conn: sqlite3.Connection) -> None:
    """Apply the shared performance/safety pragmas to a sync sqlite3 connection.

    ``executescript`` runs the pragmas outside any transaction (it implicitly
    commits first), which is required for ``foreign_keys`` to take effect.
    """
    conn.executescript(_CONNECTION_PRAGMAS)


def merge_games_by_name(games: list[Game]) -> list[MergedGame]:
    """Merge games with same name (case-insensitive) into MergedGame entries.

    Args:
        games: List of Game objects to merge

    Returns:
        List of MergedGame objects, each representing one or more games
    """
    from collections import defaultdict

    # Group by lowercase name
    name_groups: dict[str, list[Game]] = defaultdict(list)
    for game in games:
        name_groups[game.name.lower()].append(game)

    merged = []
    for name_lower, group in name_groups.items():
        if len(group) == 1:
            # Single game, wrap in MergedGame for consistency
            game = group[0]
            merged.append(MergedGame(
                primary_game=game,
                all_game_ids=[game.id],
                all_paths=[game.path],
            ))
        else:
            # Multiple games with same name - merge
            primary = group[0]  # Use first as primary
            merged.append(MergedGame(
                primary_game=primary,
                all_game_ids=[g.id for g in group],
                all_paths=[g.path for g in group],
            ))

    return merged


# ---------------------------------------------------------------------------
# Orphaned-backup identity derivation
# ---------------------------------------------------------------------------
# A backup is "orphaned" when its game_dlls / games rows were deleted (game
# removed / rescanned / unlinked) WITHOUT the ON DELETE CASCADE firing, leaving
# the dll_backups row alive with a dangling game_dll_id. Such rows are counted
# by the global stats query (raw dll_backups) but dropped by every INNER-JOIN
# grouped query, making them invisible AND unmanageable in the per-game view.
#
# The only identity left on the surviving row is backup_path, so we recover a
# readable game label + original dll filename/type from it. Backups are written
# next to the original DLL with a mangled suffix, so the original filename is
# simply backup_path re-suffixed to ".dll".

# Launcher "library container" markers: the path segment immediately AFTER a
# marker sequence is the game's own folder. Matched case-insensitively on
# normalised ("/") separators. Most-specific first.
_LIBRARY_MARKERS: tuple[tuple[str, ...], ...] = (
    ("steamapps", "common"),          # Steam
    ("gog galaxy", "games"),          # GOG Galaxy
    ("ubisoft game launcher", "games"),
    ("ubisoft", "games"),             # Ubisoft Connect
    ("epic games",),                  # Epic Games Store
    ("ea games",),                    # EA app / Origin
    ("origin games",),
    ("xboxgames",),                   # Xbox / Game Pass
    ("modifiablewindowsapps",),       # Xbox (WindowsApps mount)
)

# Generic engine/binary folders skipped by the "deepest meaningful directory"
# fallback used when no launcher marker matches.
_GENERIC_PATH_SEGMENTS: frozenset[str] = frozenset({
    "binaries", "win64", "win32", "win", "x64", "x86", "thirdparty",
    "third_party", "plugins", "marketplace", "streamline", "engine", "bin",
    "retail", "shipping", "content", "game", "mods", "dll", "dlls", "redist",
    "system", "release", "debug",
})


def _derive_orphan_game_label(backup_path: str) -> str:
    """Recover a readable game label from an orphaned backup's stored path.

    Best-effort — the path is the only surviving identity:
      1. If a known launcher library marker (e.g. ``steamapps/common``) is
         present, the segment immediately after it is the game folder. This is
         correct for the overwhelming majority of real installs.
      2. Otherwise, the deepest path segment that is not a generic engine/binary
         folder (``Binaries``, ``Win64`` ...).
      3. Otherwise the file's parent directory, then its stem.

    The raw folder token is run through :func:`prettify_display_name` so
    run-together names ("MarvelRivals") read as titles ("Marvel Rivals").
    """
    if not backup_path:
        return "Unknown game"

    parts = [p for p in PurePath(backup_path.replace("\\", "/")).parts if p not in ("/", "")]
    if not parts:
        return "Unknown game"
    lowered = [p.lower().rstrip("/").rstrip(":") for p in parts]
    last_dir_idx = len(parts) - 2  # exclude the filename at parts[-1]

    folder: str | None = None

    # Tier 1: launcher library markers -> segment right after the marker.
    for marker in _LIBRARY_MARKERS:
        n = len(marker)
        for i in range(len(lowered) - n + 1):
            if tuple(lowered[i:i + n]) == marker:
                cand = i + n
                if cand <= last_dir_idx:  # a real directory, not the filename
                    folder = parts[cand]
                    break
        if folder:
            break

    # Tier 2: deepest non-generic directory.
    if folder is None and last_dir_idx >= 0:
        for idx in range(last_dir_idx, -1, -1):
            if lowered[idx] not in _GENERIC_PATH_SEGMENTS and not parts[idx].endswith(":"):
                folder = parts[idx]
                break

    # Tier 3: parent dir, then filename stem.
    if folder is None:
        if last_dir_idx >= 0:
            folder = parts[last_dir_idx]
        else:
            folder = PurePath(parts[-1]).stem or "Unknown game"

    return prettify_display_name(folder) or folder


def _derive_orphan_dll_filename(backup_path: str) -> str:
    """Recover the original DLL filename from an orphaned backup path.

    Backups live next to the original DLL with a mangled suffix, so the original
    filename is the backup path re-suffixed to ``.dll`` (matches the restore
    path derivation in ``backup_manager.restore_dll_from_backup``).
    """
    if not backup_path:
        return "unknown.dll"
    return PurePath(backup_path.replace("\\", "/")).with_suffix(".dll").name


def _derive_orphan_dll_type(dll_filename: str) -> str:
    """Classify a derived DLL filename via the shared DLL_TYPE_MAP."""
    return DLL_TYPE_MAP.get(dll_filename.lower(), "Unknown DLL")


def _orphan_group_id(group_label: str) -> int:
    """Deterministic SYNTHETIC NEGATIVE game id for an orphan group.

    Negative so it can never collide with a real (positive, AUTOINCREMENT)
    ``games.id``; stable across calls (crc32 of the label); distinct per label.
    The UI treats these ids opaquely (art lookup misses -> folder-icon fallback;
    restore-all is not offered for orphans). ``0`` is remapped to ``-1``.
    """
    h = zlib.crc32(group_label.encode("utf-8")) & 0x7FFFFFFF
    return -(h or 1)


class DatabaseManager:
    """
    Singleton database manager for DLSS Updater
    Handles all database operations with async wrappers
    """
    _instance = None

    def __new__(cls):
        # Thread-safe singleton for free-threaded Python 3.14+
        # Always acquire lock first - outer check is NOT safe without GIL
        with _db_manager_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if not hasattr(self, 'initialized'):
            self.db_path = APP_CONFIG_DIR / "games.db"
            self.initialized = False

            # Thread-local storage for sync operations (connection reuse)
            self._thread_local = threading.local()

            # Registry of every live thread-local connection, so close() can
            # release ALL of them (not just the calling thread's) and so a
            # connection whose owner thread has exited (anyio retires idle
            # workers) is closed instead of leaking with the registry's ref.
            # Keyed by id(conn) -> (owner thread, conn). Guarded by a plain
            # threading.Lock: touched only on connect/close, never per query.
            self._conn_registry_lock = threading.Lock()
            self._conn_registry: dict[int, tuple[threading.Thread, sqlite3.Connection]] = {}
            # Bumped by close(); a thread-local connection opened under an older
            # generation was closed from another thread and must be reopened.
            self._conn_generation = 0

            logger.info(f"Database path: {self.db_path}")

    async def initialize(self):
        """Initialize database schema"""
        if self.initialized:
            return

        await anyio.to_thread.run_sync(self._create_schema, limiter=thread_io)

        self.initialized = True
        logger.info("Database schema initialized successfully")

    async def ensure_pool(self):
        """Compatibility shim: make sure the schema exists.

        There is no connection pool any more (the aiosqlite pool was created
        but never used for a query, and has been removed). Every query goes
        through ``_get_thread_connection()`` on a worker thread. Kept because
        UI views still call it before their first load; after startup it is a
        single attribute check.
        """
        if not self.initialized:
            await self.initialize()

    def _new_connection(self, *, cross_thread_close: bool = False) -> sqlite3.Connection:
        """
        Open a fresh sync connection with the shared pragma set already applied.

        EVERY sync connection in this module must be opened through here. SQLite
        defaults ``foreign_keys`` OFF *per connection*, so a bare ``sqlite3.connect``
        silently skips every ``ON DELETE CASCADE`` in the schema — that is exactly
        how orphaned ``dll_backups`` / ``update_history`` rows were produced — and
        also gets ``busy_timeout=0``, i.e. an instant SQLITE_BUSY the moment a
        genuine concurrent writer holds the lock (free-threaded Python 3.14).

        Deliberately does NOT set ``row_factory``: every caller indexes rows
        positionally, so the default (fastest) tuple factory is kept.

        ``cross_thread_close`` disables sqlite3's same-thread check. Only the
        thread-local connections use it, and only so that close() and the
        dead-thread reaper may CLOSE them from another thread; each one is still
        only ever queried by the thread that owns it.
        """
        conn = sqlite3.connect(
            str(self.db_path),
            cached_statements=_CACHED_STATEMENTS,
            check_same_thread=not cross_thread_close,
        )
        _apply_connection_pragmas(conn)
        return conn

    def _get_thread_connection(self) -> sqlite3.Connection:
        """
        Get a thread-local reusable connection for sync operations.
        Reuses connection within the same thread to reduce overhead.

        Transaction contract for callers: the connection is shared by every
        operation that runs on this thread, so a method that writes must end
        with ``commit()`` or ``rollback()`` on every path (never leave an
        implicit transaction open), and must NOT ``close()`` it.
        """
        local = self._thread_local
        conn = getattr(local, 'connection', None)
        if conn is not None and getattr(local, 'generation', -1) == self._conn_generation:
            return conn

        conn = self._new_connection(cross_thread_close=True)
        local.connection = conn
        local.generation = self._conn_generation
        self._register_connection(conn)
        return conn

    def _register_connection(self, conn: sqlite3.Connection) -> None:
        """Track a new thread-local connection; reap ones whose thread died."""
        me = threading.current_thread()
        dead: list[sqlite3.Connection] = []
        with self._conn_registry_lock:
            for key, (owner, other) in list(self._conn_registry.items()):
                if not owner.is_alive():
                    dead.append(other)
                    del self._conn_registry[key]
            self._conn_registry[id(conn)] = (me, conn)
        for other in dead:
            try:
                other.close()
            except Exception as e:
                logger.debug(f"Error closing connection of exited thread: {e}")

    def _close_thread_connection(self):
        """
        Close thread-local connection if it exists.

        Thread-safe: Only affects the calling thread's connection.
        Should be called when a thread is about to exit or during cleanup.
        """
        conn = getattr(self._thread_local, 'connection', None)
        if conn is None:
            return
        with self._conn_registry_lock:
            self._conn_registry.pop(id(conn), None)
        try:
            conn.close()
        except Exception as e:
            logger.debug(f"Error closing thread-local connection: {e}")
        finally:
            self._thread_local.connection = None

    def _close_all_connections_sync(self) -> int:
        """Run ``PRAGMA optimize`` and close EVERY registered connection.

        Bumps the generation first, so any thread that touches the database
        afterwards transparently opens a fresh connection instead of hitting
        "Cannot operate on a closed database".
        """
        with self._conn_registry_lock:
            self._conn_generation += 1
            conns = [c for _owner, c in self._conn_registry.values()]
            self._conn_registry.clear()

        closed = 0
        for conn in conns:
            try:
                # SQLite's recommendation: optimize just before closing each
                # connection. Usually a no-op; bounded by analysis_limit.
                conn.execute("PRAGMA optimize")
            except Exception as e:
                logger.debug(f"PRAGMA optimize on close failed: {e}")
            try:
                conn.close()
                closed += 1
            except Exception as e:
                logger.debug(f"Error closing connection: {e}")
        self._thread_local.connection = None
        return closed

    async def close(self):
        """
        Close every thread-local connection (all threads, not only the caller's).

        Safe to call more than once, and the manager stays usable afterwards:
        the next query on any thread opens a new connection.
        """
        closed = await anyio.to_thread.run_sync(self._close_all_connections_sync, limiter=thread_io)
        logger.info(f"Database connections closed ({closed} released)")

    @contextmanager
    def read_snapshot_sync(self) -> Generator[sqlite3.Connection]:
        """Run several reads on this thread against ONE consistent snapshot.

        Every ``*_sync`` read called inside the block uses this thread's
        connection, so wrapping them in a deferred ``BEGIN`` makes them see the
        same committed state (WAL readers never block writers). Re-entrant: an
        already-open transaction is simply reused.
        """
        conn = self._get_thread_connection()
        if conn.in_transaction:
            yield conn
            return
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            try:
                conn.commit()  # read-only: just releases the snapshot
            except Exception:
                conn.rollback()

    def optimize_sync(self) -> None:
        """Refresh planner statistics where they have gone stale.

        Call after bulk writes (a full scan, a settings import, a Steam app list
        reload). ``0x10002`` = check every table, not just ones this connection
        has queried; ``analysis_limit`` keeps it cheap.
        """
        try:
            self._get_thread_connection().execute("PRAGMA optimize=0x10002")
        except Exception as e:
            logger.debug(f"PRAGMA optimize failed: {e}")

    async def optimize(self) -> None:
        """Async wrapper for :meth:`optimize_sync`."""
        await anyio.to_thread.run_sync(self.optimize_sync, limiter=thread_io)

    def _create_schema(self):
        """Create database schema (runs in thread)"""
        conn = self._new_connection()  # Dedicated short-lived connection for schema setup
        cursor = conn.cursor()

        try:
            # Enable WAL mode for better write performance. journal_mode is a
            # persistent DB-file setting, so it is set here once (not in the
            # shared pragma helper, which _new_connection has already applied).
            cursor.execute("PRAGMA journal_mode=WAL")

            # Games table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS games (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    path TEXT NOT NULL UNIQUE,
                    launcher TEXT NOT NULL,
                    steam_app_id INTEGER,
                    last_scanned TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # DLLs found in games
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS game_dlls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id INTEGER NOT NULL,
                    dll_type TEXT NOT NULL,
                    dll_filename TEXT NOT NULL,
                    dll_path TEXT NOT NULL UNIQUE,
                    current_version TEXT,
                    detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    missing_at TIMESTAMP,
                    FOREIGN KEY (game_id) REFERENCES games(id) ON DELETE CASCADE
                )
            """)

            # Backup metadata
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS dll_backups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_dll_id INTEGER NOT NULL,
                    backup_path TEXT NOT NULL,
                    original_version TEXT,
                    backup_created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    backup_size INTEGER,
                    is_active BOOLEAN DEFAULT 1,
                    FOREIGN KEY (game_dll_id) REFERENCES game_dlls(id) ON DELETE CASCADE
                )
            """)

            # Update history
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS update_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_dll_id INTEGER NOT NULL,
                    from_version TEXT,
                    to_version TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    success BOOLEAN NOT NULL,
                    FOREIGN KEY (game_dll_id) REFERENCES game_dlls(id) ON DELETE CASCADE
                )
            """)

            # Steam image cache
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS steam_images (
                    steam_app_id INTEGER PRIMARY KEY,
                    image_url TEXT NOT NULL,
                    local_path TEXT,
                    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    fetch_failed BOOLEAN DEFAULT 0
                )
            """)

            # Steam app list cache (for name-based lookup) - LEGACY table, kept for migration
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS steam_app_list (
                    app_id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Steam apps table with FTS5 for high-performance name search
            # Eliminates ~20-30 MB in-memory index (207K+ entries)
            #
            # Three name forms are stored (issue #246):
            #   name             - raw Steam title (e.g. "S.T.A.L.K.E.R. 2: Heart of Chornobyl")
            #   name_normalized  - space-less normalized form ("stalker2heartofchornobyl"),
            #                      ONLY for exact-match lookup (get_steam_app_by_name)
            #   name_search      - normalized form that KEEPS spaces
            #                      ("stalker 2 heart of chornobyl") so FTS5 tokenizes it
            #                      into real word tokens that multi-word prefix queries hit.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS steam_apps (
                    appid INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    name_normalized TEXT NOT NULL,
                    name_search TEXT NOT NULL DEFAULT ''
                )
            """)

            # FTS5 virtual table for full-text search on Steam app names.
            # content='steam_apps' means FTS5 stores only the index, not the content.
            # content_rowid='appid' links FTS5 rows to steam_apps.appid.
            # Indexes name (raw) + name_search (spaced normalized) — NOT name_normalized,
            # whose space-less single giant token is useless for word-level search.
            cursor.execute(_STEAM_FTS_CREATE_SQL)

            # Triggers to keep FTS5 index in sync with steam_apps table
            for trigger_sql in _STEAM_FTS_TRIGGERS_SQL:
                cursor.execute(trigger_sql)

            # Search history table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS search_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    query TEXT NOT NULL,
                    launcher TEXT,
                    result_count INTEGER DEFAULT 0,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Personal game ignore list
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ignored_games (
                    game_id INTEGER PRIMARY KEY,
                    ignored_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (game_id) REFERENCES games(id) ON DELETE CASCADE
                )
            """)

            # Per-game DLSS preset overrides (SR/RR/FG) applied via NvAPI
            # per-application profiles. One row per game; the resolved exe is
            # cached here so the resolver can short-circuit on subsequent loads.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS game_dlss_presets (
                    game_id INTEGER PRIMARY KEY,
                    exe_name TEXT NOT NULL,
                    exe_path TEXT NOT NULL,
                    sr TEXT NOT NULL DEFAULT 'default',
                    rr TEXT NOT NULL DEFAULT 'default',
                    fg TEXT NOT NULL DEFAULT 'default',
                    profile_name TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (game_id) REFERENCES games(id) ON DELETE CASCADE
                )
            """)

            # Migration: Add resolution_source column if missing
            try:
                cursor.execute("ALTER TABLE games ADD COLUMN resolution_source TEXT")
                logger.info("Migration: Added resolution_source column to games table")
            except sqlite3.OperationalError:
                pass  # Column already exists

            # Migration: Manual Steam resolution override columns (issue #202).
            # These are never written by the scanner/upsert, so a manual link
            # survives rescans. override_steam_app_id drives image + identity and
            # excludes the game from the global updater; display_name_override is
            # the user-facing title while the folder-derived `name` stays the key.
            try:
                cursor.execute("ALTER TABLE games ADD COLUMN override_steam_app_id INTEGER")
                logger.info("Migration: Added override_steam_app_id column to games table")
            except sqlite3.OperationalError:
                pass  # Column already exists
            try:
                cursor.execute("ALTER TABLE games ADD COLUMN display_name_override TEXT")
                logger.info("Migration: Added display_name_override column to games table")
            except sqlite3.OperationalError:
                pass  # Column already exists

            # Migration: missing_at on game_dlls (issue #281).
            #
            # A DLL record whose file is gone but which still holds a restorable
            # backup cannot be deleted (the CASCADE would take the backup with
            # it), yet it must stop being an update target — otherwise every run
            # retries a path a game patch relocated and reports it as an error.
            # Marking rather than deleting also makes the state REVERSIBLE,
            # which is what lets this be safe on a removable/network drive that
            # is merely offline: the mark is cleared the moment the path is
            # discovered again (see the upserts' ON CONFLICT clauses).
            try:
                cursor.execute("ALTER TABLE game_dlls ADD COLUMN missing_at TIMESTAMP")
                logger.info("Migration: Added missing_at column to game_dlls table")
            except sqlite3.OperationalError:
                pass  # Column already exists

            # Migration: on-disk fingerprint of each DLL (st_mtime_ns, st_size).
            #
            # Lets the version refresh skip the PE parse for every DLL whose file
            # is byte-for-byte where we last read it (batch_refresh_dll_versions_sync,
            # and the scanner via get_dll_fingerprints_sync). Both NULL means
            # "unknown, read the file", which is what every pre-existing row gets.
            game_dll_columns = {
                row[1] for row in cursor.execute("PRAGMA table_info(game_dlls)").fetchall()
            }
            for column in ("file_mtime_ns", "file_size"):
                if column not in game_dll_columns:
                    cursor.execute(f"ALTER TABLE game_dlls ADD COLUMN {column} INTEGER")
                    logger.info(f"Migration: Added {column} column to game_dlls table")

            # Migration: Rollback detection columns on dll_backups
            try:
                cursor.execute("ALTER TABLE dll_backups ADD COLUMN restored_at TIMESTAMP")
                logger.info("Migration: Added restored_at column to dll_backups table")
            except sqlite3.OperationalError:
                pass  # Column already exists
            try:
                cursor.execute("ALTER TABLE dll_backups ADD COLUMN post_update_version TEXT")
                logger.info("Migration: Added post_update_version column to dll_backups table")
            except sqlite3.OperationalError:
                pass  # Column already exists

            # Migration: "added file" marker on dll_backups.
            #
            # Until FSR 4 the updater only ever REPLACED a DLL a game already had,
            # so every backup row meant "here is the file that was there before".
            # Upgrading an FSR 3.1 game to FSR 4 requires *adding* component DLLs
            # the game never shipped, and those have no previous version to keep.
            #
            # A row with was_added=1 records the creation itself: backup_path holds
            # the path of the file we created (never a copy, since there was
            # nothing to copy), and restoring it means DELETING that file rather
            # than copying anything back. Defaulting to 0 keeps every pre-existing
            # row meaning exactly what it always meant.
            try:
                cursor.execute("ALTER TABLE dll_backups ADD COLUMN was_added BOOLEAN DEFAULT 0")
                logger.info("Migration: Added was_added column to dll_backups table")
            except sqlite3.OperationalError:
                pass  # Column already exists

            # One-time migration: mark existing Steam-launcher games with app IDs as manifest-resolved
            cursor.execute("""
                UPDATE games SET resolution_source = 'manifest'
                WHERE launcher = 'Steam' AND steam_app_id IS NOT NULL AND resolution_source IS NULL
            """)

            # Redundant indexes dropped (each is a left prefix of another index
            # or of the PRIMARY KEY, so it only cost write amplification):
            #   idx_game_dlls_game_id       -> idx_game_dlls_game_type (game_id, dll_type)
            #   idx_dll_backups_game_dll_id -> idx_dll_backups_game_dll_active (game_dll_id, is_active)
            #   idx_game_dlss_presets_game  -> game_id IS the INTEGER PRIMARY KEY (rowid)
            #   idx_games_launcher          -> idx_games_launcher_name (launcher, name, ...)
            #   idx_games_name              -> idx_games_name_launcher (name NOCASE, launcher)
            #   idx_dll_backups_active      -> replaced by the partial
            #                                  idx_dll_backups_active_created below; a
            #                                  boolean index never beat a table scan.
            for redundant in (
                "idx_game_dlls_game_id",
                "idx_dll_backups_game_dll_id",
                "idx_game_dlss_presets_game",
                "idx_games_launcher",
                "idx_games_name",
                "idx_dll_backups_active",
            ):
                cursor.execute(f"DROP INDEX IF EXISTS {redundant}")

            # Create indexes
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_games_steam_app_id ON games(steam_app_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_games_resolution_source ON games(resolution_source)")
            # Serves "ORDER BY launcher, name" (game list loads) without a sort, and
            # the GROUP BY name, launcher, steam_app_id of the grouped variant.
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_games_launcher_name ON games(launcher, name, steam_app_id)"
            )
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_game_dlls_dll_type ON game_dlls(dll_type)")
            # Composite index for queries filtering by game_id AND dll_type
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_game_dlls_game_type ON game_dlls(game_id, dll_type)")
            # Composite index for backup queries that filter by game_dll_id AND is_active
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_dll_backups_game_dll_active ON dll_backups(game_dll_id, is_active)")
            # Every backup listing is "WHERE is_active = 1 ORDER BY backup_created_at
            # DESC" (paginated/all-backups/orphans); a partial index walks them in
            # order with no temp B-tree, and only holds the live rows.
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_dll_backups_active_created "
                "ON dll_backups(backup_created_at DESC) WHERE is_active = 1"
            )
            # Index for rollback flag detection (filter by restored_at IS NOT NULL)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_dll_backups_restored_at ON dll_backups(restored_at) WHERE restored_at IS NOT NULL")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_update_history_game_dll_id ON update_history(game_dll_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_steam_name ON steam_app_list(name COLLATE NOCASE)")

            # Index for fast exact match lookups on normalized names (spaceless)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_steam_apps_normalized ON steam_apps(name_normalized)")

            # Search-related indexes for fast game name lookups
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_games_name_launcher ON games(name COLLATE NOCASE, launcher)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_search_history_timestamp ON search_history(timestamp DESC)")
            # The search-history dedup is "query = ? COLLATE NOCASE"; this makes it
            # an index probe instead of a LOWER(query) table scan.
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_search_history_query_nocase "
                "ON search_history(query COLLATE NOCASE)"
            )

            # Steam apps FTS schema migration (issue #246).
            # Existing installs have an FTS index over (name, name_normalized) where
            # name_normalized is a single space-less token — multi-word / punctuated
            # queries can never match. Upgrade in place: add name_search, rebuild FTS
            # over (name, name_search). Uses PRAGMA user_version as the schema marker
            # (unused elsewhere in this DB). No re-download required.
            self._migrate_steam_fts_schema(cursor)

            conn.commit()

            # Gather stats for any table whose stats are missing or stale
            # (0x10002: consider every table, not only ones this connection
            # queried). Bounded by analysis_limit, so cheap on every startup.
            try:
                cursor.execute("PRAGMA optimize=0x10002")
            except sqlite3.Error as e:
                logger.debug(f"PRAGMA optimize after schema setup failed: {e}")
            logger.info("Database schema created successfully")

        except Exception as e:
            logger.error(f"Error creating database schema: {e}", exc_info=True)
            conn.rollback()
            raise
        finally:
            conn.close()

    # Steam apps FTS schema version. Bumped when the FTS index layout changes so
    # existing installs rebuild instead of silently keeping a broken index.
    #   v0 -> pre-#246: FTS over (name, name_normalized) [space-less giant token]
    #   v1 -> #246: FTS over (name, name_search) [normalized WITH spaces]
    #   v2 -> Dec 2026: same columns plus prefix='2 3' prefix indexes
    STEAM_FTS_SCHEMA_VERSION = 2

    def _migrate_steam_fts_schema(self, cursor: sqlite3.Cursor) -> None:
        """Upgrade the Steam apps FTS index in place (issue #246).

        Idempotent and keyed off PRAGMA user_version. For a brand-new DB the
        steam_apps/FTS tables were just created with the current layout and this
        is a no-op rebuild over zero rows. For a pre-#246 install it:
          1. adds the name_search column to steam_apps,
          2. backfills name_search from the raw name (normalized, spaces kept),
          3. drops and recreates the FTS virtual table + triggers over
             (name, name_search),
          4. rebuilds the FTS index from the content table.

        Runs on the schema-setup thread; no network access, so offline installs
        are fixed too. The heavy path (backfill of ~200K rows) only executes once
        because user_version is stamped afterwards.
        """
        try:
            current_version = cursor.execute("PRAGMA user_version").fetchone()[0]
        except Exception:
            current_version = 0

        if current_version >= self.STEAM_FTS_SCHEMA_VERSION:
            return

        logger.info(
            f"Migrating Steam apps FTS index to schema v{self.STEAM_FTS_SCHEMA_VERSION} "
            f"(from v{current_version}) — issue #246"
        )

        # 1. Drop the stale FTS table + triggers FIRST so the backfill UPDATE below
        #    doesn't fire the old (name, name_normalized) triggers against a table
        #    we're about to discard anyway.
        cursor.execute("DROP TRIGGER IF EXISTS steam_apps_ai")
        cursor.execute("DROP TRIGGER IF EXISTS steam_apps_ad")
        cursor.execute("DROP TRIGGER IF EXISTS steam_apps_au")
        cursor.execute("DROP TABLE IF EXISTS steam_apps_fts")

        # 2. Ensure the name_search column exists on steam_apps.
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(steam_apps)").fetchall()}
        if "name_search" not in columns:
            cursor.execute("ALTER TABLE steam_apps ADD COLUMN name_search TEXT NOT NULL DEFAULT ''")

        # 3. Backfill name_search wherever it is still empty (recompute from raw name).
        #    Single source of truth: normalize_search_name (keeps spaces) — must match
        #    the index-build path in steam_integration.download_steam_app_list.
        rows = cursor.execute(
            "SELECT appid, name FROM steam_apps WHERE name_search = '' OR name_search IS NULL"
        ).fetchall()
        if rows:
            updates = [(normalize_search_name(name), appid) for appid, name in rows]
            cursor.executemany(
                "UPDATE steam_apps SET name_search = ? WHERE appid = ?", updates
            )
            logger.info(f"Backfilled name_search for {len(updates)} Steam apps")

        # 4. Recreate the FTS virtual table + triggers over (name, name_search).
        cursor.execute(_STEAM_FTS_CREATE_SQL)
        for trigger_sql in _STEAM_FTS_TRIGGERS_SQL:
            cursor.execute(trigger_sql)

        # 5. Rebuild the FTS index from the content table in one shot.
        cursor.execute("INSERT INTO steam_apps_fts(steam_apps_fts) VALUES('rebuild')")

        # Stamp the schema version so this only runs once.
        cursor.execute(f"PRAGMA user_version = {self.STEAM_FTS_SCHEMA_VERSION}")
        logger.info("Steam apps FTS index migration complete")

    # ===== Game Operations =====

    async def mark_games_scanned(self, game_ids: list[int]) -> int:
        """Stamp ``last_scanned`` on games that were just re-verified on disk.

        Until this existed, only the two game upserts wrote that column, so a
        full library scan was the only thing that could move the Games header's
        "scanned Xd ago". The refresh button re-reads every known DLL from the
        filesystem (GamesView.refresh_all_badges) - which is exactly the
        freshness that line reports - yet the counter never budged however
        often it was pressed.

        Returns the number of rows stamped.
        """
        if not game_ids:
            return 0
        return await anyio.to_thread.run_sync(
            self._mark_games_scanned, game_ids, limiter=thread_io
        )

    def _mark_games_scanned(self, game_ids: list[int]) -> int:
        """Stamp last_scanned (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            in_json = _json_list(game_ids)
            cursor.execute(
                """
                UPDATE games
                SET last_scanned = CURRENT_TIMESTAMP
                WHERE id IN (SELECT value FROM json_each(?))
                """,
                game_ids,
            )
            conn.commit()
            return cursor.rowcount
        except Exception as e:
            logger.error(f"Error stamping last_scanned: {e}", exc_info=True)
            conn.rollback()
            return 0

    async def upsert_game(self, game_data: dict[str, Any]) -> Game | None:
        """Insert or update game record"""
        return await anyio.to_thread.run_sync(self._upsert_game, game_data, limiter=thread_io)

    def _upsert_game(self, game_data: dict[str, Any]) -> Game | None:
        """Upsert game (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                INSERT INTO games (name, path, launcher, steam_app_id, resolution_source, last_scanned)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(path) DO UPDATE SET
                    name = excluded.name,
                    steam_app_id = COALESCE(excluded.steam_app_id, games.steam_app_id),
                    resolution_source = CASE
                        WHEN excluded.steam_app_id IS NOT NULL THEN excluded.resolution_source
                        ELSE games.resolution_source
                    END,
                    last_scanned = CURRENT_TIMESTAMP
                RETURNING *
            """, (
                game_data['name'],
                game_data['path'],
                game_data['launcher'],
                game_data.get('steam_app_id'),
                game_data.get('resolution_source')
            ))

            row = cursor.fetchone()
            conn.commit()

            if row:
                return Game(
                    id=row[0],
                    name=row[1],
                    path=row[2],
                    launcher=row[3],
                    steam_app_id=row[4],
                    last_scanned=db_timestamp(row[5]),
                    created_at=db_timestamp(row[6]),
                    resolution_source=row[7] if len(row) > 7 else None,
                    # override columns are never set by upsert; default to None
                    override_steam_app_id=row[8] if len(row) > 8 else None,
                    display_name_override=row[9] if len(row) > 9 else None,
                )
            return None

        except Exception as e:
            logger.error(f"Error upserting game: {e}", exc_info=True)
            conn.rollback()
            return None
        # Note: Don't close thread-local connection - it's reused

    async def get_games_grouped_by_launcher(self) -> dict[str, list[Game]]:
        """Get all games grouped by launcher"""
        return await anyio.to_thread.run_sync(self._get_games_grouped_by_launcher, limiter=thread_io)

    def _get_games_grouped_by_launcher(self) -> dict[str, list[Game]]:
        """Get games grouped by launcher (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT
                    MIN(id) as id,
                    name,
                    MIN(path) as path,
                    launcher,
                    steam_app_id,
                    MAX(last_scanned) as last_scanned,
                    MIN(created_at) as created_at,
                    resolution_source,
                    MAX(override_steam_app_id) as override_steam_app_id,
                    MAX(display_name_override) as display_name_override
                FROM games
                GROUP BY name, launcher, steam_app_id
                ORDER BY launcher, name
            """)

            games_by_launcher = {}
            for row in cursor:  # Direct iteration instead of fetchall()
                game = Game(
                    id=row[0],
                    name=row[1],
                    path=row[2],
                    launcher=row[3],
                    steam_app_id=row[4],
                    last_scanned=db_timestamp(row[5]),
                    created_at=db_timestamp(row[6]),
                    resolution_source=row[7],
                    override_steam_app_id=row[8],
                    display_name_override=row[9]
                )

                if game.launcher not in games_by_launcher:
                    games_by_launcher[game.launcher] = []
                games_by_launcher[game.launcher].append(game)

            return self._drop_hidden_games(games_by_launcher)

        except Exception as e:
            logger.error(f"Error getting games by launcher: {e}", exc_info=True)
            return {}

    @staticmethod
    def _drop_hidden_games(games_by_launcher: dict[str, list[Game]]) -> dict[str, list[Game]]:
        """Hide games in switched-off Steam libraries and in removed folders.

        The rows stay in the database, so their backups remain restorable and
        the games come straight back when the folder does.
        """
        from dlss_updater.launcher_folders import hidden_game_filter

        is_hidden = hidden_game_filter()
        if is_hidden is None:
            return games_by_launcher
        kept = {
            name: [game for game in games if not is_hidden(name, game.path)]
            for name, games in games_by_launcher.items()
        }
        return {name: games for name, games in kept.items() if games}

    async def get_all_games_by_launcher(self) -> dict[str, list[Game]]:
        """Get all games grouped by launcher without merging duplicates.

        Unlike get_games_grouped_by_launcher(), this returns ALL game records
        even if they have the same name. Use merge_games_by_name() in UI layer
        to properly merge while preserving all paths.
        """
        return await anyio.to_thread.run_sync(self._get_all_games_by_launcher, limiter=thread_io)

    def _get_all_games_by_launcher(self) -> dict[str, list[Game]]:
        """Get all games by launcher (no GROUP BY) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT id, name, path, launcher, steam_app_id, last_scanned, created_at,
                       resolution_source, override_steam_app_id, display_name_override
                FROM games
                ORDER BY launcher, name
            """)

            games_by_launcher = {}
            for row in cursor:
                game = Game(
                    id=row[0],
                    name=row[1],
                    path=row[2],
                    launcher=row[3],
                    steam_app_id=row[4],
                    last_scanned=db_timestamp(row[5]),
                    created_at=db_timestamp(row[6]),
                    resolution_source=row[7],
                    override_steam_app_id=row[8],
                    display_name_override=row[9],
                )

                if game.launcher not in games_by_launcher:
                    games_by_launcher[game.launcher] = []
                games_by_launcher[game.launcher].append(game)

            return self._drop_hidden_games(games_by_launcher)

        except Exception as e:
            logger.error(f"Error getting all games by launcher: {e}", exc_info=True)
            return {}


    # ===== Personal Ignore List Operations =====

    async def set_game_ignored(self, game_id: int, ignored: bool) -> bool:
        """Add or remove a game from the personal ignore list."""
        return await anyio.to_thread.run_sync(self._set_game_ignored, game_id, ignored, limiter=thread_io)

    def _set_game_ignored(self, game_id: int, ignored: bool) -> bool:
        """Set game ignored status (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()
        try:
            if ignored:
                cursor.execute(
                    "INSERT OR IGNORE INTO ignored_games (game_id) VALUES (?)",
                    (game_id,)
                )
            else:
                cursor.execute(
                    "DELETE FROM ignored_games WHERE game_id = ?",
                    (game_id,)
                )
            conn.commit()
            return True
        except Exception as e:
            logger.error(f"Error setting game {game_id} ignored={ignored}: {e}")
            conn.rollback()
            return False

    async def is_game_ignored(self, game_id: int) -> bool:
        """Check if a single game is in the personal ignore list."""
        return await anyio.to_thread.run_sync(self._is_game_ignored, game_id, limiter=thread_io)

    def _is_game_ignored(self, game_id: int) -> bool:
        """Check game ignored status (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT 1 FROM ignored_games WHERE game_id = ?",
                (game_id,)
            )
            return cursor.fetchone() is not None
        except Exception as e:
            logger.error(f"Error checking ignored status for game {game_id}: {e}")
            return False

    def batch_get_ignored_game_ids_sync(self) -> set[int]:
        """Get all ignored game IDs as a set. SYNC for ThreadPoolExecutor/HyperParallelLoader."""
        conn = self._get_thread_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT game_id FROM ignored_games")
            return {row[0] for row in cursor.fetchall()}
        except Exception as e:
            logger.error(f"Error batch getting ignored game IDs: {e}")
            return set()

    async def get_all_ignored_games(self) -> list[Game]:
        """Get full Game objects for all ignored games, ordered by name."""
        return await anyio.to_thread.run_sync(self._get_all_ignored_games, limiter=thread_io)

    def _get_all_ignored_games(self) -> list[Game]:
        """Get all ignored games with details (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT g.id, g.name, g.path, g.launcher, g.steam_app_id,
                       g.last_scanned, g.created_at, g.resolution_source,
                       g.override_steam_app_id, g.display_name_override
                FROM games g
                INNER JOIN ignored_games ig ON g.id = ig.game_id
                ORDER BY g.name COLLATE NOCASE
            """)
            return [
                Game(
                    id=row[0], name=row[1], path=row[2], launcher=row[3],
                    steam_app_id=row[4],
                    last_scanned=db_timestamp(row[5]),
                    created_at=db_timestamp(row[6]),
                    resolution_source=row[7],
                    override_steam_app_id=row[8],
                    display_name_override=row[9]
                )
                for row in cursor.fetchall()
            ]
        except Exception as e:
            logger.error(f"Error getting all ignored games: {e}")
            return []

    async def set_game_override(
        self,
        game_id: int,
        override_steam_app_id: int | None,
        display_name_override: str | None,
    ) -> bool:
        """Persist manual Steam resolution override for a game (issue #202).

        Pass None for both args to clear an existing override.
        Returns True on success.
        """
        return await anyio.to_thread.run_sync(
            self._set_game_override, game_id, override_steam_app_id, display_name_override, limiter=thread_io)

    def _set_game_override(
        self,
        game_id: int,
        override_steam_app_id: int | None,
        display_name_override: str | None,
    ) -> bool:
        conn = self._get_thread_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                UPDATE games
                SET override_steam_app_id = ?,
                    display_name_override = ?
                WHERE id = ?
                """,
                (override_steam_app_id, display_name_override, game_id),
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            logger.error(f"Error setting game override for id={game_id}: {e}", exc_info=True)
            conn.rollback()
            return False

    def batch_get_game_ids_for_dll_paths_sync(self, dll_paths: list[str]) -> dict[str, int]:
        """Map DLL file paths to their game_ids. SYNC for ThreadPoolExecutor."""
        if not dll_paths:
            return {}
        conn = self._get_thread_connection()
        cursor = conn.cursor()
        try:
            in_json = _json_list(dll_paths)
            cursor.execute(
                "SELECT dll_path, game_id FROM game_dlls WHERE dll_path IN (SELECT value FROM json_each(?))",
                (in_json,)
            )
            return {row[0].lower(): row[1] for row in cursor.fetchall()}
        except Exception as e:
            logger.error(f"Error batch mapping dll paths to game IDs: {e}")
            return {}

    async def delete_all_games(self):
        """
        Delete all games from database (CASCADE deletes game_dlls, backups, update_history)
        Keeps Steam cache data (steam_images, steam_app_list)

        Returns:
            Number of games deleted
        """
        return await anyio.to_thread.run_sync(self._delete_all_games, limiter=thread_io)

    def _delete_all_games(self):
        """Delete all games (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Count games before deletion
            cursor.execute("SELECT COUNT(*) FROM games")
            count = cursor.fetchone()[0]

            # Delete all games (CASCADE will delete game_dlls, dll_backups, update_history)
            cursor.execute("DELETE FROM games")

            conn.commit()
            logger.info(f"Deleted {count} games from database")
            return count

        except Exception as e:
            logger.error(f"Error deleting all games: {e}", exc_info=True)
            conn.rollback()
            return 0

    async def cleanup_duplicate_games(self):
        """
        Clean up duplicate game entries by merging games with the same name and launcher
        Keeps the entry with the shortest path (most likely the true root)

        Returns:
            Number of duplicate entries removed
        """
        return await anyio.to_thread.run_sync(self._cleanup_duplicate_games, limiter=thread_io)

    def _cleanup_duplicate_games(self):
        """Cleanup duplicate games (runs in thread) - optimized with batched SQL"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Find duplicate games (same name + launcher)
            cursor.execute("""
                SELECT name, launcher, GROUP_CONCAT(id) as ids, GROUP_CONCAT(path) as paths
                FROM games
                GROUP BY name, launcher
                HAVING COUNT(*) > 1
            """)

            duplicates = cursor.fetchall()

            # Collect all mappings for batched operations
            dll_migrations = []  # List of (keep_id, remove_id) tuples
            all_remove_ids = []  # All IDs to delete

            for name, launcher, ids_str, paths_str in duplicates:
                ids = [int(x) for x in ids_str.split(',')]
                paths = paths_str.split(',')

                # Find the shortest path (most likely the true root)
                shortest_idx = min(range(len(paths)), key=lambda i: len(paths[i]))
                keep_id = ids[shortest_idx]
                remove_ids = [id for id in ids if id != keep_id]

                # Collect migrations: (keep_id, remove_id) for batch update
                dll_migrations.extend((keep_id, remove_id) for remove_id in remove_ids)
                all_remove_ids.extend(remove_ids)

                logger.debug(f"Queued merge: {len(remove_ids)} duplicate entries for '{name}' ({launcher})")

            if not all_remove_ids:
                logger.info("No duplicate games found")
                return 0

            # Batch migrate DLLs from duplicate games to kept games
            cursor.executemany("""
                UPDATE game_dlls
                SET game_id = ?
                WHERE game_id = ?
            """, dll_migrations)

            # Batch delete duplicate game entries
            in_json = _json_list(all_remove_ids)
            cursor.execute("""
                DELETE FROM games
                WHERE id IN (SELECT value FROM json_each(?))
            """, (in_json,))

            conn.commit()
            merged_count = len(all_remove_ids)
            logger.info(f"Cleaned up {merged_count} duplicate game entries")
            return merged_count

        except sqlite3.OperationalError as e:
            if "readonly database" in str(e):
                logger.warning(f"Database is read-only. "
                              f"To fix: chown $USER:$USER {self.db_path}")
            else:
                logger.error(f"Error cleaning up duplicate games: {e}", exc_info=True)
            conn.rollback()
            return 0
        except Exception as e:
            logger.error(f"Error cleaning up duplicate games: {e}", exc_info=True)
            conn.rollback()
            return 0

    async def cleanup_missing_games(self, valid_game_paths: set[str]) -> int:
        """
        Remove games whose paths no longer exist on the filesystem.

        This method compares stored game paths against the set of valid paths
        from the current scan and the actual filesystem. Games are deleted if:
        1. Their path is not in the valid_game_paths set (not found in current scan)
        2. AND the path no longer exists on the filesystem

        This double-check prevents accidentally deleting games that might be on
        unmounted drives or temporarily inaccessible locations.

        Args:
            valid_game_paths: Set of game paths found in the current scan

        Returns:
            Number of games removed from database

        Note:
            CASCADE delete will automatically remove associated game_dlls,
            dll_backups, and update_history records.
        """
        return await anyio.to_thread.run_sync(self._cleanup_missing_games, valid_game_paths, limiter=thread_io)

    def _cleanup_missing_games(self, valid_game_paths: set[str]) -> int:
        """Remove games not in valid_game_paths and not on filesystem (runs in thread)"""
        import os

        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Get all game paths from database
            cursor.execute("SELECT id, path FROM games")
            all_games = cursor.fetchall()

            # Normalize valid paths for comparison
            valid_paths_normalized = {os.path.normcase(os.path.normpath(p)) for p in valid_game_paths}

            # Find games to delete (not in valid set AND not on filesystem)
            games_to_delete = []
            for game_id, game_path in all_games:
                path_normalized = os.path.normcase(os.path.normpath(game_path))

                if path_normalized not in valid_paths_normalized:
                    # Path not in current scan - check if it still exists on filesystem
                    if not os.path.exists(game_path):
                        games_to_delete.append(game_id)
                        logger.debug(f"Marking phantom game for deletion: {game_path}")

            if not games_to_delete:
                logger.info("No phantom games found")
                return 0

            # Batch delete phantom games (CASCADE handles related records)
            in_json = _json_list(games_to_delete)
            cursor.execute("DELETE FROM games WHERE id IN (SELECT value FROM json_each(?))", (in_json,))

            conn.commit()
            deleted_count = len(games_to_delete)
            logger.info(f"Cleaned up {deleted_count} phantom game(s)")
            return deleted_count

        except sqlite3.OperationalError as e:
            if "readonly database" in str(e):
                logger.warning(f"Database is read-only. Cannot cleanup phantom games.")
            else:
                logger.error(f"Error cleaning up phantom games: {e}", exc_info=True)
            conn.rollback()
            return 0
        except Exception as e:
            logger.error(f"Error cleaning up phantom games: {e}", exc_info=True)
            conn.rollback()
            return 0

    async def cleanup_orphan_dlls(self, valid_dll_paths: set[str]) -> int:
        """
        Retire DLL records whose files no longer exist on the filesystem.

        A record is considered gone when its path is absent from the current
        scan AND absent from the filesystem. What happens next depends on
        whether it is the parent of a restorable (is_active = 1) backup:

        * no backup   -> DELETED outright.
        * has backup  -> MARKED (``missing_at``) and kept. Deleting it would
          CASCADE the backup away, so the row has to survive; marking it stops
          it being handed to the updater, which is the only reason it was still
          causing trouble (issue #281 — a game patch relocates its DLLs and
          every previously-updated one is pinned at a dead path forever,
          reported as an error on every run).

        The mark is reversible and self-healing: rediscovering the path clears
        it (see the upserts' ON CONFLICT clauses), and so does this method if
        the file reappears. That is what makes it safe on a removable or
        network drive that is merely offline — the drive coming back restores
        the records, where a delete would have been permanent.

        Args:
            valid_dll_paths: Set of DLL paths found in the current scan

        Returns:
            Number of DLL records DELETED (marked records are not counted; see
            ``_cleanup_orphan_dlls_detailed`` for both figures)
        """
        return await anyio.to_thread.run_sync(self._cleanup_orphan_dlls, valid_dll_paths, limiter=thread_io)

    def _cleanup_orphan_dlls(self, valid_dll_paths: set[str]) -> int:
        """Delete unbacked orphan DLL records, mark backup-protected ones
        (runs in thread). Returns the DELETED count only."""
        return self._cleanup_orphan_dlls_detailed(valid_dll_paths)[0]

    def _cleanup_orphan_dlls_detailed(self, valid_dll_paths: set[str]) -> tuple[int, int]:
        """Worker for _cleanup_orphan_dlls. Returns (deleted, newly_marked)."""
        import os

        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Every DLL record, tagged with whether it still holds a backup the
            # user could restore. This runs on every scan (scanner.py ->
            # perform_post_scan_cleanup) and the DELETE below cascades, so that
            # tag is what decides delete-vs-mark — see the comment on the delete.
            #
            # "Restorable" means is_active = 1, established from the queries
            # rather than assumed: every listing/aggregate query that can put a
            # backup in front of the user filters b.is_active = 1, and
            # get_backup_by_id (the restore/delete entry point) is only ever
            # reached with an id those listings handed out. is_active = 0 rows
            # are read by exactly one query, get_flagged_dll_versions, and that
            # INNER JOINs game_dlls — so for a DLL being pruned here they are
            # already invisible to it either way, making their cascade pure
            # cleanup rather than a loss.
            #
            # Whether the .dlsss file is still on disk is deliberately NOT a
            # criterion. It would be per-row filesystem I/O on a hot path, and
            # worse, it makes a destructive decision from transient state: a
            # removable or network drive that is merely offline would look like
            # every backup had vanished and take the records with it. The row is
            # the only handle on a backup — a stale row is harmless (restore
            # reports the missing file), a wrongly deleted one is unrecoverable.
            #
            # NOT EXISTS rather than NOT IN so this rides the composite
            # idx_dll_backups_game_dll_active index; one set-based query, no N+1.
            cursor.execute("""
                SELECT
                    gd.id,
                    gd.dll_path,
                    gd.missing_at,
                    EXISTS (
                        SELECT 1 FROM dll_backups b
                        WHERE b.game_dll_id = gd.id AND b.is_active = 1
                    ) AS has_backup
                FROM game_dlls gd
            """)
            all_dlls = cursor.fetchall()

            # Normalize valid paths for comparison
            valid_paths_normalized = {os.path.normcase(os.path.normpath(p)) for p in valid_dll_paths}

            # Partition into: delete (gone, no backup), mark (gone, backup to
            # protect) and unmark (came back — the offline-drive heal).
            dlls_to_delete = []
            dlls_to_mark = []
            dlls_to_unmark = []
            for dll_id, dll_path, missing_at, has_backup in all_dlls:
                path_normalized = os.path.normcase(os.path.normpath(dll_path))

                # In the scan set, or still on disk? Then it is a live target.
                if path_normalized in valid_paths_normalized or os.path.exists(dll_path):
                    if missing_at is not None:
                        dlls_to_unmark.append(dll_id)
                        logger.debug(f"Missing DLL is back, clearing mark: {dll_path}")
                    continue

                if has_backup:
                    # Can't delete without cascading the backup away, so retire
                    # it from the update pass instead (issue #281).
                    if missing_at is None:
                        dlls_to_mark.append(dll_id)
                        logger.debug(f"Marking DLL missing (backup retained): {dll_path}")
                else:
                    dlls_to_delete.append(dll_id)
                    logger.debug(f"Marking orphan DLL for deletion: {dll_path}")

            if dlls_to_unmark:
                in_json = _json_list(dlls_to_unmark)
                cursor.execute(
                    "UPDATE game_dlls SET missing_at = NULL WHERE id IN (SELECT value FROM json_each(?))",
                    (in_json,),
                )
                logger.info(f"Restored {len(dlls_to_unmark)} previously-missing DLL record(s)")

            if dlls_to_mark:
                in_json = _json_list(dlls_to_mark)
                cursor.execute(
                    "UPDATE game_dlls SET missing_at = CURRENT_TIMESTAMP WHERE id IN (SELECT value FROM json_each(?))",
                    (in_json,),
                )
                logger.info(
                    f"Marked {len(dlls_to_mark)} DLL record(s) missing (kept: they hold "
                    f"restorable backups). They are no longer update targets."
                )

            if not dlls_to_delete:
                if not dlls_to_mark and not dlls_to_unmark:
                    logger.info("No orphan DLLs found")
                conn.commit()
                return 0, len(dlls_to_mark)

            # Batch delete orphan DLLs. CASCADE now genuinely fires here (the
            # connection comes from _new_connection, so foreign_keys is ON; the
            # old pragma-less connection meant this comment used to be a lie and
            # every delete left dll_backups / update_history rows stranded).
            #
            # That cascade is safe by construction: the partition above routed
            # every DLL still holding a restorable backup into dlls_to_mark, so
            # the only dll_backups rows reachable from here are soft-deleted ones
            # nothing surfaces. Their update_history rows go with them, which is
            # the point — those were the stranded rows.
            #
            # Pre-existing orphans from the historical foreign_keys-OFF deletes
            # are untouched: their game_dll_id points at a row that no longer
            # exists, so no cascade can reach them, and game_dlls.id is
            # AUTOINCREMENT so a future insert can never reissue that id. They
            # keep showing up in get_orphaned_backups_grouped_sync as restorable.
            in_json = _json_list(dlls_to_delete)
            cursor.execute("DELETE FROM game_dlls WHERE id IN (SELECT value FROM json_each(?))", (in_json,))

            conn.commit()
            deleted_count = len(dlls_to_delete)
            logger.info(f"Cleaned up {deleted_count} orphan DLL record(s)")
            return deleted_count, len(dlls_to_mark)

        except sqlite3.OperationalError as e:
            if "readonly database" in str(e):
                logger.warning(f"Database is read-only. Cannot cleanup orphan DLLs.")
            else:
                logger.error(f"Error cleaning up orphan DLLs: {e}", exc_info=True)
            conn.rollback()
            return 0, 0
        except Exception as e:
            logger.error(f"Error cleaning up orphan DLLs: {e}", exc_info=True)
            conn.rollback()
            return 0, 0

    async def perform_post_scan_cleanup(
        self,
        valid_game_paths: set[str],
        valid_dll_paths: set[str]
    ) -> dict[str, int]:
        """
        Run all cleanup operations after a scan.

        This method orchestrates the complete post-scan cleanup process:
        1. Remove phantom games (uninstalled games still in DB)
        2. Remove orphan DLLs (DLL records for deleted files), or retire the
           ones that must be kept for their backups
        3. Cleanup duplicate game entries
        4. Cleanup duplicate backup entries

        Args:
            valid_game_paths: Set of game paths found in current scan
            valid_dll_paths: Set of DLL paths found in current scan

        Returns:
            Dict with cleanup counts:
            - 'phantom_games': Number of phantom games removed
            - 'orphan_dlls': Number of orphan DLLs removed
            - 'missing_dlls': Number of DLL records newly marked missing (kept
              because they hold restorable backups, but no longer update targets)
            - 'duplicate_games': Number of duplicate game entries removed
            - 'duplicate_backups': Number of duplicate backup entries removed
        """
        results = {}

        # Cleanup phantom games (games that no longer exist)
        results['phantom_games'] = await self.cleanup_missing_games(valid_game_paths)

        # Cleanup orphan DLLs (DLL records for files that no longer exist)
        orphan_dlls, missing_dlls = await anyio.to_thread.run_sync(
            self._cleanup_orphan_dlls_detailed, valid_dll_paths, limiter=thread_io
        )
        results['orphan_dlls'] = orphan_dlls
        results['missing_dlls'] = missing_dlls

        # Cleanup duplicate game entries (same name + launcher)
        results['duplicate_games'] = await anyio.to_thread.run_sync(self._cleanup_duplicate_games, limiter=thread_io)

        # Cleanup duplicate backup entries (keep most recent per DLL)
        results['duplicate_backups'] = await anyio.to_thread.run_sync(self._cleanup_duplicate_backups, limiter=thread_io)

        total_cleaned = sum(results.values())
        if total_cleaned > 0:
            logger.info(f"Post-scan cleanup complete: {results}")
        else:
            logger.debug("Post-scan cleanup: no stale data found")

        return results

    # ===== Per-Game DLSS Preset Operations =====

    @staticmethod
    def _row_to_game_dlss_presets(row) -> GameDLSSPresets:
        """Build a GameDLSSPresets from a (game_id, exe_name, exe_path, sr, rr,
        fg, profile_name, updated_at) row tuple. Tolerates NULL/odd timestamps."""
        updated_raw = row[7]
        if isinstance(updated_raw, str):
            try:
                updated_at = db_timestamp(updated_raw)
            except ValueError:
                updated_at = datetime.now()
        elif isinstance(updated_raw, datetime):
            updated_at = updated_raw
        else:
            updated_at = datetime.now()
        return GameDLSSPresets(
            game_id=row[0],
            exe_name=row[1],
            exe_path=row[2],
            sr=row[3],
            rr=row[4],
            fg=row[5],
            profile_name=row[6],
            updated_at=updated_at,
        )

    async def get_game_dlss_presets(self, game_id: int) -> GameDLSSPresets | None:
        """Get persisted per-game DLSS preset selections for a game (or None)."""
        return await anyio.to_thread.run_sync(self._get_game_dlss_presets, game_id, limiter=thread_io)

    def _get_game_dlss_presets(self, game_id: int) -> GameDLSSPresets | None:
        """Get per-game DLSS presets (runs in thread)."""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT game_id, exe_name, exe_path, sr, rr, fg, profile_name, updated_at
                FROM game_dlss_presets
                WHERE game_id = ?
            """, (game_id,))
            row = cursor.fetchone()
            if row:
                return self._row_to_game_dlss_presets(row)
            return None
        except Exception as e:
            logger.error(f"Error getting per-game DLSS presets: {e}", exc_info=True)
            return None

    def get_game_exe_sync(self, game_id: int) -> str | None:
        """Return the cached resolved exe path for a game (None if unknown).

        SYNC method used as the first (cache) step of exe_resolver. Uses the
        thread-local connection for reuse under ThreadPoolExecutor.
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                "SELECT exe_path FROM game_dlss_presets WHERE game_id = ?",
                (game_id,),
            )
            row = cursor.fetchone()
            if row and row[0]:
                return row[0]
            return None
        except Exception as e:
            logger.error(f"Error getting cached game exe: {e}", exc_info=True)
            return None

    async def save_game_dlss_presets(
        self,
        game_id: int,
        exe_name: str,
        exe_path: str,
        sr: str,
        rr: str,
        fg: str,
        profile_name: str | None = None,
    ) -> None:
        """Insert or update (UPSERT on game_id) per-game DLSS preset selections."""
        return await anyio.to_thread.run_sync(
            self._save_game_dlss_presets,
            game_id, exe_name, exe_path, sr, rr, fg, profile_name, limiter=thread_io)

    def _save_game_dlss_presets(
        self,
        game_id: int,
        exe_name: str,
        exe_path: str,
        sr: str,
        rr: str,
        fg: str,
        profile_name: str | None,
    ) -> None:
        """Upsert per-game DLSS presets (runs in thread)."""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                INSERT INTO game_dlss_presets
                    (game_id, exe_name, exe_path, sr, rr, fg, profile_name, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(game_id) DO UPDATE SET
                    exe_name = excluded.exe_name,
                    exe_path = excluded.exe_path,
                    sr = excluded.sr,
                    rr = excluded.rr,
                    fg = excluded.fg,
                    profile_name = excluded.profile_name,
                    updated_at = CURRENT_TIMESTAMP
            """, (game_id, exe_name, exe_path, sr, rr, fg, profile_name))
            conn.commit()
            logger.debug(
                f"Saved per-game DLSS presets for game {game_id}: "
                f"SR={sr} RR={rr} FG={fg} ({exe_name})"
            )
        except Exception as e:
            logger.error(f"Error saving per-game DLSS presets: {e}", exc_info=True)
            conn.rollback()

    async def delete_game_dlss_presets(self, game_id: int) -> None:
        """Delete persisted per-game DLSS preset selections for a game."""
        return await anyio.to_thread.run_sync(self._delete_game_dlss_presets, game_id, limiter=thread_io)

    def _delete_game_dlss_presets(self, game_id: int) -> None:
        """Delete per-game DLSS presets (runs in thread)."""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                "DELETE FROM game_dlss_presets WHERE game_id = ?",
                (game_id,),
            )
            conn.commit()
            logger.debug(f"Deleted per-game DLSS presets for game {game_id}")
        except Exception as e:
            logger.error(f"Error deleting per-game DLSS presets: {e}", exc_info=True)
            conn.rollback()

    def batch_get_game_dlss_presets_sync(
        self, game_ids: list[int]
    ) -> dict[int, GameDLSSPresets]:
        """Get per-game DLSS presets for multiple games in a single query.

        SYNC method designed for ThreadPoolExecutor / HyperParallelLoader use.
        Uses the thread-local connection for connection reuse.

        Returns a dict mapping game_id -> GameDLSSPresets (only games that have a
        saved row are present).
        """
        if not game_ids:
            return {}

        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            in_json = _json_list(game_ids)
            cursor.execute("""
                SELECT game_id, exe_name, exe_path, sr, rr, fg, profile_name, updated_at
                FROM game_dlss_presets
                WHERE game_id IN (SELECT value FROM json_each(?))
            """, (in_json,))

            result: dict[int, GameDLSSPresets] = {}
            for row in cursor.fetchall():
                presets = self._row_to_game_dlss_presets(row)
                result[presets.game_id] = presets
            return result
        except Exception as e:
            logger.error(f"Error batch getting per-game DLSS presets: {e}", exc_info=True)
            return {}

    # ===== GameDLL Operations =====

    async def upsert_game_dll(self, dll_data: dict[str, Any]) -> GameDLL | None:
        """Insert or update game DLL record"""
        return await anyio.to_thread.run_sync(self._upsert_game_dll, dll_data, limiter=thread_io)

    def _upsert_game_dll(self, dll_data: dict[str, Any]) -> GameDLL | None:
        """Upsert game DLL (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                INSERT INTO game_dlls (
                    game_id, dll_type, dll_filename, dll_path, current_version,
                    file_mtime_ns, file_size
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dll_path) DO UPDATE SET
                    game_id = excluded.game_id,
                    dll_type = excluded.dll_type,
                    dll_filename = excluded.dll_filename,
                    current_version = excluded.current_version,
                    detected_at = CURRENT_TIMESTAMP,
                    -- Re-discovered, so it is no longer missing. This is the
                    -- heal for the offline-drive case (issue #281).
                    missing_at = NULL,
                    -- The fingerprint always travels with current_version: a
                    -- caller that supplies none resets it to unknown (NULL).
                    file_mtime_ns = excluded.file_mtime_ns,
                    file_size = excluded.file_size
                RETURNING id, game_id, dll_type, dll_filename, dll_path, current_version, detected_at
            """, (
                dll_data['game_id'],
                dll_data['dll_type'],
                dll_data['dll_filename'],
                dll_data['dll_path'],
                dll_data.get('current_version'),
                dll_data.get('file_mtime_ns'),
                dll_data.get('file_size'),
            ))

            row = cursor.fetchone()
            conn.commit()

            if row:
                return GameDLL(
                    id=row[0],
                    game_id=row[1],
                    dll_type=row[2],
                    dll_filename=row[3],
                    dll_path=row[4],
                    current_version=row[5],
                    detected_at=db_timestamp(row[6])
                )
            return None

        except Exception as e:
            logger.error(f"Error upserting game DLL: {e}", exc_info=True)
            conn.rollback()
            return None

    async def get_game_dll_by_path(self, dll_path: str) -> GameDLL | None:
        """Get game DLL by path"""
        return await anyio.to_thread.run_sync(self._get_game_dll_by_path, dll_path, limiter=thread_io)

    def _get_game_dll_by_path(self, dll_path: str) -> GameDLL | None:
        """Get game DLL by path (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT id, game_id, dll_type, dll_filename, dll_path, current_version, detected_at
                FROM game_dlls
                WHERE dll_path = ?
            """, (dll_path,))

            row = cursor.fetchone()
            if row:
                return GameDLL(
                    id=row[0],
                    game_id=row[1],
                    dll_type=row[2],
                    dll_filename=row[3],
                    dll_path=row[4],
                    current_version=row[5],
                    detected_at=db_timestamp(row[6])
                )
            return None

        except Exception as e:
            logger.error(f"Error getting game DLL by path: {e}", exc_info=True)
            return None

    async def get_dlls_for_game(self, game_id: int) -> list[GameDLL]:
        """Get all DLLs for a specific game"""
        return await anyio.to_thread.run_sync(self._get_dlls_for_game, game_id, limiter=thread_io)

    def _get_dlls_for_game(self, game_id: int) -> list[GameDLL]:
        """Get DLLs for game (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # missing_at IS NULL: a record whose file is gone is kept only to
            # keep its backup reachable (see _cleanup_orphan_dlls). It is not an
            # update target and must not be shown as one — retrying it is what
            # produced the repeated errors in issue #281.
            cursor.execute("""
                SELECT id, game_id, dll_type, dll_filename, dll_path, current_version, detected_at
                FROM game_dlls
                WHERE game_id = ? AND missing_at IS NULL
                ORDER BY id
            """, (game_id,))

            dlls = []
            for row in cursor.fetchall():
                dlls.append(GameDLL(
                    id=row[0],
                    game_id=row[1],
                    dll_type=row[2],
                    dll_filename=row[3],
                    dll_path=row[4],
                    current_version=row[5],
                    detected_at=db_timestamp(row[6])
                ))

            return dlls

        except Exception as e:
            logger.error(f"Error getting DLLs for game: {e}", exc_info=True)
            return []

    async def update_game_dll_version(self, dll_id: int, new_version: str):
        """Update DLL version"""
        return await anyio.to_thread.run_sync(self._update_game_dll_version, dll_id, new_version, limiter=thread_io)

    def _update_game_dll_version(self, dll_id: int, new_version: str):
        """Update DLL version (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # The version was set by someone else (update/restore), not read
            # alongside a stat, so the stored fingerprint no longer vouches for
            # it: reset it and let the next refresh re-read the file.
            cursor.execute("""
                UPDATE game_dlls
                SET current_version = ?, file_mtime_ns = NULL, file_size = NULL
                WHERE id = ?
            """, (new_version, dll_id))

            conn.commit()

        except Exception as e:
            logger.error(f"Error updating DLL version: {e}", exc_info=True)
            conn.rollback()

    async def refresh_dll_versions_for_game(self, game_id: int) -> list[GameDLL]:
        """
        Re-read DLL versions from filesystem and update database.

        This method reads the actual file versions from disk for all DLLs
        associated with a game, updates the database if versions differ,
        and returns the refreshed DLL list.

        Use this before showing the DLL dialog to ensure displayed versions
        match the actual files on disk (fixes Bug 5: stale version cache).

        Args:
            game_id: The game ID to refresh DLLs for

        Returns:
            List of GameDLL objects with current versions from filesystem
        """
        return await anyio.to_thread.run_sync(self._refresh_dll_versions_for_game, game_id, limiter=thread_io)

    def _refresh_dll_versions_for_game(self, game_id: int) -> list[GameDLL]:
        """Re-read DLL versions from filesystem (runs in thread).

        Only DLLs whose (st_mtime_ns, st_size) differ from the stored
        fingerprint are PE-parsed; see :meth:`batch_refresh_dll_versions_sync`.
        """
        try:
            return self._batch_refresh_dll_versions([game_id])[game_id]
        except Exception as e:
            logger.error(f"Error refreshing DLL versions: {e}", exc_info=True)
            # Fall back to returning stored versions
            return self._get_dlls_for_game(game_id)

    def batch_refresh_dll_versions_sync(self, game_ids: list[int]) -> dict[int, list[GameDLL]]:
        """Re-read DLL versions for many games at once.

        SYNC, for ThreadPoolExecutor / HyperParallelLoader. Per game the result
        is exactly what :meth:`refresh_dll_versions_for_game` returns (every DLL
        record of the game, including ones whose file is missing, which keep
        their stored version), but:

        * ONE query for all games instead of one per game;
        * each file is ``os.stat``-ed, and ``get_dll_version`` (a PE parse) runs
          only when (st_mtime_ns, st_size) differs from the stored fingerprint
          or no fingerprint is stored yet;
        * changed rows (new version and/or new fingerprint) are written with one
          ``executemany`` in one transaction.

        Every requested game id is present in the result (empty list if it has
        no DLLs). On a database error, falls back to the stored DLL lists.
        """
        if not game_ids:
            return {}
        try:
            return self._batch_refresh_dll_versions(game_ids)
        except Exception as e:
            logger.error(f"Error batch refreshing DLL versions: {e}", exc_info=True)
            stored = self.batch_get_dlls_for_games_sync(game_ids)
            return {gid: stored.get(gid, []) for gid in game_ids}

    def _batch_refresh_dll_versions(self, game_ids: list[int]) -> dict[int, list[GameDLL]]:
        """Worker for the two refresh entry points. Raises on DB errors."""
        from dlss_updater import updater

        conn = self._get_thread_connection()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, game_id, dll_type, dll_filename, dll_path, current_version,
                   detected_at, file_mtime_ns, file_size
            FROM game_dlls
            WHERE game_id IN (SELECT value FROM json_each(?))
            ORDER BY game_id, id
        """, (_json_list(game_ids),))
        rows = cursor.fetchall()

        # Pass 1: stat everything, decide which files actually need a PE parse.
        # A stat that fails is "file missing": the existing semantics keep the
        # stored version and write nothing for it.
        stats: list[tuple[int, int] | None] = []
        to_read: list[int] = []  # indexes into rows
        for i, row in enumerate(rows):
            try:
                st = os.stat(row[4])
            except OSError:
                stats.append(None)
                continue
            fingerprint = (st.st_mtime_ns, st.st_size)
            stats.append(fingerprint)
            if row[7] is None or row[8] is None or fingerprint != (row[7], row[8]):
                to_read.append(i)

        # Pass 2: PE-parse only the changed files. pefile is CPU-bound pure
        # Python, so on the free-threaded build a small pool is a real speed-up
        # when a game patch touched many DLLs at once.
        fresh: dict[int, str | None] = {}
        if len(to_read) >= 4:
            from concurrent.futures import ThreadPoolExecutor

            workers = min(len(to_read), os.cpu_count() or 4, 16)
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dll-ver") as pool:
                versions = pool.map(updater.get_dll_version, [rows[i][4] for i in to_read])
                fresh = dict(zip(to_read, versions))
        else:
            for i in to_read:
                fresh[i] = updater.get_dll_version(rows[i][4])

        result: dict[int, list[GameDLL]] = {gid: [] for gid in game_ids}
        updates: list[tuple[str, int, int, int]] = []
        for i, row in enumerate(rows):
            dll_id, stored_version = row[0], row[5]
            current = stored_version
            if i in fresh:
                fresh_version = fresh[i]
                fingerprint = stats[i]
                if fresh_version and fingerprint is not None:
                    current = fresh_version
                    if fresh_version != stored_version:
                        logger.debug(
                            f"Version changed for {row[4]}: {stored_version} -> {fresh_version}"
                        )
                    # Store the fingerprint even when the version is unchanged,
                    # so the next refresh can skip this file.
                    updates.append((fresh_version, fingerprint[0], fingerprint[1], dll_id))

            result.setdefault(row[1], []).append(GameDLL(
                id=dll_id,
                game_id=row[1],
                dll_type=row[2],
                dll_filename=row[3],
                dll_path=row[4],
                current_version=current,
                detected_at=db_timestamp(row[6]),
            ))

        if updates:
            try:
                cursor.executemany("""
                    UPDATE game_dlls
                    SET current_version = ?, file_mtime_ns = ?, file_size = ?
                    WHERE id = ?
                """, updates)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            logger.info(
                f"Refreshed {len(updates)} DLL version(s) across {len(game_ids)} game(s) "
                f"({len(rows) - len(to_read)} unchanged file(s) skipped)"
            )

        return result

    def get_dll_fingerprints_sync(
        self, dll_paths: list[str]
    ) -> dict[str, tuple[int | None, int | None, str | None]]:
        """Stored fingerprints for DLL paths, for skipping unchanged files.

        SYNC, thread-local connection. Maps each ``dll_path`` that has a row
        (the exact stored string; no case folding) to
        ``(file_mtime_ns, file_size, current_version)``. Paths with no row are
        absent. Any list length: the paths travel as one JSON parameter.
        """
        if not dll_paths:
            return {}
        conn = self._get_thread_connection()
        try:
            cursor = conn.execute("""
                SELECT dll_path, file_mtime_ns, file_size, current_version
                FROM game_dlls
                WHERE dll_path IN (SELECT value FROM json_each(?))
            """, (_json_list(dll_paths),))
            return {row[0]: (row[1], row[2], row[3]) for row in cursor}
        except Exception as e:
            logger.error(f"Error getting DLL fingerprints: {e}", exc_info=True)
            return {}

    # ===== Batch Operations (Performance Optimized) =====

    async def batch_upsert_games(self, games: list[dict[str, Any]]) -> dict[str, Game]:
        """
        Batch upsert multiple games in a single transaction.

        Performance: O(1) transaction vs O(n) individual transactions
        Reduces database roundtrips from N to 1.

        Args:
            games: List of game dicts with keys: name, path, launcher, steam_app_id

        Returns:
            Dict mapping path to Game object
        """
        if not games:
            return {}

        return await anyio.to_thread.run_sync(self._batch_upsert_games, games, limiter=thread_io)

    def _batch_upsert_games(self, games: list[dict[str, Any]]) -> dict[str, Game]:
        """Batch upsert games (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()
        result = {}

        try:
            # Use executemany for batch insert
            game_data = [
                (g['name'], g['path'], g['launcher'], g.get('steam_app_id'), g.get('resolution_source'))
                for g in games
            ]

            cursor.executemany("""
                INSERT INTO games (name, path, launcher, steam_app_id, resolution_source, last_scanned)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(path) DO UPDATE SET
                    name = excluded.name,
                    steam_app_id = COALESCE(excluded.steam_app_id, games.steam_app_id),
                    resolution_source = CASE
                        WHEN excluded.steam_app_id IS NOT NULL THEN excluded.resolution_source
                        ELSE games.resolution_source
                    END,
                    last_scanned = CURRENT_TIMESTAMP
            """, game_data)

            conn.commit()

            # Fetch all inserted/updated records
            paths = [g['path'] for g in games]
            in_json = _json_list(paths)

            cursor.execute("""
                SELECT id, name, path, launcher, steam_app_id, last_scanned, created_at, resolution_source
                FROM games
                WHERE path IN (SELECT value FROM json_each(?))
            """, (in_json,))

            for row in cursor:  # Direct iteration
                game = Game(
                    id=row[0],
                    name=row[1],
                    path=row[2],
                    launcher=row[3],
                    steam_app_id=row[4],
                    last_scanned=db_timestamp(row[5]),
                    created_at=db_timestamp(row[6]),
                    resolution_source=row[7]
                )
                result[game.path] = game

            logger.info(f"Batch upserted {len(result)} games")
            return result

        except Exception as e:
            logger.error(f"Error batch upserting games: {e}", exc_info=True)
            conn.rollback()
            return {}

    async def batch_upsert_dlls(self, dlls: list[dict[str, Any]]) -> int:
        """
        Batch upsert multiple DLLs in a single transaction.

        Performance: O(1) transaction vs O(n) individual transactions

        Args:
            dlls: List of DLL dicts with keys: game_id, dll_type, dll_filename, dll_path,
                current_version, and optionally file_mtime_ns / file_size (the
                file's st_mtime_ns / st_size when current_version was read)

        Returns:
            Number of DLLs upserted
        """
        if not dlls:
            return 0

        return await anyio.to_thread.run_sync(self._batch_upsert_dlls, dlls, limiter=thread_io)

    def _batch_upsert_dlls(self, dlls: list[dict[str, Any]]) -> int:
        """Batch upsert DLLs (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # file_mtime_ns / file_size are OPTIONAL keys: the (st_mtime_ns,
            # st_size) the scanner observed when it read current_version.
            dll_data = [
                (
                    d['game_id'], d['dll_type'], d['dll_filename'], d['dll_path'],
                    d.get('current_version'), d.get('file_mtime_ns'), d.get('file_size'),
                )
                for d in dlls
            ]

            cursor.executemany("""
                INSERT INTO game_dlls (
                    game_id, dll_type, dll_filename, dll_path, current_version,
                    file_mtime_ns, file_size
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dll_path) DO UPDATE SET
                    game_id = excluded.game_id,
                    dll_type = excluded.dll_type,
                    dll_filename = excluded.dll_filename,
                    current_version = excluded.current_version,
                    detected_at = CURRENT_TIMESTAMP,
                    -- Re-discovered, so it is no longer missing. This is the
                    -- heal for the offline-drive case (issue #281).
                    missing_at = NULL,
                    -- The fingerprint always travels with current_version: a
                    -- caller that supplies none resets it to unknown (NULL).
                    file_mtime_ns = excluded.file_mtime_ns,
                    file_size = excluded.file_size
            """, dll_data)

            conn.commit()
            count = len(dlls)
            logger.info(f"Batch upserted {count} DLLs")
            return count

        except Exception as e:
            logger.error(f"Error batch upserting DLLs: {e}", exc_info=True)
            conn.rollback()
            return 0

    # ===== High-Performance Batch Operations for UI Loading =====
    # These sync methods are designed for use with ThreadPoolExecutor
    # to achieve true parallelism (not just asyncio.to_thread serialization)

    def batch_get_dlls_for_games_sync(self, game_ids: list[int]) -> dict[int, list[GameDLL]]:
        """
        Get DLLs for multiple games in a single query - O(1) vs O(n).

        SYNC method designed for ThreadPoolExecutor parallelism.
        Uses thread-local connection for connection reuse.

        Args:
            game_ids: List of game IDs to fetch DLLs for

        Returns:
            Dict mapping game_id to list of GameDLL objects
        """
        if not game_ids:
            return {}

        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            in_json = _json_list(game_ids)
            # missing_at IS NULL — see _get_dlls_for_game (issue #281).
            cursor.execute("""
                SELECT id, game_id, dll_type, dll_filename, dll_path, current_version, detected_at
                FROM game_dlls
                WHERE game_id IN (SELECT value FROM json_each(?)) AND missing_at IS NULL
                ORDER BY game_id, dll_type
            """, (in_json,))

            # Group results by game_id
            result: dict[int, list[GameDLL]] = {gid: [] for gid in game_ids}
            for row in cursor:
                dll = GameDLL(
                    id=row[0],
                    game_id=row[1],
                    dll_type=row[2],
                    dll_filename=row[3],
                    dll_path=row[4],
                    current_version=row[5],
                    detected_at=db_timestamp(row[6])
                )
                result[dll.game_id].append(dll)

            return result

        except Exception as e:
            logger.error(f"Error batch getting DLLs for games: {e}", exc_info=True)
            return {gid: [] for gid in game_ids}

    def batch_get_backups_grouped_sync(self, game_ids: list[int]) -> dict[int, dict[str, list[DLLBackup]]]:
        """
        Get backups grouped by DLL type for multiple games in a single query.

        SYNC method designed for ThreadPoolExecutor parallelism.
        Uses thread-local connection for connection reuse.

        Args:
            game_ids: List of game IDs to fetch backups for

        Returns:
            Dict mapping game_id to dict of dll_type -> list of DLLBackup
        """
        if not game_ids:
            return {}

        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            in_json = _json_list(game_ids)
            cursor.execute("""
                SELECT
                    gd.game_id,
                    b.id, b.game_dll_id, g.name, gd.dll_filename,
                    b.backup_path, b.original_version, b.backup_created_at,
                    b.backup_size, b.is_active, gd.dll_type
                FROM dll_backups b
                INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                INNER JOIN games g ON gd.game_id = g.id
                WHERE gd.game_id IN (SELECT value FROM json_each(?)) AND b.is_active = 1
                ORDER BY gd.game_id, gd.dll_type, b.backup_created_at DESC
            """, (in_json,))

            # Group results by game_id -> dll_type
            result: dict[int, dict[str, list[DLLBackup]]] = {gid: {} for gid in game_ids}
            for row in cursor:
                game_id = row[0]
                dll_type = row[10]
                backup = DLLBackup(
                    id=row[1],
                    game_dll_id=row[2],
                    game_name=row[3],
                    dll_filename=row[4],
                    backup_path=row[5],
                    original_version=row[6],
                    backup_created_at=db_timestamp(row[7]),
                    backup_size=row[8],
                    is_active=bool(row[9])
                )

                if dll_type not in result[game_id]:
                    result[game_id][dll_type] = []
                result[game_id][dll_type].append(backup)

            return result

        except Exception as e:
            logger.error(f"Error batch getting backups for games: {e}", exc_info=True)
            return {gid: {} for gid in game_ids}

    def get_games_with_backups_sync(self) -> list[GameWithBackupCount]:
        """
        Get all games that have active backups with their backup counts.

        SYNC method designed for ThreadPoolExecutor parallelism.

        Returns:
            List of GameWithBackupCount objects, ordered by game name
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT
                    g.id,
                    g.name,
                    g.launcher,
                    COUNT(b.id) as backup_count
                FROM games g
                INNER JOIN game_dlls gd ON g.id = gd.game_id
                INNER JOIN dll_backups b ON gd.id = b.game_dll_id
                WHERE b.is_active = 1
                GROUP BY g.id, g.name, g.launcher
                HAVING backup_count > 0
                ORDER BY g.name
            """)

            games = []
            for row in cursor:
                games.append(GameWithBackupCount(
                    game_id=row[0],
                    game_name=row[1],
                    launcher=row[2],
                    backup_count=row[3]
                ))

            return games

        except Exception as e:
            logger.error(f"Error getting games with backups (sync): {e}", exc_info=True)
            return []

    def get_backup_summary_stats_sync(self) -> tuple[int, int]:
        """
        Get summary statistics for all active backups: total count and total size in bytes.

        SYNC method designed for ThreadPoolExecutor parallelism.

        Returns:
            Tuple of (count, total_size_bytes). Returns (0, 0) on failure.
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                "SELECT COUNT(*), COALESCE(SUM(backup_size), 0) "
                "FROM dll_backups WHERE is_active = 1"
            )
            row = cursor.fetchone()
            if row is None:
                return (0, 0)
            return (int(row[0]), int(row[1]))

        except Exception as e:
            logger.error(f"Error getting backup summary stats (sync): {e}", exc_info=True)
            return (0, 0)

    def get_all_backups_filtered_sync(self, game_id: int | None = None) -> list[GameDLLBackup]:
        """
        Get all active backups, optionally filtered by game.

        SYNC method designed for ThreadPoolExecutor parallelism.

        Args:
            game_id: Optional game ID to filter by. If None, returns all backups.

        Returns:
            List of GameDLLBackup objects, ordered by creation date (newest first)
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            if game_id is not None:
                cursor.execute("""
                    SELECT b.id, b.game_dll_id, gd.game_id, g.name,
                           gd.dll_type, gd.dll_filename, b.backup_path,
                           b.original_version, b.backup_created_at,
                           b.backup_size, b.is_active
                    FROM dll_backups b
                    INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                    INNER JOIN games g ON gd.game_id = g.id
                    WHERE b.is_active = 1 AND gd.game_id = ?
                    ORDER BY b.backup_created_at DESC
                """, (game_id,))
            else:
                cursor.execute("""
                    SELECT b.id, b.game_dll_id, gd.game_id, g.name,
                           gd.dll_type, gd.dll_filename, b.backup_path,
                           b.original_version, b.backup_created_at,
                           b.backup_size, b.is_active
                    FROM dll_backups b
                    INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                    INNER JOIN games g ON gd.game_id = g.id
                    WHERE b.is_active = 1
                    ORDER BY b.backup_created_at DESC
                """)

            backups = []
            for row in cursor:
                backups.append(GameDLLBackup(
                    id=row[0],
                    game_dll_id=row[1],
                    game_id=row[2],
                    game_name=row[3],
                    dll_type=row[4],
                    dll_filename=row[5],
                    backup_path=row[6],
                    original_version=row[7],
                    backup_created_at=db_timestamp(row[8]),
                    backup_size=row[9],
                    is_active=bool(row[10])
                ))

            return backups

        except Exception as e:
            logger.error(f"Error getting filtered backups (sync): {e}", exc_info=True)
            return []

    def get_backups_paginated_sync(
        self,
        limit: int = 12,
        offset: int = 0,
        game_id: int | None = None,
    ) -> tuple[list[GameDLLBackup], int]:
        """
        Get backups with pagination for initial display.

        SYNC method designed for ThreadPoolExecutor parallelism.
        Enables fast initial load by returning only the first page of results
        along with total count for pagination UI.

        Args:
            limit: Maximum number of backups to return (default 12 for initial grid)
            offset: Number of backups to skip for pagination
            game_id: Optional game ID to filter by

        Returns:
            Tuple of (list of GameDLLBackup objects, total count)
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Build base query components
            base_query = """
                SELECT b.id, b.game_dll_id, gd.game_id, g.name,
                       gd.dll_type, gd.dll_filename, b.backup_path,
                       b.original_version, b.backup_created_at,
                       b.backup_size, b.is_active
                FROM dll_backups b
                INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                INNER JOIN games g ON gd.game_id = g.id
                WHERE b.is_active = 1
            """

            count_query = """
                SELECT COUNT(*)
                FROM dll_backups b
                INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                WHERE b.is_active = 1
            """

            params: list[int] = []
            if game_id is not None:
                base_query += " AND gd.game_id = ?"
                count_query += " AND gd.game_id = ?"
                params.append(game_id)

            # Get total count first (fast indexed query)
            cursor.execute(count_query, params)
            total_count = cursor.fetchone()[0]

            # Get paginated results
            base_query += " ORDER BY b.backup_created_at DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])

            cursor.execute(base_query, params)

            backups = []
            for row in cursor:
                backups.append(GameDLLBackup(
                    id=row[0],
                    game_dll_id=row[1],
                    game_id=row[2],
                    game_name=row[3],
                    dll_type=row[4],
                    dll_filename=row[5],
                    backup_path=row[6],
                    original_version=row[7],
                    backup_created_at=db_timestamp(row[8]),
                    backup_size=row[9],
                    is_active=bool(row[10])
                ))

            return backups, total_count

        except Exception as e:
            logger.error(f"Error getting paginated backups (sync): {e}", exc_info=True)
            return [], 0

    def get_backups_grouped_by_game_sync(
        self,
        game_id: int | None = None,
    ) -> dict[int, list[GameDLLBackup]]:
        """
        Get backups grouped by game ID for BackupGroup display.

        SYNC method designed for ThreadPoolExecutor parallelism.
        Returns backups organized by game for efficient UI rendering
        of game-grouped backup cards.

        Args:
            game_id: Optional game ID to filter by (returns single-game dict if set)

        Returns:
            Dict mapping game_id to list of GameDLLBackup objects
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            query = """
                SELECT b.id, b.game_dll_id, gd.game_id, g.name,
                       gd.dll_type, gd.dll_filename, b.backup_path,
                       b.original_version, b.backup_created_at,
                       b.backup_size, b.is_active
                FROM dll_backups b
                INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                INNER JOIN games g ON gd.game_id = g.id
                WHERE b.is_active = 1
            """

            params: list[int] = []
            if game_id is not None:
                query += " AND gd.game_id = ?"
                params.append(game_id)

            # Order by game name first, then by backup date for grouping
            query += " ORDER BY g.name, b.backup_created_at DESC"

            cursor.execute(query, params)

            # Group by game_id during iteration (single pass)
            grouped: dict[int, list[GameDLLBackup]] = {}
            for row in cursor:
                backup = GameDLLBackup(
                    id=row[0],
                    game_dll_id=row[1],
                    game_id=row[2],
                    game_name=row[3],
                    dll_type=row[4],
                    dll_filename=row[5],
                    backup_path=row[6],
                    original_version=row[7],
                    backup_created_at=db_timestamp(row[8]),
                    backup_size=row[9],
                    is_active=bool(row[10])
                )
                game_id_key = backup.game_id
                if game_id_key not in grouped:
                    grouped[game_id_key] = []
                grouped[game_id_key].append(backup)

            return grouped

        except Exception as e:
            logger.error(f"Error getting grouped backups (sync): {e}", exc_info=True)
            return {}

    def get_orphaned_backups_grouped_sync(self) -> dict[int, list[GameDLLBackup]]:
        """
        Get active backups whose owning game is no longer in the library,
        grouped for display under an "Unlinked games" section.

        An orphaned backup is an active ``dll_backups`` row that the standard
        per-game view drops because its ``game_dlls`` / ``games`` rows were
        deleted without the ON DELETE CASCADE firing (game removed, rescanned,
        unlinked, or a delete performed on a connection with foreign_keys OFF).
        These rows ARE counted by ``get_backup_summary_stats_sync`` (which reads
        raw ``dll_backups``) yet are invisible and individually unrestorable /
        undeletable in the per-game view — this method surfaces them so the
        header total and the displayed groups reconcile.

        This is the exact COMPLEMENT of ``get_backups_grouped_by_game_sync``:
        that method returns rows whose ``games`` row exists (INNER JOIN); this
        returns rows whose ``games`` row does NOT (LEFT JOIN ... WHERE
        ``g.id IS NULL``). Their union is every active backup, so
        ``(linked count/bytes) + (orphaned count/bytes) == summary stats`` — the
        drift that made the header total unreachable is removed by construction.

        SYNC method for ThreadPoolExecutor / HyperParallelLoader ``LoadTask``
        use; uses the thread-local connection for reuse.

        Returns:
            Dict mapping a SYNTHETIC NEGATIVE game id (stable per derived game
            label, never colliding with real positive game ids) to a list of
            ``GameDLLBackup`` objects — identical in shape to
            ``get_backups_grouped_by_game_sync`` for drop-in ``BackupGroup``
            reuse. Each backup carries a recovered, display-ready ``game_name``
            (derived from ``backup_path``), a derived ``dll_filename`` /
            ``dll_type``, and its real ``id`` / ``backup_path`` so the existing
            restore/delete callbacks operate unchanged. All backups in a group
            share the group's synthetic ``game_id``, and (as the view already
            does) ``backups[0].game_name`` is a valid group title.
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # LEFT JOINs + "g.id IS NULL" == the complement of the INNER-JOIN
            # linked query. Captures BOTH orphan shapes: game_dlls missing
            # (dangling game_dll_id) and game_dlls present but its game deleted.
            # gd.* is recovered opportunistically; game_name always comes from
            # the path since the games row is gone in every orphan case.
            cursor.execute("""
                SELECT b.id, b.game_dll_id, gd.game_id, gd.dll_type,
                       gd.dll_filename, b.backup_path, b.original_version,
                       b.backup_created_at, b.backup_size, b.is_active
                FROM dll_backups b
                LEFT JOIN game_dlls gd ON b.game_dll_id = gd.id
                LEFT JOIN games g ON gd.game_id = g.id
                WHERE b.is_active = 1 AND g.id IS NULL
                ORDER BY b.backup_created_at DESC
            """)

            grouped: dict[int, list[GameDLLBackup]] = {}
            for row in cursor:
                backup_path = row[5]
                group_label = _derive_orphan_game_label(backup_path)
                group_id = _orphan_group_id(group_label)

                # Prefer any surviving game_dlls metadata; fall back to path.
                dll_filename = row[4] or _derive_orphan_dll_filename(backup_path)
                dll_type = row[3] or _derive_orphan_dll_type(dll_filename)

                created_raw = row[7]
                created = (
                    db_timestamp(created_raw)
                    if created_raw else datetime.now()
                )

                backup = GameDLLBackup(
                    id=row[0],
                    game_dll_id=row[1],
                    game_id=group_id,
                    game_name=group_label,
                    dll_type=dll_type,
                    dll_filename=dll_filename,
                    backup_path=backup_path,
                    original_version=row[6],
                    backup_created_at=created,
                    backup_size=row[8] or 0,
                    is_active=bool(row[9]),
                )
                grouped.setdefault(group_id, []).append(backup)

            return grouped

        except Exception as e:
            logger.error(f"Error getting orphaned backups (sync): {e}", exc_info=True)
            return {}

    # ===== Backup Operations =====

    async def insert_backup(self, backup_data: dict[str, Any]) -> int | None:
        """Insert backup record"""
        return await anyio.to_thread.run_sync(self._insert_backup, backup_data, limiter=thread_io)

    def _insert_backup(self, backup_data: dict[str, Any]) -> int | None:
        """Insert backup (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # was_added marks a record whose "restore" means DELETE: the updater
            # created this DLL, so there is no earlier file to put back. Optional
            # and defaulted so existing callers keep replace semantics untouched.
            cursor.execute("""
                INSERT INTO dll_backups (
                    game_dll_id, backup_path, original_version, backup_size, was_added
                )
                VALUES (?, ?, ?, ?, ?)
                RETURNING id
            """, (
                backup_data['game_dll_id'],
                backup_data['backup_path'],
                backup_data.get('original_version'),
                backup_data.get('backup_size', 0),
                1 if backup_data.get('was_added') else 0,
            ))

            backup_id = cursor.fetchone()[0]
            conn.commit()
            return backup_id

        except Exception as e:
            logger.error(f"Error inserting backup: {e}", exc_info=True)
            conn.rollback()
            return None

    async def get_all_backups(self) -> list[DLLBackup]:
        """Get all active backups"""
        return await anyio.to_thread.run_sync(self._get_all_backups, limiter=thread_io)

    def _get_all_backups(self) -> list[DLLBackup]:
        """Get all backups (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT
                    b.id, b.game_dll_id, g.name, d.dll_filename,
                    b.backup_path, b.original_version, b.backup_created_at,
                    b.backup_size, b.is_active
                FROM dll_backups b
                JOIN game_dlls d ON b.game_dll_id = d.id
                JOIN games g ON d.game_id = g.id
                WHERE b.is_active = 1
                ORDER BY b.backup_created_at DESC
            """)

            backups = []
            for row in cursor.fetchall():
                backups.append(DLLBackup(
                    id=row[0],
                    game_dll_id=row[1],
                    game_name=row[2],
                    dll_filename=row[3],
                    backup_path=row[4],
                    original_version=row[5],
                    backup_created_at=db_timestamp(row[6]),
                    backup_size=row[7],
                    is_active=bool(row[8])
                ))

            return backups

        except Exception as e:
            logger.error(f"Error getting backups: {e}", exc_info=True)
            return []

    async def get_backup_by_id(self, backup_id: int) -> DLLBackup | None:
        """Get backup by ID"""
        return await anyio.to_thread.run_sync(self._get_backup_by_id, backup_id, limiter=thread_io)

    # Shared by _get_backup_by_id and get_backups_by_ids_sync.
    #
    # LEFT JOINs so ORPHANED backups (game_dlls/games rows deleted without
    # CASCADE) are still resolvable by id. Without this, both delete_backup and
    # restore_dll_from_backup — which fetch the row here first — would bail
    # with "Backup not found" for orphans, leaving them permanently
    # unmanageable. game_name/dll_filename are recovered from backup_path when
    # their source rows are gone.
    _BACKUP_BY_ID_SELECT = """
        SELECT
            b.id, b.game_dll_id, g.name, d.dll_filename,
            b.backup_path, b.original_version, b.backup_created_at,
            b.backup_size, b.is_active, b.was_added
        FROM dll_backups b
        LEFT JOIN game_dlls d ON b.game_dll_id = d.id
        LEFT JOIN games g ON d.game_id = g.id
    """

    @staticmethod
    def _row_to_resolved_backup(row) -> DLLBackup:
        backup_path = row[4]
        game_name = row[2] if row[2] is not None else _derive_orphan_game_label(backup_path)
        dll_filename = row[3] if row[3] is not None else _derive_orphan_dll_filename(backup_path)
        return DLLBackup(
            id=row[0],
            game_dll_id=row[1],
            game_name=game_name,
            dll_filename=dll_filename,
            backup_path=backup_path,
            original_version=row[5],
            backup_created_at=db_timestamp(row[6]),
            backup_size=row[7],
            is_active=bool(row[8]),
            was_added=bool(row[9]),
        )

    def _get_backup_by_id(self, backup_id: int) -> DLLBackup | None:
        """Get backup by ID (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(self._BACKUP_BY_ID_SELECT + " WHERE b.id = ?", (backup_id,))
            row = cursor.fetchone()
            return self._row_to_resolved_backup(row) if row else None

        except Exception as e:
            logger.error(f"Error getting backup by ID: {e}", exc_info=True)
            return None

    def get_backups_by_ids_sync(self, backup_ids: list[int]) -> dict[int, DLLBackup]:
        """Batch :meth:`get_backup_by_id`: one query for many ids.

        SYNC, thread-local connection. Same per-row result as
        ``get_backup_by_id`` (orphans resolved, inactive rows included); ids
        with no row are absent from the dict.
        """
        if not backup_ids:
            return {}
        conn = self._get_thread_connection()
        try:
            cursor = conn.execute(
                self._BACKUP_BY_ID_SELECT + " WHERE b.id IN (SELECT value FROM json_each(?))",
                (_json_list(backup_ids),),
            )
            return {row[0]: self._row_to_resolved_backup(row) for row in cursor}
        except Exception as e:
            logger.error(f"Error batch getting backups by ID: {e}", exc_info=True)
            return {}

    def record_backup_sync(
        self,
        dll_path: str,
        backup_path: str,
        original_version: str | None,
        backup_size: int,
        was_added: bool = False,
    ) -> int | None:
        """Record a new backup for a DLL in ONE write transaction.

        Looks up the game_dlls row by ``dll_path``, retires that DLL's previous
        active backups, and inserts the new row — atomically, so a concurrent
        reader never sees the DLL with zero or two active backups, and the hot
        update path pays for one transaction instead of three.

        Do the file I/O (version read, stat) BEFORE calling this; the write lock
        is held for the duration of the transaction.

        Returns the new backup id, or None when no game_dlls row exists for
        ``dll_path`` or on error.
        """
        conn = self._get_thread_connection()
        try:
            # IMMEDIATE: take the write lock up front so the lookup and the
            # writes see one consistent snapshot (no read->write upgrade race).
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id FROM game_dlls WHERE dll_path = ?", (dll_path,)
            ).fetchone()
            if row is None:
                conn.rollback()
                logger.warning(f"No game DLL record found for {dll_path}, cannot record backup metadata")
                return None
            game_dll_id = row[0]

            retired = conn.execute(
                "UPDATE dll_backups SET is_active = 0 WHERE game_dll_id = ? AND is_active = 1",
                (game_dll_id,),
            ).rowcount
            backup_id = conn.execute("""
                INSERT INTO dll_backups (
                    game_dll_id, backup_path, original_version, backup_size, was_added
                )
                VALUES (?, ?, ?, ?, ?)
                RETURNING id
            """, (
                game_dll_id, backup_path, original_version, backup_size, 1 if was_added else 0,
            )).fetchone()[0]
            conn.commit()

            if retired > 0:
                logger.info(f"Marked {retired} old backup(s) as inactive for game_dll_id {game_dll_id}")
            return backup_id

        except Exception as e:
            logger.error(f"Error recording backup: {e}", exc_info=True)
            try:
                conn.rollback()
            except Exception:
                pass
            return None

    async def mark_backup_inactive(self, backup_id: int):
        """Mark backup as inactive"""
        return await anyio.to_thread.run_sync(self._mark_backup_inactive, backup_id, limiter=thread_io)

    def _mark_backup_inactive(self, backup_id: int):
        """Mark backup inactive (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                UPDATE dll_backups
                SET is_active = 0
                WHERE id = ?
            """, (backup_id,))

            conn.commit()

        except Exception as e:
            logger.error(f"Error marking backup inactive: {e}", exc_info=True)
            conn.rollback()

    async def mark_old_backups_inactive(self, game_dll_id: int):
        """Mark all existing backups for a game DLL as inactive"""
        return await anyio.to_thread.run_sync(self._mark_old_backups_inactive, game_dll_id, limiter=thread_io)

    def _mark_old_backups_inactive(self, game_dll_id: int):
        """Mark old backups inactive (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                UPDATE dll_backups
                SET is_active = 0
                WHERE game_dll_id = ? AND is_active = 1
            """, (game_dll_id,))

            affected_rows = cursor.rowcount
            conn.commit()

            if affected_rows > 0:
                logger.info(f"Marked {affected_rows} old backup(s) as inactive for game_dll_id {game_dll_id}")

        except Exception as e:
            logger.error(f"Error marking old backups inactive: {e}", exc_info=True)
            conn.rollback()

    async def mark_backup_restored(self, backup_id: int):
        """Mark backup as inactive AND record the restore timestamp.

        This is the canonical way to indicate a user performed a rollback.
        Distinguishes user-initiated rollbacks from administrative deactivations.
        """
        return await anyio.to_thread.run_sync(self._mark_backup_restored, backup_id, limiter=thread_io)

    def _mark_backup_restored(self, backup_id: int):
        """Mark backup restored (runs in thread)."""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                UPDATE dll_backups
                SET is_active = 0,
                    restored_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (backup_id,))

            conn.commit()

        except Exception as e:
            logger.error(f"Error marking backup restored: {e}", exc_info=True)
            conn.rollback()

    async def record_post_update_version(self, dll_path: str, post_update_version: str):
        """Record the version a DLL was updated to, on the most recent active backup.

        Used by rollback detection: pairs `original_version` (what the user rolled back TO)
        with `post_update_version` (what they rolled back FROM).
        """
        return await anyio.to_thread.run_sync(self._record_post_update_version, dll_path, post_update_version, limiter=thread_io)

    def _record_post_update_version(self, dll_path: str, post_update_version: str):
        """Record post-update version (runs in thread).

        Targets the most recent active backup for this dll_path. If none is active
        (e.g. update without backup), silently no-ops — rollback detection needs the
        backup anyway.
        """
        if not post_update_version:
            return
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                UPDATE dll_backups
                SET post_update_version = ?
                WHERE id = (
                    SELECT b.id FROM dll_backups b
                    JOIN game_dlls d ON b.game_dll_id = d.id
                    WHERE d.dll_path = ? AND b.is_active = 1
                    ORDER BY b.backup_created_at DESC
                    LIMIT 1
                )
            """, (post_update_version, dll_path))
            conn.commit()

        except Exception as e:
            logger.error(f"Error recording post-update version: {e}", exc_info=True)
            conn.rollback()

    async def get_flagged_dll_versions(
        self,
        threshold: int = ROLLBACK_FLAG_THRESHOLD,
        window_days: float = ROLLBACK_WINDOW_DAYS,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Get DLL versions flagged as likely-problematic based on user's rollback history.

        DLLs are vendor-signed, so a given (dll_filename, version) is identical across
        every game it ships in — a bad version is bad universally. A (dll_filename,
        post_update_version) is flagged when >= threshold total rollback events target
        it within window_days of updating away from it (may be the same game multiple
        times, different games, or any mix).

        Returns:
            Dict keyed by (dll_filename, post_update_version) → {
                'count': int,          # Total rollback events (rows) for this version
                'games': list[str],    # Distinct game names affected (for display)
                'from_versions': list[str],  # Versions user rolled back TO
            }
        """
        return await anyio.to_thread.run_sync(self._get_flagged_dll_versions, threshold, window_days, limiter=thread_io)

    def _get_flagged_dll_versions(
        self,
        threshold: int = ROLLBACK_FLAG_THRESHOLD,
        window_days: float = ROLLBACK_WINDOW_DAYS,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Get flagged DLL versions (runs in thread).

        Groups restored backups by (dll_filename, post_update_version) and flags when
        the total rollback event count >= threshold. Vendor-signed DLLs don't differ
        between games, so each rollback event is an independent vote against the
        version, regardless of which game it came from.
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            window_hours = window_days * 24.0
            cursor.execute("""
                SELECT
                    d.dll_filename,
                    b.original_version,
                    b.post_update_version,
                    g.name AS game_name,
                    g.id AS game_id
                FROM dll_backups b
                JOIN game_dlls d ON b.game_dll_id = d.id
                JOIN games g ON d.game_id = g.id
                WHERE b.restored_at IS NOT NULL
                  AND b.post_update_version IS NOT NULL
                  AND b.post_update_version != ''
                  AND (JULIANDAY(b.restored_at) - JULIANDAY(b.backup_created_at)) * 24.0 <= ?
            """, (window_hours,))

            rows = cursor.fetchall()

            grouped: dict[tuple[str, str], dict[str, Any]] = {}
            for dll_filename, original_version, post_update_version, game_name, game_id in rows:
                key = (dll_filename, post_update_version)
                entry = grouped.setdefault(key, {
                    'event_count': 0,
                    'game_ids': set(),
                    'games': [],
                    'from_versions': set(),
                })
                entry['event_count'] += 1
                if game_id not in entry['game_ids']:
                    entry['game_ids'].add(game_id)
                    entry['games'].append(game_name)
                if original_version:
                    entry['from_versions'].add(original_version)

            flagged: dict[tuple[str, str], dict[str, Any]] = {}
            for key, entry in grouped.items():
                if entry['event_count'] >= threshold:
                    flagged[key] = {
                        'count': entry['event_count'],
                        'games': entry['games'],
                        'from_versions': sorted(entry['from_versions']),
                    }
            return flagged

        except Exception as e:
            logger.error(f"Error getting flagged DLL versions: {e}", exc_info=True)
            return {}

    async def cleanup_duplicate_backups(self):
        """
        Clean up duplicate backup entries by keeping only the most recent backup for each DLL
        This is a one-time cleanup for existing databases with duplicates
        """
        return await anyio.to_thread.run_sync(self._cleanup_duplicate_backups, limiter=thread_io)

    def _cleanup_duplicate_backups(self):
        """Cleanup duplicate backups (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # For each game_dll_id, keep only the most recent active backup
            cursor.execute("""
                UPDATE dll_backups
                SET is_active = 0
                WHERE is_active = 1
                AND id NOT IN (
                    SELECT MAX(id)
                    FROM dll_backups
                    WHERE is_active = 1
                    GROUP BY game_dll_id
                )
            """)

            affected_rows = cursor.rowcount
            conn.commit()

            if affected_rows > 0:
                logger.info(f"Cleaned up {affected_rows} duplicate backup entries")
            else:
                logger.info("No duplicate backups found")

            return affected_rows

        except sqlite3.OperationalError as e:
            if "readonly database" in str(e):
                logger.warning(f"Database is read-only. "
                              f"To fix: chown $USER:$USER {self.db_path}")
            else:
                logger.error(f"Error cleaning up duplicate backups: {e}", exc_info=True)
            conn.rollback()
            return 0
        except Exception as e:
            logger.error(f"Error cleaning up duplicate backups: {e}", exc_info=True)
            conn.rollback()
            return 0

    async def delete_all_backups(self):
        """Mark all active backups as inactive"""
        return await anyio.to_thread.run_sync(self._delete_all_backups, limiter=thread_io)

    def _delete_all_backups(self):
        """Delete all backups (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Mark all active backups as inactive
            cursor.execute("""
                UPDATE dll_backups
                SET is_active = 0
                WHERE is_active = 1
            """)

            affected_rows = cursor.rowcount
            conn.commit()

            logger.info(f"Marked {affected_rows} backup(s) as inactive")
            return affected_rows

        except Exception as e:
            logger.error(f"Error deleting all backups: {e}", exc_info=True)
            conn.rollback()
            return 0

    # ===== Update History Operations =====

    async def record_update_history(self, history_data: dict[str, Any]):
        """Record update history"""
        return await anyio.to_thread.run_sync(self._record_update_history, history_data, limiter=thread_io)

    def _record_update_history(self, history_data: dict[str, Any]):
        """Record update history (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                INSERT INTO update_history (game_dll_id, from_version, to_version, success)
                VALUES (?, ?, ?, ?)
            """, (
                history_data['game_dll_id'],
                history_data.get('from_version'),
                history_data.get('to_version'),
                history_data['success']
            ))

            conn.commit()

        except Exception as e:
            logger.error(f"Error recording update history: {e}", exc_info=True)
            conn.rollback()

    # ===== Steam Integration Operations =====

    async def upsert_steam_app(self, app_id: int, name: str):
        """Insert or update Steam app list entry"""
        return await anyio.to_thread.run_sync(self._upsert_steam_app, app_id, name, limiter=thread_io)

    def _upsert_steam_app(self, app_id: int, name: str):
        """Upsert Steam app (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                INSERT INTO steam_app_list (app_id, name, last_updated)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(app_id) DO UPDATE SET
                    name = excluded.name,
                    last_updated = CURRENT_TIMESTAMP
            """, (app_id, name))

            conn.commit()

        except Exception as e:
            logger.error(f"Error upserting Steam app: {e}", exc_info=True)
            conn.rollback()

    async def find_steam_app_by_name(self, game_name: str) -> int | None:
        """Find Steam app ID by game name"""
        return await anyio.to_thread.run_sync(self._find_steam_app_by_name, game_name, limiter=thread_io)

    def _find_steam_app_by_name(self, game_name: str) -> int | None:
        """Find Steam app by name (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Normalize name for comparison
            normalized_name = game_name.lower().strip()

            # Try exact match first
            cursor.execute("""
                SELECT app_id FROM steam_app_list
                WHERE LOWER(name) = ?
                LIMIT 1
            """, (normalized_name,))

            row = cursor.fetchone()
            if row:
                return row[0]

            # Try partial match
            cursor.execute("""
                SELECT app_id FROM steam_app_list
                WHERE LOWER(name) LIKE ?
                LIMIT 1
            """, (f"%{normalized_name}%",))

            row = cursor.fetchone()
            if row:
                return row[0]

            return None

        except Exception as e:
            logger.error(f"Error finding Steam app by name: {e}", exc_info=True)
            return None

    async def get_steam_app_list_timestamp(self) -> datetime | None:
        """Get timestamp of last Steam app list update"""
        return await anyio.to_thread.run_sync(self._get_steam_app_list_timestamp, limiter=thread_io)

    def _get_steam_app_list_timestamp(self) -> datetime | None:
        """Get Steam app list timestamp (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT MAX(last_updated) FROM steam_app_list
            """)

            row = cursor.fetchone()
            if row and row[0]:
                return db_timestamp(row[0])
            return None

        except Exception as e:
            logger.error(f"Error getting Steam app list timestamp: {e}", exc_info=True)
            return None

    async def cache_steam_image(self, app_id: int, local_path: str):
        """Cache Steam image metadata"""
        return await anyio.to_thread.run_sync(self._cache_steam_image, app_id, local_path, limiter=thread_io)

    def _cache_steam_image(self, app_id: int, local_path: str):
        """Cache Steam image (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                INSERT INTO steam_images (steam_app_id, image_url, local_path, fetch_failed)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(steam_app_id) DO UPDATE SET
                    local_path = excluded.local_path,
                    cached_at = CURRENT_TIMESTAMP,
                    fetch_failed = 0
            """, (
                app_id,
                # Informational only (never read back to decide freshness). Reflects
                # the new primary asset; the actual cached art may be a header.jpg or
                # appdetails fallback — the on-disk local_path is the source of truth.
                f"https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/library_hero.jpg",
                local_path
            ))

            conn.commit()

        except Exception as e:
            logger.error(f"Error caching Steam image: {e}", exc_info=True)
            conn.rollback()

    async def get_cached_image_path(self, app_id: int) -> str | None:
        """Get cached image path for Steam app"""
        return await anyio.to_thread.run_sync(self._get_cached_image_path, app_id, limiter=thread_io)

    def _get_cached_image_path(self, app_id: int) -> str | None:
        """Get cached image path (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT local_path FROM steam_images
                WHERE steam_app_id = ? AND fetch_failed = 0
            """, (app_id,))

            row = cursor.fetchone()
            return row[0] if row else None

        except Exception as e:
            logger.error(f"Error getting cached image path: {e}", exc_info=True)
            return None

    async def batch_get_cached_image_paths(self, app_ids: list[int]) -> dict[int, str]:
        """
        Batch get cached image paths for multiple Steam apps.

        Performance: Single query instead of N queries for N games.
        Reduces database roundtrips from N to 1.

        Args:
            app_ids: List of Steam app IDs

        Returns:
            Dict mapping app_id to local_path (only for cached images)
        """
        if not app_ids:
            return {}
        return await anyio.to_thread.run_sync(self._batch_get_cached_image_paths, app_ids, limiter=thread_io)

    def _batch_get_cached_image_paths(self, app_ids: list[int]) -> dict[int, str]:
        """Batch get cached image paths (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            in_json = _json_list(app_ids)
            cursor.execute("""
                SELECT steam_app_id, local_path FROM steam_images
                WHERE steam_app_id IN (SELECT value FROM json_each(?)) AND fetch_failed = 0
            """, (in_json,))

            result = {}
            for row in cursor:
                result[row[0]] = row[1]
            return result

        except Exception as e:
            logger.error(f"Error batch getting cached image paths: {e}", exc_info=True)
            return {}

    def get_mosaic_app_ids_sync(self, limit: int = 60) -> list[int]:
        """Return up to ``limit`` distinct non-null ``steam_app_id`` values from games.

        Sync (for HyperParallelLoader / direct UI-thread calls). Powers the hub
        mosaic, which only needs a handful of app IDs to render artwork - this
        avoids loading the entire games table just to read ~6 image IDs.

        Args:
            limit: Maximum number of distinct app IDs to return.

        Returns:
            List of distinct steam_app_id ints (at most ``limit``).
        """
        if limit <= 0:
            return []

        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                """
                SELECT DISTINCT steam_app_id
                FROM games
                WHERE steam_app_id IS NOT NULL
                LIMIT ?
                """,
                (limit,),
            )
            return [row[0] for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"Error getting mosaic app ids: {e}", exc_info=True)
            return []

    def batch_get_app_ids_for_games_sync(self, game_ids: list[int]) -> dict[int, int]:
        """Map ``game_id -> steam_app_id`` for the given games, skipping nulls.

        Sync single-query (chunked) lookup for the backups-view artwork, replacing
        a full games-table load previously used to map a handful of IDs.

        Args:
            game_ids: Game database IDs to look up.

        Returns:
            Dict mapping game_id to steam_app_id (games with NULL app_id are omitted).
        """
        if not game_ids:
            return {}

        conn = self._get_thread_connection()
        cursor = conn.cursor()
        result: dict[int, int] = {}

        # One JSON parameter, so no chunking is needed to stay under SQLite's
        # bound-parameter limit however many ids there are.
        try:
            cursor.execute(
                """
                SELECT id, steam_app_id
                FROM games
                WHERE id IN (SELECT value FROM json_each(?)) AND steam_app_id IS NOT NULL
                """,
                (_json_list(game_ids),),
            )
            for row in cursor.fetchall():
                result[row[0]] = row[1]
            return result
        except Exception as e:
            logger.error(f"Error batch getting app ids for games: {e}", exc_info=True)
            return result

    async def mark_image_fetch_failed(self, app_id: int):
        """Mark image fetch as failed"""
        return await anyio.to_thread.run_sync(self._mark_image_fetch_failed, app_id, limiter=thread_io)

    def _mark_image_fetch_failed(self, app_id: int):
        """Mark image fetch failed (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                INSERT INTO steam_images (steam_app_id, image_url, fetch_failed)
                VALUES (?, ?, 1)
                ON CONFLICT(steam_app_id) DO UPDATE SET
                    fetch_failed = 1
            """, (
                app_id,
                # Informational only (image_url is never read back). Reflects the
                # new primary asset for consistency with _cache_steam_image.
                f"https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/library_hero.jpg"
            ))

            conn.commit()

        except Exception as e:
            logger.error(f"Error marking image fetch failed: {e}", exc_info=True)
            conn.rollback()

    async def is_image_fetch_failed(self, app_id: int) -> bool:
        """Check if image fetch has already failed for this app"""
        return await anyio.to_thread.run_sync(self._is_image_fetch_failed, app_id, limiter=thread_io)

    def _is_image_fetch_failed(self, app_id: int) -> bool:
        """Check if image fetch failed (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT fetch_failed FROM steam_images
                WHERE steam_app_id = ?
            """, (app_id,))

            row = cursor.fetchone()
            return row[0] == 1 if row else False

        except Exception as e:
            logger.error(f"Error checking image fetch status: {e}", exc_info=True)
            return False

    async def clear_steam_images_cache(self):
        """
        Clear all steam image cache entries (for migration).

        Non-blocking: runs in thread pool via asyncio.to_thread().
        """
        return await anyio.to_thread.run_sync(self._clear_steam_images_cache, limiter=thread_io)

    def _clear_steam_images_cache(self):
        """Clear all steam image cache entries (runs in thread) - uses thread-local connection."""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("DELETE FROM steam_images")
            conn.commit()
            logger.info(f"Cleared {cursor.rowcount} steam image cache entries")
        except Exception as e:
            logger.error(f"Error clearing steam images cache: {e}", exc_info=True)
            conn.rollback()

    # ===== Steam Apps FTS5 Operations (Phase 3) =====

    async def upsert_steam_apps(self, apps: list[tuple[int, str, str, str]]) -> int:
        """
        Bulk insert/update Steam apps with FTS5 indexing.

        Uses INSERT OR REPLACE with batching for optimal performance.
        Batch size of 1000 balances memory usage and transaction overhead.

        Performance: ~207K apps in ~2-3 seconds with proper batching.

        Args:
            apps: List of tuples (appid, name, name_normalized, name_search)
                  where name_normalized is space-less (exact-match lookup) and
                  name_search is normalized WITH spaces (FTS word tokens).

        Returns:
            Number of apps upserted
        """
        if not apps:
            return 0

        return await anyio.to_thread.run_sync(self._upsert_steam_apps, apps, limiter=thread_io)

    def _upsert_steam_apps(self, apps: list[tuple[int, str, str, str]]) -> int:
        """Bulk upsert Steam apps (runs in thread).

        Commits after every batch and rolls back on error, so it leaves the
        thread-local connection with no open transaction. For a full reload of
        the app list prefer :meth:`replace_steam_apps`, which skips the per-row
        FTS triggers entirely.
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Batch size for optimal performance
            BATCH_SIZE = 1000
            total_upserted = 0

            # Process in batches to avoid memory pressure
            for i in range(0, len(apps), BATCH_SIZE):
                batch = apps[i:i + BATCH_SIZE]

                # Use INSERT OR REPLACE which triggers the FTS5 update triggers
                cursor.executemany("""
                    INSERT OR REPLACE INTO steam_apps (appid, name, name_normalized, name_search)
                    VALUES (?, ?, ?, ?)
                """, batch)

                total_upserted += len(batch)

                # Commit after each batch to avoid holding locks too long
                if i + BATCH_SIZE < len(apps):
                    conn.commit()

            conn.commit()
            logger.info(f"Upserted {total_upserted} Steam apps to database")
            return total_upserted

        except Exception as e:
            logger.error(f"Error upserting Steam apps: {e}", exc_info=True)
            conn.rollback()
            return 0

    async def search_steam_app(self, query: str, limit: int = 10) -> list[tuple[int, str]]:
        """
        FTS5 full-text search for Steam apps by name.

        Uses FTS5 MATCH for high-performance prefix and fuzzy matching.

        Args:
            query: Search query string
            limit: Maximum results to return (default 10)

        Returns:
            List of tuples (appid, name) matching the query
        """
        return await anyio.to_thread.run_sync(self._search_steam_app, query, limit, limiter=thread_io)

    def _search_steam_app(self, query: str, limit: int) -> list[tuple[int, str]]:
        """FTS5 search for Steam app (runs in thread).

        The query is normalized the SAME way the index is built
        (normalize_search_name: lowercase, drop punctuation, KEEP spaces) so a
        punctuated title like "S.T.A.L.K.E.R. 2" becomes the query "stalker 2"
        and matches the tokenized name_search column. This removes the two ways
        the pre-#246 path failed: FTS5 syntax errors from raw punctuation (e.g.
        the '.' in "S.T.A.L.K.E.R.") and the missing word tokens for multi-word
        queries against a space-less column.

        Uses the reusable thread-local connection (read-only SELECT/MATCH — no
        implicit transaction is opened, so nothing is left dangling on reuse).
        This runs per debounced search keystroke against the 207K-row FTS table,
        so avoiding a fresh connect()/close() per call matters.
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Normalize the query to the same token space as the index.
            # After this only [a-z0-9 ] remain, so no FTS5 special char (" ' - + *
            # ( ) : . , / ! ? etc.) can survive to break MATCH parsing.
            normalized_query = normalize_search_name(query)
            words = normalized_query.split()
            if not words:
                return []

            # Prefix-match the last word so incremental typing matches
            # ("stalker 2 hea" -> "stalker 2 hea*"). Earlier words are exact
            # tokens, all AND-ed together by FTS5.
            fts_query = " ".join(words[:-1] + [words[-1] + "*"]).strip()
            if not fts_query:
                return []

            # Use FTS5 MATCH for search, join with steam_apps for data
            cursor.execute("""
                SELECT s.appid, s.name
                FROM steam_apps_fts fts
                JOIN steam_apps s ON fts.rowid = s.appid
                WHERE steam_apps_fts MATCH ?
                ORDER BY rank
                LIMIT ?
            """, (fts_query, limit))

            results = [(row[0], row[1]) for row in cursor.fetchall()]
            return results

        except Exception as e:
            # FTS5 MATCH can still fail on pathological input - fall back to LIKE.
            # Compare a space-less/punctuation-less form of the input against the
            # space-less name_normalized column so "S.T.A.L.K.E.R. 2" still hits
            # "stalker2heartofchornobyl".
            logger.debug(f"FTS5 search failed, falling back to LIKE: {e}")
            try:
                spaceless = normalize_search_name_spaceless(query)
                if not spaceless:
                    return []
                cursor.execute("""
                    SELECT appid, name
                    FROM steam_apps
                    WHERE name_normalized LIKE ?
                    LIMIT ?
                """, (f"%{spaceless}%", limit))

                return [(row[0], row[1]) for row in cursor.fetchall()]
            except Exception as e2:
                logger.error(f"Error searching Steam apps: {e2}", exc_info=True)
                return []

    async def get_steam_app_by_name(self, name_normalized: str) -> int | None:
        """
        Exact match lookup for Steam app by normalized name.

        Uses the idx_steam_apps_normalized index for O(log n) lookup.

        Args:
            name_normalized: Normalized game name (lowercase, no spaces)

        Returns:
            Steam app ID if found, None otherwise
        """
        return await anyio.to_thread.run_sync(self._get_steam_app_by_name, name_normalized, limiter=thread_io)

    def _get_steam_app_by_name(self, name_normalized: str) -> int | None:
        """Get Steam app by normalized name (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT appid FROM steam_apps
                WHERE name_normalized = ?
                LIMIT 1
            """, (name_normalized,))

            row = cursor.fetchone()
            return row[0] if row else None

        except Exception as e:
            logger.error(f"Error getting Steam app by name: {e}", exc_info=True)
            return None

    async def get_steam_apps_count(self) -> int:
        """
        Get the count of Steam apps in the database.

        Useful for checking if the database needs to be populated.

        Returns:
            Number of Steam apps in the database
        """
        return await anyio.to_thread.run_sync(self._get_steam_apps_count, limiter=thread_io)

    def _get_steam_apps_count(self) -> int:
        """Get Steam apps count (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("SELECT COUNT(*) FROM steam_apps")
            row = cursor.fetchone()
            return row[0] if row else 0

        except Exception as e:
            logger.error(f"Error getting Steam apps count: {e}", exc_info=True)
            return 0

    async def clear_steam_apps(self):
        """
        Clear all Steam apps from the database.

        This also clears the FTS5 index via the DELETE trigger.
        """
        return await anyio.to_thread.run_sync(self._clear_steam_apps, limiter=thread_io)

    def _clear_steam_apps(self):
        """Clear all Steam apps (runs in thread).

        The bulk delete fires the FTS5 delete trigger per row; for a full
        reload use :meth:`replace_steam_apps` instead.
        """
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("DELETE FROM steam_apps")
            conn.commit()
            logger.info(f"Cleared {cursor.rowcount} Steam apps from database")
        except Exception as e:
            logger.error(f"Error clearing Steam apps: {e}", exc_info=True)
            conn.rollback()

    async def replace_steam_apps(self, apps: list[tuple[int, str, str, str]]) -> int:
        """Replace the whole Steam app list in ONE transaction.

        The fast path for a full app-list refresh (instead of ``clear_steam_apps``
        followed by ``upsert_steam_apps``): the FTS sync triggers are dropped, the
        table is emptied and bulk-loaded, the FTS index is rebuilt once from the
        content table, and the triggers are recreated — all atomically, so a
        concurrent search sees either the old list or the new one, never an
        empty or half-indexed table. A one-pass ``'rebuild'`` is far cheaper than
        firing a delete + insert trigger for each of ~200K rows.

        Args:
            apps: Same shape ``upsert_steam_apps`` takes — tuples of
                (appid, name, name_normalized, name_search). Duplicate appids are
                collapsed, last one wins (what INSERT OR REPLACE did).

        Returns:
            Number of distinct apps stored; 0 on error (the previous list is then
            left intact) or when ``apps`` is empty (an empty download never
            wipes the existing list).
        """
        if not apps:
            return 0
        return await anyio.to_thread.run_sync(self.replace_steam_apps_sync, apps, limiter=thread_io)

    def replace_steam_apps_sync(self, apps: list[tuple[int, str, str, str]]) -> int:
        """Sync body of :meth:`replace_steam_apps` (thread-local connection)."""
        if not apps:
            return 0

        # Dedupe by appid (last wins), then insert in appid order so every
        # insert appends to the rowid B-tree instead of splitting pages.
        by_appid = {app[0]: app for app in apps}
        rows = [by_appid[appid] for appid in sorted(by_appid)]

        conn = self._get_thread_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for name in _STEAM_FTS_TRIGGER_NAMES:
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            # No WHERE and no triggers: SQLite's truncate optimisation applies.
            conn.execute("DELETE FROM steam_apps")
            conn.executemany(
                "INSERT INTO steam_apps (appid, name, name_normalized, name_search) VALUES (?, ?, ?, ?)",
                rows,
            )
            conn.execute("INSERT INTO steam_apps_fts(steam_apps_fts) VALUES('rebuild')")
            for trigger_sql in _STEAM_FTS_TRIGGERS_SQL:
                conn.execute(trigger_sql)
            conn.commit()
        except Exception as e:
            logger.error(f"Error replacing Steam apps: {e}", exc_info=True)
            try:
                conn.rollback()
            except Exception:
                pass
            return 0

        # Merge the freshly built FTS b-trees into one segment for faster
        # MATCH. Separate transaction: the new list is already committed, so a
        # failure here costs only query speed.
        try:
            conn.execute("INSERT INTO steam_apps_fts(steam_apps_fts) VALUES('optimize')")
            conn.commit()
        except Exception as e:
            logger.debug(f"FTS optimize after Steam app reload failed: {e}")
            try:
                conn.rollback()
            except Exception:
                pass

        logger.info(f"Replaced Steam app list with {len(rows)} apps")
        return len(rows)

    # ===== Per-Game Backup Operations =====

    async def get_backups_for_game(self, game_id: int) -> list[GameDLLBackup]:
        """
        Get all active backups for a specific game.

        Args:
            game_id: Database ID of the game

        Returns:
            List of GameDLLBackup objects for the game, ordered by creation date (newest first)
        """
        return await anyio.to_thread.run_sync(self._get_backups_for_game, game_id, limiter=thread_io)

    def _get_backups_for_game(self, game_id: int) -> list[GameDLLBackup]:
        """Get backups for game (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT b.id, b.game_dll_id, gd.game_id, g.name,
                       gd.dll_type, gd.dll_filename, b.backup_path,
                       b.original_version, b.backup_created_at,
                       b.backup_size, b.is_active
                FROM dll_backups b
                INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                INNER JOIN games g ON gd.game_id = g.id
                WHERE gd.game_id = ? AND b.is_active = 1
                ORDER BY b.backup_created_at DESC
            """, (game_id,))

            backups = []
            for row in cursor.fetchall():
                backups.append(GameDLLBackup(
                    id=row[0],
                    game_dll_id=row[1],
                    game_id=row[2],
                    game_name=row[3],
                    dll_type=row[4],
                    dll_filename=row[5],
                    backup_path=row[6],
                    original_version=row[7],
                    backup_created_at=db_timestamp(row[8]),
                    backup_size=row[9],
                    is_active=bool(row[10])
                ))

            return backups

        except Exception as e:
            logger.error(f"Error getting backups for game {game_id}: {e}", exc_info=True)
            return []

    async def game_has_backups(self, game_id: int) -> bool:
        """
        Check if a game has any active backups.

        Uses EXISTS + LIMIT 1 for optimal performance - stops at first match.

        Args:
            game_id: Database ID of the game

        Returns:
            True if game has at least one active backup, False otherwise
        """
        return await anyio.to_thread.run_sync(self._game_has_backups, game_id, limiter=thread_io)

    def _game_has_backups(self, game_id: int) -> bool:
        """Check if game has backups (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT EXISTS(
                    SELECT 1
                    FROM dll_backups b
                    INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                    WHERE gd.game_id = ? AND b.is_active = 1
                    LIMIT 1
                )
            """, (game_id,))

            result = cursor.fetchone()
            return bool(result[0]) if result else False

        except Exception as e:
            logger.error(f"Error checking backups for game {game_id}: {e}", exc_info=True)
            return False

    async def get_game_backup_summary(self, game_id: int) -> GameBackupSummary | None:
        """
        Get summary of backups for a specific game.

        Aggregates backup information including count, total size, and date range.

        Args:
            game_id: Database ID of the game

        Returns:
            GameBackupSummary if game has backups, None otherwise
        """
        return await anyio.to_thread.run_sync(self._get_game_backup_summary, game_id, limiter=thread_io)

    def _get_game_backup_summary(self, game_id: int) -> GameBackupSummary | None:
        """Get game backup summary (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Get aggregated backup info
            cursor.execute("""
                SELECT
                    g.id,
                    g.name,
                    COUNT(b.id) as backup_count,
                    COALESCE(SUM(b.backup_size), 0) as total_size,
                    MIN(b.backup_created_at) as oldest_backup,
                    MAX(b.backup_created_at) as newest_backup
                FROM games g
                INNER JOIN game_dlls gd ON g.id = gd.game_id
                INNER JOIN dll_backups b ON gd.id = b.game_dll_id
                WHERE g.id = ? AND b.is_active = 1
                GROUP BY g.id, g.name
            """, (game_id,))

            row = cursor.fetchone()
            if not row or row[2] == 0:  # No backups
                return None

            # Get distinct DLL types for this game's backups
            cursor.execute("""
                SELECT DISTINCT gd.dll_type
                FROM game_dlls gd
                INNER JOIN dll_backups b ON gd.id = b.game_dll_id
                WHERE gd.game_id = ? AND b.is_active = 1
                ORDER BY gd.dll_type
            """, (game_id,))

            dll_types = [r[0] for r in cursor.fetchall()]

            return GameBackupSummary(
                game_id=row[0],
                game_name=row[1],
                backup_count=row[2],
                total_backup_size=row[3],
                dll_types=dll_types,
                oldest_backup=db_timestamp(row[4]) if row[4] else None,
                newest_backup=db_timestamp(row[5]) if row[5] else None
            )

        except Exception as e:
            logger.error(f"Error getting backup summary for game {game_id}: {e}", exc_info=True)
            return None

    async def get_backups_grouped_by_dll_type(self, game_id: int) -> dict[str, list[DLLBackup]]:
        """
        Get backups for a game grouped by DLL type.

        Useful for restore operations where user wants to restore specific DLL types.

        Args:
            game_id: Database ID of the game

        Returns:
            Dict mapping dll_type (e.g., "DLSS", "FSR") to list of DLLBackup objects
        """
        return await anyio.to_thread.run_sync(self._get_backups_grouped_by_dll_type, game_id, limiter=thread_io)

    def _get_backups_grouped_by_dll_type(self, game_id: int) -> dict[str, list[DLLBackup]]:
        """Get backups grouped by DLL type (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT
                    b.id, b.game_dll_id, g.name, gd.dll_filename,
                    b.backup_path, b.original_version, b.backup_created_at,
                    b.backup_size, b.is_active, gd.dll_type, b.was_added
                FROM dll_backups b
                INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                INNER JOIN games g ON gd.game_id = g.id
                WHERE gd.game_id = ? AND b.is_active = 1
                ORDER BY gd.dll_type, b.backup_created_at DESC
            """, (game_id,))

            # Rows are complete DLLBackup records (was_added included), the same
            # values get_backup_by_id returns for a linked backup, so
            # restore_group_for_game can hand them straight to the restore
            # instead of re-fetching each one by id.
            grouped: dict[str, list[DLLBackup]] = {}
            for row in cursor.fetchall():
                dll_type = row[9]
                backup = DLLBackup(
                    id=row[0],
                    game_dll_id=row[1],
                    game_name=row[2],
                    dll_filename=row[3],
                    backup_path=row[4],
                    original_version=row[5],
                    backup_created_at=db_timestamp(row[6]),
                    backup_size=row[7],
                    is_active=bool(row[8]),
                    was_added=bool(row[10]),
                )

                if dll_type not in grouped:
                    grouped[dll_type] = []
                grouped[dll_type].append(backup)

            return grouped

        except Exception as e:
            logger.error(f"Error getting grouped backups for game {game_id}: {e}", exc_info=True)
            return {}

    async def get_games_with_backups(self) -> list[GameWithBackupCount]:
        """
        Get all games that have active backups with their backup counts.

        Useful for populating filter dropdowns in the UI.

        Returns:
            List of GameWithBackupCount objects, ordered by game name
        """
        return await anyio.to_thread.run_sync(self._get_games_with_backups, limiter=thread_io)

    def _get_games_with_backups(self) -> list[GameWithBackupCount]:
        """Get games with backups (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT
                    g.id,
                    g.name,
                    g.launcher,
                    COUNT(b.id) as backup_count
                FROM games g
                INNER JOIN game_dlls gd ON g.id = gd.game_id
                INNER JOIN dll_backups b ON gd.id = b.game_dll_id
                WHERE b.is_active = 1
                GROUP BY g.id, g.name, g.launcher
                HAVING backup_count > 0
                ORDER BY g.name
            """)

            games = []
            for row in cursor.fetchall():
                games.append(GameWithBackupCount(
                    game_id=row[0],
                    game_name=row[1],
                    launcher=row[2],
                    backup_count=row[3]
                ))

            return games

        except Exception as e:
            logger.error(f"Error getting games with backups: {e}", exc_info=True)
            return []

    async def get_all_backups_filtered(
        self,
        game_id: int | None = None
    ) -> list[GameDLLBackup]:
        """
        Get all active backups, optionally filtered by game.

        Args:
            game_id: Optional game ID to filter by. If None, returns all backups.

        Returns:
            List of GameDLLBackup objects, ordered by creation date (newest first)
        """
        return await anyio.to_thread.run_sync(self._get_all_backups_filtered, game_id, limiter=thread_io)

    def _get_all_backups_filtered(
        self,
        game_id: int | None = None
    ) -> list[GameDLLBackup]:
        """Get all backups with optional game filter (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            if game_id is not None:
                cursor.execute("""
                    SELECT b.id, b.game_dll_id, gd.game_id, g.name,
                           gd.dll_type, gd.dll_filename, b.backup_path,
                           b.original_version, b.backup_created_at,
                           b.backup_size, b.is_active
                    FROM dll_backups b
                    INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                    INNER JOIN games g ON gd.game_id = g.id
                    WHERE b.is_active = 1 AND gd.game_id = ?
                    ORDER BY b.backup_created_at DESC
                """, (game_id,))
            else:
                cursor.execute("""
                    SELECT b.id, b.game_dll_id, gd.game_id, g.name,
                           gd.dll_type, gd.dll_filename, b.backup_path,
                           b.original_version, b.backup_created_at,
                           b.backup_size, b.is_active
                    FROM dll_backups b
                    INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                    INNER JOIN games g ON gd.game_id = g.id
                    WHERE b.is_active = 1
                    ORDER BY b.backup_created_at DESC
                """)

            backups = []
            for row in cursor.fetchall():
                backups.append(GameDLLBackup(
                    id=row[0],
                    game_dll_id=row[1],
                    game_id=row[2],
                    game_name=row[3],
                    dll_type=row[4],
                    dll_filename=row[5],
                    backup_path=row[6],
                    original_version=row[7],
                    backup_created_at=db_timestamp(row[8]),
                    backup_size=row[9],
                    is_active=bool(row[10])
                ))

            return backups

        except Exception as e:
            logger.error(f"Error getting filtered backups: {e}", exc_info=True)
            return []

    async def batch_check_games_have_backups(
        self,
        game_ids: list[int]
    ) -> dict[int, bool]:
        """
        Check multiple games for backup existence in a single query.

        Optimized for UI state checks where we need to know if restore
        buttons should be enabled for multiple games at once.

        Args:
            game_ids: List of game IDs to check

        Returns:
            Dict mapping game_id to bool (True if has backups)
        """
        if not game_ids:
            return {}
        return await anyio.to_thread.run_sync(self._batch_check_games_have_backups, game_ids, limiter=thread_io)

    def _batch_check_games_have_backups(
        self,
        game_ids: list[int]
    ) -> dict[int, bool]:
        """Batch check games for backups (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Initialize all game_ids to False
            result = {gid: False for gid in game_ids}

            # Query for games that DO have active backups
            in_json = _json_list(game_ids)
            cursor.execute("""
                SELECT DISTINCT gd.game_id
                FROM dll_backups b
                INNER JOIN game_dlls gd ON b.game_dll_id = gd.id
                WHERE gd.game_id IN (SELECT value FROM json_each(?)) AND b.is_active = 1
            """, (in_json,))

            # Mark games with backups as True
            for row in cursor.fetchall():
                result[row[0]] = True

            return result

        except Exception as e:
            logger.error(f"Error batch checking games for backups: {e}", exc_info=True)
            return {gid: False for gid in game_ids}

    # ===== Search Operations =====

    async def search_games(
        self,
        query: str,
        launcher: str | None = None,
        limit: int = 50
    ) -> list[Game]:
        """
        Search games by name using case-insensitive LIKE matching.

        Performance: Uses idx_games_name_launcher index for fast lookups.
        Typical query time: <10ms for databases up to 10,000 games.

        Args:
            query: Search query string
            launcher: Optional launcher filter
            limit: Maximum results to return

        Returns:
            List of Game objects matching the query
        """
        return await anyio.to_thread.run_sync(self._search_games, query, launcher, limit, limiter=thread_io)

    def _search_games(
        self,
        query: str,
        launcher: str | None,
        limit: int
    ) -> list[Game]:
        """Search games (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Normalize query for LIKE matching
            search_pattern = f"%{query.strip()}%"

            if launcher:
                cursor.execute("""
                    SELECT id, name, path, launcher, steam_app_id, last_scanned, created_at, resolution_source
                    FROM games
                    WHERE name LIKE ? COLLATE NOCASE AND launcher = ?
                    ORDER BY
                        CASE
                            WHEN LOWER(name) = LOWER(?) THEN 1
                            WHEN LOWER(name) LIKE LOWER(?) || '%' THEN 2
                            ELSE 3
                        END,
                        name COLLATE NOCASE
                    LIMIT ?
                """, (search_pattern, launcher, query.strip(), query.strip(), limit))
            else:
                cursor.execute("""
                    SELECT id, name, path, launcher, steam_app_id, last_scanned, created_at, resolution_source
                    FROM games
                    WHERE name LIKE ? COLLATE NOCASE
                    ORDER BY
                        CASE
                            WHEN LOWER(name) = LOWER(?) THEN 1
                            WHEN LOWER(name) LIKE LOWER(?) || '%' THEN 2
                            ELSE 3
                        END,
                        name COLLATE NOCASE
                    LIMIT ?
                """, (search_pattern, query.strip(), query.strip(), limit))

            games = []
            for row in cursor:
                games.append(Game(
                    id=row[0],
                    name=row[1],
                    path=row[2],
                    launcher=row[3],
                    steam_app_id=row[4],
                    last_scanned=db_timestamp(row[5]),
                    created_at=db_timestamp(row[6]),
                    resolution_source=row[7]
                ))

            from dlss_updater.launcher_folders import hidden_game_filter

            is_hidden = hidden_game_filter()
            if is_hidden is not None:
                games = [g for g in games if not is_hidden(g.launcher, g.path)]
            return games

        except Exception as e:
            logger.error(f"Error searching games: {e}", exc_info=True)
            return []

    async def get_game_count(self) -> int:
        """Get total number of games in database."""
        return await anyio.to_thread.run_sync(self._get_game_count, limiter=thread_io)

    def _get_game_count(self) -> int:
        """Get game count (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            from dlss_updater.launcher_folders import hidden_game_filter

            is_hidden = hidden_game_filter()
            if is_hidden is not None:
                cursor.execute("SELECT launcher, path FROM games")
                return sum(1 for launcher, path in cursor if not is_hidden(launcher, path))
            cursor.execute("SELECT COUNT(*) FROM games")
            row = cursor.fetchone()
            return row[0] if row else 0
        except Exception as e:
            logger.error(f"Error getting game count: {e}", exc_info=True)
            return 0

    def get_game_count_sync(self) -> int:
        """Get total game count (sync, for HyperParallelLoader)."""
        return self._get_game_count()

    def get_configured_launchers_count_sync(self) -> int:
        """Count launchers that have configured paths (sync, for HyperParallelLoader)."""
        try:
            from dlss_updater.config import LauncherPathName
            from dlss_updater.launcher_folders import get_launcher_folders

            return sum(
                1 for launcher in LauncherPathName
                if any(not folder.excluded for folder in get_launcher_folders(launcher))
            )
        except Exception as e:
            logger.error(f"Error counting configured launchers: {e}", exc_info=True)
            return 0

    # ===== Search History Operations =====

    async def add_search_history(
        self,
        query: str,
        launcher: str | None = None,
        result_count: int = 0
    ):
        """
        Add a search query to history.

        Deduplicates by query (case-insensitive), updating timestamp if exists.

        Args:
            query: The search query
            launcher: Optional launcher filter used
            result_count: Number of results returned
        """
        return await anyio.to_thread.run_sync(
            self._add_search_history, query, launcher, result_count, limiter=thread_io)

    def _add_search_history(
        self,
        query: str,
        launcher: str | None,
        result_count: int
    ):
        """Add search history (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # First, delete any existing entry with same query (case-insensitive).
            # COLLATE NOCASE folds ASCII case exactly like the old LOWER()=LOWER()
            # did, but can probe idx_search_history_query_nocase.
            cursor.execute("""
                DELETE FROM search_history
                WHERE query = ? COLLATE NOCASE
            """, (query.strip(),))

            # Insert new entry
            cursor.execute("""
                INSERT INTO search_history (query, launcher, result_count, timestamp)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            """, (query.strip(), launcher, result_count))

            # Trim to max 50 entries
            cursor.execute("""
                DELETE FROM search_history
                WHERE id NOT IN (
                    SELECT id FROM search_history
                    ORDER BY timestamp DESC
                    LIMIT 50
                )
            """)

            conn.commit()

        except Exception as e:
            logger.error(f"Error adding search history: {e}", exc_info=True)
            conn.rollback()

    async def add_search_history_batch(
        self,
        entries: list[tuple[str, str | None, int]]
    ):
        """Persist multiple search-history entries in a single batched write.

        Used by the search service on shutdown to flush its in-memory history
        snapshot without a per-row DB round-trip.

        Args:
            entries: List of (query, launcher, result_count) tuples.
        """
        if not entries:
            return
        return await anyio.to_thread.run_sync(
            self._add_search_history_batch, entries, limiter=thread_io)

    def _add_search_history_batch(
        self,
        entries: list[tuple[str, str | None, int]]
    ):
        """Batch add search history (runs in thread) - uses thread-local connection.

        executemany for both the dedup DELETE and the INSERT, then a single trim,
        replacing the previous per-entry ``add_search_history`` loop.
        """
        if not entries:
            return

        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            # Deduplicate: drop any existing rows for these queries (case-insensitive).
            cursor.executemany(
                "DELETE FROM search_history WHERE query = ? COLLATE NOCASE",
                [(q.strip(),) for q, _launcher, _rc in entries],
            )

            # Bulk insert the new entries.
            cursor.executemany(
                """
                INSERT INTO search_history (query, launcher, result_count, timestamp)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                """,
                [(q.strip(), launcher, result_count) for q, launcher, result_count in entries],
            )

            # Trim to max 50 entries (same cap as the single-row path).
            cursor.execute("""
                DELETE FROM search_history
                WHERE id NOT IN (
                    SELECT id FROM search_history
                    ORDER BY timestamp DESC
                    LIMIT 50
                )
            """)

            conn.commit()

        except Exception as e:
            logger.error(f"Error batch adding search history: {e}", exc_info=True)
            conn.rollback()

    async def get_search_history(self, limit: int = 10) -> list[dict[str, Any]]:
        """
        Get recent search history.

        Args:
            limit: Maximum entries to return

        Returns:
            List of dicts with query, launcher, result_count, timestamp
        """
        return await anyio.to_thread.run_sync(self._get_search_history, limit, limiter=thread_io)

    def _get_search_history(self, limit: int) -> list[dict[str, Any]]:
        """Get search history (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT query, launcher, result_count, timestamp
                FROM search_history
                ORDER BY timestamp DESC
                LIMIT ?
            """, (limit,))

            history = []
            for row in cursor.fetchall():
                history.append({
                    'query': row[0],
                    'launcher': row[1],
                    'result_count': row[2],
                    'timestamp': row[3]
                })

            return history

        except Exception as e:
            logger.error(f"Error getting search history: {e}", exc_info=True)
            return []

    async def clear_search_history(self):
        """Clear all search history."""
        return await anyio.to_thread.run_sync(self._clear_search_history, limiter=thread_io)

    def _clear_search_history(self):
        """Clear search history (runs in thread)"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("DELETE FROM search_history")
            conn.commit()
            logger.info("Search history cleared")
        except Exception as e:
            logger.error(f"Error clearing search history: {e}", exc_info=True)
            conn.rollback()

    # ===== Steam Resolution Operations =====

    async def get_games_needing_reresolution(self) -> list[Game]:
        """Get games that would benefit from re-resolution (FTS5, NULL source, or no app_id).

        Returns games whose steam_app_id was resolved via lower-confidence methods
        (fts5) or not resolved at all (NULL resolution_source, NULL steam_app_id).
        These are candidates for re-resolution via higher-confidence methods
        (Steam API, store search).

        Returns:
            List of Game objects needing re-resolution
        """
        return await anyio.to_thread.run_sync(self._get_games_needing_reresolution, limiter=thread_io)

    def _get_games_needing_reresolution(self) -> list[Game]:
        """Get games needing re-resolution (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT id, name, path, launcher, steam_app_id, last_scanned, created_at, resolution_source
                FROM games
                WHERE resolution_source IN ('fts5') OR resolution_source IS NULL OR steam_app_id IS NULL
            """)

            return [Game(
                id=row[0],
                name=row[1],
                path=row[2],
                launcher=row[3],
                steam_app_id=row[4],
                last_scanned=db_timestamp(row[5]),
                created_at=db_timestamp(row[6]),
                resolution_source=row[7]
            ) for row in cursor.fetchall()]

        except Exception as e:
            logger.error(f"Error getting games needing re-resolution: {e}", exc_info=True)
            return []

    def get_games_needing_reresolution_sync(self) -> list[Game]:
        """Get games needing re-resolution (sync, for HyperParallelLoader)."""
        return self._get_games_needing_reresolution()

    async def get_all_games_for_reresolution(self) -> list[Game]:
        """Get ALL games for forced re-resolution (ignores resolution_source)."""
        return await anyio.to_thread.run_sync(self._get_all_games_for_reresolution, limiter=thread_io)

    def _get_all_games_for_reresolution(self) -> list[Game]:
        """Get all games for forced re-resolution (runs in thread)."""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT id, name, path, launcher, steam_app_id, last_scanned, created_at, resolution_source
                FROM games
            """)

            return [Game(
                id=row[0],
                name=row[1],
                path=row[2],
                launcher=row[3],
                steam_app_id=row[4],
                last_scanned=db_timestamp(row[5]),
                created_at=db_timestamp(row[6]),
                resolution_source=row[7]
            ) for row in cursor.fetchall()]

        except Exception as e:
            logger.error(f"Error getting all games for re-resolution: {e}", exc_info=True)
            return []

    async def batch_update_game_app_ids(self, updates: list[dict]) -> int:
        """Batch update steam_app_id and resolution_source for multiple games.

        Used after re-resolution to persist improved app ID mappings.

        Args:
            updates: List of dicts with keys: game_id, steam_app_id, resolution_source

        Returns:
            Number of games updated
        """
        if not updates:
            return 0
        return await anyio.to_thread.run_sync(self._batch_update_game_app_ids, updates, limiter=thread_io)

    def _batch_update_game_app_ids(self, updates: list[dict]) -> int:
        """Batch update game app IDs (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            cursor.executemany(
                "UPDATE games SET steam_app_id = ?, resolution_source = ? WHERE id = ?",
                [(u['steam_app_id'], u['resolution_source'], u['game_id']) for u in updates]
            )
            conn.commit()
            count = len(updates)  # executemany rowcount is unreliable (last stmt only)
            logger.info(f"Batch updated app IDs for {count} games")
            return count

        except Exception as e:
            logger.error(f"Error batch updating game app IDs: {e}", exc_info=True)
            conn.rollback()
            return 0

    def batch_update_game_app_ids_sync(self, updates: list[dict]) -> int:
        """Batch update game app IDs (sync, for HyperParallelLoader)."""
        return self._batch_update_game_app_ids(updates)

    async def clear_fetch_failed_for_app_ids(self, app_ids: list[int]) -> int:
        """Reset fetch_failed=0 for specified app IDs, enabling fresh image fetches.

        When a game's steam_app_id changes due to re-resolution, the old app ID's
        fetch_failed state should be cleared so the new app ID can be fetched.

        Args:
            app_ids: List of Steam app IDs to reset

        Returns:
            Number of rows updated
        """
        if not app_ids:
            return 0
        return await anyio.to_thread.run_sync(self._clear_fetch_failed_for_app_ids, app_ids, limiter=thread_io)

    def _clear_fetch_failed_for_app_ids(self, app_ids: list[int]) -> int:
        """Clear fetch_failed for app IDs (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            in_json = _json_list(app_ids)
            cursor.execute(
                "UPDATE steam_images SET fetch_failed = 0 WHERE steam_app_id IN (SELECT value FROM json_each(?))",
                (in_json,)
            )
            conn.commit()
            count = cursor.rowcount
            if count > 0:
                logger.info(f"Cleared fetch_failed for {count} steam_images rows")
            return count

        except Exception as e:
            logger.error(f"Error clearing fetch_failed for app IDs: {e}", exc_info=True)
            conn.rollback()
            return 0

    def clear_fetch_failed_for_app_ids_sync(self, app_ids: list[int]) -> int:
        """Clear fetch_failed for app IDs (sync, for HyperParallelLoader)."""
        return self._clear_fetch_failed_for_app_ids(app_ids)

    async def delete_cached_images_for_app_ids(self, app_ids: list[int]) -> int:
        """Delete steam_images rows and corresponding .webp files for specified app IDs.

        Used when a game's steam_app_id changes - the old cached image is no longer
        valid and should be removed from both the database and disk.

        Args:
            app_ids: List of Steam app IDs whose cached images should be deleted

        Returns:
            Number of database rows deleted
        """
        if not app_ids:
            return 0
        return await anyio.to_thread.run_sync(self._delete_cached_images_for_app_ids, app_ids, limiter=thread_io)

    def _delete_cached_images_for_app_ids(self, app_ids: list[int]) -> int:
        """Delete cached images for app IDs (runs in thread) - uses thread-local connection"""
        conn = self._get_thread_connection()
        cursor = conn.cursor()

        try:
            in_json = _json_list(app_ids)

            # Get file paths before deleting rows
            cursor.execute(
                "SELECT local_path FROM steam_images WHERE steam_app_id IN (SELECT value FROM json_each(?))",
                (in_json,)
            )
            paths = [row[0] for row in cursor.fetchall() if row[0]]

            # Delete DB rows
            cursor.execute(
                "DELETE FROM steam_images WHERE steam_app_id IN (SELECT value FROM json_each(?))",
                (in_json,)
            )
            conn.commit()
            db_count = cursor.rowcount

            # Delete files from disk
            deleted_files = 0
            for path_str in paths:
                try:
                    p = Path(path_str)
                    if p.exists():
                        p.unlink()
                        deleted_files += 1
                except Exception:
                    pass

            logger.info(f"Deleted {db_count} DB rows and {deleted_files} cached image files for {len(app_ids)} app IDs")
            return db_count

        except Exception as e:
            logger.error(f"Error deleting cached images for app IDs: {e}", exc_info=True)
            conn.rollback()
            return 0

    def delete_cached_images_for_app_ids_sync(self, app_ids: list[int]) -> int:
        """Delete cached images for app IDs (sync, for HyperParallelLoader)."""
        return self._delete_cached_images_for_app_ids(app_ids)


# Singleton instance
db_manager = DatabaseManager()
