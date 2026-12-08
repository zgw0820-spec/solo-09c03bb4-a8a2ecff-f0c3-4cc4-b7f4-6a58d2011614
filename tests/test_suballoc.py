"""Tests for automatic sub-UID/GID pool allocation and its ledger."""

from __future__ import annotations

import threading

import pytest

from app.errors import (
    AllocationConflict,
    AllocationInProgress,
    AllocationRequestError,
    SubPoolExhausted,
)
from app.maps import NEW_GID, NEW_UID, OLD_GID, OLD_UID, MapSet, build_bridge, parse_map_text
from app.samples import SAMPLE_MAPS
from app.suballoc import (
    POOL_GID,
    POOL_UID,
    AllocationStore,
    SubPoolConfig,
    find_free_segment,
    largest_free_gap,
    merge_intervals,
    parse_allocation_form,
)


def _pools(uid_size: int = 1_000_000, gid_size: int = 1_000_000,
           uid_start: int = 100_000, gid_start: int = 200_000) -> dict[str, SubPoolConfig]:
    return {
        POOL_UID: SubPoolConfig(POOL_UID, uid_start, uid_size),
        POOL_GID: SubPoolConfig(POOL_GID, gid_start, gid_size),
    }


# --------------------------------------------------------------- segment math
def test_merge_intervals_merges_overlapping_and_adjacent():
    assert merge_intervals([(30, 40), (10, 20), (20, 30), (50, 60)]) == [
        (10, 40), (50, 60)
    ]


def test_find_free_segment_first_fit_in_first_gap():
    pool = SubPoolConfig(POOL_UID, 1000, 100)  # [1000, 1100)
    seg = find_free_segment(pool, [(1010, 1030)], length=5)
    assert seg is not None
    assert (seg.start, seg.length, seg.end) == (1000, 5, 1005)


def test_find_free_segment_uses_gap_between_occupied():
    pool = SubPoolConfig(POOL_UID, 1000, 100)
    seg = find_free_segment(pool, [(1000, 1020), (1050, 1080)], length=25)
    assert seg is not None
    assert seg.start == 1020 and seg.length == 25  # [1020,1045)


def test_find_free_segment_picks_tail_gap():
    pool = SubPoolConfig(POOL_UID, 1000, 100)
    seg = find_free_segment(pool, [(1000, 1090)], length=10)
    assert seg is not None and seg.start == 1090


def test_find_free_segment_none_when_too_long():
    pool = SubPoolConfig(POOL_UID, 1000, 100)
    assert find_free_segment(pool, [(1000, 1050)], length=51) is None
    assert largest_free_gap(pool, [(1000, 1050)]) == 50


def test_find_free_segment_clips_intervals_outside_pool():
    pool = SubPoolConfig(POOL_UID, 1000, 100)
    seg = find_free_segment(pool, [(900, 1010), (1095, 1200)], length=80)
    assert seg is not None and seg.start == 1010 and seg.end == 1090


def test_pool_config_rejects_bad_values():
    with pytest.raises(AllocationRequestError):
        SubPoolConfig(POOL_UID, -1, 100)
    with pytest.raises(AllocationRequestError):
        SubPoolConfig(POOL_UID, 100, 0)
    with pytest.raises(AllocationRequestError):
        SubPoolConfig(POOL_UID, 0xFFFF_FFF0, 100)


# ------------------------------------------------------------- form parsing
def test_parse_allocation_form_ok():
    req = parse_allocation_form(
        target_account="alice", target_uid="1000", target_gid=1000, sub_id_count="65536"
    )
    assert req.account == "alice" and req.host_uid == 1000
    assert req.host_gid == 1000 and req.sub_count == 65536


@pytest.mark.parametrize("account", ["", "  ", "1bad", "bad name", "a:b", "x" * 33, "../etc"])
def test_parse_allocation_form_bad_account(account):
    with pytest.raises(AllocationRequestError) as ei:
        parse_allocation_form(
            target_account=account, target_uid="1000", target_gid="1000", sub_id_count="100"
        )
    assert ei.value.code == "allocation_request_invalid"


