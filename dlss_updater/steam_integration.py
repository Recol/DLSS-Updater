"""
Steam Integration for DLSS Updater
Universal image fetching for ALL games (not just Steam launcher) via name matching
"""

import threading
import msgspec
from pathlib import Path
from datetime import datetime
import aiohttp
import anyio

from dlss_updater.logger import setup_logger
from dlss_updater.concurrency_limiters import thread_io
from dlss_updater.database import db_manager
from dlss_updater.name_normalize import normalize_search_name

logger = setup_logger()

# msgspec decoder for better performance
_json_decoder = msgspec.json.Decoder()

# Thread-safe cache for normalize_game_name (replaces @lru_cache for free-threading)
_normalize_cache_lock = threading.Lock()
_normalize_cache: dict = {}

# Shared aiohttp session for connection reuse across all Steam HTTP calls.
# A new ClientSession per request forces a fresh TCP+TLS handshake every time -
# especially costly during the cold-start image fan-out (one handshake per image).
# Mirrors dll_repository.get_http_session() but is a separate session owned here.
# Thread-safe for free-threading (Python 3.14+): guarded by _session_lock with
# double-checked locking.
_session_lock = threading.Lock()
_http_session: aiohttp.ClientSession | None = None

# Session-level timeout is a STALL guard, not a deadline: no overall total (the
# app-list download is tens of MB), but a dead connect or a silent socket fails.
# Every call site still passes its own tight ``total`` for small requests.
_SESSION_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)


def _make_connector() -> aiohttp.TCPConnector:
    """Connection pool for the Steam session (aiohttp 3.14 TCPConnector).

    limit_per_host=16 keeps the cold-start image fan-out from opening an
    unbounded burst against one CDN host; ttl_dns_cache=300 stops re-resolving
    the same few CDN/API hosts every 10s (the default) during a long fan-out.
    """
    return aiohttp.TCPConnector(limit=64, limit_per_host=16, ttl_dns_cache=300)


async def get_http_session() -> aiohttp.ClientSession:
    """Get or create the shared Steam HTTP session.

    Reuses one connection pool across all Steam API / CDN requests. Per-request
    timeouts are passed at each call site, so the session-level timeout is only a
    safety ceiling. Thread-safe for free-threading (Python 3.14+).
    """
    global _http_session

    # Fast path: no lock when an open session already exists.
    if _http_session is not None and not _http_session.closed:
        return _http_session

    with _session_lock:
        # Double-check after acquiring the lock.
        if _http_session is None or _http_session.closed:
            _http_session = aiohttp.ClientSession(
                connector=_make_connector(),
                timeout=_SESSION_TIMEOUT,
            )
    return _http_session


async def close_http_session() -> None:
    """Close the shared Steam HTTP session (call on app shutdown).

    Thread-safe for free-threading (Python 3.14+).
    """
    global _http_session

    with _session_lock:
        session = _http_session
        _http_session = None
    if session and not session.closed:
        await session.close()


# Per-steamapps-dir memo for detect_steam_app_id_from_manifest():
#   str(steamapps_dir) -> (dir st_mtime_ns, {installdir_lower: app_id})
# Built once per library on a worker thread instead of globbing + parsing every
# appmanifest for every game (O(games x manifests)). Validated against the
# directory mtime, which changes whenever Steam adds/removes a manifest; the
# scanner also clears it at the start of each scan. Lock-guarded for the
# free-threaded build.
_manifest_memo: dict[str, tuple[int, dict[str, int]]] = {}
_manifest_memo_lock = threading.Lock()


def clear_manifest_memo() -> None:
    """Drop every memoized steamapps installdir map (start of a scan)."""
    with _manifest_memo_lock:
        _manifest_memo.clear()


def _installdir_map_for(steamapps_dir: Path) -> dict[str, int] | None:
    """Memoized ``{installdir_lower: app_id}`` for ``steamapps_dir`` (sync).

    Returns None when the directory does not exist.
    """
    from dlss_updater.vdf_parser import VDFParser

    key = str(steamapps_dir)
    try:
        mtime_ns = steamapps_dir.stat().st_mtime_ns
    except OSError:
        return None

    with _manifest_memo_lock:
        cached = _manifest_memo.get(key)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]

    mapping = VDFParser.build_installdir_map_sync(steamapps_dir)
    with _manifest_memo_lock:
        _manifest_memo[key] = (mtime_ns, mapping)
    return mapping


