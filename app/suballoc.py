"""Automatic allocation of target-host sub-UID / sub-GID segments.

The migration page runs inside a container and cannot inspect the *target*
host's real ``/etc/subuid`` / ``/etc/subgid``.  The operator therefore
declares the host's currently **free** sub-id pools through environment
variables (wired in ``docker-compose.yml``)::

    SUBUID_POOL_START / SUBUID_POOL_SIZE   # free sub-UID pool, half-open [start, start+size)
    SUBGID_POOL_START / SUBGID_POOL_SIZE   # free sub-GID pool

For every target account the page requests ``sub_count`` subordinate ids.
The generated new-host maps have the fixed rootless shape

    0 <host_uid> 1
    1 <uid_segment_start> <sub_count>

and analogously for gid: inner id 0 is the account itself, inner ids
``[1, 1+sub_count)`` are the contiguous subordinate segment.  The matching
``/etc/subuid`` / ``/etc/subgid`` configuration lines are
``<account>:<segment_start>:<sub_count>``.

The ledger is persisted under ``$MIGRATE_DATA_DIR/allocations/`` and is the
single source of truth for assignments:

* ``acquire`` is serialized by an in-process lock *and* an ``fcntl`` file
  lock, so concurrent migrations for different accounts never receive
  overlapping same-kind segments;
* a brand-new assignment starts as ``reserved`` (a conversion is in flight);
  ``commit`` turns it into ``active`` only after the conversion + publish
  succeeded;
* ``release`` removes a freshly reserved assignment when its conversion
  fails, freeing both segments immediately;
* an ``active`` assignment for the same account with identical
  host UID/GID/count is reused on later migrations; changed parameters raise
  :class:`AllocationConflict`;
* ``reserved`` records left by a dead process are discarded at startup
  (the corresponding jobs are marked ``interrupted`` by the job manager);
* ``active`` records survive restarts and are served by ``GET /api/allocations``.

The pure segment math (:func:`find_free_segment`) is independent of FastAPI
and the filesystem and is covered by unit tests.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .errors import (
    AllocationConflict,
    AllocationInProgress,
    AllocationRequestError,
    SubPoolExhausted,
)
from .maps import NEW_GID, NEW_UID, IdMap, IdRange

#: Pool kinds used in API payloads and error details.
POOL_UID = "subuid"
POOL_GID = "subgid"
POOL_KINDS = (POOL_UID, POOL_GID)

POOL_LABELS = {
    POOL_UID: "子 UID 池（/etc/subuid）",
    POOL_GID: "子 GID 池（/etc/subgid）",
}

#: Ledger record key holding each pool's allocated segment.
SEGMENT_KEYS = {
    POOL_UID: "uid_segment",
    POOL_GID: "gid_segment",
}

#: Default pools mirror a typical standalone rootless host layout.  The
#: compose file overrides/sets these explicitly; code defaults keep local
#: (non-Docker) runs usable.
DEFAULT_UID_POOL_START = 100_000
DEFAULT_ID_POOL_SIZE = 1_048_576  # 1 MiB ids -> 16 x 65536 segments
DEFAULT_GID_POOL_START = 200_000

#: Linux user-name-ish validation: no colon/whitespace/control chars, so the
#: value can safely be emitted into an /etc/subuid line and used as a JSON key.
_ACCOUNT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,31}$")

MAX_ID = 0xFFFF_FFFF  # 2^32 - 1, the widest numeric id in uid_map / tar


@dataclass(frozen=True)
class SubPoolConfig:
    """A configured free sub-id pool as a half-open interval."""

    kind: str
    start: int
    size: int

    def __post_init__(self) -> None:
        if self.kind not in POOL_KINDS:
            raise AllocationRequestError(f"未知子号池类型: {self.kind!r}")
        if not isinstance(self.start, int) or self.start < 0:
            raise AllocationRequestError(
                f"{self.kind} 池起始编号必须是非负整数，收到 {self.start!r}"
            )
        if not isinstance(self.size, int) or self.size <= 0:
            raise AllocationRequestError(
                f"{self.kind} 池大小必须是正整数，收到 {self.size!r}"
            )
        if self.start + self.size > MAX_ID + 1:
            raise AllocationRequestError(
                f"{self.kind} 池范围 [{self.start}, {self.start + self.size}) "
                f"超出 32 位编号空间（最大 {MAX_ID}）"
            )

    @property
    def end(self) -> int:
        return self.start + self.size


def _env_int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise AllocationRequestError(
            f"环境变量 {key} 必须是整数，收到 {raw!r}"
        ) from exc


def load_pool_configs(env: dict[str, str] | None = None) -> dict[str, SubPoolConfig]:
    """Read the two pool declarations from environment variables."""
    env = os.environ if env is None else env
    return {
        POOL_UID: SubPoolConfig(
            POOL_UID,
            _env_int(env, "SUBUID_POOL_START", DEFAULT_UID_POOL_START),
            _env_int(env, "SUBUID_POOL_SIZE", DEFAULT_ID_POOL_SIZE),
        ),
        POOL_GID: SubPoolConfig(
            POOL_GID,
            _env_int(env, "SUBGID_POOL_START", DEFAULT_GID_POOL_START),
            _env_int(env, "SUBGID_POOL_SIZE", DEFAULT_ID_POOL_SIZE),
        ),
    }


@dataclass(frozen=True)
class Segment:
    """A contiguous half-open id segment ``[start, start + length)``."""

    start: int
    length: int

    @property
    def end(self) -> int:
        return self.start + self.length

    def to_dict(self) -> dict[str, int]:
        return {"start": self.start, "length": self.length, "end": self.end}


@dataclass(frozen=True)
class AllocationRequest:
    account: str
    host_uid: int
    host_gid: int
    sub_count: int


@dataclass(frozen=True)
class AllocationTicket:
    """Result of ``acquire``; carried by the conversion job."""

    account: str
    host_uid: int
    host_gid: int
    sub_count: int
    uid_segment: Segment
    gid_segment: Segment
    newly_allocated: bool
    token: str

    @property
    def uid_start(self) -> int:
        return self.uid_segment.start

    @property
    def gid_start(self) -> int:
        return self.gid_segment.start

    def subuid_line(self) -> str:
        return f"{self.account}:{self.uid_start}:{self.sub_count}"

    def subgid_line(self) -> str:
        return f"{self.account}:{self.gid_start}:{self.sub_count}"

    def preview(self) -> dict[str, Any]:
        """Serializable snapshot shown in the job panel while running."""
        return {
            "account": self.account,
            "host_uid": self.host_uid,
            "host_gid": self.host_gid,
            "sub_count": self.sub_count,
            "uid_segment": self.uid_segment.to_dict(),
            "gid_segment": self.gid_segment.to_dict(),
            "subuid_line": self.subuid_line(),
            "subgid_line": self.subgid_line(),
            "newly_allocated": self.newly_allocated,
            "reused": not self.newly_allocated,
            "status": "reserved" if self.newly_allocated else "active",
        }


def validate_account(name: str | None) -> str:
    account = (name or "").strip()
    if not account:
        raise AllocationRequestError(
            "请填写目标账号名（新宿主机上接收该卷的 rootless 账号，"
            "对应 /etc/passwd 与 /etc/subuid 中的用户名）。",
            details=[{"field": "target_account", "reason": "empty"}],
        )
    if not _ACCOUNT_RE.match(account):
        raise AllocationRequestError(
            f"目标账号名 {account!r} 不合法：需以字母或下划线开头，"
            "只含字母、数字、点、连字符或下划线，长度 1–32，且不能包含冒号或空白。",
            details=[{"field": "target_account", "reason": "bad_name", "value": account}],
        )
    return account


def _validate_id(value: str | int | None, field: str, label: str) -> int:
    if value is None or (isinstance(value, str) and value.strip() == ""):
        raise AllocationRequestError(
            f"请填写{label}。", details=[{"field": field, "reason": "empty"}]
        )
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise AllocationRequestError(
            f"{label}必须是整数，收到 {value!r}。",
            details=[{"field": field, "reason": "not_integer", "value": str(value)}],
        ) from exc
    if number < 0 or number > MAX_ID:
        raise AllocationRequestError(
            f"{label}必须在 0–{MAX_ID} 之间，收到 {number}。",
            details=[{"field": field, "reason": "out_of_range", "value": number}],
        )
    return number


def parse_allocation_form(
    *,
    target_account: str | None,
    target_uid: str | int | None,
    target_gid: str | int | None,
    sub_id_count: str | int | None,
) -> AllocationRequest:
    """Validate the auto-allocation form fields."""
    account = validate_account(target_account)
    host_uid = _validate_id(target_uid, "target_uid", "目标宿主 UID（账号在 /etc/passwd 中的数字 UID）")
    host_gid = _validate_id(target_gid, "target_gid", "目标宿主 GID（账号主组的数字 GID）")
    count = _validate_id(sub_id_count, "sub_id_count", "所需子编号数")
    if count < 1:
        raise AllocationRequestError(
            "所需子编号数必须 ≥ 1（即第二个映射区间的长度；常见 rootless 取值 65536）。",
            details=[{"field": "sub_id_count", "reason": "too_small", "value": count}],
        )
    return AllocationRequest(
        account=account, host_uid=host_uid, host_gid=host_gid, sub_count=count
    )


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge half-open intervals; adjacent intervals are merged."""
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        cur_start, cur_end = merged[-1]
        if start <= cur_end:
            merged[-1] = (cur_start, max(cur_end, end))
        else:
            merged.append((start, end))
    return merged


