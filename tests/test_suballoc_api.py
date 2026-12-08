"""HTTP API tests for the automatic sub-UID/GID allocation mode."""

from __future__ import annotations

import io
import tarfile

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.maps import OLD_GID, OLD_UID
from app.samples import build_success_sample
from app.suballoc import POOL_GID, POOL_UID, SubPoolConfig
from tests.conftest import Entry, build_archive, wait_for_job


def _auto_files(archive_path, *, old_uid_text=None, old_gid_text=None):
    from app.samples import SAMPLE_MAPS

    return {
        "archive": (
            archive_path.name,
            archive_path.read_bytes(),
            "application/gzip",
        ),
        OLD_UID: (
            "old_uid.map",
            (old_uid_text or SAMPLE_MAPS[OLD_UID]).encode(),
            "text/plain",
        ),
        OLD_GID: (
            "old_gid.map",
            (old_gid_text or SAMPLE_MAPS[OLD_GID]).encode(),
            "text/plain",
        ),
    }


def _auto_data(
    *,
    account: str = "miguser",
    uid: str = "1000",
    gid: str = "1000",
    count: str = "65536",
    mode: str = "auto",
    id_space: str = "old_outer",
) -> dict[str, str]:
    return {
        "new_map_mode": mode,
        "target_account": account,
        "target_uid": uid,
        "target_gid": gid,
        "sub_id_count": count,
        "id_space": id_space,
    }


def _download_tar_members(client: TestClient, url: str) -> dict[str, tarfile.TarInfo]:
    resp = client.get(url)
    assert resp.status_code == 200, resp.text
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tf:
        return {m.name: m for m in tf}


def test_auto_allocation_success_produces_lines_and_correct_ids(client, tmp_path):
    bundle = build_success_sample(tmp_path / "sample")
    resp = client.post("/api/jobs", files=_auto_files(bundle.archive_path), data=_auto_data())
    assert resp.status_code == 200, resp.text
    created = resp.json()
    assert created["new_map_mode"] == "auto"
    assert created["allocation"]["subuid_line"] == "miguser:100000:65536"
    assert created["allocation"]["subgid_line"] == "miguser:200000:65536"

    job = wait_for_job(client, created["job_id"], timeout=30)
    assert job["status"] == "succeeded", job.get("error")
    alloc = job["result"]["allocation"]
    assert alloc["account"] == "miguser"
    assert alloc["status"] == "active"
    assert alloc["subuid_line"] == "miguser:100000:65536"
    assert alloc["subgid_line"] == "miguser:200000:65536"
    assert job["result"]["subuid_download_url"] == f"/download/jobs/{job['job_id']}/subuid"

    # The converted package carries ids in the auto-allocated new outer space,
    # pivoted through the container inner identity.
    members = _download_tar_members(client, job["result"]["download_url"])
    assert members["data/README.txt"].uid == 1000
    assert members["data/README.txt"].gid == 1000
    assert members["data"].uid == 100000
    assert members["data"].gid == 200000
    app_conf = members["data/app.conf"]
    assert app_conf.uid == 101000
    assert app_conf.gid == 200000
    acl = app_conf.pax_headers["SCHILY.acl.access"]
    assert "user:100001:r--" in acl
    assert "group:200002:r-x" in acl
    run = members["data/run"]
    assert "user:100003:rwx" in run.pax_headers["SCHILY.acl.default"]
    assert "group:200004:r-x" in run.pax_headers["SCHILY.acl.default"]

    # /etc/subuid and /etc/subgid line downloads, only available after success.
    su = client.get(f"/download/jobs/{job['job_id']}/subuid")
    sg = client.get(f"/download/jobs/{job['job_id']}/subgid")
    assert su.status_code == 200
    assert su.text == "miguser:100000:65536\n"
    assert su.headers["content-type"].startswith("text/plain")
    assert 'filename="subuid"' in su.headers["content-disposition"]
    assert sg.text == "miguser:200000:65536\n"
    assert 'filename="subgid"' in sg.headers["content-disposition"]

    # The effective allocation is queryable through the ledger API.
    overview = client.get("/api/allocations").json()
    accounts = {a["account"]: a for a in overview["allocations"]}
    assert "miguser" in accounts
    assert accounts["miguser"]["status"] == "active"
    pools = {p["kind"]: p for p in overview["pools"]}
    assert pools[POOL_UID]["start"] == 100000
    assert pools[POOL_UID]["used_ids"] == 65536
    assert pools[POOL_GID]["start"] == 200000
    assert pools[POOL_GID]["used_ids"] == 65536


