"""
Game Search Service for DLSS Updater

High-performance search infrastructure optimized for:
- Near-instant results (<50ms perceived latency)
- In-memory caching for loaded games
- Database-level search with FTS5 full-text search
- Search history persistence
- Optional fuzzy matching with rapidfuzz

Performance Architecture:
- L1 Cache: In-memory trie/hash for loaded games (sub-millisecond)
- L2 Cache: LRU cache for recent query results
- L3: Database FTS5 search (fallback for large datasets)

Thread Safety:
- All operations are async-safe
- Uses threading.Lock for free-threaded Python 3.14 compatibility
- Database access goes through DatabaseManager's thread-local sqlite3 connections

Library Versions (checked 2026-12-28):
- rapidfuzz 4.0.1 (typo-tolerant, fuzzy matching)
"""

import re
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any
from datetime import datetime

import anyio
import msgspec

from dlss_updater.concurrency_limiters import thread_cpu
from dlss_updater.database import db_timestamp
from dlss_updater.logger import setup_logger
from dlss_updater.models import Game

logger = setup_logger()

# Thread-safety lock for search history (free-threaded Python 3.14)
# Note: SearchResultCache has its own internal lock
_history_lock = threading.Lock()

# Pre-compiled once at import. _tokenize runs on every game name during index
# build and on every query, so avoid re.compile / uncompiled re.split per call.
_TOKEN_SPLIT_RE = re.compile(r'[\s\-_:]+')


# =============================================================================
# Data Models
# =============================================================================

class SearchResult(msgspec.Struct):
    """
    Single search result with relevance score.

    Attributes:
        game: The matched Game object
        score: Relevance score (0-100, higher is better)
        match_type: Type of match ('exact', 'prefix', 'substring', 'fuzzy')
    """
    game: Game
    score: float
    match_type: str


class SearchHistoryEntry(msgspec.Struct):
    """
    Search history entry for persistence.

    Attributes:
        query: The search query string
        timestamp: When the search was performed
        launcher: Optional launcher filter used
        result_count: Number of results returned
    """
    query: str
    timestamp: datetime
    launcher: str | None = None
    result_count: int = 0


@dataclass
class SearchCacheEntry:
    """LRU cache entry for search results."""
    results: list[SearchResult]
    created_at: float = field(default_factory=time.time)
    ttl_seconds: float = 60.0  # 1 minute TTL

    def is_expired(self) -> bool:
        return (time.time() - self.created_at) > self.ttl_seconds


# =============================================================================
# In-Memory Search Index
# =============================================================================

class _IndexedGame(msgspec.Struct, frozen=True, gc=False):
    """A game with its match keys precomputed once at index-build time."""
    game: Game
    normalized: str
    tokens: tuple[str, ...]