def detect_steam_app_id_from_manifest_sync(game_dir: Path) -> int | None:
    """Synchronous manifest lookup (run on a worker thread).

    Finds the nearest ``steamapps`` ancestor (max 5 levels up) and matches the
    game folder name against the memoized installdir map for that library.
    """
    current = game_dir
    steamapps_dir = None
    for _ in range(5):  # Max 5 levels up
        current = current.parent
        if current.name.lower() == 'steamapps':
            steamapps_dir = current
            break
    if steamapps_dir is None:
        return None

    mapping = _installdir_map_for(steamapps_dir)
    if not mapping:
        return None
    app_id = mapping.get(game_dir.name.lower())
    if app_id is not None:
        logger.debug(f"Found Steam app ID {app_id} from appmanifest for {game_dir.name}")
    return app_id


class SteamIntegration:
    """
    Steam integration for fetching game images and app list
    """

    # GitHub repository with daily-updated Steam app lists (no API key required)
    GITHUB_APP_LIST_BASE = "https://raw.githubusercontent.com/jsnli/steamappidlist/master/data"
    STEAM_APP_LIST_URLS = [
        f"{GITHUB_APP_LIST_BASE}/games_appid.json",
        f"{GITHUB_APP_LIST_BASE}/dlc_appid.json",
        f"{GITHUB_APP_LIST_BASE}/software_appid.json",
    ]
    CDN_PRIMARY = "https://cdn.cloudflare.steamstatic.com/steam/apps"
    CDN_FALLBACK = "https://cdn.akamai.steamstatic.com/steam/apps"

    APP_LIST_CACHE_DAYS = 7  # Re-download app list after 7 days
    IMAGE_SEMAPHORE = 10  # Max concurrent image CDN downloads (cold-start fan-out).
    #                       Gates ONLY fetch_steam_header_image (CDN image pulls);
    #                       the rate-limited storesearch/appdetails lookups have their
    #                       own guards and are not throttled by this semaphore.

    def __init__(self):
        from dlss_updater.platform_utils import APP_CONFIG_DIR
        self.image_cache_dir = APP_CONFIG_DIR / "steam_images"
        self.image_cache_dir.mkdir(parents=True, exist_ok=True)

        # Local cache file for Steam app list (used for downloading, then stored in DB)
        self.app_list_cache_file = APP_CONFIG_DIR / "steam_app_list.json"

        # Database-backed storage replaces in-memory indexes
        # This saves ~20-30 MB RAM by eliminating the 207K-entry dictionaries
        self._db_populated = False  # Track if database has been populated

        self.semaphore = anyio.Semaphore(self.IMAGE_SEMAPHORE)

        # Steam API owned games cache (for tiered resolution)
        self._owned_games_cache: dict[str, int] | None = None  # normalized_name -> app_id
        self._owned_games_lock = threading.Lock()

        logger.info(f"Steam image cache directory: {self.image_cache_dir}")

    async def migrate_image_cache(self) -> bool:
        """
        One-time migration of the WebP thumbnail cache.

        Wipes the on-disk cache directory and the steam_images DB table whenever
        the cache version is bumped, so every install refetches with the current
        asset/sizing rules. v4 switches the primary asset to library_hero.jpg — a
        full purge is required because the fast-path in fetch_steam_header_image
        keys off the DB local_path (a stable {app_id}.webp), which would otherwise
        keep serving the stale header.jpg-derived thumbnails.

        Non-blocking: file and DB ops run on thread_io worker threads.

        Returns True if migration was performed, False if already up-to-date.
        """
        from .config import config_manager
        import shutil

        CURRENT_CACHE_VERSION = 4  # v4: switched primary asset to library_hero.jpg
        #                             (full-bleed banner art) + higher MIN_DIMENSION.
        #                             Purges the header.jpg-derived v3 cache so every
        #                             install refetches the hero art once.

        if config_manager.get_image_cache_version() >= CURRENT_CACHE_VERSION:
            return False  # Already migrated

        logger.info("Migrating image cache to WebP thumbnail format...")

        # 1. Clear the steam_images directory (async via thread pool)
        if self.image_cache_dir.exists():
            await anyio.to_thread.run_sync(shutil.rmtree, self.image_cache_dir, limiter=thread_io)
        await anyio.to_thread.run_sync(
            lambda: self.image_cache_dir.mkdir(parents=True, exist_ok=True), limiter=thread_io
        )

        # 2. Clear the database table (on a worker thread)
        await db_manager.clear_steam_images_cache()

        # 3. Update version flag (sync - small INI write, acceptable)
        config_manager.set_image_cache_version(CURRENT_CACHE_VERSION)

        logger.info("Image cache migration complete - old cache purged")
        return True

    async def update_app_list_if_needed(self):
        """
        Update Steam app list in database if needed.

        Checks:
        1. If database is empty, download and populate
        2. If JSON cache file is stale (>7 days old), re-download and update DB
        """
        try:
            # Check database first - if populated, check if cache file is stale
            db_count = await db_manager.get_steam_apps_count()

            if db_count == 0:
                # Database empty - need to populate
                logger.info("Steam apps database empty, downloading app list...")
                await self.download_steam_app_list()
                self._db_populated = True
            elif self.app_list_cache_file.exists():
                # Check file age for staleness
                file_time = datetime.fromtimestamp(self.app_list_cache_file.stat().st_mtime)
                age_days = (datetime.now() - file_time).days

                if age_days > self.APP_LIST_CACHE_DAYS:
                    logger.info(f"Steam app list cache is {age_days} days old, updating...")
                    await self.download_steam_app_list()
                else:
                    logger.info(f"Steam apps database has {db_count} entries (cache age: {age_days} days)")
                    self._db_populated = True
            else:
                # Database populated but no cache file - create cache file timestamp
                logger.info(f"Steam apps database has {db_count} entries")
                self._db_populated = True

        except Exception as e:
            logger.error(f"Error checking Steam app list: {e}", exc_info=True)

    async def download_steam_app_list(self):
        """
        Download full Steam app list and store in database with FTS5 indexing.

        Downloads from GitHub repository, normalizes names, and bulk-inserts
        into the steam_apps table with FTS5 triggers handling the search index.
        """
        try:
            logger.info("Downloading Steam app list from GitHub repository...")
            all_apps = []

            session = await get_http_session()

            # Download all category files in PARALLEL (independent GitHub raw
            # files); results are index-keyed so the concatenation order is
            # unchanged from the old sequential loop.
            per_url: list[list | None] = [None] * len(self.STEAM_APP_LIST_URLS)

            async def _fetch_list(i: int, url: str) -> None:
                name = url.split('/')[-1]
                try:
                    logger.info(f"Fetching {name}...")
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as response:
                        if response.status != 200:
                            logger.warning(f"Failed to download {url}: HTTP {response.status}")
                            return
                        # Read raw bytes and decode with msgspec (GitHub returns text/plain MIME type)
                        content = await response.read()
                    apps = _json_decoder.decode(content)
                    # GitHub repo format: array of {appid, name, last_modified, price_change_number}
                    if isinstance(apps, list):
                        per_url[i] = apps
                        logger.info(f"Downloaded {len(apps)} apps from {name}")
                    else:
                        logger.warning(f"Unexpected format from {url}")
                except TimeoutError:
                    logger.warning(f"Timeout downloading {url}")
                except Exception as e:
                    logger.warning(f"Error downloading {url}: {e}")

            async with anyio.create_task_group() as tg:
                for i, url in enumerate(self.STEAM_APP_LIST_URLS):
                    tg.start_soon(_fetch_list, i, url)

            for apps in per_url:
                if apps:
                    all_apps.extend(apps)

            if not all_apps:
                logger.error("Failed to download any Steam app data")
                return

            logger.info(f"Total: {len(all_apps)} Steam apps, processing for database...")

            # Prepare data for database: (appid, name, name_normalized, name_search)
            #   name_normalized - space-less form for exact-match lookup
            #   name_search     - normalized WITH spaces for FTS word-token search
            db_apps = []
            for app in all_apps:
                if not app.get('name'):
                    continue

                appid = app['appid']
                name = app['name']
                # Compute once (cached); derive both forms from it.
                name_search = self.normalize_game_name(name)  # keeps spaces
                name_normalized = name_search.replace(' ', '')  # space-less
                db_apps.append((appid, name, name_normalized, name_search))

            logger.info(f"Inserting {len(db_apps)} apps into database with FTS5 indexing...")

            # Atomic clear + insert + FTS rebuild in one transaction (a reader
            # never sees an empty table mid-refresh).
            count = await db_manager.replace_steam_apps(db_apps)

            # Save to local cache file for timestamp tracking (smaller subset)
            cache_data = msgspec.json.encode(all_apps)
            await anyio.to_thread.run_sync(
                self.app_list_cache_file.write_bytes, cache_data, limiter=thread_io
            )

            self._db_populated = True
            logger.info(f"Steam app list saved to database ({count} apps with FTS5 index)")

        except Exception as e:
            logger.error(f"Error downloading Steam app list: {e}", exc_info=True)

    @staticmethod
    def normalize_game_name(name: str) -> str:
        """
        Normalize game name for matching
        - Lowercase
        - Remove special characters
        - Remove "The" prefix
        - Remove trademark symbols

        Thread-safe cached for performance (up to 1024 unique names).
        Uses manual cache instead of @lru_cache for Python 3.14 free-threading compatibility.
        """
        # Check cache first (with lock for thread safety)
        with _normalize_cache_lock:
            if name in _normalize_cache:
                return _normalize_cache[name]

        # Compute normalized name via the shared single-source-of-truth helper
        # (keeps spaces). Must stay identical to the FTS index/query normalization
        # in database.py — see dlss_updater.name_normalize for why (issue #246).
        normalized = normalize_search_name(name)

        # Store in cache with size limit (thread-safe)
        with _normalize_cache_lock:
            # Limit cache size to 1024 entries (FIFO eviction)
            if len(_normalize_cache) >= 1024:
                # Remove oldest entry
                oldest_key = next(iter(_normalize_cache))
                del _normalize_cache[oldest_key]
            _normalize_cache[name] = normalized

        return normalized

    async def find_steam_app_id_by_name(self, game_name: str) -> int | None:
        """
        Find Steam app ID by game name using database-backed FTS5 search.

        Matching strategies (in order):
        1. Exact match on normalized name (O(log n) B-tree lookup)
        2. FTS5 search for partial matches

        Memory efficient: No in-memory indexes needed (~20-30 MB saved).

        Args:
            game_name: Name of the game to search for

        Returns:
            Steam app ID if found, None otherwise
        """
        try:
            # Normalize the game name
            normalized_name = self.normalize_game_name(game_name)
            spaceless = normalized_name.replace(' ', '')

            # Strategy 1: Exact match on normalized name (fast path)
            app_id = await db_manager.get_steam_app_by_name(spaceless)

            if app_id:
                logger.debug(f"Found Steam app ID {app_id} for '{game_name}' (exact match)")
                return app_id

            # Strategy 2: FTS5 search for partial/fuzzy matches
            results = await db_manager.search_steam_app(normalized_name, limit=1)

            if results:
                app_id, matched_name = results[0]
                logger.info(f"Found Steam app ID {app_id} for '{game_name}' via FTS5 (matched: '{matched_name}')")
                return app_id

            logger.debug(f"No Steam app ID found for '{game_name}'")
            return None

        except Exception as e:
            logger.error(f"Error finding Steam app ID for '{game_name}': {e}", exc_info=True)
            return None

    async def search_steam_apps(self, query: str, limit: int = 10) -> list[tuple[int, str]]:
        """
        Search Steam apps by name using FTS5 full-text search.

        Provides fast prefix and fuzzy matching for UI autocomplete.

        Args:
            query: Search query string
            limit: Maximum results to return (default 10)

        Returns:
            List of tuples (appid, name) matching the query
        """
        try:
            return await db_manager.search_steam_app(query, limit)
        except Exception as e:
            logger.error(f"Error searching Steam apps: {e}", exc_info=True)
            return []

    async def detect_steam_app_id_from_manifest(self, game_dir: Path) -> int | None:
        """
        Detect Steam app ID from appmanifest files (for Steam launcher games)
        This is faster and more accurate than name matching

        Args:
            game_dir: Path to game directory

        Returns:
            Steam app ID if found, None otherwise
        """
        try:
            return await anyio.to_thread.run_sync(
                detect_steam_app_id_from_manifest_sync, Path(game_dir), limiter=thread_io
            )
        except Exception as e:
            logger.error(f"Error detecting Steam app ID from manifest for {game_dir}: {e}", exc_info=True)
            return None

    async def fetch_steam_header_image(self, app_id: int, *, cache_checked: bool = False) -> Path | None:
        """
        Fetch Steam game hero banner and save as optimized WebP thumbnail.

        Prefers Steam's ``library_hero.jpg`` (3840x1240, ~3.1:1) — the same
        full-bleed banner asset Steam's own client renders in the library grid /
        Big Picture. Falls back to the legacy ``header.jpg`` (460x215) and finally
        the appdetails ``header_image`` field, since older/smaller titles do not
        ship a library_hero asset.

        Fetch order (never fatal):
        1. library_hero.jpg on CDN_PRIMARY
        2. library_hero.jpg on CDN_FALLBACK - only if (1) timed out, hit a
           connection error or a 5xx; a 404 is authoritative (same objects)
        3. header.jpg on CDN_PRIMARY
        4. header.jpg on CDN_FALLBACK - same rule as (2)
        5. appdetails API ``header_image`` (hash-based URL, header-sized art)

        Fully async/non-blocking:
        - Network requests via aiohttp
        - Image decode, resize and WebP write on a worker thread (Pillow)
        - Database ops on thread_io worker threads

        Args:
            app_id: Steam app ID
            cache_checked: True when the caller already confirmed there is no
                usable cached thumbnail (queue_image_downloads batches that
                lookup), so the per-app cache query is skipped.

        Returns:
            Path to cached WebP thumbnail file, or None if failed
        """
        try:
            if not cache_checked:
                # Check if already cached (async DB query)
                cached_path = await db_manager.get_cached_image_path(app_id)
                if cached_path:
                    cache_file = Path(cached_path)
                    if await anyio.to_thread.run_sync(cache_file.exists, limiter=thread_io):
                        logger.debug(f"Using cached image for app {app_id}")
                        return cache_file

            # Check if previously failed - skip immediately (async DB query)
            if await db_manager.is_image_fetch_failed(app_id):
                logger.debug(f"Skipping image fetch for app {app_id} - previously failed")
                return None

            # Use semaphore to limit concurrent downloads
            async with self.semaphore:
                # Stable WebP cache filename. The switch to library_hero art ships
                # as a one-time regen via the migrate_image_cache() version bump
                # (which purges the whole dir + DB table), so a single filename
                # scheme is kept — no parallel/legacy naming to maintain.
                cache_file = self.image_cache_dir / f"{app_id}.webp"

                async def _persist(raw_data: bytes) -> Path:
                    """Save WebP thumbnail to disk and record it in the DB."""
                    from .image_optimizer import save_thumbnail
                    await save_thumbnail(raw_data, cache_file)
                    await db_manager.cache_steam_image(app_id, str(cache_file))
                    return cache_file

                # Prefer library_hero (full-bleed banner), then fall back to the
                # legacy header asset. The Akamai mirror serves the same objects
                # as the Cloudflare one, so it is only worth asking when the
                # primary failed TRANSIENTLY (timeout / connection error / 5xx).
                # A 404 from the primary is authoritative: skip the mirror.
                assets = ("library_hero.jpg", "header.jpg")

                # Shared session (connection reuse across the whole image fan-out).
                session = await get_http_session()

                async def _try(url: str) -> tuple[bytes | None, bool]:
                    """(data, transient_failure) for one CDN URL."""
                    try:
                        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                            if response.status == 200:
                                return await response.read(), False
                            if response.status == 404:
                                logger.debug(f"Image not found (404) for app {app_id} at {url}")
                                return None, False
                            return None, response.status >= 500
                    except TimeoutError:
                        logger.debug(f"Timeout fetching image from {url}")
                        return None, True
                    except aiohttp.ClientError as e:
                        logger.debug(f"Error fetching from {url}: {e}")
                        return None, True
                    except Exception as e:
                        logger.debug(f"Error fetching from {url}: {e}")
                        return None, False

                for asset in assets:
                    for base in (self.CDN_PRIMARY, self.CDN_FALLBACK):
                        url = f"{base}/{app_id}/{asset}"
                        raw_data, transient = await _try(url)
                        if raw_data is not None:
                            try:
                                await _persist(raw_data)
                            except Exception as e:
                                # Undecodable/corrupt image: same as before, move on
                                # to the next asset rather than failing the app.
                                logger.debug(f"Error saving image from {url}: {e}")
                                break
                            logger.info(f"Fetched and cached hero thumbnail for Steam app {app_id} from {url}")
                            return cache_file
                        if not transient:
                            break  # authoritative miss: the mirror has the same objects

                # CDN URLs failed — newer games use hash-based URLs that
                # can only be discovered via the appdetails API. This field is
                # header-sized art (no hero variant), acceptable as last resort.
                try:
                    api_url = f"https://store.steampowered.com/api/appdetails?appids={app_id}"
                    async with session.get(api_url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                        if response.status == 200:
                            data = _json_decoder.decode(await response.read())
                            app_data = data.get(str(app_id), {})
                            if app_data.get("success"):
                                header_url = app_data.get("data", {}).get("header_image")
                                if header_url:
                                    async with session.get(header_url, timeout=aiohttp.ClientTimeout(total=10)) as img_resp:
                                        if img_resp.status == 200:
                                            raw_data = await img_resp.read()
                                            await _persist(raw_data)
                                            logger.info(f"Fetched thumbnail for Steam app {app_id} via appdetails API")
                                            return cache_file
                except Exception as e:
                    logger.debug(f"appdetails fallback failed for app {app_id}: {e}")

                # All methods failed - expected for games without images
                logger.debug(f"Failed to fetch image for Steam app {app_id} from all sources")
                await db_manager.mark_image_fetch_failed(app_id)
                return None

        except Exception as e:
            logger.error(f"Error fetching Steam image for app {app_id}: {e}", exc_info=True)
            return None

    async def queue_image_downloads(self, app_ids: list[int]):
        """
        Queue multiple image downloads with concurrency control

        Args:
            app_ids: List of Steam app IDs to download
        """
        logger.info(f"Queueing {len(app_ids)} image downloads...")

        app_ids = list(app_ids)
        results: list = [None] * len(app_ids)

        # One batched cache query (+ one thread hop for the file checks) instead
        # of a DB round trip per app. Failed-fetch markers are still checked per
        # app inside fetch_steam_header_image (no batch DB method for those).
        cached_ok: dict[int, Path] = {}
        try:
            cached_paths = await db_manager.batch_get_cached_image_paths(app_ids)

            def _existing() -> dict[int, Path]:
                return {aid: Path(p) for aid, p in cached_paths.items() if p and Path(p).exists()}

            cached_ok = await anyio.to_thread.run_sync(_existing, limiter=thread_io)
            batch_checked = True
        except Exception as e:
            logger.debug(f"Batch image cache lookup failed, falling back per app: {e}")
            batch_checked = False

        async def _fetch(i, app_id):
            try:
                if app_id in cached_ok:
                    results[i] = cached_ok[app_id]
                    return
                results[i] = await self.fetch_steam_header_image(app_id, cache_checked=batch_checked)
            except Exception as e:
                results[i] = e

        async with anyio.create_task_group() as tg:
            for i, app_id in enumerate(app_ids):
                tg.start_soon(_fetch, i, app_id)

        successful = sum(1 for r in results if isinstance(r, Path))
        logger.info(f"Image download complete: {successful}/{len(app_ids)} successful")

    async def validate_api_key(self, api_key: str) -> bool:
        """Validate Steam API key via ISteamWebAPIUtil/GetSupportedAPIList.

        This is a lightweight endpoint with no rate limiting that requires
        a valid API key. Returns True if the key is valid.
        """
        url = f"https://api.steampowered.com/ISteamWebAPIUtil/GetSupportedAPIList/v1/?key={api_key}"
        try:
            session = await get_http_session()
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                is_valid = resp.status == 200
                if is_valid:
                    logger.info("Steam API key validated successfully")
                else:
                    logger.warning(f"Steam API key validation failed: HTTP {resp.status}")
                return is_valid
        except Exception as e:
            logger.error(f"Error validating Steam API key: {e}")
            return False

    async def get_owned_games(self, api_key: str, steam_id: str) -> dict[str, int]:
        """Fetch user's owned games via IPlayerService/GetOwnedGames.

        Returns dict mapping normalized game name (spaceless) -> app_id.
        This is a single API call that returns all owned games with names.
        The result is cached in _owned_games_cache for use by find_app_id_via_api().

        Args:
            api_key: Steam Web API key
            steam_id: Steam 64-bit user ID

        Returns:
            Dict mapping normalized_name -> app_id

        Raises:
            ValueError: If API returns non-200 status
        """
        url = (
            f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
            f"?key={api_key}&steamid={steam_id}"
            f"&include_appinfo=1&include_played_free_games=1"
            f"&skip_unvetted_apps=0"
        )

        session = await get_http_session()
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status == 401:
                raise ValueError("Invalid API key")
            if resp.status != 200:
                raise ValueError(f"Steam API returned HTTP {resp.status}")
            data = _json_decoder.decode(await resp.read())

        response = data.get("response", {})
        games = response.get("games", [])

        if not games and response.get("game_count", 0) == 0:
            logger.warning(
                "GetOwnedGames returned 0 games. "
                "User's Steam profile game details may be set to private."
            )

        result = {}
        for game in games:
            name = game.get("name", "")
            appid = game.get("appid")
            if name and appid:
                normalized = self.normalize_game_name(name).replace(' ', '')
                result[normalized] = appid

        logger.info(f"Fetched {len(result)} owned games from Steam API for user {steam_id}")

        with self._owned_games_lock:
            self._owned_games_cache = result

        return result

    async def find_app_id_via_api(self, game_name: str) -> int | None:
        """Look up a game in the cached owned games list.

        Must call get_owned_games() first to populate the cache.
        Performs a normalized name match against the user's Steam library.

        Args:
            game_name: Game name (typically the directory name)

        Returns:
            Steam app ID if found in owned games, None otherwise
        """
        with self._owned_games_lock:
            cache = self._owned_games_cache

        if cache is None:
            return None

        normalized = self.normalize_game_name(game_name).replace(' ', '')
        app_id = cache.get(normalized)

        if app_id:
            logger.debug(f"Found app ID {app_id} for '{game_name}' via Steam API owned games")

        return app_id

    def get_owned_app_ids(self) -> set[int]:
        """Return the set of app IDs from the cached owned-games library.

        Empty when no Steam API key is configured / get_owned_games() has not
        run. Used purely as a ranking-boost signal in the resolve dialog — never
        as a substitute for search (issue #246, item 8).
        """
        with self._owned_games_lock:
            cache = self._owned_games_cache
        if not cache:
            return set()
        return {app_id for app_id in cache.values() if app_id}

    async def search_store_apps(self, game_name: str, limit: int = 20) -> list[tuple[int, str]]:
        """Search the Steam Store API, returning the FULL result list.

        Sibling of find_app_id_via_store_search (which returns only the top hit).
        Uses the unauthenticated store.steampowered.com/api/storesearch endpoint
        (rate-limited ~200 requests / 5 min) — works without credentials, and
        Steam handles punctuation/fuzzy matching server-side.

        Args:
            game_name: Game name to search for
            limit: Maximum results to return

        Returns:
            List of (appid, name) tuples in Steam's relevance order (may be empty).
        """
        import urllib.parse
        encoded_name = urllib.parse.quote(game_name)
        url = f"https://store.steampowered.com/api/storesearch/?term={encoded_name}&l=english&cc=US"

        try:
            session = await get_http_session()
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 429:
                    logger.warning("Steam store search rate limited, skipping")
                    return []
                if resp.status != 200:
                    logger.debug(f"Store search returned HTTP {resp.status} for '{game_name}'")
                    return []
                data = _json_decoder.decode(await resp.read())

            items = data.get("items", [])
            results: list[tuple[int, str]] = []
            for item in items[:limit]:
                app_id = item.get("id")
                name = item.get("name")
                if app_id and name:
                    results.append((int(app_id), name))
            return results

        except TimeoutError:
            logger.debug(f"Store search timed out for '{game_name}'")
            return []
        except Exception as e:
            logger.debug(f"Store search error for '{game_name}': {e}")
            return []

    async def find_app_id_via_store_search(self, game_name: str) -> int | None:
        """Search Steam Store API for a game by name, returning the best match.

        Thin wrapper over search_store_apps for the automatic resolution
        pipeline (scanner / reresolution), which only needs the top hit.

        Args:
            game_name: Game name to search for

        Returns:
            Steam app ID of the best match, or None
        """
        results = await self.search_store_apps(game_name, limit=1)
        if not results:
            logger.debug(f"Store search found no results for '{game_name}'")
            return None
        app_id, matched_name = results[0]
        logger.debug(f"Store search for '{game_name}' -> app_id {app_id} ('{matched_name}')")
        return app_id

    async def detect_steam_id_from_loginusers_vdf(self) -> str | None:
        """Auto-detect Steam 64-bit ID from loginusers.vdf.

        Parses Steam's config/loginusers.vdf to find the most recently
        logged-in user (MostRecent=1). The top-level keys in the 'users'
        block are Steam64 IDs.

        Returns:
            Steam 64-bit ID string, or None if not detectable
        """
        try:
            from .scanner import get_steam_install_path

            steam_path = await anyio.to_thread.run_sync(get_steam_install_path, limiter=thread_io)
            if not steam_path:
                logger.debug("Cannot detect Steam ID: Steam installation not found")
                return None

            vdf_path = Path(steam_path) / "config" / "loginusers.vdf"
            if not vdf_path.exists():
                logger.debug(f"loginusers.vdf not found at {vdf_path}")
                return None

            # Parse via the shared VDF parser (async I/O, error-tolerant: returns
            # {} on a malformed/partial file rather than raising).
            from dlss_updater.vdf_parser import VDFParser

            data = await VDFParser.parse_file(vdf_path)

            # Structure:
            #   "users" { "76561198084417777" { "PersonaName" "User" "MostRecent" "1" } }
            # Top-level keys under "users" are Steam64 IDs. Keep the 17-digit
            # filter so non-ID keys are ignored (matches prior behaviour).
            users = data.get('users', data)
            if not isinstance(users, dict):
                users = {}

            most_recent_id = None
            first_id = None

            for steam_id, info in users.items():
                if not (steam_id.isdigit() and len(steam_id) == 17):
                    continue
                if first_id is None:
                    first_id = steam_id
                if isinstance(info, dict) and str(info.get('MostRecent')) == '1':
                    most_recent_id = steam_id

            result = most_recent_id or first_id
            if result:
                logger.info(f"Auto-detected Steam ID: {result}")
            else:
                logger.debug("No Steam ID found in loginusers.vdf")

            return result

        except Exception as e:
            logger.error(f"Error detecting Steam ID from loginusers.vdf: {e}", exc_info=True)
            return None


# Singleton instance
steam_integration = SteamIntegration()


# Convenience functions for external use
async def update_steam_app_list_if_needed():
    """Update Steam app list if stale"""
    await steam_integration.update_app_list_if_needed()


async def find_steam_app_id_by_name(game_name: str) -> int | None:
    """Find Steam app ID by game name"""
    return await steam_integration.find_steam_app_id_by_name(game_name)


async def detect_steam_app_id_from_manifest(game_dir: Path) -> int | None:
    """Detect Steam app ID from appmanifest files"""
    return await steam_integration.detect_steam_app_id_from_manifest(game_dir)


async def fetch_steam_image(app_id: int) -> Path | None:
    """Fetch Steam header image"""
    return await steam_integration.fetch_steam_header_image(app_id)


async def migrate_image_cache_if_needed() -> bool:
    """
    One-time migration to WebP thumbnail cache format.

    Should be called early during app startup. Purges old full-size JPEG images
    and clears the database cache for all users upgrading to the new format.

    Returns True if migration was performed, False if already up-to-date.
    """
    return await steam_integration.migrate_image_cache()


async def queue_image_downloads(app_ids: list[int]):
    """Queue multiple image downloads"""
    await steam_integration.queue_image_downloads(app_ids)


async def search_steam_apps(query: str, limit: int = 10) -> list[tuple[int, str]]:
    """
    Search Steam apps by name using FTS5 full-text search.

    Args:
        query: Search query string
        limit: Maximum results to return (default 10)

    Returns:
        List of tuples (appid, name) matching the query
    """
    return await steam_integration.search_steam_apps(query, limit)


async def search_store_apps(query: str, limit: int = 20) -> list[tuple[int, str]]:
    """
    Search the Steam Store API by name, returning the full result list.

    Unauthenticated (no API key required); rate-limited ~200 req / 5 min.

    Args:
        query: Search query string
        limit: Maximum results to return (default 20)

    Returns:
        List of tuples (appid, name) in Steam's relevance order (may be empty)
    """
    return await steam_integration.search_store_apps(query, limit)


async def validate_steam_api_key(api_key: str) -> bool:
    """Validate a Steam Web API key."""
    return await steam_integration.validate_api_key(api_key)


async def get_steam_owned_games(api_key: str, steam_id: str) -> dict[str, int]:
    """Fetch user's owned games from Steam API."""
    return await steam_integration.get_owned_games(api_key, steam_id)


async def find_app_id_via_api(game_name: str) -> int | None:
    """Look up game in cached Steam API owned games."""
    return await steam_integration.find_app_id_via_api(game_name)


async def find_app_id_via_store_search(game_name: str) -> int | None:
    """Search Steam Store for a game by name."""
    return await steam_integration.find_app_id_via_store_search(game_name)


async def detect_steam_id() -> str | None:
    """Auto-detect Steam 64-bit ID from local Steam installation."""
    return await steam_integration.detect_steam_id_from_loginusers_vdf()