def test_same_account_remeigration_reuses_and_changed_params_conflict(client, tmp_path):
    archive = build_archive(tmp_path / "vol.tar.gz", [
        Entry("data", kind="dir", uid=100000, gid=100000, mode=0o755),
        Entry("data/ok.txt", uid=100000, gid=100000, content=b"again\n"),
    ])
    old_uid = "0 100000 65536\n"
    old_gid = "0 100000 65536\n"
    files = _auto_files(archive, old_uid_text=old_uid, old_gid_text=old_gid)

    r1 = client.post("/api/jobs", files=files, data=_auto_data(count="2000"))
    j1 = wait_for_job(client, r1.json()["job_id"])
    assert j1["status"] == "succeeded", j1.get("error")
    assert j1["result"]["allocation"]["reused"] is False

    # Second migration for the same account with identical parameters reuses.
    r2 = client.post("/api/jobs", files=files, data=_auto_data(count="2000"))
    j2 = wait_for_job(client, r2.json()["job_id"])
    assert j2["status"] == "succeeded", j2.get("error")
    alloc2 = j2["result"]["allocation"]
    assert alloc2["reused"] is True
    assert alloc2["uid_segment"]["start"] == 100000
    assert alloc2["gid_segment"]["start"] == 200000
    assert alloc2["reuse_count"] == 1

    overview = client.get("/api/allocations").json()
    assert [a["account"] for a in overview["allocations"]] == ["miguser"]

    # Changed host UID -> structured 409 conflict naming the field.
    r3 = client.post("/api/jobs", files=files, data=_auto_data(uid="1001", count="2000"))
    assert r3.status_code == 409, r3.text
    body = r3.json()
    assert body["code"] == "allocation_conflict"
    mismatch = body["details"][0]["mismatches"]["host_uid"]
    assert mismatch == {"existing": 1000, "requested": 1001}

    # Changed count -> conflict as well; the ledger still holds the original.
    r4 = client.post("/api/jobs", files=files, data=_auto_data(count="4000"))
    assert r4.status_code == 409
    assert r4.json()["code"] == "allocation_conflict"
    rec = client.get("/api/allocations").json()["allocations"][0]
    assert rec["sub_count"] == 2000
    assert rec["subuid_line"] == "miguser:100000:2000"


def test_failed_conversion_releases_provisional_segments_and_reapply_succeeds(client, tmp_path):
    # Archive with an identity outside the (sample) old map -> conversion fails.
    bad = build_archive(tmp_path / "bad.tar.gz", [
        Entry("data", kind="dir", uid=100000, gid=100000),
        Entry("data/bad.txt", uid=999999, gid=100000, content=b"x"),
    ])
    r1 = client.post(
        "/api/jobs",
        files=_auto_files(bad),
        data=_auto_data(account="release-me", count="2000"),
    )
    assert r1.status_code == 200, r1.text
    preview = r1.json()["allocation"]
    assert preview["uid_segment"]["start"] == 100000
    assert preview["gid_segment"]["start"] == 200000
    j1 = wait_for_job(client, r1.json()["job_id"])
    assert j1["status"] == "failed"
    assert j1["error"]["code"] == "unmapped_identity"
    assert j1["allocation_event"] == "released"
    assert j1["allocation"]["status"] == "released"

    # The provisional assignment is gone from the effective ledger.
    overview = client.get("/api/allocations").json()
    assert overview["allocations"] == []
    uid_pool = next(p for p in overview["pools"] if p["kind"] == POOL_UID)
    assert uid_pool["used_ids"] == 0

    # Re-apply with a good archive and the same account/parameters: the same
    # first-fit segments are handed out and the job succeeds.
    good = build_archive(tmp_path / "good.tar.gz", [
        Entry("data", kind="dir", uid=100000, gid=100000),
        Entry("data/ok.txt", uid=100000, gid=100000, content=b"ok\n"),
    ])
    r2 = client.post(
        "/api/jobs",
        files=_auto_files(good, old_uid_text="0 100000 65536\n", old_gid_text="0 100000 65536\n"),
        data=_auto_data(account="release-me", count="2000"),
    )
    assert r2.status_code == 200, r2.text
    j2 = wait_for_job(client, r2.json()["job_id"])
    assert j2["status"] == "succeeded", j2.get("error")
    alloc = j2["result"]["allocation"]
    assert alloc["subuid_line"] == "release-me:100000:2000"
    assert alloc["subgid_line"] == "release-me:200000:2000"


