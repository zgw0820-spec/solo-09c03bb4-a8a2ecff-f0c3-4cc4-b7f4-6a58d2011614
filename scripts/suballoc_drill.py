#!/usr/bin/env python3
"""Live drill for the automatic sub-UID/GID allocation feature.

Runs against a running migration server (start it with small custom pools,
e.g. the command printed in the README / 交付记录) and verifies over HTTP:

  1. the page exposes the auto-allocation UI and ``GET /api/allocations``
     reports the configured pools;
  2. N concurrent auto-mode jobs for distinct accounts receive pairwise
     non-overlapping, in-pool uid/gid segments; every job succeeds and its
     ``/etc/subuid`` / ``/etc/subgid`` downloads match the ledger lines;
     one converted package is checked end-to-end against the generated map;
  3. a conversion failure releases the newly reserved segments; re-applying
     the same account/parameters gets the very same segment back and succeeds;
  4. an over-long request is rejected with ``subpool_exhausted`` and names the
     pool that ran out;
  5. ``--persist-check`` re-checks the ledger after a server restart.

Only the Python standard library is used (urllib + tarfile), so the drill can
run with the same interpreter that runs the server or a plain python3.

Example:
    python3 scripts/suballoc_drill.py --base http://127.0.0.1:18082
    python3 scripts/suballoc_drill.py --base http://127.0.0.1:18082 --persist-check
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

CHECKS: list[tuple[str, bool, str]] = []
DRILL_ACCOUNTS = [f"drill-acct-{i}" for i in range(8)]
FAIL_ACCOUNT = "drill-fail"
EXHAUST_ACCOUNT = "drill-exhaust"
CONCURRENCY = 8
SEG_COUNT = 2048
FAIL_COUNT = 1024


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


def wait_health(base: str, timeout: float = 40.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _h, body = http_request(base, "GET", "/api/health", timeout=5)
            if status == 200 and json.loads(body).get("ok"):
                return
        except Exception:  # noqa: BLE001 - server still booting
            pass
        time.sleep(0.5)
    raise RuntimeError(f"server at {base} did not become healthy in {timeout}s")


def build_multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]):
    boundary = "----drill" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(str(value).encode("utf-8"))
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


def make_archive(*, bad_owner: bool = False, with_inner_one: bool = True) -> bytes:
    """Small PAX gzip archive whose ids are old-host outer ids.

    The drill old maps are the single extent ``0 100000 65536``, so outer
    100000 -> inner 0 and outer 100001 -> inner 1.  ``bad_owner`` adds
    uid 999999, which no old map covers.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
        d = tarfile.TarInfo("data")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        d.uid = d.gid = 100000
        d.mtime = 1_700_000_000
        tf.addfile(d)

        def add_file(name: str, uid: int, gid: int, content: bytes) -> None:
            info = tarfile.TarInfo(name)
            info.type = tarfile.REGTYPE
            info.mode = 0o644
            info.uid, info.gid = uid, gid
            info.size = len(content)
            info.mtime = 1_700_000_000
            tf.addfile(info, io.BytesIO(content))

        add_file("data/owner-zero.txt", 100000, 100000, b"inner-0 owner\n")
        if with_inner_one:
            add_file("data/sub-one.txt", 100001, 100001, b"inner-1 subid\n")
        if bad_owner:
            add_file("data/bad.txt", 999999, 100000, b"unmappable\n")
    return buf.getvalue()


OLD_UID_MAP = b"# drill old uid_map\n0 100000 65536\n"
OLD_GID_MAP = b"# drill old gid_map\n0 100000 65536\n"


def post_auto_job(base: str, account: str, uid: int, gid: int, count: int,
                  archive: bytes, *, timeout: int = 60):
    files = {
        "archive": ("drill-volume.tar.gz", archive, "application/gzip"),
        "old_uid_map": ("old_uid.map", OLD_UID_MAP, "text/plain"),
        "old_gid_map": ("old_gid.map", OLD_GID_MAP, "text/plain"),
    }
    fields = {
        "new_map_mode": "auto",
        "target_account": account,
        "target_uid": str(uid),
        "target_gid": str(gid),
        "sub_id_count": str(count),
        "id_space": "old_outer",
    }
    body, headers = build_multipart(fields, files)
    return http_request(base, "POST", "/api/jobs", body, headers, timeout=timeout)


