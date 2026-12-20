import hashlib
import inspect
import os
import random
import threading
from pathlib import Path
from urllib.parse import urlsplit
import anyio
import msgspec
import aiohttp
from .logger import setup_logger
from .config import initialize_dll_paths, update_latest_dll_versions_from_cache
from .concurrency_limiters import io_heavy, io_extreme, thread_cpu, thread_io

logger = setup_logger()

# msgspec decoder for better performance
_json_decoder = msgspec.json.Decoder()

# Configuration
GITHUB_DLL_REPO = "Recol/DLSS-Updater-DLLs"
GITHUB_API_BASE = f"https://api.github.com/repos/{GITHUB_DLL_REPO}"
GITHUB_RAW_BASE = f"https://raw.githubusercontent.com/{GITHUB_DLL_REPO}/main"
DLL_MANIFEST_URL = f"{GITHUB_RAW_BASE}/manifest.json"
def _get_dll_cache_dir():
    """Get the DLL cache directory using centralized config path."""
    from dlss_updater.platform_utils import APP_CONFIG_DIR
    return str(APP_CONFIG_DIR / "dll_cache")


LOCAL_DLL_CACHE_DIR = _get_dll_cache_dir()

# Known-bad DLL builds that must be evicted from the cache regardless of what
# version they report. The 310.7 DLSS DLLs originally published to the DLL repo
# were NVIDIA's dev-variant builds (in-game "development build - do not
# redistribute" watermark, issue #241). They carry the same PE version
# (310.7.0.0) as the clean rel builds, so the version comparison in
# check_for_dll_update() can never replace them on its own.
# Size is checked before hashing so unaffected caches only pay a stat().
KNOWN_BAD_DLL_BUILDS = {
    "nvngx_dlss.dll": {
        "size": 69725808,
        "sha256": "1cdfdc957cb7fc9805500ca6793f607ef2d4dbd7c967feac70aca9caf382d0c0",
    },
    "nvngx_dlssd.dll": {
        "size": 41400432,
        "sha256": "fd83687c98d00754ae8e26b5daa7dabfed04557113c69c9eddfe4b6f3acaf426",
    },
    "nvngx_dlssg.dll": {
        "size": 13959792,
        "sha256": "0d33b5de65d60a943c33bd096d574297302b214a1c5baa6bcb74bc1150a608de",
    },
}


# Hosts a manifest "url" override is allowed to point at.
#
# This vets the URL the manifest supplies, not the redirect chain the HTTP
# client then follows: a /releases/download/ link on github.com answers with a
# 302 to a signed, expiring release-assets.githubusercontent.com URL (verified
# 2026-09-06), and aiohttp/niquests follow that themselves. Signed URLs expire
# within the hour, so they are never what the manifest should carry — the
# canonical github.com form is. The googleusercontent hosts are listed only so
# a hand-written manifest pointing at one still resolves.
_ALLOWED_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "raw.githubusercontent.com",
})


def resolve_download_url(dll_name: str, dll_info: dict | None) -> str:
    """Where to fetch ``dll_name`` from.

    Normally the DLL repo's ``dlls/`` directory via raw.githubusercontent.com.
    That has a ceiling: GitHub rejects any pushed file over 100 MiB, and
    nvngx_dlssnr.dll (DLSS 5 Neural Rendering) is ~158 MiB, so it cannot live
    in the tree at all. Those DLLs ship as GitHub *release assets* and their
    manifest entry carries a "url".

    Git LFS is not an alternative here: raw.githubusercontent.com serves the
    LFS pointer text rather than the binary, so the client would cache a
    ~130-byte text file as the DLL and cheerfully copy it over a game's.

    The override is constrained to the DLL repo. These files are written into
    game directories, so a manifest that has been tampered with must not be
    able to redirect the download somewhere else; anything unparseable, non-
    HTTPS, off-host or out-of-repo falls back to the raw URL.
    """
    fallback = f"{GITHUB_RAW_BASE}/dlls/{dll_name}"

    url = (dll_info or {}).get("url")
    if not url or not isinstance(url, str):
        return fallback

    try:
        parsed = urlsplit(url)
    except ValueError:
        logger.warning(f"Unparseable download URL for {dll_name}, using {fallback}")
        return fallback

    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_DOWNLOAD_HOSTS:
        logger.warning(
            f"Ignoring out-of-repo download URL for {dll_name}: {url}"
        )
        return fallback

    # github.com also hosts every other repository; pin to ours.
    if parsed.hostname == "github.com" and not parsed.path.startswith(
        f"/{GITHUB_DLL_REPO}/"
    ):
        logger.warning(
            f"Ignoring download URL outside {GITHUB_DLL_REPO} for {dll_name}: {url}"
        )
        return fallback

    return url