def test_pool_exhaustion_identifies_uid_then_gid_pool(tmp_path):
    # UID pool far too small for the request.
    app = create_app(tmp_path / "data-uid", subpools={
        POOL_UID: SubPoolConfig(POOL_UID, 100000, 100),
        POOL_GID: SubPoolConfig(POOL_GID, 200000, 1_000_000),
    })
    archive = build_archive(tmp_path / "a.tar.gz", [Entry("a", content=b"x")])
    with TestClient(app) as c:
        r = c.post("/api/jobs", files=_auto_files(archive), data=_auto_data(count="200"))
        assert r.status_code == 409
        body = r.json()
        assert body["code"] == "subpool_exhausted"
        assert body["details"][0]["pool"] == POOL_UID
        assert "子 UID 池" in body["message"]
        assert c.get("/api/allocations").json()["allocations"] == []

    # UID pool fits; the GID pool cannot satisfy it -> gid named.
    app2 = create_app(tmp_path / "data-gid", subpools={
        POOL_UID: SubPoolConfig(POOL_UID, 100000, 1_000_000),
        POOL_GID: SubPoolConfig(POOL_GID, 200000, 100),
    })
    with TestClient(app2) as c2:
        r = c2.post("/api/jobs", files=_auto_files(archive), data=_auto_data(count="200"))
        assert r.status_code == 409
        body = r.json()
        assert body["code"] == "subpool_exhausted"
        assert body["details"][0]["pool"] == POOL_GID
        assert "子 GID 池" in body["message"]
        # UID segment was chosen in memory but never persisted.
        assert c2.get("/api/allocations").json()["allocations"] == []


def test_auto_mode_validates_form_fields(client, tmp_path):
    archive = build_archive(tmp_path / "a.tar.gz", [Entry("a", content=b"x")])
    files = _auto_files(archive)

    r = client.post("/api/jobs", files=files, data=_auto_data(account="bad name"))
    assert r.status_code == 400
    assert r.json()["code"] == "allocation_request_invalid"

    r = client.post("/api/jobs", files=files, data=_auto_data(uid="not-a-number"))
    assert r.status_code == 400
    assert r.json()["code"] == "allocation_request_invalid"

    r = client.post("/api/jobs", files=files, data=_auto_data(count="0"))
    assert r.status_code == 400
    assert r.json()["code"] == "allocation_request_invalid"

    r = client.post("/api/jobs", files=files, data={"new_map_mode": "telepathy"})
    assert r.status_code == 400
    assert r.json()["code"] == "migration_error"


def test_auto_mode_requires_old_maps(client, tmp_path):
    archive = build_archive(tmp_path / "a.tar.gz", [Entry("a", content=b"x")])
    # Only the archive, no map files at all.
    resp = client.post(
        "/api/jobs",
        files={"archive": ("a.tar.gz", archive.read_bytes(), "application/gzip")},
        data=_auto_data(),
    )
    assert resp.status_code == 400
    assert resp.json()["details"][0]["field"] == OLD_UID


def test_manual_mode_still_requires_all_four_maps(client, tmp_path):
    archive = build_archive(tmp_path / "a.tar.gz", [Entry("a", content=b"x")])
    resp = client.post(
        "/api/jobs",
        files={
            "archive": ("a.tar.gz", archive.read_bytes(), "application/gzip"),
            OLD_UID: ("old_uid.map", b"0 100000 65536\n", "text/plain"),
            OLD_GID: ("old_gid.map", b"0 100000 65536\n", "text/plain"),
            # missing new maps
        },
        data={"new_map_mode": "upload", "id_space": "old_outer"},
    )
    assert resp.status_code == 400
    assert resp.json()["details"][0]["field"] == "new_uid_map"