class GameSearchIndex:
    """
    In-memory search index for fast game lookups.

    Uses:
    - Normalized name hash map for O(1) exact matches
    - Per-game precomputed (normalized name, tokens), so a query scans plain
      strings instead of re-lowercasing and re-tokenizing every name

    Building is one pass with one small allocation per game. (The former
    prefix and word indexes were dropped: the word index was never read, and
    every prefix-index hit was re-derived by the scan with the same score.)

    Thread-safe for free-threaded Python 3.14.
    """

    def __init__(self):
        self._lock = threading.Lock()

        # Hash map: normalized_name -> Game
        self._exact_index: dict[str, Game] = {}

        # Launcher filter index: launcher -> list of Game
        self._launcher_index: dict[str, list[Game]] = {}

        # Precomputed entries, all games and per launcher
        self._entries: list[_IndexedGame] = []
        self._launcher_entries: dict[str, list[_IndexedGame]] = {}

        # All games list for full iteration when needed
        self._all_games: list[Game] = []

        self._is_built = False

    def _normalize(self, text: str) -> str:
        """Normalize text for matching (lowercase, strip)."""
        return text.lower().strip()

    def _tokenize(self, text: str) -> list[str]:
        """Split text into searchable tokens."""
        # Split on common separators using the module-level compiled pattern.
        tokens = _TOKEN_SPLIT_RE.split(text.lower())
        return [t for t in tokens if len(t) >= 2]  # Min 2 chars

    def build(self, games_by_launcher: dict[str, list[Game]]):
        """
        Build the search index from games data.

        This is O(n) where n is total games and runs once on load. The
        per-game work is done before taking the lock, so searches on other
        threads are only blocked for the final swap.

        Args:
            games_by_launcher: Games grouped by launcher from database
        """
        exact_index: dict[str, Game] = {}
        launcher_index: dict[str, list[Game]] = {}
        launcher_entries: dict[str, list[_IndexedGame]] = {}
        entries: list[_IndexedGame] = []
        all_games: list[Game] = []

        for launcher, games in games_by_launcher.items():
            launcher_index[launcher] = games
            bucket: list[_IndexedGame] = []
            for game in games:
                normalized = self._normalize(game.name)
                entry = _IndexedGame(game, normalized, tuple(self._tokenize(game.name)))
                bucket.append(entry)
                exact_index[normalized] = game
            launcher_entries[launcher] = bucket
            entries.extend(bucket)
            all_games.extend(games)

        with self._lock:
            self._exact_index = exact_index
            self._launcher_index = launcher_index
            self._launcher_entries = launcher_entries
            self._entries = entries
            self._all_games = all_games
            self._is_built = True
        logger.info(f"Search index built: {len(all_games)} games indexed")

    def search(
        self,
        query: str,
        launcher: str | None = None,
        limit: int = 50
    ) -> list[SearchResult]:
        """
        Search for games matching query.

        Search strategy (in order of priority):
        1. Exact match (score 100)
        2. Prefix match (score 90-99 based on length)
        3. Word match (score 70-89 based on word position)
        4. Substring match (score 50-69)
        5. Multi-word match (all query words prefix some name word)

        Args:
            query: Search query string
            launcher: Optional launcher filter
            limit: Maximum results to return

        Returns:
            List of SearchResult sorted by relevance score
        """
        if not self._is_built or not query:
            return []

        query_normalized = self._normalize(query)
        query_words = self._tokenize(query)

        results: dict[int, SearchResult] = {}  # game_id -> SearchResult

        with self._lock:
            if launcher:
                candidates = self._launcher_entries.get(launcher, [])
                allowed_ids: set[int] | None = {e.game.id for e in candidates}
            else:
                candidates = self._entries
                allowed_ids = None  # no filter

            # --- Tier 1: exact match via O(1) hash index ---
            exact_game = self._exact_index.get(query_normalized)
            if exact_game is not None and (
                allowed_ids is None or exact_game.id in allowed_ids
            ):
                results[exact_game.id] = SearchResult(
                    game=exact_game, score=100.0, match_type="exact"
                )

            # --- Scored scan for every other tier ---
            for entry in candidates:
                game = entry.game
                if game.id in results:
                    continue
                game_normalized = entry.normalized
                score = 0.0
                match_type = ""

                if game_normalized == query_normalized:
                    score = 100.0
                    match_type = "exact"
                elif game_normalized.startswith(query_normalized):
                    # Score based on how much of the name matches
                    match_ratio = len(query_normalized) / len(game_normalized)
                    score = 90.0 + (match_ratio * 9.0)  # 90-99
                    match_type = "prefix"
                else:
                    # Word match (any word starts with query); earlier words score higher
                    for i, word in enumerate(entry.tokens):
                        if word.startswith(query_normalized):
                            score = 70.0 + max(0, 19 - (i * 5))
                            match_type = "word"
                            break

                # Substring match
                if not match_type and query_normalized in game_normalized:
                    pos = game_normalized.find(query_normalized)
                    score = 50.0 + max(0, 19 - (pos * 2))  # Earlier = better
                    match_type = "substring"

                # Multi-word match (all query words appear somewhere)
                if not match_type and len(query_words) > 1:
                    if all(
                        any(gw.startswith(qw) for gw in entry.tokens)
                        for qw in query_words
                    ):
                        score = 40.0 + (len(query_words) * 5)
                        match_type = "multi_word"

                if score > 0:
                    results[game.id] = SearchResult(
                        game=game,
                        score=score,
                        match_type=match_type
                    )

        # Sort by score descending, then by name
        sorted_results = sorted(
            results.values(),
            key=lambda r: (-r.score, r.game.name.lower())
        )

        return sorted_results[:limit]

    def get_all_games(self, launcher: str | None = None) -> list[Game]:
        """Get all games, optionally filtered by launcher."""
        with self._lock:
            if launcher:
                return list(self._launcher_index.get(launcher, []))
            return list(self._all_games)

    def is_built(self) -> bool:
        """Check if index has been built."""
        return self._is_built

    def clear(self):
        """Clear the search index."""
        with self._lock:
            self._exact_index = {}
            self._launcher_index = {}
            self._launcher_entries = {}
            self._entries = []
            self._all_games = []
            self._is_built = False