def is_known_bad_dll(dll_name: str, local_path: Path) -> bool:
    """Check whether a cached DLL is a known-bad build (see KNOWN_BAD_DLL_BUILDS)."""
    bad_build = KNOWN_BAD_DLL_BUILDS.get(dll_name.lower())
    if not bad_build:
        return False
    try:
        if local_path.stat().st_size != bad_build["size"]:
            return False
        with open(local_path, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        return digest == bad_build["sha256"]
    except OSError as e:
        logger.warning(f"Could not check {local_path} against known-bad builds: {e}")
        return False

# Thread-safety locks for free-threading (Python 3.14+)
_session_lock = threading.Lock()
_cache_init_lock = threading.Lock()

# Shared aiohttp session for connection reuse
_http_session: aiohttp.ClientSession | None = None

# Session default: no wall-clock ceiling. This session also streams the
# self-update installer and 40-160MB DLLs, where a `total` cancels a healthy
# but slow transfer; a stalled socket is what sock_read catches. Small requests
# (manifest, release metadata) pass SMALL_REQUEST_TIMEOUT per call.
_SESSION_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)
SMALL_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)

# Download retry policy: transient network errors, 429 and 5xx only.
_DOWNLOAD_ATTEMPTS = 3
_RETRY_BASE_DELAY_S = 1.0
# Received bytes are written in batches of this size (on a worker thread), not
# one await per network chunk.
_WRITE_BATCH_BYTES = 4 * 1024 * 1024


async def get_http_session() -> aiohttp.ClientSession:
    """Get or create shared HTTP session.

    Thread-safe for free-threading (Python 3.14+).
    """
    global _http_session

    # Quick check without lock
    if _http_session is not None and not _http_session.closed:
        return _http_session

    # Need to create session - use lock
    with _session_lock:
        # Double-check after acquiring lock
        if _http_session is None or _http_session.closed:
            _http_session = aiohttp.ClientSession(
                timeout=_SESSION_TIMEOUT,
                # Explicit pool: up to 16 parallel streams to one host (the
                # DLL fan-out all hits raw.githubusercontent.com) and DNS kept
                # for 5 minutes instead of re-resolving every 10s.
                connector=aiohttp.TCPConnector(
                    limit=64, limit_per_host=16, ttl_dns_cache=300
                ),
            )
    return _http_session


async def close_http_session() -> None:
    """Close shared HTTP session (call on app shutdown).

    The session is detached under the lock and closed outside it: awaiting
    while holding a threading.Lock would block every other thread (and the
    loop itself, if anything on it touched the lock) for the whole close.

    Thread-safe for free-threading (Python 3.14+).
    """
    global _http_session

    with _session_lock:
        session = _http_session
        _http_session = None
    if session is not None and not session.closed:
        await session.close()


# One pooled niquests session for the legacy sync helpers below, created on
# first use. Previously every sync call built and tore down its own connection.
_sync_session = None
_sync_session_lock = threading.Lock()


def _get_sync_session():
    global _sync_session
    if _sync_session is None:
        with _sync_session_lock:
            if _sync_session is None:
                import niquests

                _sync_session = niquests.Session()
    return _sync_session


def ensure_cache_dir():
    """Ensure local cache directory exists"""
    Path(LOCAL_DLL_CACHE_DIR).mkdir(parents=True, exist_ok=True)


def get_local_dll_path(dll_name, skip_update_check=False, *, allow_download=True):
    """Get path to cached DLL, download if newer version exists

    Args:
        dll_name: Name of the DLL file
        skip_update_check: If True, skip version comparison (used after cache init)
        allow_download: If False, never touch the network: a DLL that isn't
            cached resolves to None. initialize_dll_cache_async() uses this - it
            has already tried (asynchronously) to download every manifest DLL
            that was missing, so a second, blocking attempt could only stall
            startup on timeouts, once per name, when offline.
    """
    ensure_cache_dir()
    local_path = Path(LOCAL_DLL_CACHE_DIR) / dll_name

    # If it doesn't exist locally, try to download
    if not local_path.exists():
        if not allow_download:
            logger.debug(f"{dll_name} is not cached")
            return None
        if download_latest_dll(dll_name):
            return str(local_path)
        else:
            logger.error(f"Failed to download {dll_name} and no local copy exists")
            return None

    # Skip update check if cache is already initialized or explicitly skipped
    with _cache_init_lock:
        cache_init = _cache_initialized

    if allow_download and not skip_update_check and not cache_init:
        if check_for_dll_update(dll_name):
            download_latest_dll(dll_name)

    return str(local_path)


class HttpValidators(msgspec.Struct, omit_defaults=True):
    """HTTP cache validators stored beside a cached response body."""

    etag: str | None = None
    last_modified: str | None = None


_validators_encoder = msgspec.json.Encoder()
_validators_decoder = msgspec.json.Decoder(HttpValidators)


def read_validators(path: Path) -> HttpValidators:
    """Validators saved at ``path``, or empty ones if absent/unreadable."""
    try:
        return _validators_decoder.decode(path.read_bytes())
    except (OSError, msgspec.DecodeError):
        return HttpValidators()


def conditional_headers(validators: HttpValidators) -> dict[str, str]:
    """If-None-Match / If-Modified-Since headers for a revalidation request."""
    headers: dict[str, str] = {}
    if validators.etag:
        headers["If-None-Match"] = validators.etag
    if validators.last_modified:
        headers["If-Modified-Since"] = validators.last_modified
    return headers


def validators_from_headers(headers) -> HttpValidators:
    return HttpValidators(
        etag=headers.get("ETag"), last_modified=headers.get("Last-Modified")
    )


def write_bytes_atomically(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via a sibling temp file and os.replace."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def store_with_validators(body_path: Path, meta_path: Path, body: bytes,
                          validators: HttpValidators) -> None:
    """Persist a body and its validators so they always describe each other.

    The validators are removed first and only written back after the body is
    in place: a crash in between leaves a body without validators (costs one
    unconditional fetch), never validators for a body we don't have (which
    would turn every later 304 into a stale read).
    """
    try:
        os.remove(meta_path)
    except FileNotFoundError:
        pass
    write_bytes_atomically(body_path, body)
    if validators.etag or validators.last_modified:
        write_bytes_atomically(meta_path, _validators_encoder.encode(validators))


def _manifest_path() -> Path:
    return Path(LOCAL_DLL_CACHE_DIR) / "manifest.json"


def _manifest_meta_path() -> Path:
    return Path(LOCAL_DLL_CACHE_DIR) / "manifest.meta.json"


async def get_remote_manifest_async() -> dict | None:
    """Fetch the remote DLL manifest (async version).

    Revalidates against the cached copy: the request carries the ETag /
    Last-Modified saved with it, and a 304 reuses the cached body instead of
    downloading and re-parsing the manifest. A fresh 200 is written to the
    cache (with its validators) before returning, so callers no longer need to
    call update_cached_manifest_async() themselves.
    """
    manifest_path = _manifest_path()
    meta_path = _manifest_meta_path()
    try:
        has_cache = await anyio.to_thread.run_sync(manifest_path.exists, limiter=thread_io)
        validators = (
            await anyio.to_thread.run_sync(read_validators, meta_path, limiter=thread_io)
            if has_cache else HttpValidators()
        )
        session = await get_http_session()
        async with session.get(
            DLL_MANIFEST_URL,
            timeout=SMALL_REQUEST_TIMEOUT,
            headers=conditional_headers(validators),
        ) as response:
            if response.status == 304:
                cached = await get_cached_manifest_async()
                if cached is not None:
                    logger.debug("DLL manifest unchanged (304), using cached copy")
                    return cached
                # Validators outlived their body: drop them and refetch fully.
                await anyio.to_thread.run_sync(_remove_quietly, meta_path, limiter=thread_io)
                return await _fetch_manifest_unconditionally()
            if response.status != 200:
                logger.error(f"Failed to fetch DLL manifest: HTTP {response.status}")
                return None
            content = await response.read()
            new_validators = validators_from_headers(response.headers)
        manifest = _json_decoder.decode(content)
        await _store_manifest(manifest, new_validators)
        return manifest
    except TimeoutError:
        logger.error("Timeout fetching DLL manifest")
        return None
    except aiohttp.ClientError as e:
        logger.error(f"Failed to fetch DLL manifest: {e}")
        return None
    except Exception as e:
        logger.error(f"Failed to fetch DLL manifest: {e}")
        return None


async def _fetch_manifest_unconditionally() -> dict | None:
    session = await get_http_session()
    async with session.get(DLL_MANIFEST_URL, timeout=SMALL_REQUEST_TIMEOUT) as response:
        if response.status != 200:
            logger.error(f"Failed to fetch DLL manifest: HTTP {response.status}")
            return None
        content = await response.read()
        validators = validators_from_headers(response.headers)
    manifest = _json_decoder.decode(content)
    await _store_manifest(manifest, validators)
    return manifest


async def _store_manifest(manifest: dict, validators: HttpValidators) -> None:
    try:
        encoded = msgspec.json.format(msgspec.json.encode(manifest), indent=2)
        await anyio.to_thread.run_sync(
            store_with_validators, _manifest_path(), _manifest_meta_path(),
            encoded, validators, limiter=thread_io,
        )
    except Exception as e:
        logger.error(f"Failed to update cached manifest: {e}")


def _remove_quietly(path: Path) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def get_remote_manifest():
    """Fetch the remote DLL manifest (sync version - for backward compatibility)"""
    try:
        response = _get_sync_session().get(DLL_MANIFEST_URL, timeout=10)
        response.raise_for_status()
        return _json_decoder.decode(response.content)
    except Exception as e:
        logger.error(f"Failed to fetch DLL manifest: {e}")
        return None


def get_cached_manifest():
    """Get the cached manifest if available (sync version)"""
    manifest_path = _manifest_path()
    try:
        with open(manifest_path, "rb") as f:
            return _json_decoder.decode(f.read())
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.error(f"Failed to read cached manifest: {e}")
    return None


async def get_cached_manifest_async():
    """Get the cached manifest if available (async version)"""
    return await anyio.to_thread.run_sync(get_cached_manifest, limiter=thread_io)


def update_cached_manifest(manifest):
    """Update the cached manifest (sync version).

    Any saved HTTP validators are dropped: they described the previous body.
    """
    try:
        encoded = msgspec.json.format(msgspec.json.encode(manifest), indent=2)
        store_with_validators(_manifest_path(), _manifest_meta_path(), encoded, HttpValidators())
        return True
    except Exception as e:
        logger.error(f"Failed to update cached manifest: {e}")
        return False


async def update_cached_manifest_async(manifest):
    """Update the cached manifest (async version)"""
    return await anyio.to_thread.run_sync(update_cached_manifest, manifest, limiter=thread_io)


async def check_for_dll_update_async(dll_name: str, manifest: dict | None = None) -> bool:
    """Check if a newer version of the DLL is available (async version)"""
    from .updater import get_dll_version, parse_version

    local_path = Path(LOCAL_DLL_CACHE_DIR) / dll_name
    if not local_path.exists():
        logger.info(f"No local copy of {dll_name} exists, download needed")
        return True

    # Known-bad builds report the same version as their clean replacement,
    # so they must be caught before the version comparison (hashing is
    # CPU/IO-bound, run in a bounded worker thread)
    if await anyio.to_thread.run_sync(is_known_bad_dll, dll_name, local_path, limiter=thread_cpu):
        logger.info(f"Cached {dll_name} is a known-bad build, forcing re-download")
        return True

    # get_dll_version is CPU-bound (reads PE headers), run in a bounded CPU worker thread
    local_version = await anyio.to_thread.run_sync(get_dll_version, str(local_path), limiter=thread_cpu)
    if not local_version:
        logger.info(f"Could not determine version of local {dll_name}, assuming update needed")
        return True

    # Use provided manifest or fetch it
    if manifest is None:
        manifest = await get_remote_manifest_async()
        if not manifest:
            manifest = await get_cached_manifest_async()

    if not manifest:
        logger.warning("No manifest available, can't check for updates")
        return False

    if dll_name not in manifest:
        logger.warning(f"{dll_name} not found in manifest")
        return False

    remote_version = manifest[dll_name]["version"]

    try:
        local_parsed = parse_version(local_version)
        remote_parsed = parse_version(remote_version)

        logger.info(
            f"Comparing versions for {dll_name}: local={local_version} ({local_parsed}) remote={remote_version} ({remote_parsed})"
        )

        if remote_parsed > local_parsed:
            logger.info(f"Update available for {dll_name}: {local_version} -> {remote_version}")
            return True
        else:
            logger.info(f"{dll_name} is up to date (local: {local_version}, remote: {remote_version})")
            return False
    except Exception as e:
        logger.error(f"Version comparison error for {dll_name}: {e}")
        logger.info(f"Assuming update needed for {dll_name} due to version comparison error")
        return True


def check_for_dll_update(dll_name):
    """Check if a newer version of the DLL is available (sync version)"""
    from .updater import get_dll_version, parse_version

    local_path = Path(LOCAL_DLL_CACHE_DIR) / dll_name
    if not local_path.exists():
        logger.info(f"No local copy of {dll_name} exists, download needed")
        return True

    # Known-bad builds report the same version as their clean replacement,
    # so they must be caught before the version comparison
    if is_known_bad_dll(dll_name, local_path):
        logger.info(f"Cached {dll_name} is a known-bad build, forcing re-download")
        return True

    local_version = get_dll_version(str(local_path))
    if not local_version:
        logger.info(f"Could not determine version of local {dll_name}, assuming update needed")
        return True

    manifest = get_remote_manifest() or get_cached_manifest()
    if not manifest:
        logger.warning("No manifest available, can't check for updates")
        return False

    if dll_name not in manifest:
        logger.warning(f"{dll_name} not found in manifest")
        return False

    remote_version = manifest[dll_name]["version"]

    try:
        local_parsed = parse_version(local_version)
        remote_parsed = parse_version(remote_version)

        logger.info(
            f"Comparing versions for {dll_name}: local={local_version} ({local_parsed}) remote={remote_version} ({remote_parsed})"
        )

        if remote_parsed > local_parsed:
            logger.info(f"Update available for {dll_name}: {local_version} -> {remote_version}")
            return True
        else:
            logger.info(f"{dll_name} is up to date (local: {local_version}, remote: {remote_version})")
            return False
    except Exception as e:
        logger.error(f"Version comparison error for {dll_name}: {e}")
        logger.info(f"Assuming update needed for {dll_name} due to version comparison error")
        return True


class _RetryableDownloadError(Exception):
    """A download failure worth retrying (transient network / server state)."""


class _DownloadSink:
    """Blocking file writer + optional sha256, driven from a worker thread."""

    def __init__(self, path: Path, want_hash: bool):
        self._f = open(path, "wb")
        self._digest = hashlib.sha256() if want_hash else None

    def write(self, data: bytes) -> None:
        self._f.write(data)
        if self._digest is not None:
            self._digest.update(data)

    def close(self) -> None:
        self._f.close()

    def hexdigest(self) -> str | None:
        return self._digest.hexdigest() if self._digest is not None else None


