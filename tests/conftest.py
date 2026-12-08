"""Pytest fixtures and small archive/map builders for the migration tests."""

from __future__ import annotations

import io
import os
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path

# Keep the import-time module-level app (app.main.app) out of the repo tree.
os.environ.setdefault("MIGRATE_DATA_DIR", "/tmp/rootless-migration-pytest-data")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from app.maps import (  # noqa: E402
    NEW_GID,
    NEW_UID,
    OLD_GID,
    OLD_UID,
    MapSet,
    build_bridge,
    parse_map_text,
)

# Simple single-extent maps used by converter/API tests.
OLD_UID_MAP = "0 100000 65536\n"
NEW_UID_MAP = "0 200000 65536\n"
OLD_GID_MAP = "0 100000 65536\n"
NEW_GID_MAP = "0 300000 65536\n"

SIMPLE_MAPS_TEXT = {
    OLD_UID: OLD_UID_MAP,
    OLD_GID: OLD_GID_MAP,
    NEW_UID: NEW_UID_MAP,
    NEW_GID: NEW_GID_MAP,
}


def simple_map_set() -> MapSet:
    return MapSet(
        old_uid=parse_map_text(OLD_UID_MAP, OLD_UID),
        old_gid=parse_map_text(OLD_GID_MAP, OLD_GID),
        new_uid=parse_map_text(NEW_UID_MAP, NEW_UID),
        new_gid=parse_map_text(NEW_GID_MAP, NEW_GID),
    )


def simple_bridge(id_space: str = "old_outer"):
    return build_bridge(simple_map_set(), id_space)


@dataclass
class Entry:
    name: str
    kind: str = "file"  # file | dir | symlink
    uid: int = 100000
    gid: int = 100000
    mode: int = 0o644
    content: bytes = b""
    pax: dict[str, str] | None = None
    linkname: str = ""
    mtime: int = 1_700_000_000


def build_archive(path: str | Path, entries: list[Entry], *, compress: bool = True) -> Path:
    """Build a PAX (optionally gzip) archive from Entry specs."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "w:gz" if compress else "w"
    with tarfile.open(path, mode=mode, format=tarfile.PAX_FORMAT) as tf:
        for spec in entries:
            info = tarfile.TarInfo(name=spec.name)
            info.uid = spec.uid
            info.gid = spec.gid
            info.mode = spec.mode & 0o7777
            info.mtime = spec.mtime
            if spec.pax:
                info.pax_headers.update(spec.pax)
            if spec.kind == "dir":
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            elif spec.kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = spec.linkname or "target"
                tf.addfile(info)
            else:
                info.type = tarfile.REGTYPE
                info.size = len(spec.content)
                tf.addfile(info, io.BytesIO(spec.content))
    return path


def read_archive(path: str | Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(path, mode="r:gz") as tf:
        return {m.name: m for m in tf}


def gzip_bytes(path: str | Path) -> bytes:
    return Path(path).read_bytes()


@pytest.fixture
def app(tmp_path):
    application = create_app(tmp_path / "data")
    yield application


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def wait_for_job(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last["status"] in ("succeeded", "failed"):
            return last
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish: {last}")


def multipart_upload(archive_path: Path, maps: dict[str, str] = SIMPLE_MAPS_TEXT) -> dict:
    return {
        "archive": (
            "volume.tar.gz",
            archive_path.read_bytes(),
            "application/gzip",
        ),
        OLD_UID: ("old_uid.map", maps[OLD_UID].encode(), "text/plain"),
        OLD_GID: ("old_gid.map", maps[OLD_GID].encode(), "text/plain"),
        NEW_UID: ("new_uid.map", maps[NEW_UID].encode(), "text/plain"),
        NEW_GID: ("new_gid.map", maps[NEW_GID].encode(), "text/plain"),
    }
