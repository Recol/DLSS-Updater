"""Conditional (ETag) manifest/release fetches and resilient DLL downloads."""
import hashlib

import msgspec
import pytest

import dlss_updater.auto_updater as auto_updater
import dlss_updater.dll_repository as repo


class _Content:
    def __init__(self, chunks):
        self._chunks = chunks

    async def iter_chunked(self, n):
        for c in self._chunks:
            yield c


class _Response:
    def __init__(self, status=200, body=b"", headers=None, chunks=None):
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.content = _Content(chunks if chunks is not None else [body])

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    """Returns queued responses in order and records request headers."""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.requests = []

    def get(self, url, timeout=None, headers=None):
        self.requests.append((url, dict(headers or {})))
        return self._responses.pop(0)


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "LOCAL_DLL_CACHE_DIR", str(tmp_path))
    return tmp_path


def _use_session(monkeypatch, session):
    async def fake_get_session():
        return session

    monkeypatch.setattr(repo, "get_http_session", fake_get_session)


@pytest.mark.anyio
async def test_manifest_200_is_cached_with_its_etag(cache_dir, monkeypatch):
    manifest = {"nvngx_dlss.dll": {"version": "310.9.0.0"}}
    session = _Session(_Response(200, msgspec.json.encode(manifest), {"ETag": '"abc"'}))
    _use_session(monkeypatch, session)

    assert await repo.get_remote_manifest_async() == manifest
    assert session.requests[0][1].get("If-None-Match") is None  # nothing cached yet
    assert repo.get_cached_manifest() == manifest
    assert repo.read_validators(cache_dir / "manifest.meta.json").etag == '"abc"'


@pytest.mark.anyio
async def test_manifest_304_reuses_the_cached_body(cache_dir, monkeypatch):
    manifest = {"nvngx_dlss.dll": {"version": "310.9.0.0"}}
    repo.store_with_validators(
        cache_dir / "manifest.json", cache_dir / "manifest.meta.json",
        msgspec.json.encode(manifest), repo.HttpValidators(etag='"abc"', last_modified="Mon"),
    )
    session = _Session(_Response(304))
    _use_session(monkeypatch, session)

    assert await repo.get_remote_manifest_async() == manifest
    sent = session.requests[0][1]
    assert sent["If-None-Match"] == '"abc"'
    assert sent["If-Modified-Since"] == "Mon"


@pytest.mark.anyio
async def test_manifest_304_without_a_body_refetches(cache_dir, monkeypatch):
    # Validators exist but the body is gone: must not return None/stale.
    (cache_dir / "manifest.meta.json").write_bytes(b'{"etag":"\\"abc\\""}')
    (cache_dir / "manifest.json").write_bytes(b"not json")
    manifest = {"a.dll": {"version": "1"}}
    session = _Session(_Response(304), _Response(200, msgspec.json.encode(manifest)))
    _use_session(monkeypatch, session)

    assert await repo.get_remote_manifest_async() == manifest
    assert len(session.requests) == 2
    assert "If-None-Match" not in session.requests[1][1]


@pytest.mark.anyio
async def test_release_check_304_reuses_cached_payload(tmp_path, monkeypatch):
    body, meta = tmp_path / "rel.json", tmp_path / "rel.meta.json"
    monkeypatch.setattr(auto_updater, "_release_cache_paths", lambda: (body, meta))
    release = {"tag_name": "V9.9.9", "assets": []}

    session = _Session(_Response(200, msgspec.json.encode(release), {"ETag": 'W/"r1"'}), _Response(304))
    _use_session(monkeypatch, session)

    assert await auto_updater.fetch_latest_release() == release
    assert await auto_updater.fetch_latest_release() == release
    assert session.requests[1][1]["If-None-Match"] == 'W/"r1"'


@pytest.mark.anyio
async def test_download_retries_a_503_then_lands_atomically(cache_dir, monkeypatch):
    payload = b"MZ" + b"\0" * 5000
    chunks = [payload[:2000], payload[2000:]]
    session = _Session(
        _Response(503),
        _Response(200, headers={"content-length": str(len(payload))}, chunks=chunks),
    )
    _use_session(monkeypatch, session)
    monkeypatch.setattr(repo, "_RETRY_BASE_DELAY_S", 0.0)
    (cache_dir / "x.dll").write_bytes(b"old")

    manifest = {"x.dll": {"version": "1", "sha256": hashlib.sha256(payload).hexdigest()}}
    assert await repo.download_latest_dll_async("x.dll", manifest) is True
    assert (cache_dir / "x.dll").read_bytes() == payload
    assert not (cache_dir / "x.dll.tmp").exists()


@pytest.mark.anyio
async def test_hash_mismatch_keeps_the_old_cached_dll(cache_dir, monkeypatch):
    payload = b"tampered"
    session = _Session(_Response(200, headers={"content-length": str(len(payload))}, chunks=[payload]))
    _use_session(monkeypatch, session)
    (cache_dir / "x.dll").write_bytes(b"old")

    manifest = {"x.dll": {"version": "1", "sha256": "0" * 64}}
    assert await repo.download_latest_dll_async("x.dll", manifest) is False
    assert (cache_dir / "x.dll").read_bytes() == b"old"
    assert not (cache_dir / "x.dll.tmp").exists()


@pytest.mark.anyio
async def test_truncated_body_is_never_cached(cache_dir, monkeypatch):
    short = _Response(200, headers={"content-length": "100"}, chunks=[b"x" * 10])
    session = _Session(short, short, short)
    _use_session(monkeypatch, session)
    monkeypatch.setattr(repo, "_RETRY_BASE_DELAY_S", 0.0)

    assert await repo.download_latest_dll_async("x.dll", {"x.dll": {"version": "1"}}) is False
    assert not (cache_dir / "x.dll").exists()
    assert len(session.requests) == repo._DOWNLOAD_ATTEMPTS