def find_free_segment(
    pool: SubPoolConfig, occupied: list[tuple[int, int]], length: int
) -> Segment | None:
    """First-fit contiguous free segment of ``length`` in the pool.

    ``occupied`` is a list of half-open ``[start, end)`` intervals; intervals
    outside the pool are clipped.  Returns ``None`` when no gap is long
    enough.
    """
    if length <= 0:
        return None
    clipped: list[tuple[int, int]] = []
    for start, end in occupied:
        lo = max(start, pool.start)
        hi = min(end, pool.end)
        if hi > lo:
            clipped.append((lo, hi))
    merged = merge_intervals(clipped)

    cursor = pool.start
    for start, end in merged:
        if start - cursor >= length:
            return Segment(start=cursor, length=length)
        if end > cursor:
            cursor = end
    if pool.end - cursor >= length:
        return Segment(start=cursor, length=length)
    return None


def largest_free_gap(pool: SubPoolConfig, occupied: list[tuple[int, int]]) -> int:
    """Return the longest contiguous free gap in the pool (for diagnostics)."""
    clipped: list[tuple[int, int]] = []
    for start, end in occupied:
        lo = max(start, pool.start)
        hi = min(end, pool.end)
        if hi > lo:
            clipped.append((lo, hi))
    merged = merge_intervals(clipped)
    biggest = 0
    cursor = pool.start
    for start, end in merged:
        biggest = max(biggest, start - cursor)
        cursor = max(cursor, end)
    biggest = max(biggest, pool.end - cursor)
    return biggest


def subuid_config_line(record: dict[str, Any]) -> str:
    return f"{record['account']}:{record['uid_segment']['start']}:{record['sub_count']}"


def subgid_config_line(record: dict[str, Any]) -> str:
    return f"{record['account']}:{record['gid_segment']['start']}:{record['sub_count']}"


def generated_map_text(record: dict[str, Any], *, kind: str) -> str:
    """Render the generated new-host uid_map / gid_map content."""
    if kind == POOL_UID:
        host_id = record["host_uid"]
        seg_start = record["uid_segment"]["start"]
        label = "uid_map"
        pool_env = "SUBUID_POOL"
    else:
        host_id = record["host_gid"]
        seg_start = record["gid_segment"]["start"]
        label = "gid_map"
        pool_env = "SUBGID_POOL"
    count = record["sub_count"]
    return (
        f"# 迁移页自动分配的新机 {label}（账号 {record['account']}）\n"
        f"# 容器内 0 -> 该账号宿主 {kind[-3:].upper()} {host_id}；\n"
        f"# 容器内 [1, {1 + count}) -> {pool_env} 连续号段 [{seg_start}, {seg_start + count})\n"
        f"0 {host_id} 1\n"
        f"1 {seg_start} {count}\n"
    )


def build_generated_maps(record: dict[str, Any]) -> tuple[IdMap, IdMap]:
    """Build the ``MapSet``-ready new uid/gid maps from a ledger record."""
    count = int(record["sub_count"])
    uid_map = IdMap(
        label=NEW_UID,
        ranges=(
            IdRange(inner=0, outer=int(record["host_uid"]), length=1),
            IdRange(inner=1, outer=int(record["uid_segment"]["start"]), length=count),
        ),
    )
    gid_map = IdMap(
        label=NEW_GID,
        ranges=(
            IdRange(inner=0, outer=int(record["host_gid"]), length=1),
            IdRange(inner=1, outer=int(record["gid_segment"]["start"]), length=count),
        ),
    )
    return uid_map, gid_map


