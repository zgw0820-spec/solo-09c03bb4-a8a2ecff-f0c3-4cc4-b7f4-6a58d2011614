"""Background conversion jobs, persistent metadata and atomic publishing.

Storage layout under ``MIGRATE_DATA_DIR`` (default ``.runtime-data/``):

    jobs/<job_id>/input.tar.gz          uploaded / generated archive
    jobs/<job_id>/maps/<label>.map      the four map files
    jobs/<job_id>/result.tar.gz.tmp     in-progress output (never served)
    jobs/<job_id>/job.json              latest job snapshot
    packages/<job_id>.tar.gz            immutable per-job result
    packages/<job_id>.json              result metadata
    packages/latest.tar.gz              atomically swapped "current package"
    packages/latest.json                pointer to the current job

The download endpoints only ever serve files from ``packages/``.  The
``latest.tar.gz`` swap is a single ``os.replace`` after the whole package has
been converted and verified, so a failed job leaves the previous package
(and every older per-job package) exactly where it was.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .converter import ConversionProgress, convert_archive
from .errors import MigrationError
from .maps import (
    ID_SPACE_OLD_OUTER,
    MapSet,
    build_bridge,
)
from .suballoc import AllocationStore, AllocationTicket

log = logging.getLogger("migration.jobs")

_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_PACKAGE_RE = re.compile(r"^([0-9a-f]{32})\.tar\.gz$")


@dataclass
class Job:
    id: str
    kind: str
    source_filename: str
    created_at: float
    dir: Path
    status: str = "queued"  # queued | running | succeeded | failed
    progress: float = 0.0
    current: str = ""
    members: int = 0
    files: int = 0
    directories: int = 0
    bytes_copied: int = 0
    error: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    allocation: dict[str, Any] | None = None
    allocation_event: str | None = None  # reserved | committed | released | reused
    started_at: float | None = None
    finished_at: float | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def update(self, **changes: Any) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self, key, value)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "job_id": self.id,
                "kind": self.kind,
                "source_filename": self.source_filename,
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "status": self.status,
                "progress": round(float(self.progress or 0.0), 3),
                "current": self.current,
                "stats": {
                    "members": self.members,
                    "files": self.files,
                    "directories": self.directories,
                    "bytes_copied": self.bytes_copied,
                },
                "error": self.error,
                "result": self.result,
                "allocation": self.allocation,
                "allocation_event": self.allocation_event,
            }


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def download_filename_for(source_filename: str) -> str:
    name = Path(source_filename or "archive.tar.gz").name
    lowered = name.lower()
    for suffix in (".tar.gz", ".tgz", ".tar"):
        if lowered.endswith(suffix):
            return f"{name[: -len(suffix)]}.remapped.tar.gz"
    return f"{name}.remapped.tar.gz"


class JobManager:
    def __init__(
        self,
        data_dir: str | Path,
        allocator: AllocationStore | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.jobs_dir = self.data_dir / "jobs"
        self.packages_dir = self.data_dir / "packages"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.packages_dir.mkdir(parents=True, exist_ok=True)
        self.allocator = allocator or AllocationStore(self.data_dir / "allocations")
        self._jobs: dict[str, Job] = {}
        self._dict_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="migrate-job")
        self._load_persisted_jobs()

    # ------------------------------------------------------------------ jobs
    def create_job(self, kind: str, source_filename: str) -> Job:
        job_id = uuid.uuid4().hex
        job_dir = self.jobs_dir / job_id
        (job_dir / "maps").mkdir(parents=True, exist_ok=True)
        job = Job(
            id=job_id,
            kind=kind,
            source_filename=source_filename or "archive.tar.gz",
            created_at=time.time(),
            dir=job_dir,
        )
        with self._dict_lock:
            self._jobs[job_id] = job
        self._write_job_json(job)
        return job

    def forget(self, job_id: str, *, remove_dir: bool = True) -> None:
        """Remove a job that failed validation before submission."""
        with self._dict_lock:
            self._jobs.pop(job_id, None)
        if remove_dir:
            shutil.rmtree(self.jobs_dir / job_id, ignore_errors=True)

    def get(self, job_id: str) -> Job | None:
        with self._dict_lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[Job]:
        with self._dict_lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)

    def submit(
        self,
        job: Job,
        archive_path: str | Path,
        maps: MapSet,
        id_space: str = ID_SPACE_OLD_OUTER,
        ticket: AllocationTicket | None = None,
    ) -> None:
        job.update(status="queued")
        if ticket is not None:
            job.update(
                allocation=ticket.preview(),
                allocation_event="reserved" if ticket.newly_allocated else "reused",
            )
        self._pool.submit(
            self._run_job, job, Path(archive_path), maps, id_space, ticket
        )

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------- execution
    def _run_job(
        self,
        job: Job,
        archive_path: Path,
        maps: MapSet,
        id_space: str = ID_SPACE_OLD_OUTER,
        ticket: AllocationTicket | None = None,
    ) -> None:
        job.update(status="running", started_at=time.time(), progress=0.0, current="准备转换")
        self._write_job_json(job)
        bridge = build_bridge(maps, id_space)
        tmp_output = job.dir / "result.tar.gz.tmp"
        allocation_payload: dict[str, Any] | None = None
        allocation_committed = False
        try:
            if tmp_output.exists():
                tmp_output.unlink()

            def on_progress(p: ConversionProgress) -> None:
                job.update(
                    progress=p.fraction,
                    current=p.current,
                    members=p.members,
                    files=p.files,
                    directories=p.directories,
                    bytes_copied=p.bytes_copied,
                )

            stats = convert_archive(
                input_path=archive_path,
                output_path=tmp_output,
                bridge=bridge,
                progress_cb=on_progress,
                verify=True,
            )

            # ---- Whole package is converted and verified: publish atomically.
            package_name = f"{job.id}.tar.gz"
            package_path = self.packages_dir / package_name
            os.replace(tmp_output, package_path)  # same filesystem

            # Conversion succeeded: make the auto-allocated segments effective
            # in the persistent ledger.  For a reused active assignment this
            # just refreshes the last job pointer.
            if ticket is not None:
                allocation_payload = self.allocator.commit(ticket, job_id=job.id)
                allocation_committed = True
                # Expose the ticket-level reuse flag to the UI/API consumers
                # (the ledger record itself only tracks reuse_count).
                allocation_payload["reused"] = not ticket.newly_allocated
                allocation_payload["newly_allocated"] = ticket.newly_allocated
                job.update(allocation=allocation_payload, allocation_event="committed")

            download_name = download_filename_for(job.source_filename)
            package_meta = {
                "job_id": job.id,
                "kind": job.kind,
                "source_filename": job.source_filename,
                "download_filename": download_name,
                "created_at": job.created_at,
                "finished_at": time.time(),
                "size": package_path.stat().st_size,
                "id_space": id_space,
                "stats": asdict(stats),
                "maps": maps.describe(),
                "allocation": allocation_payload,
            }
            _atomic_json(self.packages_dir / f"{job.id}.json", package_meta)

            # Swap the "latest" download file atomically via a same-directory
            # hardlink staging name + rename.  Previous per-job packages are
            # untouched and remain downloadable forever.
            latest_path = self.packages_dir / "latest.tar.gz"
            staging = self.packages_dir / f".latest-{job.id}.tmp"
            try:
                if staging.exists():
                    staging.unlink()
                os.link(package_path, staging)
                os.replace(staging, latest_path)
            finally:
                if staging.exists():
                    staging.unlink()

            _atomic_json(
                self.packages_dir / "latest.json",
                {"job_id": job.id, "package": package_name, "updated_at": time.time()},
            )

            result = {
                "job_id": job.id,
                "package": package_name,
                "download_url": f"/download/jobs/{job.id}",
                "latest_url": "/download/latest",
                "download_filename": download_name,
                "size": package_meta["size"],
                "stats": package_meta["stats"],
            }
            if allocation_payload is not None:
                result["allocation"] = allocation_payload
                result["subuid_download_url"] = f"/download/jobs/{job.id}/subuid"
                result["subgid_download_url"] = f"/download/jobs/{job.id}/subgid"
            job.update(
                status="succeeded",
                progress=1.0,
                current="转换完成",
                finished_at=time.time(),
                result=result,
            )
            log.info(
                "job %s succeeded: %s members, %s bytes payload, %s ACL ids%s",
                job.id, stats.members, stats.bytes_copied, stats.acl_ids_remapped,
                f", account {ticket.account} segments committed" if ticket else "",
            )
        except MigrationError as exc:
            log.warning("job %s rejected: %s", job.id, exc.code)
            self._release_ticket_after_failure(job, ticket, allocation_committed)
            job.update(
                status="failed",
                error=exc.to_dict(),
                finished_at=time.time(),
                current="",
            )
            self._unlink_quiet(tmp_output)
        except Exception as exc:  # noqa: BLE001 - record any crash for the UI
            log.exception("job %s crashed", job.id)
            self._release_ticket_after_failure(job, ticket, allocation_committed)
            job.update(
                status="failed",
                error={
                    "code": "internal_error",
                    "message": f"服务器内部错误: {type(exc).__name__}: {exc}",
                    "details": [],
                },
                finished_at=time.time(),
                current="",
            )
            self._unlink_quiet(tmp_output)
        finally:
            self._write_job_json(job)

    def _release_ticket_after_failure(
        self,
        job: Job,
        ticket: AllocationTicket | None,
        committed: bool,
    ) -> None:
        """Free segments newly reserved by this job when conversion failed.

        Reused active assignments stay in the ledger (their mapping remains
        effective for the account).
        """
        if ticket is None or committed:
            return
        try:
            released = self.allocator.release(ticket)
        except Exception:  # noqa: BLE001 - release failure must not mask the job error
            log.exception("job %s: allocation release failed for %s", job.id, ticket.account)
            return
        if released:
            log.info(
                "job %s failed: released provisional sub-id segments for account %s",
                job.id, ticket.account,
            )
            preview = dict(job.allocation or ticket.preview())
            preview["status"] = "released"
            job.update(allocation=preview, allocation_event="released")

    # ------------------------------------------------------------- persistence
    def _write_job_json(self, job: Job) -> None:
        try:
            _atomic_json(job.dir / "job.json", job.snapshot())
        except OSError:
            log.exception("failed to persist job snapshot for %s", job.id)

    def _load_persisted_jobs(self) -> None:
        if not self.jobs_dir.exists():
            return
        for job_json in self.jobs_dir.glob("*/job.json"):
            try:
                data = json.loads(job_json.read_text(encoding="utf-8"))
                job_id = data["job_id"]
                if not _JOB_ID_RE.match(job_id):
                    continue
                status = data.get("status", "queued")
                if status in ("queued", "running"):
                    # The worker thread died with the previous process.
                    data["status"] = "failed"
                    data["error"] = {
                        "code": "interrupted",
                        "message": "服务重启导致该任务中断，请重新上传或试转样例。",
                        "details": [],
                    }
                    data["finished_at"] = time.time()
                job = Job(
                    id=job_id,
                    kind=data.get("kind", "upload"),
                    source_filename=data.get("source_filename", "archive.tar.gz"),
                    created_at=data.get("created_at", time.time()),
                    dir=self.jobs_dir / job_id,
                    status=data["status"],
                    progress=data.get("progress", 0.0),
                    current=data.get("current", ""),
                    members=data.get("stats", {}).get("members", 0),
                    files=data.get("stats", {}).get("files", 0),
                    directories=data.get("stats", {}).get("directories", 0),
                    bytes_copied=data.get("stats", {}).get("bytes_copied", 0),
                    error=data.get("error"),
                    result=data.get("result"),
                    allocation=data.get("allocation"),
                    allocation_event=data.get("allocation_event"),
                    started_at=data.get("started_at"),
                    finished_at=data.get("finished_at"),
                )
                self._jobs[job_id] = job
                if status in ("queued", "running"):
                    self._write_job_json(job)
            except (OSError, json.JSONDecodeError, KeyError):
                log.warning("cannot load job snapshot %s", job_json, exc_info=True)

    # -------------------------------------------------------------- packages
    def packages_overview(self) -> dict[str, Any]:
        packages: list[dict[str, Any]] = []
        for path in self.packages_dir.glob("*.tar.gz"):
            match = _PACKAGE_RE.match(path.name)
            if not match:
                continue  # latest.tar.gz and any staging files
            job_id = match.group(1)
            meta = self.package_meta(job_id) or {}
            stat = path.stat()
            packages.append(
                {
                    "job_id": job_id,
                    "filename": path.name,
                    "download_url": f"/download/jobs/{job_id}",
                    "download_filename": meta.get("download_filename", f"{job_id}.tar.gz"),
                    "size": meta.get("size", stat.st_size),
                    "created_at": meta.get("created_at", stat.st_mtime),
                    "source_filename": meta.get("source_filename", ""),
                    "kind": meta.get("kind", ""),
                    "stats": meta.get("stats"),
                }
            )
        packages.sort(key=lambda p: p["created_at"], reverse=True)

        latest_job_id: str | None = None
        pointer = self.packages_dir / "latest.json"
        if pointer.is_file():
            try:
                latest_job_id = json.loads(pointer.read_text(encoding="utf-8")).get("job_id")
            except (OSError, json.JSONDecodeError):
                latest_job_id = None
        if latest_job_id is None and packages:
            latest_job_id = packages[0]["job_id"]

        latest_exists = (self.packages_dir / "latest.tar.gz").is_file()
        return {
            "latest_job_id": latest_job_id if latest_exists else None,
            "latest_url": "/download/latest" if latest_exists else None,
            "packages": packages,
        }

    def package_meta(self, job_id: str) -> dict[str, Any] | None:
        if not _JOB_ID_RE.match(job_id or ""):
            return None
        meta_path = self.packages_dir / f"{job_id}.json"
        if not meta_path.is_file():
            return None
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def package_path(self, job_id: str) -> Path | None:
        if not _JOB_ID_RE.match(job_id or ""):
            return None
        path = (self.packages_dir / f"{job_id}.tar.gz").resolve()
        packages_resolved = self.packages_dir.resolve()
        if not path.is_relative_to(packages_resolved) or not path.is_file():
            return None
        return path

    def latest_path(self) -> Path | None:
        path = self.packages_dir / "latest.tar.gz"
        return path if path.is_file() else None

    @staticmethod
    def _unlink_quiet(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass
