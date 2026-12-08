#!/usr/bin/env python3
"""End-to-end smoke test for a running migration server.

Uses only the Python standard library (urllib + tarfile), so it can run
against ``docker compose up`` or a local ``uvicorn`` without installing the
test dependencies.

Checks:
  1. the HTML page and health endpoint;
  2. the built-in success sample finishes and its download has mapped ids/ACLs;
  3. the reject sample fails with path + number 999999;
  4. ``/download/latest`` is byte-identical before and after the rejection
     (atomic swap + previous package retention);
  5. optionally upload a real GNU-tar fixture (``--real-archive`` plus the
     four ``--real-map-*`` files) and verify the converted download.

Example:
    python3 scripts/smoke_e2e.py --base http://127.0.0.1:8080 \\
        --real-archive /tmp/acl-lab/out/sample-real.tar.gz \\
        --real-map-old-uid /tmp/acl-lab/maps/old_uid.map ...
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import tarfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


def http_request(base: str, method: str, path: str, body: bytes | None = None,
                 headers: dict[str, str] | None = None, timeout: int = 60):
    req = urllib.request.Request(base + path, method=method, data=body,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def poll_job(base: str, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, _headers, body = http_request(base, "GET", f"/api/jobs/{job_id}")
        if status != 200:
            raise RuntimeError(f"job query {job_id} -> HTTP {status}: {body[:300]!r}")
        job = json.loads(body.decode("utf-8"))
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.5)
    raise TimeoutError(f"job {job_id} did not finish in {timeout}s")


def create_sample(base: str, kind: str) -> dict:
    status, _h, body = http_request(base, "POST", f"/api/samples?kind={kind}", b"",
                                    {"Content-Length": "0"})
    if status != 200:
        raise RuntimeError(f"create sample {kind} -> {status}: {body[:300]!r}")
    return json.loads(body.decode("utf-8"))


def build_multipart(fields: dict[str, bytes], files: dict[str, tuple[str, bytes, str]]):
    boundary = "----smoke" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        if isinstance(value, str):
            value = value.encode("utf-8")
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(value)
        chunks.append(b"\r\n")
    for name, (filename, content, ctype) in files.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
        )
        chunks.append(f"Content-Type: {ctype}\r\n\r\n".encode())
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def tar_members(data: bytes) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        return {m.name: m for m in tf}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8080")
    ap.add_argument("--real-archive", default=None)
    ap.add_argument("--real-map-old-uid", default=None)
    ap.add_argument("--real-map-old-gid", default=None)
    ap.add_argument("--real-map-new-uid", default=None)
    ap.add_argument("--real-map-new-gid", default=None)
    args = ap.parse_args()

    base = args.base.rstrip("/")

    status, _h, body = http_request(base, "GET", "/api/health")
    health = json.loads(body.decode()) if status == 200 else {}
    check("health endpoint", status == 200 and health.get("ok") is True, str(health))

    status, _h, page = http_request(base, "GET", "/")
    page_text = page.decode("utf-8", "replace")
    check("index page served", status == 200 and "Rootless" in page_text
          and "uid_map" in page_text and "sample-success-btn" in page_text)

    # ---- success sample
    created = create_sample(base, "success")
    job_ok = poll_job(base, created["job_id"], timeout=60)
    check("success sample job succeeds", job_ok["status"] == "succeeded",
          json.dumps(job_ok.get("error"), ensure_ascii=False)[:300])
    if job_ok["status"] != "succeeded":
        return _summary()

    status, _h, latest_before = http_request(base, "GET", "/download/latest")
    check("latest download is gzip", status == 200 and latest_before[:2] == b"\x1f\x8b",
          f"{len(latest_before)} bytes")
    latest_hash_before = sha256(latest_before)

    members = tar_members(latest_before)
    app_conf = members.get("data/app.conf")
    check("sample owner remapped 101000 -> 201000",
          app_conf is not None and app_conf.uid == 201000,
          f"uid={app_conf.uid if app_conf else None}")
    check("sample group remapped 100000 -> 300000",
          app_conf is not None and app_conf.gid == 300000,
          f"gid={app_conf.gid if app_conf else None}")
    acl = (app_conf.pax_headers.get("SCHILY.acl.access") if app_conf else "") or ""
    check("sample access ACL user 100001 -> 200001", "user:200001:r--" in acl, acl.replace("\n", " | "))
    check("sample access ACL group 100002 -> 300002", "group:300002:r-x" in acl)
    run_dir = members.get("data/run")
    default_acl = (run_dir.pax_headers.get("SCHILY.acl.default") if run_dir else "") or ""
    check("sample default ACL 100003/100004 -> 200003/300004",
          "user:200003:rwx" in default_acl and "group:300004:r-x" in default_acl)
    blob = members.get("data/blob.bin")
    check("sample 2MiB blob metadata", blob is not None and blob.size == 2_000_000)
    long_names = [n for n in members if n.startswith("data/this-is-a-very-long")]
    check("long PAX path preserved", bool(long_names))

    job_pkg_url = job_ok["result"]["download_url"]
    status, _h, job_pkg = http_request(base, "GET", job_pkg_url)
    check("per-job package downloadable and identical to latest",
          status == 200 and sha256(job_pkg) == latest_hash_before)

    # ---- reject sample
    created_bad = create_sample(base, "reject")
    job_bad = poll_job(base, created_bad["job_id"], timeout=30)
    check("reject sample job fails", job_bad["status"] == "failed", job_bad["status"])
    err = job_bad.get("error") or {}
    details = err.get("details") or [{}]
    d0 = details[0]
    check("reject error code", err.get("code") == "unmapped_identity", err.get("code", ""))
    check("reject points at path", d0.get("path") == "data/acl-bad.conf", str(d0.get("path")))
    check("reject points at number 999999", d0.get("identity") == 999999, str(d0.get("identity")))
    check("reject names ACL keyword", d0.get("field") == "SCHILY.acl.access", str(d0.get("field")))

    # ---- previous package still served unchanged
    status, _h, latest_after = http_request(base, "GET", "/download/latest")
    check("latest survives rejection byte-for-byte",
          status == 200 and sha256(latest_after) == latest_hash_before)

    overview_status, _h, overview_body = http_request(base, "GET", "/api/packages")
    overview = json.loads(overview_body.decode())
    check("packages history lists the success job",
          overview_status == 200 and any(p["job_id"] == created["job_id"] for p in overview["packages"]))
    check("latest pointer stays on success job",
          overview.get("latest_job_id") == created["job_id"], str(overview.get("latest_job_id")))

    # ---- optional real GNU tar fixture upload
    if args.real_archive:
        archive_bytes = Path(args.real_archive).read_bytes()
        map_paths = {
            "old_uid_map": args.real_map_old_uid,
            "old_gid_map": args.real_map_old_gid,
            "new_uid_map": args.real_map_new_uid,
            "new_gid_map": args.real_map_new_gid,
        }
        missing = [k for k, v in map_paths.items() if not v or not Path(v).is_file()]
        if missing:
            check("real fixture map files provided", False, f"missing {missing}")
        else:
            files = {
                "archive": (Path(args.real_archive).name, archive_bytes, "application/gzip"),
            }
            for field, path in map_paths.items():
                files[field] = (Path(path).name, Path(path).read_bytes(), "text/plain")
            body, headers = build_multipart({"id_space": "old_outer"}, files)
            status, _h, resp_body = http_request(base, "POST", "/api/jobs", body, headers)
            check("real GNU fixture upload accepted", status == 200, resp_body.decode()[:200])
            if status == 200:
                real_job = poll_job(base, json.loads(resp_body)["job_id"], timeout=60)
                check("real GNU fixture conversion succeeds",
                      real_job["status"] == "succeeded",
                      json.dumps(real_job.get("error"), ensure_ascii=False)[:300])
                if real_job["status"] == "succeeded":
                    status, _h, real_pkg = http_request(
                        base, "GET", real_job["result"]["download_url"])
                    rm = tar_members(real_pkg)
                    conf = rm.get("data/app.conf")
                    acl_real = conf.pax_headers.get("SCHILY.acl.access", "") if conf else ""
                    check("real GNU ACL ids remapped (200001/300002)",
                          "user:200001:r--" in acl_real and "group:300002:r-x" in acl_real,
                          acl_real.replace("\n", " | "))
                    sub = rm.get("data/sub")
                    dacl = sub.pax_headers.get("SCHILY.acl.default", "") if sub else ""
                    check("real GNU default ACL ids remapped (200003/300004)",
                          "user:200003:rwx" in dacl and "group:300004:r-x" in dacl)
                    check("real GNU owner 1000 -> new outer 5000/6000",
                          conf is not None and conf.uid == 5000 and conf.gid == 6000,
                          f"uid={conf.uid if conf else None} gid={conf.gid if conf else None}")

    return _summary()


def _summary() -> int:
    failed = [name for name, ok, _detail in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
        return 1
    print("ALL SMOKE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
