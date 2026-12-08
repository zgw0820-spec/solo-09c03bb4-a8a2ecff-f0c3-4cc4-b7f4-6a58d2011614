"""End-to-end API tests: upload job, downloads, rejection and atomic swap."""

from __future__ import annotations

import hashlib
import tarfile

import pytest

from app.samples import SAMPLE_MAPS
from app.maps import NEW_GID, NEW_UID, OLD_GID, OLD_UID
from tests.conftest import (
    Entry,
    build_archive,
    multipart_upload,
    wait_for_job,
)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _download_tar_map(client, url: str) -> dict:
    resp = client.get(url)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/gzip"
    path = None
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as fh:
        fh.write(resp.content)
        path = Path(fh.name)
    try:
        with tarfile.open(path, mode="r:gz") as tf:
            return {m.name: m for m in tf}
    finally:
        path.unlink()


def test_index_and_health(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Rootless" in resp.text and "uid_map" in resp.text

    health = client.get("/api/health").json()
    assert health["ok"] is True
    assert health["version"]


def test_upload_success_full_flow_and_downloads(client, tmp_path):
    archive = build_archive(tmp_path / "vol.tar.gz", [
        Entry("data", kind="dir", uid=100000, gid=100000, mode=0o755),
        Entry("data/app.conf", uid=100000, gid=100002, mode=0o640,
              content=b"config=1\n",
              pax={"SCHILY.acl.access":
                   "user::rw-\nuser:100001:r--\ngroup::r--\n"
                   "group:100002:r-x\nmask::r-x\nother::---\n"}),
    ])

    resp = client.post("/api/jobs", files=multipart_upload(archive))
    assert resp.status_code == 200, resp.text
    job_id = resp.json()["job_id"]

    job = wait_for_job(client, job_id)
    assert job["status"] == "succeeded", job
    assert job["result"]["download_url"] == f"/download/jobs/{job_id}"

    # Latest and per-job downloads both work and carry remapped identities.
    latest = client.get("/download/latest")
    assert latest.status_code == 200
    assert latest.headers["content-disposition"].startswith("attachment")
    assert 'filename="rootless-volume-migrated.tar.gz"' in latest.headers["content-disposition"]

    job_pkg = client.get(f"/download/jobs/{job_id}")
    assert job_pkg.status_code == 200
    assert job_pkg.content == latest.content  # hardlinked publish
    assert ".remapped.tar.gz" in job_pkg.headers["content-disposition"]

    members = _download_tar_map(client, "/download/latest")
    assert members["data"].uid == 200000
    app = members["data/app.conf"]
    assert app.uid == 200000
    assert app.gid == 300002
    assert "user:200001:r--" in app.pax_headers["SCHILY.acl.access"]
    assert "group:300002:r-x" in app.pax_headers["SCHILY.acl.access"]

    overview = client.get("/api/packages").json()
    assert overview["latest_job_id"] == job_id
    assert len(overview["packages"]) == 1
    assert overview["packages"][0]["job_id"] == job_id

    jobs = client.get("/api/jobs").json()["jobs"]
    assert any(j["job_id"] == job_id for j in jobs)


def test_rejection_reports_path_and_number_and_previous_package_kept(client, tmp_path):
    # 1) First a good package is published.
    good1 = build_archive(tmp_path / "good1.tar.gz", [
        Entry("data", kind="dir"),
        Entry("data/ok.txt", uid=100000, gid=100000, content=b"good-one\n"),
    ])
    r1 = client.post("/api/jobs", files=multipart_upload(good1))
    j1 = wait_for_job(client, r1.json()["job_id"])
    assert j1["status"] == "succeeded", j1
    good1_bytes = client.get("/download/latest").content
    good1_hash = _hash(good1_bytes)

    # 2) A bad archive with an unmappable owner is rejected.
    bad = build_archive(tmp_path / "bad.tar.gz", [
        Entry("data", kind="dir"),
        Entry("data/should-not-exist.txt", uid=999999, gid=100000, content=b"x"),
    ])
    rb = client.post("/api/jobs", files=multipart_upload(bad))
    assert rb.status_code == 200
    jb = wait_for_job(client, rb.json()["job_id"])
    assert jb["status"] == "failed"
    err = jb["error"]
    assert err["code"] == "unmapped_identity"
    detail = err["details"][0]
    assert detail["path"] == "data/should-not-exist.txt"
    assert detail["identity"] == 999999
    assert detail["field"] == "uid"

    # The previous package is still served byte-for-byte.
    latest_after_bad = client.get("/download/latest")
    assert latest_after_bad.status_code == 200
    assert _hash(latest_after_bad.content) == good1_hash
    # The first job's immutable package is still downloadable.
    pkg1 = client.get(f"/download/jobs/{j1['job_id']}")
    assert pkg1.status_code == 200
    assert _hash(pkg1.content) == good1_hash

    # 3) A second good package replaces latest atomically; old one remains.
    good2 = build_archive(tmp_path / "good2.tar.gz", [
        Entry("data", kind="dir"),
        Entry("data/ok2.txt", uid=100000, gid=100000, content=b"good-two-different\n"),
    ])
    r2 = client.post("/api/jobs", files=multipart_upload(good2))
    j2 = wait_for_job(client, r2.json()["job_id"])
    assert j2["status"] == "succeeded", j2
    good2_bytes = client.get("/download/latest").content
    assert _hash(good2_bytes) != good1_hash
    assert _hash(client.get(f"/download/jobs/{j2['job_id']}").content) == _hash(good2_bytes)
    assert _hash(client.get(f"/download/jobs/{j1['job_id']}").content) == good1_hash

    overview = client.get("/api/packages").json()
    assert overview["latest_job_id"] == j2["job_id"]
    assert {p["job_id"] for p in overview["packages"]} == {j1["job_id"], j2["job_id"]}

    # 4) Another rejection must not roll latest back or alter it.
    rb2 = client.post("/api/jobs", files=multipart_upload(bad))
    jb2 = wait_for_job(client, rb2.json()["job_id"])
    assert jb2["status"] == "failed"
    assert _hash(client.get("/download/latest").content) == _hash(good2_bytes)


def test_sample_success_job_matches_documented_bridging(client):
    resp = client.post("/api/samples?kind=success")
    assert resp.status_code == 200, resp.text
    job = wait_for_job(client, resp.json()["job_id"], timeout=30)
    assert job["status"] == "succeeded", job.get("error")

    members = _download_tar_map(client, "/download/latest")
    assert "data/app.conf" in members
    app = members["data/app.conf"]
    # Multi-extent sample maps: 101000 -> inner 1001 -> new uid 201000.
    assert app.uid == 201000
    assert app.gid == 300000
    acl = app.pax_headers["SCHILY.acl.access"]
    assert "user:200001:r--" in acl
    assert "group:300002:r-x" in acl

    run = members["data/run"]
    assert "user:200003:rwx" in run.pax_headers["SCHILY.acl.default"]
    assert "group:300004:r-x" in run.pax_headers["SCHILY.acl.default"]

    readme = members["data/README.txt"]
    assert readme.uid == 2000 and readme.gid == 3000

    # Long PAX path survived.
    long_matches = [n for n in members if n.startswith("data/this-is-a-very-long")]
    assert long_matches and members[long_matches[0]].uid == 200000

    # Big blob content is intact.
    blob = members["data/blob.bin"]
    assert blob.size == 2_000_000


def test_sample_reject_job_points_at_acl_number(client):
    resp = client.post("/api/samples?kind=reject")
    job = wait_for_job(client, resp.json()["job_id"])
    assert job["status"] == "failed"
    d = job["error"]["details"][0]
    assert d["identity"] == 999999
    assert d["path"] == "data/acl-bad.conf"
    assert d["field"] == "SCHILY.acl.access"


def test_sample_kind_validation(client):
    resp = client.post("/api/samples?kind=bogus")
    assert resp.status_code == 422


def test_bad_map_upload_returns_400(client, tmp_path):
    archive = build_archive(tmp_path / "a.tar.gz", [Entry("a", content=b"x")])
    maps = dict(SAMPLE_MAPS)
    bad_maps = dict(maps)
    bad_maps[OLD_UID] = "this is not a map\n"
    resp = client.post("/api/jobs", files=multipart_upload(archive, bad_maps))
    assert resp.status_code == 400
    assert resp.json()["code"] == "map_parse_error"


def test_non_gzip_archive_returns_400(client, tmp_path):
    plain = tmp_path / "plain.tar"
    with tarfile.open(plain, mode="w") as tf:
        info = tarfile.TarInfo("a")
        info.size = 1
        tf.addfile(info, __import__("io").BytesIO(b"x"))
    maps = {k: "0 100000 65536\n" for k in (OLD_UID, OLD_GID, NEW_UID, NEW_GID)}
    files = multipart_upload(plain, maps)
    files["archive"] = ("plain.tar", plain.read_bytes(), "application/x-tar")
    resp = client.post("/api/jobs", files=files)
    assert resp.status_code == 400
    assert resp.json()["code"] == "migration_error"


def test_download_unknown_job_404(client):
    resp = client.get("/download/jobs/" + "0" * 32)
    assert resp.status_code == 404
    assert resp.json()["code"] == "job_not_found"


def test_inner_id_space_form_field_uses_new_map_only(client, tmp_path):
    # Archive ids are container-inner (0/1/2); maps are the simple fixtures.
    archive = build_archive(tmp_path / "inner.tar.gz", [
        Entry("data", kind="dir", uid=0, gid=0, mode=0o755),
        Entry("data/app", uid=0, gid=0, mode=0o640, content=b"x",
              pax={"SCHILY.acl.access":
                   "user::rwx\nuser:1:r--\ngroup::r-x\ngroup:2:r-x\n"
                   "mask::rwx\nother::---\n"}),
    ])
    resp = client.post(
        "/api/jobs",
        files=multipart_upload(archive),
        data={"id_space": "inner"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["id_space"] == "inner"
    job = wait_for_job(client, resp.json()["job_id"])
    assert job["status"] == "succeeded", job.get("error")

    members = _download_tar_map(client, "/download/latest")
    assert members["data"].uid == 200000 and members["data"].gid == 300000
    acl = members["data/app"].pax_headers["SCHILY.acl.access"]
    assert "user:200001:r--" in acl
    assert "group:300002:r-x" in acl


def test_bad_id_space_value_returns_400(client, tmp_path):
    archive = build_archive(tmp_path / "a.tar.gz", [Entry("a", content=b"x")])
    resp = client.post(
        "/api/jobs",
        files=multipart_upload(archive),
        data={"id_space": "mars"},
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "map_parse_error"



def test_download_latest_before_any_package_404(client):
    # Fresh app fixture per test -> empty package store.
    resp = client.get("/download/latest")
    assert resp.status_code == 404


def test_map_format_endpoint_lists_sample_maps(client):
    data = client.get("/api/map-format").json()
    assert data["example"] == "0 100000 65536"
    assert set(data["labels"]) == {OLD_UID, OLD_GID, NEW_UID, NEW_GID}
    assert OLD_UID in data["sample_maps"]