# =============================================================================
# LRU Cache for Query Results
# =============================================================================

class SearchResultCache:
    """
    LRU cache for search query results.

    Provides O(1) lookup for recently executed queries.
    Thread-safe for free-threaded Python 3.14.
    """

    def __init__(self, max_size: int = 100, ttl_seconds: float = 60.0):
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, SearchCacheEntry] = OrderedDict()
        self._max_size = max_size
        self._ttl_seconds = ttl_seconds

        # Stats
        self._hits = 0
        self._misses = 0

    def _make_key(self, query: str, launcher: str | None) -> str:
        """Create cache key from query parameters."""
        launcher_part = launcher or "__all__"
        return f"{query.lower().strip()}::{launcher_part}"

    def get(self, query: str, launcher: str | None = None) -> list[SearchResult] | None:
        """Get cached results if available and not expired."""
        key = self._make_key(query, launcher)

        with self._lock:
            entry = self._cache.get(key)

            if entry is None:
                self._misses += 1
                return None

            if entry.is_expired():
                del self._cache[key]
                self._misses += 1
                return None

            # Move to end (most recently used)
            self._cache.move_to_end(key)
            self._hits += 1
            return entry.results

    def put(self, query: str, launcher: str | None, results: list[SearchResult]):
        """Cache search results."""
        key = self._make_key(query, launcher)

        with self._lock:
            # Remove oldest only if at capacity (use if, not while)
            if len(self._cache) >= self._max_size:
                self._cache.popitem(last=False)

            self._cache[key] = SearchCacheEntry(
                results=results,
                ttl_seconds=self._ttl_seconds
            )

    def invalidate(self):
        """Invalidate all cached results (call after data changes)."""
        with self._lock:
            self._cache.clear()

    def get_stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        with self._lock:
            total = self._hits + self._misses
            hit_rate = (self._hits / total * 100) if total > 0 else 0
            return {
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(hit_rate, 1),
                "size": len(self._cache),
                "max_size": self._max_size
            }


def fuzzy_name_matches(query: str, names: Sequence[str], threshold: int = 82) -> list[int]:
    """Indexes of the names that look like a misspelt ``query``, best first.

    Every word of the query has to resemble some word of the name. A whole-string
    scorer (``fuzz.WRatio``) lets one shared token carry the match: "remnant 2"
    scored Red Dead Redemption 2 above Remnant II. The second comparison ignores
    spaces, for "spiderman" and "witcher3".
    """
    from rapidfuzz import fuzz, utils

    words = utils.default_process(query).split()
    joined = "".join(words)
    if len(joined) < 3:
        return []
    scored = []
    for index, name in enumerate(names):
        name_words = utils.default_process(name).split()
        if not name_words:
            continue
        score = min(max(fuzz.ratio(w, n) for n in name_words) for w in words)
        name_joined = "".join(name_words)
        if len(joined) >= 4 and len(name_joined) >= len(joined):
            score = max(score, fuzz.partial_ratio(joined, name_joined))
        if score >= threshold:
            scored.append((-score, index))
    return [index for _, index in sorted(scored)]