def test_effective_allocation_visible_after_restart(tmp_path):
    pools = {
        POOL_UID: SubPoolConfig(POOL_UID, 100000, 1_000_000),
        POOL_GID: SubPoolConfig(POOL_GID, 200000, 1_000_000),
    }
    data_dir = tmp_path / "data"
    app1 = create_app(data_dir, subpools=pools)
    archive = build_archive(tmp_path / "vol.tar.gz", [
        Entry("data", kind="dir", uid=100000, gid=100000),
        Entry("data/f", uid=100000, gid=100000, content=b"persist\n"),
    ])
    with TestClient(app1) as c1:
        r = c1.post(
            "/api/jobs",
            files=_auto_files(archive, old_uid_text="0 100000 65536\n",
                              old_gid_text="0 100000 65536\n"),
            data=_auto_data(account="persist-acct", count="8192"),
        )
        job = wait_for_job(c1, r.json()["job_id"])
        assert job["status"] == "succeeded", job.get("error")
        job_id = job["job_id"]
        line_resp = c1.get(f"/download/jobs/{job_id}/subuid")
        assert line_resp.text == "persist-acct:100000:8192\n"

    # Reopen the same data directory in a brand-new app/process-like state.
    app2 = create_app(data_dir, subpools=pools)
    with TestClient(app2) as c2:
        overview = c2.get("/api/allocations").json()
        assert len(overview["allocations"]) == 1
        rec = overview["allocations"][0]
        assert rec["account"] == "persist-acct"
        assert rec["status"] == "active"
        assert rec["subuid_line"] == "persist-acct:100000:8192"
        assert rec["subgid_line"] == "persist-acct:200000:8192"
        # Config-line download and package history survive too.
        su = c2.get(f"/download/jobs/{job_id}/subuid")
        assert su.status_code == 200 and su.text == "persist-acct:100000:8192\n"
        pkg = c2.get(f"/download/jobs/{job_id}")
        assert pkg.status_code == 200 and pkg.content[:2] == b"\x1f\x8b"
        jobs = c2.get("/api/jobs").json()["jobs"]
        assert any(j["job_id"] == job_id and j["status"] == "succeeded" for j in jobs)


def test_auto_mode_with_inner_id_space_uses_generated_map_only(client, tmp_path):
    # Archive already stores container-inner ids (0/1/2); old maps are still
    # uploaded/parsed but must not participate in the translation.
    archive = build_archive(tmp_path / "inner-auto.tar.gz", [
        Entry("data", kind="dir", uid=0, gid=0, mode=0o755),
        Entry("data/app", uid=0, gid=0, mode=0o640, content=b"x",
              pax={"SCHILY.acl.access":
                   "user::rwx\nuser:1:r--\ngroup::r-x\ngroup:1:r-x\n"
                   "mask::rwx\nother::---\n"}),
    ])
    old = "0 100000 65536\n"
    resp = client.post(
        "/api/jobs",
        files=_auto_files(archive, old_uid_text=old, old_gid_text=old),
        data=_auto_data(account="inner-acct", uid="1000", gid="1000",
                         count="100", id_space="inner"),
    )
    assert resp.status_code == 200, resp.text
    job = wait_for_job(client, resp.json()["job_id"])
    assert job["status"] == "succeeded", job.get("error")
    members = _download_tar_members(client, job["result"]["download_url"])
    # inner 0 -> account host uid/gid 1000; inner 1 -> segment starts
    # (uid 100000 / gid 200000); ACL id 1 follows the same extents.
    assert members["data"].uid == 1000 and members["data"].gid == 1000
    app = members["data/app"]
    assert app.uid == 1000 and app.gid == 1000
    acl = app.pax_headers["SCHILY.acl.access"]
    assert "user:100000:r--" in acl
    assert "group:200000:r-x" in acl
    assert job["result"]["allocation"]["subuid_line"] == "inner-acct:100000:100"
    assert job["result"]["allocation"]["subgid_line"] == "inner-acct:200000:100"


def test_subid_download_404_for_plain_manual_job(client, tmp_path):
    # A normal manual-mode job has no allocation payload -> config endpoints 404.
    archive = build_archive(tmp_path / "a.tar.gz", [Entry("a", content=b"x")])
    from tests.conftest import multipart_upload

    r = client.post("/api/jobs", files=multipart_upload(archive))
    job = wait_for_job(client, r.json()["job_id"])
    assert job["status"] == "succeeded", job.get("error")
    resp = client.get(f"/download/jobs/{job['job_id']}/subuid")
    assert resp.status_code == 404
    assert resp.json()["code"] == "job_not_found"
