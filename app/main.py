"""FastAPI application: upload migration page, job API and downloads."""

from __future__ import annotations

import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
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

_WEB_INDEX = Path(__file__).parent / "web" / "index.html"

_MAP_UPLOAD_FIELDS = (
    (OLD_UID, "old_uid_map"),
    (OLD_GID, "old_gid_map"),
    (NEW_UID, "new_uid_map"),
    (NEW_GID, "new_gid_map"),
)


def create_app(data_dir: str | Path | None = None) -> FastAPI:
    manager = JobManager(data_dir or DEFAULT_DATA_DIR)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        manager.shutdown()

    app = FastAPI(title=APP_TITLE, version=__version__, lifespan=lifespan)
    app.state.manager = manager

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
        old_uid_map: UploadFile = File(...),
        old_gid_map: UploadFile = File(...),
        new_uid_map: UploadFile = File(...),
        new_gid_map: UploadFile = File(...),
        id_space: str = Form(ID_SPACE_OLD_OUTER,
                             description="old_outer=归档编号为旧机外层(默认)；inner=容器内编号"),
    ) -> dict:
        if id_space not in ID_SPACE_MODES:
            raise MapParseError(
                f"id_space 只能是 {', '.join(ID_SPACE_MODES)}，收到 {id_space!r}。"
            )
        source_name = Path(archive.filename or "archive.tar.gz").name
        job = manager.create_job(kind="upload", source_filename=source_name)
        archive_path = job.dir / "input.tar.gz"
        try:
            # Stream the spooled upload to the job directory (bounded memory).
            with open(archive_path, "wb") as out:
                shutil.copyfileobj(archive.file, out, length=1 << 20)

            map_texts: dict[str, str] = {}
            uploads = {
                OLD_UID: old_uid_map,
                OLD_GID: old_gid_map,
                NEW_UID: new_uid_map,
                NEW_GID: new_gid_map,
            }
            for label, _field in _MAP_UPLOAD_FIELDS:
                upload = uploads[label]
                raw = upload.file.read()
                if not raw:
                    raise MigrationError(
                        f"{label} 上传内容为空，请上传两端的 uid_map/gid_map 文件。",
                        details=[{"field": label, "reason": "empty"}],
                    )
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise MigrationError(
                        f"{label} 不是 UTF-8 文本文件: {exc}",
                        details=[{"field": label, "reason": "not_utf8"}],
                    ) from exc
                map_texts[label] = text
                (job.dir / "maps" / f"{label}.map").write_bytes(raw)

            # Early gzip magic validation for a friendly 400.
            with open(archive_path, "rb") as fh:
                if fh.read(2) != b"\x1f\x8b":
                    raise MigrationError(
                        "归档不是 gzip 压缩流（tar.gz）；请确认上传的是 GNU tar "
                        "生成的 .tar.gz / .tgz，而不是未压缩的 .tar。",
                        details=[{"field": "archive", "reason": "bad_gzip_magic"}],
                    )
            if archive_path.stat().st_size == 0:
                raise MigrationError("归档文件为空。", details=[{"field": "archive"}])

            maps = MapSet(
                old_uid=parse_map_text(map_texts[OLD_UID], OLD_UID),
                old_gid=parse_map_text(map_texts[OLD_GID], OLD_GID),
                new_uid=parse_map_text(map_texts[NEW_UID], NEW_UID),
                new_gid=parse_map_text(map_texts[NEW_GID], NEW_GID),
            )
        except MigrationError:
            # Validation failed before the worker started: drop the job dir.
            manager.forget(job.id)
            raise

        manager.submit(job, archive_path, maps, id_space=id_space)
        return {"job_id": job.id, "status": job.status, "kind": "upload",
                "id_space": id_space}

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

    return app


#: Module-level ASGI app used by ``uvicorn app.main:app`` and the Docker image.
app = create_app()