# =============================================================================
# Main Search Service
# =============================================================================

class GameSearchService:
    """
    High-performance game search service.

    Provides a unified interface for:
    - In-memory search with caching
    - Database search (fallback)
    - Search history management
    - Optional fuzzy matching

    Performance characteristics:
    - In-memory search: <1ms for typical queries
    - Cached results: <0.1ms
    - Database fallback: <50ms with proper indexes

    Thread-safe for free-threaded Python 3.14.
    """

    _instance = None
    _instance_lock = threading.Lock()

    def __new__(cls):
        """Singleton pattern - always acquire lock first for thread safety."""
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if hasattr(self, '_initialized'):
            return

        self._index = GameSearchIndex()
        self._cache = SearchResultCache(max_size=100, ttl_seconds=60.0)

        # Search history (in-memory, synced to DB)
        self._history: list[SearchHistoryEntry] = []
        self._history_max = 50

        # Fuzzy matching support (optional)
        self._fuzzy_enabled = False
        self._init_fuzzy()

        # Database manager reference (lazy loaded)
        self._db_manager = None

        self._initialized = True
        logger.info(f"GameSearchService initialized (fuzzy={self._fuzzy_enabled})")

    def _init_fuzzy(self):
        """Initialize fuzzy matching if rapidfuzz is available."""
        try:
            import rapidfuzz  # noqa: F401
            self._fuzzy_enabled = True
            logger.info("Fuzzy matching enabled (rapidfuzz)")
        except ImportError:
            self._fuzzy_enabled = False
            logger.info("Fuzzy matching disabled (rapidfuzz not installed)")

    async def _get_db_manager(self):
        """Lazy load database manager."""
        if self._db_manager is None:
            from dlss_updater.database import db_manager
            self._db_manager = db_manager
        return self._db_manager

    # =========================================================================
    # Index Management
    # =========================================================================

    async def build_index(self, games_by_launcher: dict[str, list[Game]] | None = None):
        """
        Build or rebuild the search index.

        Args:
            games_by_launcher: Pre-loaded games data, or None to load from DB
        """
        if games_by_launcher is None:
            db = await self._get_db_manager()
            games_by_launcher = await db.get_games_grouped_by_launcher()

        # Build index in thread pool (CPU-bound operation)
        await anyio.to_thread.run_sync(self._index.build, games_by_launcher, limiter=thread_cpu)

        # Invalidate cache since data changed
        self._cache.invalidate()

        total_games = sum(len(g) for g in games_by_launcher.values())
        logger.info(f"Search index built: {total_games} games")

    def invalidate_cache(self):
        """Invalidate search cache (call after games data changes)."""
        self._cache.invalidate()
        logger.debug("Search cache invalidated")

    def clear_index(self):
        """Clear the search index and cache."""
        self._index.clear()
        self._cache.invalidate()
        logger.info("Search index cleared")

    # =========================================================================
    # Search Operations
    # =========================================================================

    async def search(
        self,
        query: str,
        launcher: str | None = None,
        limit: int = 50,
        use_fuzzy: bool = False,
        fuzzy_threshold: int = 60,
        record_history: bool = True
    ) -> list[SearchResult]:
        """
        Search for games matching query.

        Search is performed in order of preference:
        1. Cache lookup (fastest)
        2. In-memory index search
        3. Fuzzy matching (if enabled and requested)
        4. Database fallback (if index not built)

        Args:
            query: Search query string
            launcher: Optional launcher filter
            limit: Maximum results to return
            use_fuzzy: Enable fuzzy matching for typo tolerance
            fuzzy_threshold: Minimum fuzzy score (0-100) for matches
            record_history: Whether to record this search in history

        Returns:
            List of SearchResult sorted by relevance
        """
        if not query or not query.strip():
            return []

        query = query.strip()
        start_time = time.perf_counter()

        # 1. Check cache
        cached = self._cache.get(query, launcher)
        if cached is not None:
            elapsed_ms = (time.perf_counter() - start_time) * 1000
            logger.debug(f"Search cache hit: '{query}' ({elapsed_ms:.2f}ms)")

            if record_history:
                # Cache hit: refresh in-memory recency only, skip the DB write
                # (the query is already persisted from when it first missed).
                await self._record_history(query, launcher, len(cached), persist=False)

            return cached[:limit]

        # 2. In-memory index search
        results = []
        if self._index.is_built():
            results = await anyio.to_thread.run_sync(
                self._index.search, query, launcher, limit * 2, limiter=thread_cpu
            )

            # 3. Add fuzzy matches if enabled and requested
            if use_fuzzy and self._fuzzy_enabled and len(results) < limit:
                fuzzy_results = await self._fuzzy_search(
                    query, launcher, limit, fuzzy_threshold
                )
                # Merge fuzzy results (avoid duplicates)
                seen_ids = {r.game.id for r in results}
                for fr in fuzzy_results:
                    if fr.game.id not in seen_ids:
                        results.append(fr)
                        seen_ids.add(fr.game.id)

        # 4. Database fallback if index not built
        if not self._index.is_built():
            results = await self._database_search(query, launcher, limit)

        # Sort by score and limit
        results = sorted(results, key=lambda r: -r.score)[:limit]

        # Cache results
        self._cache.put(query, launcher, results)

        elapsed_ms = (time.perf_counter() - start_time) * 1000
        logger.debug(f"Search completed: '{query}' -> {len(results)} results ({elapsed_ms:.2f}ms)")

        if record_history:
            await self._record_history(query, launcher, len(results))

        return results

    async def _fuzzy_search(
        self,
        query: str,
        launcher: str | None,
        limit: int,
        threshold: int
    ) -> list[SearchResult]:
        """Perform fuzzy matching search using rapidfuzz."""
        if not self._fuzzy_enabled:
            return []

        from rapidfuzz import fuzz, process, utils

        games = self._index.get_all_games(launcher)
        if not games:
            return []

        # Choices as a LIST, mapped back by index: a name-keyed dict collapsed
        # every game sharing a name (same title on two launchers) into one.
        # utils.default_process lowercases and strips punctuation on both sides;
        # rapidfuzz applies no processor by default since 3.0, so matching was
        # case-sensitive. partial() binds the kwargs since anyio.to_thread.run_sync
        # only forwards positional args to the target callable.
        names = [g.name for g in games]
        matches = await anyio.to_thread.run_sync(
            partial(
                process.extract,
                query,
                names,
                scorer=fuzz.WRatio,
                processor=utils.default_process,
                limit=limit,
                score_cutoff=threshold,
            ),
            limiter=thread_cpu,
        )

        results = []
        for _name, score, index in matches:
            results.append(SearchResult(
                game=games[index],
                score=score * 0.5,  # Scale down fuzzy scores (max 50)
                match_type="fuzzy"
            ))

        return results

    async def _database_search(
        self,
        query: str,
        launcher: str | None,
        limit: int
    ) -> list[SearchResult]:
        """
        Fallback database search using SQL LIKE.

        Used when in-memory index is not built.
        """
        db = await self._get_db_manager()
        games = await db.search_games(query, launcher, limit)

        results = []
        for game in games:
            # Simple scoring for DB results
            name_lower = game.name.lower()
            query_lower = query.lower()

            if name_lower == query_lower:
                score = 100.0
                match_type = "exact"
            elif name_lower.startswith(query_lower):
                score = 80.0
                match_type = "prefix"
            else:
                score = 50.0
                match_type = "substring"

            results.append(SearchResult(
                game=game,
                score=score,
                match_type=match_type
            ))

        return results

    # =========================================================================
    # Search History
    # =========================================================================

    async def _record_history(
        self,
        query: str,
        launcher: str | None,
        result_count: int,
        persist: bool = True,
    ):
        """Record a search in history.

        Args:
            persist: When False (cache hits), only the in-memory recency list is
                updated and the DB write is skipped - the query was already
                persisted on its first (cache-missing) execution.
        """
        entry = SearchHistoryEntry(
            query=query,
            timestamp=datetime.now(),
            launcher=launcher,
            result_count=result_count
        )

        with _history_lock:
            # Remove duplicate of same query
            self._history = [h for h in self._history if h.query.lower() != query.lower()]

            # Add to front
            self._history.insert(0, entry)

            # Trim to max size
            self._history = self._history[:self._history_max]

        if not persist:
            return

        # Persist to database (async, non-blocking)
        try:
            db = await self._get_db_manager()
            await db.add_search_history(query, launcher, result_count)
        except Exception as e:
            logger.debug(f"Failed to persist search history: {e}")

    async def get_search_history(self, limit: int = 10) -> list[SearchHistoryEntry]:
        """
        Get recent search history.

        Args:
            limit: Maximum entries to return

        Returns:
            List of SearchHistoryEntry, most recent first
        """
        # First, try in-memory history
        with _history_lock:
            if self._history:
                return self._history[:limit]

        # Fall back to database
        try:
            db = await self._get_db_manager()
            db_history = await db.get_search_history(limit)

            # Convert to SearchHistoryEntry objects
            entries = []
            for row in db_history:
                entries.append(SearchHistoryEntry(
                    query=row['query'],
                    # search_history.timestamp is CURRENT_TIMESTAMP, i.e. UTC,
                    # while the in-memory entries this cache is merged with are
                    # built from a local datetime.now() (see add_to_history).
                    timestamp=db_timestamp(row['timestamp']),
                    launcher=row.get('launcher'),
                    result_count=row.get('result_count', 0)
                ))

            # Update in-memory cache
            with _history_lock:
                self._history = entries

            return entries
        except Exception as e:
            logger.debug(f"Failed to load search history: {e}")
            return []

    async def clear_search_history(self):
        """Clear all search history."""
        with _history_lock:
            self._history.clear()

        try:
            db = await self._get_db_manager()
            await db.clear_search_history()
            logger.info("Search history cleared")
        except Exception as e:
            logger.warning(f"Failed to clear search history from DB: {e}")

    # =========================================================================
    # Utilities
    # =========================================================================

    def get_cache_stats(self) -> dict[str, Any]:
        """Get search cache statistics."""
        return self._cache.get_stats()

    def is_index_built(self) -> bool:
        """Check if search index is built and ready."""
        return self._index.is_built()

    def get_game_count(self) -> int:
        """Get total number of indexed games."""
        return len(self._index.get_all_games())

    def is_fuzzy_available(self) -> bool:
        """Check if fuzzy matching is available."""
        return self._fuzzy_enabled

    # =========================================================================
    # Shutdown
    # =========================================================================

    async def shutdown(self):
        """
        Clean up search service resources.

        Called during application shutdown to release memory and save state.
        """
        logger.info("Shutting down GameSearchService...")

        # Save search history to database before shutdown
        try:
            await self._save_history_to_db()
        except Exception as e:
            logger.warning(f"Failed to save search history on shutdown: {e}")

        # Clear in-memory indexes
        self._index.clear()
        self._cache.invalidate()

        with _history_lock:
            self._history.clear()

        logger.info("GameSearchService shutdown complete")

    async def _save_history_to_db(self):
        """Save in-memory history to database."""
        with _history_lock:
            if not self._history:
                return
            history_snapshot = list(self._history)

        try:
            db = await self._get_db_manager()
            # Single batched write (executemany) instead of a per-entry loop.
            await db.add_search_history_batch(
                [(e.query, e.launcher, e.result_count) for e in history_snapshot]
            )
        except Exception as e:
            logger.debug(f"Failed to save search history: {e}")


# Singleton instance
search_service = GameSearchService()