def _expected_integrity(dll_info: dict) -> tuple[str | None, int | None]:
    """sha256/size the manifest publishes for a DLL, when it publishes them."""
    sha = dll_info.get("sha256")
    size = dll_info.get("size")
    sha = sha.lower() if isinstance(sha, str) and len(sha) == 64 else None
    size = size if isinstance(size, int) and size > 0 else None
    return sha, size


async def _stream_to_file(session, url: str, temp_path: Path, dll_name: str,
                          expected_sha: str | None, expected_size: int | None,
                          progress_callback) -> None:
    """One download attempt into ``temp_path``. Raises on any failure."""
    async with session.get(
        url,
        # Per-read, not per-download. A wall-clock `total` penalises large
        # files rather than stalled ones (nvngx_dlssnr.dll is ~158 MB). sock_read
        # fires only when no bytes arrive for 60s, which is what "stalled"
        # actually means; sock_connect bounds an unreachable host.
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60),
    ) as response:
        if response.status == 429 or response.status >= 500:
            raise _RetryableDownloadError(f"HTTP {response.status}")
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")

        total_size = int(response.headers.get("content-length", 0) or 0)
        downloaded = 0
        sink = await anyio.to_thread.run_sync(
            _DownloadSink, temp_path, expected_sha is not None, limiter=thread_io
        )
        try:
            pending = bytearray()
            # 256 KB network reads; disk writes batched to ~4 MB on a worker
            # thread, so the loop never blocks on the disk.
            async for chunk in response.content.iter_chunked(262144):
                pending += chunk
                downloaded += len(chunk)
                if len(pending) >= _WRITE_BATCH_BYTES:
                    data, pending = bytes(pending), bytearray()
                    await anyio.to_thread.run_sync(sink.write, data, limiter=thread_io)

                if progress_callback and total_size > 0:
                    if inspect.iscoroutinefunction(progress_callback):
                        await progress_callback(downloaded, total_size, dll_name)
                    else:
                        progress_callback(downloaded, total_size, dll_name)
            if pending:
                await anyio.to_thread.run_sync(sink.write, bytes(pending), limiter=thread_io)
        finally:
            # Shielded: a cancelled download must still release the handle,
            # or the temp file can't be removed or replaced later (Windows).
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(sink.close, limiter=thread_io)

    # A short body must never be cached as a DLL: it would later be copied
    # over a game's.
    if total_size and downloaded != total_size:
        raise _RetryableDownloadError(
            f"truncated download ({downloaded} of {total_size} bytes)"
        )
    if expected_size is not None and downloaded != expected_size:
        raise RuntimeError(
            f"size mismatch: got {downloaded} bytes, manifest says {expected_size}"
        )
    if expected_sha is not None:
        actual = sink.hexdigest()
        if actual != expected_sha:
            raise RuntimeError(f"sha256 mismatch: got {actual}, manifest says {expected_sha}")


