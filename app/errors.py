"""Typed errors for the volume identity migration tool.

Every error that is expected to be reported back to the web UI carries a
stable ``code`` and, where relevant, structured details (path, field and
the unmappable numeric identity).
"""

from __future__ import annotations

from typing import Any


class MigrationError(Exception):
    """Base class for all expected, user-facing migration errors."""

    code: str = "migration_error"
    http_status: int = 400

    def __init__(self, message: str = "", *, details: list[dict[str, Any]] | None = None):
        super().__init__(message or self.__class__.__name__)
        self.message = message or self.__class__.__name__
        self.details: list[dict[str, Any]] = details or []

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


class MapParseError(MigrationError):
    """A uid_map / gid_map file is not in the expected three-column format."""

    code = "map_parse_error"


class UnmappedIdentity(MigrationError):
    """A numeric id in the archive cannot be bridged through the two maps."""

    code = "unmapped_identity"

    def __init__(
        self,
        *,
        identity: int,
        map_label: str,
        stage: str,
        path: str | None = None,
        field: str | None = None,
        ace: str | None = None,
    ):
        self.identity = identity
        self.map_label = map_label
        self.stage = stage
        self.path = path
        self.field = field
        self.ace = ace
        location = ".".join(part for part in (field, ace) if part) or "uid/gid"
        msg = (
            f"身份编号 {identity} 无法通过 {map_label}（{stage}）换算"
            + (f"，归档路径: {path}" if path else "")
            + (f"，位置: {location}" if location else "")
        )
        detail = {
            "path": path,
            "field": field,
            "ace": ace,
            "identity": identity,
            "map": map_label,
            "stage": stage,
        }
        super().__init__(msg, details=[detail])

    def with_location(self, *, path: str, field: str, ace: str | None = None) -> "UnmappedIdentity":
        """Return a copy annotated with the archive member location."""
        return UnmappedIdentity(
            identity=self.identity,
            map_label=self.map_label,
            stage=self.stage,
            path=path,
            field=field,
            ace=ace or self.ace,
        )


class UnsupportedArchiveMember(MigrationError):
    """The archive contains something other than a regular file or directory."""

    code = "unsupported_member"


class ArchiveFormatError(MigrationError):
    """The uploaded archive cannot be read as a PAX tar.gz."""

    code = "archive_format_error"


class JobNotFound(MigrationError):
    code = "job_not_found"
    http_status = 404

    def __init__(self, job_id: str):
        super().__init__(f"任务不存在: {job_id}", details=[{"job_id": job_id}])


class AllocationRequestError(MigrationError):
    """Auto-allocation form fields are missing or invalid."""

    code = "allocation_request_invalid"


class AllocationConflict(MigrationError):
    """A known account re-migrates with different UID/GID/count."""

    code = "allocation_conflict"
    http_status = 409


class AllocationInProgress(MigrationError):
    """The same account already has a reservation being converted."""

    code = "allocation_in_progress"
    http_status = 409


class SubPoolExhausted(MigrationError):
    """A configured sub-UID/sub-GID pool has no long enough free segment."""

    code = "subpool_exhausted"
    http_status = 409

    def __init__(
        self,
        *,
        pool: str,
        pool_label: str,
        start: int,
        size: int,
        requested: int,
        largest_gap: int,
    ):
        self.pool = pool
        msg = (
            f"{pool_label} 中找不到长度为 {requested} 的连续空闲号段"
            f"（池范围 [{start}, {start + size})，当前最大空闲段仅 {largest_gap}）。"
            f"请减小「所需子编号数」，或在 docker-compose.yml 中扩大 "
            f"{'SUBUID_POOL_SIZE' if pool == 'subuid' else 'SUBGID_POOL_SIZE'} "
            f"/ 调整池起始编号后重启服务。"
        )
        detail = {
            "pool": pool,
            "pool_label": pool_label,
            "start": start,
            "size": size,
            "end": start + size,
            "requested": requested,
            "largest_free_gap": largest_gap,
        }
        super().__init__(msg, details=[detail])