def build_generated_maps_for_ticket(ticket: AllocationTicket) -> tuple[IdMap, IdMap]:
    """Build the generated new maps directly from an acquired ticket."""
    return build_generated_maps(
        {
            "account": ticket.account,
            "host_uid": ticket.host_uid,
            "host_gid": ticket.host_gid,
            "sub_count": ticket.sub_count,
            "uid_segment": ticket.uid_segment.to_dict(),
            "gid_segment": ticket.gid_segment.to_dict(),
        }
    )


class AllocationStore:
    """Persistent, thread/process-safe ledger of sub-id assignments."""

    def __init__(
        self,
        state_dir: str | Path,
        pools: dict[str, SubPoolConfig] | None = None,
    ):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "allocations.json"
        self.lock_path = self.dir / "state.lock"
        self._pools = pools or load_pool_configs()
        for kind in POOL_KINDS:
            if kind not in self._pools:
                raise AllocationRequestError(f"缺少子号池配置: {kind}")
        self._lock = threading.RLock()
        self._state = self._read_state()
        self._recover_orphaned_reservations()

    def _recover_orphaned_reservations(self) -> None:
        """Drop ``reserved`` records left by a process that died mid-job."""
        records = self._state["records"]
        orphaned = [
            account
            for account, rec in records.items()
            if isinstance(rec, dict) and rec.get("status") == "reserved"
        ]
        if not orphaned:
            return
        # The process that reserved these segments died (restart/crash); its
        # jobs are marked interrupted by JobManager.  Free the provisional
        # segments so the pool stays allocatable.
        for account in orphaned:
            records.pop(account, None)
        with self._lock, self._process_lock():
            self._write_state_locked()

    # ------------------------------------------------------------ persistence
    @contextlib.contextmanager
    def _process_lock(self) -> Iterator[None]:
        # fcntl.flock serializes separate processes (e.g. a local uvicorn and a
        # compose container sharing a data directory in edge cases).
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    def _read_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"version": 1, "records": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # A corrupt ledger must not block migrations forever; rename it
            # aside and start fresh (allocations are planner state; the
            # operator can reconcile /etc/subuid from the page history).
            backup = self.state_path.with_name(
                f"allocations.corrupt.{uuid.uuid4().hex[:8]}.json"
            )
            with contextlib.suppress(OSError):
                self.state_path.rename(backup)
            return {"version": 1, "records": {}}
        if not isinstance(data, dict) or not isinstance(data.get("records"), dict):
            return {"version": 1, "records": {}}
        return data

    def _write_state_locked(self) -> None:
        tmp = self.state_path.with_name(
            f".allocations.{uuid.uuid4().hex[:8]}.tmp"
        )
        payload = json.dumps(self._state, ensure_ascii=False, indent=2)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)

    # ---------------------------------------------------------------- queries
    @property
    def pools(self) -> dict[str, SubPoolConfig]:
        return dict(self._pools)

    def _occupied_intervals(
        self, kind: str, *, exclude_account: str | None = None
    ) -> list[tuple[int, int]]:
        key = SEGMENT_KEYS[kind]
        intervals: list[tuple[int, int]] = []
        for account, rec in self._state["records"].items():
            if exclude_account is not None and account == exclude_account:
                continue
            seg = rec.get(key)
            if isinstance(seg, dict):
                intervals.append((int(seg["start"]), int(seg["end"])))
        return intervals

    def pool_overview(self) -> list[dict[str, Any]]:
        """Pool configuration plus current occupancy for the page."""
        result: list[dict[str, Any]] = []
        for kind in POOL_KINDS:
            pool = self._pools[kind]
            key = SEGMENT_KEYS[kind]
            segments = [
                {
                    "account": account,
                    "start": rec[key]["start"],
                    "end": rec[key]["end"],
                    "length": rec[key]["length"],
                    "status": rec.get("status", "active"),
                    "sub_count": rec.get("sub_count"),
                }
                for account, rec in sorted(
                    self._state["records"].items(), key=lambda kv: kv[0]
                )
                if isinstance(rec.get(key), dict)
            ]
            used = sum(s["length"] for s in segments)
            occupied = [(s["start"], s["end"]) for s in segments]
            result.append(
                {
                    "kind": kind,
                    "label": POOL_LABELS[kind],
                    "start": pool.start,
                    "size": pool.size,
                    "end": pool.end,
                    "used_ids": used,
                    "free_ids": pool.size - used,
                    "largest_free_gap": largest_free_gap(pool, occupied),
                    "segments": segments,
                }
            )
        return result

    def list_records(self) -> list[dict[str, Any]]:
        with self._lock:
            records = [self._snapshot(rec) for rec in self._state["records"].values()]
        records.sort(key=lambda r: r.get("created_at", 0), reverse=True)
        return records

    def get_record(self, account: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._state["records"].get(account)
            return self._snapshot(rec) if rec is not None else None

    @staticmethod
    def _snapshot(rec: dict[str, Any]) -> dict[str, Any]:
        snap = dict(rec)
        snap["subuid_line"] = subuid_config_line(rec)
        snap["subgid_line"] = subgid_config_line(rec)
        snap["new_uid_map"] = generated_map_text(rec, kind=POOL_UID)
        snap["new_gid_map"] = generated_map_text(rec, kind=POOL_GID)
        return snap

    # ------------------------------------------------------------- lifecycle
    def acquire(
        self,
        *,
        account: str,
        host_uid: int,
        host_gid: int,
        sub_count: int,
    ) -> AllocationTicket:
        """Allocate (or reuse) segments for one migration request.

        Raises :class:`AllocationConflict` for a known active account whose
        parameters changed, :class:`AllocationInProgress` for a concurrent
        in-flight reservation, or :class:`SubPoolExhausted` naming the pool
        that cannot satisfy the request.
        """
        with self._lock, self._process_lock():
            records = self._state["records"]
            existing = records.get(account)
            if existing is not None:
                if existing.get("status") == "reserved":
                    raise AllocationInProgress(
                        f"账号 {account!r} 已有一个迁移任务正在进行（号段已临时预留）；"
                        "请等待该任务成功或失败释放后再提交同一账号的迁移。",
                        details=[
                            {
                                "field": "target_account",
                                "account": account,
                                "status": "reserved",
                                "job_id": existing.get("job_id"),
                            }
                        ],
                    )
                mismatch = {}
                for field, requested in (
                    ("host_uid", host_uid),
                    ("host_gid", host_gid),
                    ("sub_count", sub_count),
                ):
                    if int(existing.get(field, -1)) != int(requested):
                        mismatch[field] = {
                            "existing": existing.get(field),
                            "requested": requested,
                        }
                if mismatch:
                    raise AllocationConflict(
                        f"目标账号 {account!r} 已分配过子号段，但本次填写的 "
                        + "、".join(
                            {
                                "host_uid": "宿主 UID",
                                "host_gid": "宿主 GID",
                                "sub_count": "所需子编号数",
                            }[k]
                            for k in mismatch
                        )
                        + " 与已生效分配不一致；同一账号再次迁卷必须沿用原映射。"
                        "如确需变更，请先在目标主机调整 /etc/subuid、/etc/subgid "
                        "并由管理员清理旧分配台账。",
                        details=[
                            {
                                "field": "allocation",
                                "account": account,
                                "mismatches": mismatch,
                                "existing": {
                                    "host_uid": existing.get("host_uid"),
                                    "host_gid": existing.get("host_gid"),
                                    "sub_count": existing.get("sub_count"),
                                    "subuid_line": subuid_config_line(existing),
                                    "subgid_line": subgid_config_line(existing),
                                },
                                "requested": {
                                    "host_uid": host_uid,
                                    "host_gid": host_gid,
                                    "sub_count": sub_count,
                                },
                            }
                        ],
                    )
                ticket = AllocationTicket(
                    account=account,
                    host_uid=int(existing["host_uid"]),
                    host_gid=int(existing["host_gid"]),
                    sub_count=int(existing["sub_count"]),
                    uid_segment=Segment(
                        start=int(existing["uid_segment"]["start"]),
                        length=int(existing["uid_segment"]["length"]),
                    ),
                    gid_segment=Segment(
                        start=int(existing["gid_segment"]["start"]),
                        length=int(existing["gid_segment"]["length"]),
                    ),
                    newly_allocated=False,
                    token=str(existing.get("token") or ""),
                )
                return ticket

            # New account: allocate both pools.  The uid segment is chosen
            # first; because nothing is persisted until both succeed, a gid
            # failure needs no explicit rollback.
            uid_pool = self._pools[POOL_UID]
            gid_pool = self._pools[POOL_GID]
            uid_seg = find_free_segment(
                uid_pool, self._occupied_intervals(POOL_UID), sub_count
            )
            if uid_seg is None:
                raise self.exhaustion_error(uid_pool, sub_count)
            gid_seg = find_free_segment(
                gid_pool, self._occupied_intervals(POOL_GID), sub_count
            )
            if gid_seg is None:
                raise self.exhaustion_error(gid_pool, sub_count)

            now = time.time()
            token = uuid.uuid4().hex
            record = {
                "account": account,
                "host_uid": host_uid,
                "host_gid": host_gid,
                "sub_count": sub_count,
                "uid_segment": uid_seg.to_dict(),
                "gid_segment": gid_seg.to_dict(),
                "status": "reserved",
                "token": token,
                "job_id": None,
                "created_at": now,
                "updated_at": now,
                "committed_at": None,
                "last_job_id": None,
                "reuse_count": 0,
            }
            records[account] = record
            self._write_state_locked()
            return AllocationTicket(
                account=account,
                host_uid=host_uid,
                host_gid=host_gid,
                sub_count=sub_count,
                uid_segment=uid_seg,
                gid_segment=gid_seg,
                newly_allocated=True,
                token=token,
            )

    def commit(self, ticket: AllocationTicket, *, job_id: str) -> dict[str, Any]:
        """Mark the ticket's assignment active after a successful conversion."""
        with self._lock, self._process_lock():
            rec = self._state["records"].get(ticket.account)
            if rec is None:
                raise AllocationRequestError(
                    f"分配台账中找不到账号 {ticket.account!r} 的预留记录，无法提交。",
                    details=[{"field": "allocation", "account": ticket.account}],
                )
            now = time.time()
            rec["status"] = "active"
            rec["job_id"] = job_id
            rec["last_job_id"] = job_id
            rec["updated_at"] = now
            if rec.get("committed_at") is None:
                rec["committed_at"] = now
            if not ticket.newly_allocated:
                rec["reuse_count"] = int(rec.get("reuse_count", 0)) + 1
            self._write_state_locked()
            return self._snapshot(rec)

    def release(self, ticket: AllocationTicket) -> bool:
        """Release a newly reserved segment after conversion failure.

        Reused active assignments are never removed: a failed re-migration of
        an already-effective account must keep its mapping.
        """
        if not ticket.newly_allocated:
            return False
        with self._lock, self._process_lock():
            rec = self._state["records"].get(ticket.account)
            if rec is None or rec.get("status") != "reserved":
                return False
            self._state["records"].pop(ticket.account, None)
            self._write_state_locked()
            return True

    # ------------------------------------------------------------- diagnostics
    def exhaustion_error(self, pool: SubPoolConfig, count: int) -> SubPoolExhausted:
        """Build the pool-exhausted error with the current largest free gap."""
        occupied = self._occupied_intervals(pool.kind)
        largest = largest_free_gap(pool, occupied)
        return SubPoolExhausted(
            pool=pool.kind,
            pool_label=POOL_LABELS[pool.kind],
            start=pool.start,
            size=pool.size,
            requested=count,
            largest_gap=largest,
        )
