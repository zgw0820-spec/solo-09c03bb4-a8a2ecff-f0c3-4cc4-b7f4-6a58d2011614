"""FastAPI application: upload migration page, job API and downloads."""

from __future__ import annotations

import contextlib
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.exception_handlers import http_exception_handler
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .config import APP_TITLE, DEFAULT_DATA_DIR
from .errors import JobNotFound, MapParseError, MigrationError
from .jobs import JobManager
from .maps import (
    ID_SPACE_MODES,
    ID_SPACE_OLD_OUTER,
    MAP_LABELS,
    NEW_GID,
    NEW_UID,
    OLD_GID,
    OLD_UID,
    MapSet,
    parse_map_text,
)
from .samples import SAMPLE_MAPS, build_sample
from .suballoc import (
    AllocationStore,
    SubPoolConfig,
    build_generated_maps_for_ticket,
    parse_allocation_form,
)

_WEB_INDEX = Path(__file__).parent / "web" / "index.html"

_MAP_UPLOAD_FIELDS = (
    (OLD_UID, "old_uid_map"),
    (OLD_GID, "old_gid_map"),
    (NEW_UID, "new_uid_map"),
    (NEW_GID, "new_gid_map"),
)

#: Target-map modes accepted by the upload form.
NEW_MAP_MODE_UPLOAD = "upload"
NEW_MAP_MODE_AUTO = "auto"
NEW_MAP_MODES = (NEW_MAP_MODE_UPLOAD, NEW_MAP_MODE_AUTO)


def create_app(
    data_dir: str | Path | None = None,
    subpools: dict[str, SubPoolConfig] | None = None,
) -> FastAPI:
    data_path = Path(data_dir or DEFAULT_DATA_DIR)
    # The ledger is constructed first so orphaned "reserved" assignments from a
    # previous process are recovered before the job manager restores jobs.
    allocator = AllocationStore(data_path / "allocations", pools=subpools)
    manager = JobManager(data_path, allocator=allocator)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        manager.shutdown()

    app = FastAPI(title=APP_TITLE, version=__version__, lifespan=lifespan)
    app.state.manager = manager
    app.state.allocator = allocator

    @app.exception_handler(MigrationError)
    async def _migration_error_handler(_request, exc: MigrationError):
        return JSONResponse(status_code=exc.http_status, content=exc.to_dict())

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(request, exc: StarletteHTTPException):
        # Keep the default shape for normal HTTP errors.
        return await http_exception_handler(request, exc)

    # ------------------------------------------------------------ page
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index() -> HTMLResponse:
        return HTMLResponse(_WEB_INDEX.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> dict:
        return {
            "ok": True,
            "service": "rootless-volume-migration",
            "version": __version__,
            "data_dir": str(manager.data_dir),
            "latest_available": manager.latest_path() is not None,
        }

    @app.get("/api/map-format")
    def map_format() -> dict:
        return {
            "format": "<container-inner-start> <host-outer-start> <length>",
            "example": "0 100000 65536",
            "comments": "Lines starting with # and blank lines are ignored; "
            "multiple extents are supported.",
            "labels": list(MAP_LABELS),
            "sample_maps": SAMPLE_MAPS,
        }

    @app.get("/api/packages")
    def packages_overview() -> dict:
        return manager.packages_overview()

    @app.get("/api/allocations")
    def allocations_overview() -> dict:
        """Configured sub-id pools and the persistent allocation ledger."""
        return {
            "pools": allocator.pool_overview(),
            "allocations": allocator.list_records(),
        }

    @app.get("/api/jobs")
    def list_jobs() -> dict:
        return {"jobs": [job.snapshot() for job in manager.list_jobs()]}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        job = manager.get(job_id)
        if job is None:
            raise JobNotFound(job_id)
        return job.snapshot()

    # ------------------------------------------------------------ upload
    @app.post("/api/jobs")
    def create_upload_job(
        archive: UploadFile = File(..., description="旧机 GNU tar 打出的 PAX tar.gz"),
        old_uid_map: UploadFile | None = File(None),
        old_gid_map: UploadFile | None = File(None),
        new_uid_map: UploadFile | None = File(None),
        new_gid_map: UploadFile | None = File(None),
        id_space: str = Form(ID_SPACE_OLD_OUTER,
                             description="old_outer=归档编号为旧机外层(默认)；inner=容器内编号"),
        new_map_mode: str = Form(NEW_MAP_MODE_UPLOAD,
                                 description="upload=上传新机四份地图(默认)；auto=按账号自动分配子 UID/GID 段"),
        target_account: str | None = Form(None),
        target_uid: str | None = Form(None),
        target_gid: str | None = Form(None),
        sub_id_count: str | None = Form(None),
    ) -> dict:
        if id_space not in ID_SPACE_MODES:
            raise MapParseError(
                f"id_space 只能是 {', '.join(ID_SPACE_MODES)}，收到 {id_space!r}。"
            )
        if new_map_mode not in NEW_MAP_MODES:
            raise MigrationError(
                f"new_map_mode 只能是 {', '.join(NEW_MAP_MODES)}，收到 {new_map_mode!r}。",
                details=[{"field": "new_map_mode", "reason": "bad_mode"}],
            )
        source_name = Path(archive.filename or "archive.tar.gz").name
        job = manager.create_job(kind="upload", source_filename=source_name)
        archive_path = job.dir / "input.tar.gz"
        ticket = None

        def _read_map_upload(upload: UploadFile | None, label: str) -> str:
            if upload is None:
                raise MigrationError(
                    f"{label} 上传内容为空，请上传迁移所需的源映射文件。",
                    details=[{"field": label, "reason": "empty"}],
                )
            raw = upload.file.read()
            if not raw:
                raise MigrationError(
                    f"{label} 上传内容为空，请上传有效的 uid_map/gid_map 文件。",
                    details=[{"field": label, "reason": "empty"}],
                )
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise MigrationError(
                    f"{label} 不是 UTF-8 文本文件: {exc}",
                    details=[{"field": label, "reason": "not_utf8"}],
                ) from exc
            (job.dir / "maps" / f"{label}.map").write_bytes(raw)
            return text

        try:
            # Stream the spooled upload to the job directory (bounded memory).
            with open(archive_path, "wb") as out:
                shutil.copyfileobj(archive.file, out, length=1 << 20)

            # Early gzip magic validation for a friendly 400, before any
            # allocation exists.
            with open(archive_path, "rb") as fh:
                if fh.read(2) != b"\x1f\x8b":
                    raise MigrationError(
                        "归档不是 gzip 压缩流（tar.gz）；请确认上传的是 GNU tar "
                        "生成的 .tar.gz / .tgz，而不是未压缩的 .tar。",
                        details=[{"field": "archive", "reason": "bad_gzip_magic"}],
                    )
            if archive_path.stat().st_size == 0:
                raise MigrationError("归档文件为空。", details=[{"field": "archive"}])

            # The old/source maps are required in both modes.
            old_uid_text = _read_map_upload(old_uid_map, OLD_UID)
            old_gid_text = _read_map_upload(old_gid_map, OLD_GID)

            if new_map_mode == NEW_MAP_MODE_UPLOAD:
                new_uid_text = _read_map_upload(new_uid_map, NEW_UID)
                new_gid_text = _read_map_upload(new_gid_map, NEW_GID)
                maps = MapSet(
                    old_uid=parse_map_text(old_uid_text, OLD_UID),
                    old_gid=parse_map_text(old_gid_text, OLD_GID),
                    new_uid=parse_map_text(new_uid_text, NEW_UID),
                    new_gid=parse_map_text(new_gid_text, NEW_GID),
                )
            else:
                # Auto mode: validate and parse the source maps first so a bad
                # map is rejected before the allocation ledger is touched.
                old_uid = parse_map_text(old_uid_text, OLD_UID)
                old_gid = parse_map_text(old_gid_text, OLD_GID)
                request = parse_allocation_form(
                    target_account=target_account,
                    target_uid=target_uid,
                    target_gid=target_gid,
                    sub_id_count=sub_id_count,
                )
                ticket = allocator.acquire(
                    account=request.account,
                    host_uid=request.host_uid,
                    host_gid=request.host_gid,
                    sub_count=request.sub_count,
                )
                new_uid_map, new_gid_map = build_generated_maps_for_ticket(ticket)
                maps = MapSet(
                    old_uid=old_uid,
                    old_gid=old_gid,
                    new_uid=new_uid_map,
                    new_gid=new_gid_map,
                )
        except MigrationError:
            # Validation/allocation failed before the worker started: release
            # any provisional segment and drop the job directory.
            if ticket is not None and ticket.newly_allocated:
                with contextlib.suppress(Exception):
                    allocator.release(ticket)
            manager.forget(job.id)
            raise

        manager.submit(job, archive_path, maps, id_space=id_space, ticket=ticket)
        return {
            "job_id": job.id,
            "status": job.status,
            "kind": "upload",
            "id_space": id_space,
            "new_map_mode": new_map_mode,
            "allocation": ticket.preview() if ticket is not None else None,
        }

    # ------------------------------------------------------------ samples
    @app.post("/api/samples")
    def create_sample_job(kind: str = Query("success", pattern="^(success|reject)$")) -> dict:
        source_name = f"sample-{kind}.tar.gz"
        job = manager.create_job(kind=f"sample-{kind}", source_filename=source_name)
        try:
            bundle = build_sample(job.dir, kind)
            maps = MapSet(
                old_uid=parse_map_text(bundle.maps[OLD_UID], OLD_UID),
                old_gid=parse_map_text(bundle.maps[OLD_GID], OLD_GID),
                new_uid=parse_map_text(bundle.maps[NEW_UID], NEW_UID),
                new_gid=parse_map_text(bundle.maps[NEW_GID], NEW_GID),
            )
        except Exception:
            manager.forget(job.id)
            raise
        manager.submit(job, bundle.archive_path, maps)
        return {"job_id": job.id, "status": job.status, "kind": kind}

    # ------------------------------------------------------------ downloads
    @app.get("/download/latest")
    def download_latest() -> FileResponse:
        path = manager.latest_path()
        if path is None:
            from fastapi import HTTPException

            raise HTTPException(
                status_code=404,
                detail="还没有成功转换的整包；请先完成一次转换。",
            )
        return FileResponse(
            path,
            media_type="application/gzip",
            filename="rootless-volume-migrated.tar.gz",
        )

    @app.get("/download/jobs/{job_id}")
    def download_job_package(job_id: str) -> FileResponse:
        path = manager.package_path(job_id)
        if path is None:
            raise JobNotFound(job_id)
        meta = manager.package_meta(job_id) or {}
        filename = meta.get("download_filename") or f"{job_id}.tar.gz"
        return FileResponse(path, media_type="application/gzip", filename=filename)

    def _download_subid_line(job_id: str, kind: str) -> PlainTextResponse:
        meta = manager.package_meta(job_id)
        allocation = (meta or {}).get("allocation")
        if not allocation:
            raise JobNotFound(job_id)
        line = allocation.get("subuid_line" if kind == "subuid" else "subgid_line")
        if not line:
            raise JobNotFound(job_id)
        return PlainTextResponse(
            line + "\n",
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{kind}"'},
        )

    @app.get("/download/jobs/{job_id}/subuid", include_in_schema=False)
    def download_subuid_config(job_id: str) -> PlainTextResponse:
        """Download the exact /etc/subuid line produced by auto allocation."""
        return _download_subid_line(job_id, "subuid")

    @app.get("/download/jobs/{job_id}/subgid", include_in_schema=False)
    def download_subgid_config(job_id: str) -> PlainTextResponse:
        """Download the exact /etc/subgid line produced by auto allocation."""
        return _download_subid_line(job_id, "subgid")

    return app


#: Module-level ASGI app used by ``uvicorn app.main:app`` and the Docker image.
app = create_app()