async def download_latest_dll_async(dll_name: str, manifest: dict | None = None, progress_callback=None) -> bool:
    """
    Download the latest version of a DLL (async version with streaming)

    Streams into ``<name>.tmp`` and renames it over the cached copy only once
    the body is complete (and matches the manifest's sha256/size when the
    manifest carries them), so the cache never holds a partial DLL. Transient
    failures (connection errors, timeouts, 429/5xx, truncated bodies) are
    retried with jittered exponential backoff.

    Args:
        dll_name: Name of the DLL to download
        manifest: Optional manifest to use (avoids refetching)
        progress_callback: Optional async callback(bytes_downloaded, total_bytes, dll_name) for progress
    """
    if manifest is None:
        manifest = await get_remote_manifest_async()

    if not manifest:
        logger.error("Failed to fetch manifest, cannot download DLL")
        return False

    if dll_name not in manifest:
        logger.error(f"{dll_name} not found in manifest")
        return False

    dll_info = manifest[dll_name]
    download_url = resolve_download_url(dll_name, dll_info)
    expected_sha, expected_size = _expected_integrity(dll_info)
    local_path = Path(LOCAL_DLL_CACHE_DIR) / dll_name
    temp_path = local_path.with_suffix(local_path.suffix + ".tmp")

    for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
        try:
            session = await get_http_session()
            await _stream_to_file(
                session, download_url, temp_path, dll_name,
                expected_sha, expected_size, progress_callback,
            )
            await anyio.to_thread.run_sync(os.replace, temp_path, local_path, limiter=thread_io)
            logger.info(f"Successfully downloaded {dll_name} v{dll_info['version']}")
            return True
        except (_RetryableDownloadError, TimeoutError, aiohttp.ClientError) as e:
            await anyio.to_thread.run_sync(_remove_quietly, temp_path, limiter=thread_io)
            if attempt == _DOWNLOAD_ATTEMPTS:
                logger.error(f"Failed to download {dll_name} after {attempt} attempts: {e!r}")
                return False
            delay = _RETRY_BASE_DELAY_S * (2 ** (attempt - 1)) * random.uniform(0.5, 1.5)
            logger.warning(
                f"Download of {dll_name} failed ({e!r}); retry {attempt}/{_DOWNLOAD_ATTEMPTS - 1} in {delay:.1f}s"
            )
            await anyio.sleep(delay)
        except Exception as e:
            await anyio.to_thread.run_sync(_remove_quietly, temp_path, limiter=thread_io)
            logger.error(f"Failed to download {dll_name}: {e}")
            return False
    return False


def download_latest_dll(dll_name, progress_callback=None):
    """
    Download the latest version of a DLL (sync version - for backward compatibility)

    Args:
        dll_name: Name of the DLL to download
        progress_callback: Optional callback(bytes_downloaded, total_bytes, dll_name) for progress
    """
    manifest = get_remote_manifest()
    if not manifest:
        logger.error("Failed to fetch manifest, cannot download DLL")
        return False

    if dll_name not in manifest:
        logger.error(f"{dll_name} not found in manifest")
        return False

    dll_info = manifest[dll_name]
    download_url = resolve_download_url(dll_name, dll_info)
    expected_sha, expected_size = _expected_integrity(dll_info)
    local_path = Path(LOCAL_DLL_CACHE_DIR) / dll_name
    temp_path = local_path.with_suffix(local_path.suffix + ".tmp")

    try:
        response = _get_sync_session().get(download_url, stream=True, timeout=30)
        response.raise_for_status()

        total_size = int(response.headers.get('content-length', 0) or 0)
        downloaded = 0
        digest = hashlib.sha256() if expected_sha else None

        with open(temp_path, "wb") as f:
            # 256 KB chunks - see download_latest_dll_async; DLLs are multi-MB.
            for chunk in response.iter_content(chunk_size=262144):
                f.write(chunk)
                if digest is not None:
                    digest.update(chunk)
                downloaded += len(chunk)

                if progress_callback and total_size > 0:
                    progress_callback(downloaded, total_size, dll_name)

        if total_size and downloaded != total_size:
            raise RuntimeError(f"truncated download ({downloaded} of {total_size} bytes)")
        if expected_size is not None and downloaded != expected_size:
            raise RuntimeError(f"size mismatch: got {downloaded}, manifest says {expected_size}")
        if digest is not None and digest.hexdigest() != expected_sha:
            raise RuntimeError("sha256 mismatch")

        os.replace(temp_path, local_path)

        logger.info(f"Successfully downloaded {dll_name} v{dll_info['version']}")
        return True
    except Exception as e:
        _remove_quietly(temp_path)
        logger.error(f"Failed to download {dll_name}: {e}")
        return False


_cache_initialized = False