def poll_job(base: str, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, _h, body = http_request(base, "GET", f"/api/jobs/{job_id}")
        if status != 200:
            raise RuntimeError(f"job query {job_id} -> HTTP {status}: {body[:200]!r}")
        job = json.loads(body.decode())
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.25)
    raise TimeoutError(f"job {job_id} did not finish")


def get_allocations(base: str) -> dict:
    status, _h, body = http_request(base, "GET", "/api/allocations")
    assert status == 200, body[:200]
    return json.loads(body.decode())


def assert_disjoint(segments: list[tuple[int, int]], kind: str) -> None:
    ordered = sorted(segments)
    for (s1, e1), (s2, e2) in zip(ordered, ordered[1:]):
        assert e1 <= s2, f"{kind} overlap: [{s1},{e1}) and [{s2},{e2})"


def run_concurrency_phase(base: str, archive_good: bytes) -> dict:
    print("\n== 阶段 1：8 个并发自动分配迁移 ==")
    results: dict[int, dict] = {}
    errors: list[BaseException] = []
    barrier = threading.Barrier(CONCURRENCY)

    def worker(i: int) -> None:
        try:
            barrier.wait()
            status, _h, body = post_auto_job(
                base, DRILL_ACCOUNTS[i], uid=5000 + i, gid=5000 + i,
                count=SEG_COUNT, archive=archive_good,
            )
            data = json.loads(body.decode())
            if status != 200:
                errors.append(RuntimeError(f"acct {i} POST HTTP {status}: {body[:300]!r}"))
                return
            job = poll_job(base, data["job_id"])
            results[i] = {"post": data, "job": job}
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(CONCURRENCY)]
    t0 = time.time()
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=120)
    elapsed = time.time() - t0
    check("8 concurrent POSTs all accepted", not errors,
          f"{elapsed:.2f}s; errors={[repr(e) for e in errors][:2]}")

    alloc = get_allocations(base)
    by_account = {a["account"]: a for a in alloc["allocations"]}
    check("ledger lists 8 drill accounts as active",
          all(DRILL_ACCOUNTS[i] in by_account and by_account[DRILL_ACCOUNTS[i]]["status"] == "active"
              for i in range(CONCURRENCY)),
          f"accounts={sorted(by_account)}")

    uid_segs, gid_segs = [], []
    lines_ok = True
    package_check_detail = ""
    for i in range(CONCURRENCY):
        item = results.get(i)
        if not item:
            continue
        job = item["job"]
        check(f"acct-{i} job succeeded", job["status"] == "succeeded",
              json.dumps(job.get("error"), ensure_ascii=False)[:200])
        a = by_account.get(DRILL_ACCOUNTS[i])
        if not a:
            continue
        uid_segs.append((a["uid_segment"]["start"], a["uid_segment"]["end"]))
        gid_segs.append((a["gid_segment"]["start"], a["gid_segment"]["end"]))
        if a["subuid_line"] != f"{DRILL_ACCOUNTS[i]}:{a['uid_segment']['start']}:{SEG_COUNT}":
            lines_ok = False
        if a["subgid_line"] != f"{DRILL_ACCOUNTS[i]}:{a['gid_segment']['start']}:{SEG_COUNT}":
            lines_ok = False
        res_alloc = (job.get("result") or {}).get("allocation") or {}
        if res_alloc.get("subuid_line") != a["subuid_line"]:
            lines_ok = False
        # Config-line downloads match the ledger exactly.
        jid = job["job_id"]
        su_status, _h, su_body = http_request(base, "GET", f"/download/jobs/{jid}/subuid")
        sg_status, _h, sg_body = http_request(base, "GET", f"/download/jobs/{jid}/subgid")
        if (su_status != 200 or su_body.decode().strip() != a["subuid_line"] or
                sg_status != 200 or sg_body.decode().strip() != a["subgid_line"]):
            lines_ok = False
        # End-to-end id check for account 0's package against its generated map.
        if i == 0 and job["status"] == "succeeded":
            pkg_status, _h, pkg = http_request(base, "GET", job["result"]["download_url"])
            try:
                with tarfile.open(fileobj=io.BytesIO(pkg), mode="r:gz") as tf:
                    members = {m.name: m for m in tf}
                d = members["data"]
                z = members["data/owner-zero.txt"]
                one = members["data/sub-one.txt"]
                expected_host_uid = 5000
                expected_seg = a["uid_segment"]["start"]
                package_check_detail = (
                    f"dir uid={d.uid} (want {expected_host_uid}), "
                    f"owner-zero uid={z.uid} (want {expected_host_uid}), "
                    f"sub-one uid={one.uid} (want {expected_seg})"
                )
                check("generated map end-to-end ids (acct-0)",
                      pkg_status == 200 and d.uid == expected_host_uid and
                      z.uid == expected_host_uid and one.uid == expected_seg,
                      package_check_detail)
            except Exception as exc:  # noqa: BLE001
                check("generated map end-to-end ids (acct-0)", False, repr(exc))

    pools = {p["kind"]: p for p in alloc["pools"]}
    up, gp = pools["subuid"], pools["subgid"]
    check("concurrent uid segments pairwise disjoint", len(uid_segs) == CONCURRENCY and
          not _overlaps(uid_segs), f"segments={sorted(uid_segs)}")
    check("concurrent gid segments pairwise disjoint", len(gid_segs) == CONCURRENCY and
          not _overlaps(gid_segs), f"segments={sorted(gid_segs)}")
    check("uid segments inside configured pool",
          all(up["start"] <= s and e <= up["end"] for s, e in uid_segs),
          f"pool=[{up['start']},{up['end']})")
    check("gid segments inside configured pool",
          all(gp["start"] <= s and e <= gp["end"] for s, e in gid_segs),
          f"pool=[{gp['start']},{gp['end']})")
    check("subuid/subgid lines and downloads consistent", lines_ok)
    return alloc