@pytest.mark.parametrize("field,value", [
    ("target_uid", "abc"), ("target_uid", "-1"), ("target_uid", "99999999999"),
    ("target_gid", ""), ("sub_id_count", "0"), ("sub_id_count", "-5"),
])
def test_parse_allocation_form_bad_numbers(field, value):
    kwargs = dict(target_account="alice", target_uid="1000", target_gid="1000", sub_id_count="100")
    kwargs[field] = value
    with pytest.raises(AllocationRequestError):
        parse_allocation_form(**kwargs)


# ------------------------------------------------------------- store lifecycle
def test_acquire_commit_lines_and_generated_maps(tmp_path):
    store = AllocationStore(tmp_path / "alloc", _pools())
    ticket = store.acquire(account="alice", host_uid=1000, host_gid=1000, sub_count=65536)
    assert ticket.newly_allocated is True
    assert ticket.subuid_line() == "alice:100000:65536"
    assert ticket.subgid_line() == "alice:200000:65536"
    assert ticket.uid_segment.end == 165536
    assert ticket.gid_segment.end == 265536

    record = store.commit(ticket, job_id="a" * 32)
    assert record["status"] == "active"
    assert record["subuid_line"] == "alice:100000:65536"
    assert "0 1000 1\n1 100000 65536\n" in record["new_uid_map"]
    assert "0 1000 1\n1 200000 65536\n" in record["new_gid_map"]

    # The generated maps bridge the documented sample identities exactly.
    from app.suballoc import build_generated_maps

    new_uid, new_gid = build_generated_maps(record)
    maps = MapSet(
        old_uid=parse_map_text(SAMPLE_MAPS[OLD_UID], OLD_UID),
        old_gid=parse_map_text(SAMPLE_MAPS[OLD_GID], OLD_GID),
        new_uid=new_uid,
        new_gid=new_gid,
    )
    bridge = build_bridge(maps, "old_outer")
    assert bridge.uid(1000) == 1000          # old host user -> inner 0 -> target uid
    assert bridge.uid(100000) == 100000      # inner 1 -> segment start
    assert bridge.uid(101000) == 101000      # inner 1001 -> start + 1000
    assert bridge.uid(100001) == 100001      # ACL uid -> inner 2
    assert bridge.gid(100002) == 200002      # ACL gid -> inner 3 -> gid segment
    assert bridge.gid(100004) == 200004


def test_same_account_same_params_reuses_mapping(tmp_path):
    store = AllocationStore(tmp_path / "alloc", _pools())
    t1 = store.acquire(account="alice", host_uid=1000, host_gid=1000, sub_count=2000)
    store.commit(t1, job_id="a" * 32)
    t2 = store.acquire(account="alice", host_uid=1000, host_gid=1000, sub_count=2000)
    assert t2.newly_allocated is False
    assert (t2.uid_start, t2.gid_start) == (t1.uid_start, t1.gid_start)
    snap = store.commit(t2, job_id="b" * 32)
    assert snap["reuse_count"] == 1
    assert len(store.list_records()) == 1


def test_changed_host_uid_or_count_conflicts(tmp_path):
    store = AllocationStore(tmp_path / "alloc", _pools())
    t = store.acquire(account="alice", host_uid=1000, host_gid=1000, sub_count=2000)
    store.commit(t, job_id="a" * 32)

    with pytest.raises(AllocationConflict) as ei:
        store.acquire(account="alice", host_uid=1001, host_gid=1000, sub_count=2000)
    assert ei.value.http_status == 409
    assert ei.value.details[0]["mismatches"]["host_uid"] == {
        "existing": 1000, "requested": 1001
    }

    with pytest.raises(AllocationConflict) as ei:
        store.acquire(account="alice", host_uid=1000, host_gid=1000, sub_count=4000)
    assert "sub_count" in ei.value.details[0]["mismatches"]

    with pytest.raises(AllocationConflict):
        store.acquire(account="alice", host_uid=1000, host_gid=1002, sub_count=2000)
    # The original mapping is untouched.
    assert store.get_record("alice")["uid_segment"]["start"] == 100000


def test_concurrent_reservation_for_same_account_rejected(tmp_path):
    store = AllocationStore(tmp_path / "alloc", _pools())
    t = store.acquire(account="alice", host_uid=1000, host_gid=1000, sub_count=1000)
    assert t.newly_allocated is True
    with pytest.raises(AllocationInProgress):
        store.acquire(account="alice", host_uid=1000, host_gid=1000, sub_count=1000)
    store.release(t)
    # After release the account can be acquired again.
    t2 = store.acquire(account="alice", host_uid=1000, host_gid=1000, sub_count=1000)
    assert t2.newly_allocated is True


def test_uid_pool_exhaustion_names_subuid_pool(tmp_path):
    pools = _pools(uid_size=100, gid_size=100_000)
    store = AllocationStore(tmp_path / "alloc", pools)
    with pytest.raises(SubPoolExhausted) as ei:
        store.acquire(account="big", host_uid=1, host_gid=1, sub_count=200)
    err = ei.value
    assert err.code == "subpool_exhausted" and err.http_status == 409
    assert err.details[0]["pool"] == POOL_UID
    assert "子 UID 池" in err.message
    # Nothing was persisted for the failed attempt.
    assert store.list_records() == []


def test_gid_pool_exhaustion_names_subgid_pool(tmp_path):
    pools = _pools(uid_size=100_000, gid_size=1000)
    store = AllocationStore(tmp_path / "alloc", pools)
    t1 = store.acquire(account="carol", host_uid=2000, host_gid=2000, sub_count=600)
    store.commit(t1, job_id="c" * 32)  # gid [200000,200600), tail gap 400
    with pytest.raises(SubPoolExhausted) as ei:
        store.acquire(account="dave", host_uid=2001, host_gid=2001, sub_count=500)
    assert ei.value.details[0]["pool"] == POOL_GID
    assert ei.value.details[0]["largest_free_gap"] == 400


def test_failed_conversion_release_allows_reapply_same_segment(tmp_path):
    store = AllocationStore(tmp_path / "alloc", _pools())
    t1 = store.acquire(account="erin", host_uid=2002, host_gid=2002, sub_count=1000)
    first_uid, first_gid = t1.uid_start, t1.gid_start
    assert store.release(t1) is True

    # Immediate re-application by the same account gets the same first-fit
    # segment back (the provisional range was fully freed).
    t2 = store.acquire(account="erin", host_uid=2002, host_gid=2002, sub_count=1000)
    assert t2.newly_allocated is True
    assert (t2.uid_start, t2.gid_start) == (first_uid, first_gid)
    store.commit(t2, job_id="e" * 32)

    # Releasing an already-committed (active) assignment is a no-op, and a
    # later migration reusing the active mapping can never release it.
    frank = store.acquire(account="frank", host_uid=1, host_gid=1, sub_count=100)
    store.commit(frank, job_id="f" * 32)
    assert store.release(frank) is False
    assert store.get_record("frank") is not None

    t3 = store.acquire(account="erin", host_uid=2002, host_gid=2002, sub_count=1000)
    assert t3.newly_allocated is False
    assert store.release(t3) is False
    assert store.get_record("erin")["status"] == "active"


def test_active_allocations_survive_restart(tmp_path):
    pools = _pools()
    store = AllocationStore(tmp_path / "alloc", pools)
    t = store.acquire(account="grace", host_uid=3000, host_gid=3000, sub_count=3000)
    store.commit(t, job_id="g" * 32)

    reopened = AllocationStore(tmp_path / "alloc", pools)
    records = reopened.list_records()
    assert len(records) == 1
    rec = records[0]
    assert rec["account"] == "grace" and rec["status"] == "active"
    assert rec["subuid_line"] == "grace:100000:3000"
    assert rec["subgid_line"] == "grace:200000:3000"
    overview = reopened.pool_overview()
    uid_pool = next(p for p in overview if p["kind"] == POOL_UID)
    assert uid_pool["used_ids"] == 3000
    assert uid_pool["segments"][0]["account"] == "grace"