async def initialize_dll_cache_async(progress_callback=None):
    """
    Fully async DLL cache initialization

    Args:
        progress_callback: Optional async callback(current, total, message) for progress updates

    Thread-safe for free-threading (Python 3.14+).
    """
    global _cache_initialized

    # Quick check with lock
    with _cache_init_lock:
        if _cache_initialized:
            logger.debug("DLL cache already initialized, skipping")
            return

    logger.info("Initializing DLL cache (async)")
    ensure_cache_dir()

    async def report_progress(current, total, message):
        if progress_callback:
            if inspect.iscoroutinefunction(progress_callback):
                await progress_callback(current, total, message)
            else:
                progress_callback(current, total, message)

    await report_progress(0, 100, "Fetching DLL manifest...")

    # Fetch latest manifest
    # get_remote_manifest_async() revalidates against, and refreshes, the
    # cached manifest itself.
    manifest = await get_remote_manifest_async()
    if manifest:
        await report_progress(10, 100, "Checking for DLL updates...")

        # Check all DLLs for updates concurrently
        dll_names = list(manifest.keys())
        total_dlls = len(dll_names)

        # Each check_for_dll_update_async offloads its PE parse to a worker thread;
        # bound the in-flight async checks with the shared io_heavy limiter.
        check_results: list[bool | None] = [None] * total_dlls
        check_errors: list[Exception | None] = [None] * total_dlls

        async def bounded_check(index, name):
            async with io_heavy:
                try:
                    check_results[index] = await check_for_dll_update_async(name, manifest)
                except Exception as e:
                    check_errors[index] = e

        async with anyio.create_task_group() as tg:
            for i, name in enumerate(dll_names):
                tg.start_soon(bounded_check, i, name)

        # Report progress after all checks complete (mirrors prior gather semantics)
        dlls_to_update = []
        for i in range(total_dlls):
            if check_errors[i] is not None:
                logger.error(f"Error checking {dll_names[i]}: {check_errors[i]}")
            elif check_results[i]:
                dlls_to_update.append(dll_names[i])

            progress_pct = int(10 + ((i + 1) / total_dlls) * 30)
            await report_progress(progress_pct, 100, f"Checked {i + 1}/{total_dlls} DLLs")

        # Download updates concurrently
        if dlls_to_update:
            await report_progress(40, 100, f"Downloading {len(dlls_to_update)} DLL updates...")

            # Network I/O - use extreme concurrency to saturate bandwidth
            total_downloads = len(dlls_to_update)
            download_results: list[bool | None] = [None] * total_downloads
            download_errors: list[Exception | None] = [None] * total_downloads

            async def bounded_download(index, name):
                async with io_extreme:
                    try:
                        download_results[index] = await download_latest_dll_async(name, manifest)
                    except Exception as e:
                        download_errors[index] = e

            async with anyio.create_task_group() as tg:
                for i, name in enumerate(dlls_to_update):
                    tg.start_soon(bounded_download, i, name)

            for i in range(total_downloads):
                if download_errors[i] is not None:
                    logger.error(f"Error downloading {dlls_to_update[i]}: {download_errors[i]}")
                elif not download_results[i]:
                    logger.error(f"Failed to download {dlls_to_update[i]}")

                progress_pct = int(40 + ((i + 1) / total_downloads) * 60)
                await report_progress(progress_pct, 100, f"Downloaded {i + 1}/{total_downloads} DLLs")
        else:
            await report_progress(100, 100, "All DLLs up to date")
    else:
        logger.warning("Using cached manifest, updates may not be available")
        await report_progress(100, 100, "Using cached manifest")

    # Set initialized flag with lock for thread safety
    with _cache_init_lock:
        _cache_initialized = True
    # Resolving paths stats ~30 files and reading versions PE-parses them:
    # blocking work, so it runs on a worker. allow_download=False: every
    # manifest DLL that was missing was already attempted above, so a second,
    # blocking attempt per name would only stall startup when offline.
    def _resolve_paths_and_versions() -> None:
        initialize_dll_paths(allow_download=False)
        update_latest_dll_versions_from_cache()

    await anyio.to_thread.run_sync(_resolve_paths_and_versions, limiter=thread_io)

    await report_progress(100, 100, "DLL cache initialized")