def _overlaps(segments: list[tuple[int, int]]) -> bool:
    ordered = sorted(segments)
    return any(e1 > s2 for (s1, e1), (s2, e2) in zip(ordered, ordered[1:]))


def run_failure_reapply_phase(base: str, archive_bad: bytes, archive_good: bytes) -> None:
    print("\n== 阶段 2：转换失败释放号段，失败后再申请 ==")
    status, _h, body = post_auto_job(
        base, FAIL_ACCOUNT, uid=7000, gid=7000, count=FAIL_COUNT, archive=archive_bad)
    check("failure-phase first POST accepted", status == 200, body[:200].decode("utf-8", "replace"))
    first = json.loads(body.decode())
    preview = first.get("allocation") or {}
    first_uid = (preview.get("uid_segment") or {}).get("start")
    first_gid = (preview.get("gid_segment") or {}).get("start")
    check("provisional segment assigned", first_uid is not None and first_gid is not None,
          f"uid_start={first_uid} gid_start={first_gid}")

    job = poll_job(base, first["job_id"])
    check("bad archive job fails with unmapped_identity",
          job["status"] == "failed" and (job.get("error") or {}).get("code") == "unmapped_identity",
          (job.get("error") or {}).get("code", ""))
    check("job records allocation_event=released", job.get("allocation_event") == "released",
          str(job.get("allocation_event")))

    alloc = get_allocations(base)
    accounts = {a["account"]: a for a in alloc["allocations"]}
    check("failed account absent from ledger after release", FAIL_ACCOUNT not in accounts,
          f"accounts={sorted(accounts)}")
    used_uid = next(p for p in alloc["pools"] if p["kind"] == "subuid")["used_ids"]

    status2, _h, body2 = post_auto_job(
        base, FAIL_ACCOUNT, uid=7000, gid=7000, count=FAIL_COUNT, archive=archive_good)
    check("re-apply POST accepted", status2 == 200, body2[:200].decode("utf-8", "replace"))
    second = json.loads(body2.decode())
    job2 = poll_job(base, second["job_id"])
    check("re-apply job succeeds", job2["status"] == "succeeded",
          json.dumps(job2.get("error"), ensure_ascii=False)[:200])
    alloc2 = get_allocations(base)
    rec = next((a for a in alloc2["allocations"] if a["account"] == FAIL_ACCOUNT), None)
    check("same segment reclaimed after release",
          rec is not None and rec["uid_segment"]["start"] == first_uid and
          rec["gid_segment"]["start"] == first_gid,
          f"first=({first_uid},{first_gid}) now="
          f"({(rec or {}).get('uid_segment', {}).get('start')}, "
          f"{(rec or {}).get('gid_segment', {}).get('start')})")
    check("re-applied config lines correct",
          rec is not None and rec["subuid_line"] == f"{FAIL_ACCOUNT}:{first_uid}:{FAIL_COUNT}" and
          rec["subgid_line"] == f"{FAIL_ACCOUNT}:{first_gid}:{FAIL_COUNT}",
          rec and (rec["subuid_line"], rec["subgid_line"]))
    used_uid_after = next(p for p in alloc2["pools"] if p["kind"] == "subuid")["used_ids"]
    check("pool used count grew by exactly the re-applied segment",
          used_uid_after - used_uid == FAIL_COUNT, f"{used_uid} -> {used_uid_after}")