def test_orphaned_reserved_records_recovered_on_restart(tmp_path):
    pools = _pools()
    store = AllocationStore(tmp_path / "alloc", pools)
    t = store.acquire(account="ghost", host_uid=4000, host_gid=4000, sub_count=500)
    assert t.newly_allocated is True  # left reserved, never committed/released

    reopened = AllocationStore(tmp_path / "alloc", pools)
    assert reopened.list_records() == []
    # The freed segment is handed to the next account at the same start.
    t2 = reopened.acquire(account="next", host_uid=4001, host_gid=4001, sub_count=500)
    assert t2.uid_start == 100000 and t2.gid_start == 200000


def test_concurrent_acquire_for_distinct_accounts_never_overlaps(tmp_path):
    pools = _pools(uid_size=300_000, gid_size=300_000)
    store = AllocationStore(tmp_path / "alloc", pools)
    n_accounts = 24
    count = 4000
    barrier = threading.Barrier(n_accounts)
    outcomes: dict[int, tuple[int, int]] = {}
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        barrier.wait()
        try:
            ticket = store.acquire(
                account=f"acct{i:02d}",
                host_uid=5000 + i,
                host_gid=5000 + i,
                sub_count=count,
            )
            store.commit(ticket, job_id=f"{i:032x}")
            outcomes[i] = (ticket.uid_start, ticket.gid_start)
        except BaseException as exc:  # noqa: BLE001 - collect from threads
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_accounts)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)

    assert not errors, [repr(e) for e in errors]
    assert len(outcomes) == n_accounts

    for kind, idx_start, pool_start, pool_end in (
        (POOL_UID, 0, 100_000, 400_000),
        (POOL_GID, 1, 200_000, 500_000),
    ):
        starts = sorted(v[idx_start] for v in outcomes.values())
        # First-fit allocations are packed from the pool start in commit order;
        # the hard guarantee is pairwise disjointness inside the pool.
        intervals = sorted((s, s + count) for s in starts)
        for (s1, e1), (s2, e2) in zip(intervals, intervals[1:]):
            assert e1 <= s2, f"{kind} overlap: [{s1},{e1}) vs [{s2},{e2})"
        assert intervals[0][0] >= pool_start
        assert intervals[-1][1] <= pool_end

    assert len(store.list_records()) == n_accounts
    overview = {p["kind"]: p for p in store.pool_overview()}
    assert overview[POOL_UID]["used_ids"] == n_accounts * count
    assert overview[POOL_GID]["used_ids"] == n_accounts * count


def test_concurrent_acquire_and_release_stays_consistent(tmp_path):
    """Many threads reserve/release/commit distinct accounts concurrently."""
    pools = _pools(uid_size=50_000, gid_size=50_000)
    store = AllocationStore(tmp_path / "alloc", pools)
    n = 16
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            for round_no in range(5):
                # Unique account per round so rounds never reuse each other's
                # ledger records; each ticket is either released (failed
                # conversion, even rounds) or committed (successful, odd rounds).
                account = f"flux{i}-r{round_no}"
                ticket = store.acquire(
                    account=account, host_uid=6000 + i, host_gid=6000 + i,
                    sub_count=1000,
                )
                if round_no % 2 == 0:
                    store.release(ticket)
                else:
                    store.commit(ticket, job_id=f"{i:031x}{round_no:x}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)
    assert not errors, [repr(e) for e in errors]

    records = store.list_records()
    # Odd rounds (1 and 3) committed: 16 threads * 2 = 32 active assignments.
    assert len(records) == n * 2
    assert all(r["status"] == "active" for r in records)
    overview = {p["kind"]: p for p in store.pool_overview()}
    assert overview[POOL_UID]["used_ids"] == n * 2 * 1000
    assert overview[POOL_GID]["used_ids"] == n * 2 * 1000
    # Every committed segment pair is disjoint.
    for kind, key in ((POOL_UID, "uid_segment"), (POOL_GID, "gid_segment")):
        intervals = sorted(
            (r[key]["start"], r[key]["end"]) for r in records
        )
        for (s1, e1), (s2, e2) in zip(intervals, intervals[1:]):
            assert e1 <= s2
