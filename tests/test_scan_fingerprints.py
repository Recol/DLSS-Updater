"""A rescan reuses the stored DLL version when the file's (mtime, size)
fingerprint is unchanged, and only PE-parses new/changed DLLs."""

import os

import anyio
import pytest

import dlss_updater.scanner as scanner
import dlss_updater.updater as updater
from dlss_updater.database import db_manager


@pytest.fixture
def dlls(tmp_path):
    paths = {}
    for name in ("unchanged", "resized", "no_version", "new"):
        p = tmp_path / name / "nvngx_dlss.dll"
        p.parent.mkdir()
        p.write_bytes(b"MZ" + name.encode())
        paths[name] = str(p)
    return paths


def test_unchanged_dlls_skip_the_pe_parse(dlls, monkeypatch):
    def fp(path, version, size_delta=0):
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size + size_delta, version)

    stored = {
        dlls["unchanged"]: fp(dlls["unchanged"], "310.2.1.0"),
        dlls["resized"]: fp(dlls["resized"], "310.1.0.0", size_delta=1),
        dlls["no_version"]: fp(dlls["no_version"], None),
    }
    requested = []

    def fake_fingerprints(paths):
        requested.append(list(paths))
        return {p: stored[p] for p in paths if p in stored}

    monkeypatch.setattr(db_manager, "get_dll_fingerprints_sync", fake_fingerprints, raising=False)
    parsed = []

    def fake_version(path):
        parsed.append(path)
        return "999.0.0.0"

    monkeypatch.setattr(updater, "get_dll_version", fake_version)

    specs = [("game", path, i) for i, path in enumerate(dlls.values())]
    records, with_versions, reused = anyio.run(scanner._extract_dll_records, specs)

    assert len(requested) == 1, "fingerprints are fetched in ONE batch"
    assert sorted(parsed) == sorted([dlls["resized"], dlls["no_version"], dlls["new"]])
    assert reused == 1 and with_versions == 4

    by_path = {r["dll_path"]: r for r in records}
    assert by_path[dlls["unchanged"]]["current_version"] == "310.2.1.0"
    assert by_path[dlls["resized"]]["current_version"] == "999.0.0.0"
    for path, record in by_path.items():
        st = os.stat(path)
        assert record["file_mtime_ns"] == st.st_mtime_ns
        assert record["file_size"] == st.st_size
        assert record["dll_filename"] == "nvngx_dlss.dll"


def test_fingerprint_lookup_failure_falls_back_to_parsing(dlls, monkeypatch):
    def broken(paths):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(db_manager, "get_dll_fingerprints_sync", broken, raising=False)
    parsed = []
    monkeypatch.setattr(updater, "get_dll_version", lambda p: parsed.append(p) or "1.0")

    specs = [("game", path, i) for i, path in enumerate(dlls.values())]
    records, _, reused = anyio.run(scanner._extract_dll_records, specs)

    assert reused == 0 and len(parsed) == len(dlls) == len(records)