def run_exhaustion_phase(base: str, archive_good: bytes) -> None:
    print("\n== 阶段 3：池耗尽指出具体池 ==")
    status, _h, body = post_auto_job(
        base, EXHAUST_ACCOUNT, uid=8000, gid=8000, count=1_000_000, archive=archive_good)
    check("oversized request rejected HTTP 409", status == 409, f"status={status}")
    try:
        err = json.loads(body.decode())
        detail = (err.get("details") or [{}])[0]
        check("error code subpool_exhausted", err.get("code") == "subpool_exhausted", err.get("code", ""))
        check("error names the uid pool first", detail.get("pool") == "subuid",
              f"pool={detail.get('pool')} message={err.get('message', '')[:120]}")
        check("exhaustion message is Chinese and actionable",
              "子 UID 池" in err.get("message", "") and "SUBUID_POOL_SIZE" in err.get("message", ""),
              err.get("message", "")[:160])
    except Exception as exc:  # noqa: BLE001
        check("exhaustion error parse", False, repr(exc))
    alloc = get_allocations(base)
    check("failed exhaustion attempt left no ledger record",
          all(a["account"] != EXHAUST_ACCOUNT for a in alloc["allocations"]))


def run_persist_check(base: str) -> None:
    print("\n== 阶段 4：重启后台账仍可查询 ==")
    alloc = get_allocations(base)
    accounts = {a["account"]: a for a in alloc["allocations"]}
    expected = set(DRILL_ACCOUNTS) | {FAIL_ACCOUNT}
    present = expected & set(accounts)
    check("drill allocations survived restart", expected <= set(accounts),
          f"present={sorted(present)} missing={sorted(expected - set(accounts))}")
    if FAIL_ACCOUNT in accounts:
        rec = accounts[FAIL_ACCOUNT]
        status, _h, body = http_request(
            base, "GET", f"/download/jobs/{rec['last_job_id']}/subuid")
        check("subuid line downloadable after restart",
              status == 200 and body.decode().strip() == rec["subuid_line"],
              f"status={status} body={body[:80]!r}")
    status, _h, body = http_request(base, "GET", "/api/jobs")
    jobs = json.loads(body.decode()).get("jobs", [])
    succeeded = [j for j in jobs if j["status"] == "succeeded"]
    check("job history restored after restart", len(succeeded) >= CONCURRENCY + 1,
          f"succeeded jobs={len(succeeded)}")


def run_page_check(base: str) -> None:
    status, _h, page = http_request(base, "GET", "/")
    text = page.decode("utf-8", "replace")
    check("page served with auto-allocation UI",
          status == 200 and "mode-tab-auto" in text and "auto-panel" in text and
          "allocations-body" in text and "自动分配子 UID/GID" in text)
    status, _h, body = http_request(base, "GET", "/api/allocations")
    data = json.loads(body.decode())
    check("/api/allocations reports two pools",
          status == 200 and {p["kind"] for p in data["pools"]} == {"subuid", "subgid"})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:18082")
    ap.add_argument("--persist-check", action="store_true",
                    help="only verify the ledger survived a server restart")
    args = ap.parse_args()
    base = args.base.rstrip("/")
    wait_health(base)
    run_page_check(base)
    if args.persist_check:
        run_persist_check(base)
    else:
        archive_good = make_archive(bad_owner=False)
        archive_bad = make_archive(bad_owner=True)
        run_concurrency_phase(base, archive_good)
        run_failure_reapply_phase(base, archive_bad, archive_good)
        run_exhaustion_phase(base, archive_good)
        # Give the background interval/UI nothing to do; ledger is already durable.
        run_persist_check(base)  # same process: proves API read path, restart check is separate

    failed = [name for name, ok, _d in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} drill checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
        return 1
    print("SUBALLOC DRILL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
