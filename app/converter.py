"""Streaming PAX tar.gz identity remapping engine.

Design goals
------------
* Stream both the gzip input and the gzip output: member payloads are copied
  in fixed-size chunks (default 1 MiB) and never loaded whole into memory,
  so multi-gigabyte volumes keep memory bounded.
* Rewrite only identity-bearing data:
    - ``TarInfo.uid`` / ``TarInfo.gid`` and any PAX ``uid`` / ``gid``
      override keywords (otherwise the PAX override would win on extract);
    - numeric ids inside ``SCHILY.acl.access`` / ``SCHILY.acl.default``.
  Everything else (modes, mtimes, names, link targets, xattr PAX records,
  ...) is preserved byte-for-byte at the metadata level.
* The output is written to a caller-provided temporary path.  The job layer
  only atomically publishes it after conversion *and* a full re-read
  verification succeed.
"""

from __future__ import annotations

import gzip
import os
import tarfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .acl import rewrite_pax_acl_headers
from .errors import (
    ArchiveFormatError,
    MigrationError,
    UnsupportedArchiveMember,
)
from .maps import IdentityBridge

DEFAULT_CHUNK_SIZE = 1 << 20  # 1 MiB copy chunks


@dataclass
class ConversionProgress:
    fraction: float
    current: str
    members: int
    files: int
    directories: int
    bytes_copied: int
    compressed_bytes: int
    compressed_total: int


@dataclass
class ConversionResult:
    members: int = 0
    files: int = 0
    directories: int = 0
    bytes_copied: int = 0
    acl_ids_remapped: int = 0
    output_size: int = 0
    verified: bool = False
    progress_events: int = 0


ProgressCallback = Callable[[ConversionProgress], None]


_TYPE_NAMES: dict[bytes, str] = {
    tarfile.REGTYPE: "普通文件",
    tarfile.AREGTYPE: "普通文件",
    tarfile.DIRTYPE: "目录",
    tarfile.SYMTYPE: "符号链接",
    tarfile.LNKTYPE: "硬链接",
    tarfile.CHRTYPE: "字符设备",
    tarfile.BLKTYPE: "块设备",
    tarfile.FIFOTYPE: "FIFO 管道",
    tarfile.CONTTYPE: "连续文件",
    tarfile.GNUTYPE_SPARSE: "GNU 稀疏文件",
    tarfile.XHDTYPE: "PAX 扩展头",
    tarfile.XGLTYPE: "PAX 全局头",
    tarfile.SOLARIS_XHDTYPE: "Solaris 扩展头",
}


class _CountingReader:
    """Wraps a binary file object and counts bytes pulled from it."""

    def __init__(self, raw):
        self._raw = raw
        self.bytes_read = 0

    def read(self, size: int | None = -1):
        if size is None or size < 0:
            data = self._raw.read()
        else:
            data = self._raw.read(size)
        self.bytes_read += len(data)
        return data

    def seek(self, *args):
        return self._raw.seek(*args)

    def tell(self):
        return self._raw.tell()

    def close(self):
        self._raw.close()


class _ChunkCountingReader:
    """Counts decompressed payload bytes and throttles progress callbacks."""

    def __init__(self, raw, on_chunk: Callable[[int], None], report_interval: int):
        self._raw = raw
        self._on_chunk = on_chunk
        self._interval = report_interval
        self.bytes_read = 0
        self._last_reported = 0

    def read(self, size: int | None = -1):
        data = self._raw.read(size) if size is not None and size >= 0 else self._raw.read()
        count = len(data)
        self.bytes_read += count
        if self.bytes_read - self._last_reported >= self._interval:
            self._last_reported = self.bytes_read
            self._on_chunk(self.bytes_read)
        return data

    def close(self):
        # ExFileObject is owned/closed by the tar iteration; closing here is
        # harmless but we never call it from addfile.
        close = getattr(self._raw, "close", None)
        if close is not None:
            close()


def _type_label(member: tarfile.TarInfo) -> str:
    code = member.type if isinstance(member.type, bytes) else str(member.type).encode()
    return _TYPE_NAMES.get(code, f"未知类型({code!r})")


def convert_archive(
    *,
    input_path: str | Path,
    output_path: str | Path,
    bridge: IdentityBridge,
    progress_cb: ProgressCallback | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    verify: bool = True,
) -> ConversionResult:
    """Convert one PAX tar.gz. See module docstring for the semantics."""
    input_path = Path(input_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if not input_path.is_file():
        raise ArchiveFormatError(f"找不到输入归档: {input_path}")

    compressed_total = input_path.stat().st_size
    stats = ConversionResult()
    state = {
        "current": "",
        "compressed_bytes": 0,
        "bytes_copied": 0,
    }

    def emit(fraction: float | None = None) -> None:
        if progress_cb is None:
            return
        if fraction is None:
            fraction = (
                min(0.999, state["compressed_bytes"] / compressed_total)
                if compressed_total
                else 0.0
            )
        stats.progress_events += 1
        progress_cb(
            ConversionProgress(
                fraction=max(0.0, min(1.0, fraction)),
                current=state["current"],
                members=stats.members,
                files=stats.files,
                directories=stats.directories,
                bytes_copied=state["bytes_copied"],
                compressed_bytes=state["compressed_bytes"],
                compressed_total=compressed_total,
            )
        )

    raw_in = open(input_path, "rb")
    counting_in = _CountingReader(raw_in)
    gz_in: gzip.GzipFile | None = None
    tin: tarfile.TarFile | None = None
    raw_out = None
    gz_out: gzip.GzipFile | None = None
    tout: tarfile.TarFile | None = None

    try:
        # Friendly magic check before handing off to gzip.
        magic = counting_in.read(2)
        if magic != b"\x1f\x8b":
            raise ArchiveFormatError(
                "输入文件不是 gzip 压缩流（缺少 1f 8b 魔数）；"
                "请上传 GNU tar 以 PAX 格式打出的 .tar.gz / .tgz。"
            )
        counting_in.seek(0)

        gz_in = gzip.GzipFile(fileobj=counting_in, mode="rb")
        try:
            tin = tarfile.open(fileobj=gz_in, mode="r|", format=tarfile.PAX_FORMAT)
        except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
            raise ArchiveFormatError(f"无法打开 tar.gz 输入: {exc}") from exc

        raw_out = open(output_path, "wb")
        # mtime=0 keeps the gzip header deterministic; compression level 6 is
        # the gzip default and gives a good CPU/size trade-off.
        gz_out = gzip.GzipFile(
            filename="", mode="wb", fileobj=raw_out, compresslevel=6, mtime=0
        )
        tout = tarfile.open(
            fileobj=gz_out,
            mode="w|",
            format=tarfile.PAX_FORMAT,
            copybufsize=chunk_size,
        )

        for member in tin:
            stats.members += 1
            state["current"] = member.name
            emit()

            # ---- Archive content policy: only regular files & directories.
            if member.isdir():
                stats.directories += 1
            elif member.isreg():
                stats.files += 1
            else:
                raise UnsupportedArchiveMember(
                    f"归档 {member.name} 是{_type_label(member)}，"
                    "本次迁移只接受普通文件和目录；请在旧机重新打包时排除"
                    "符号链接、设备、FIFO、稀疏文件等特殊成员。",
                    details=[
                        {
                            "path": member.name,
                            "type": _type_label(member),
                            "type_code": (
                                member.type.decode("ascii", "replace")
                                if isinstance(member.type, bytes)
                                else str(member.type)
                            ),
                        }
                    ],
                )

            if any(key.startswith("GNU.sparse") for key in member.pax_headers):
                raise UnsupportedArchiveMember(
                    f"归档 {member.name} 是 GNU 稀疏文件，流式逐块换算不支持其"
                    "稀疏编码；请用 tar 重新打包为普通文件（例如先复制到普通目录）。",
                    details=[{"path": member.name, "type": "GNU 稀疏文件"}],
                )

            # ---- Numeric owner / group through the identity bridge.
            try:
                new_uid = bridge.uid(int(member.uid))
            except MigrationError as exc:
                raise _locate(exc, member.name, "uid") from exc
            try:
                new_gid = bridge.gid(int(member.gid))
            except MigrationError as exc:
                raise _locate(exc, member.name, "gid") from exc

            member.uid = new_uid
            member.gid = new_gid

            # PAX uid/gid override keywords have priority over the ustar
            # header on extraction, so they must be rewritten as well.
            pax_headers = member.pax_headers
            if "uid" in pax_headers:
                pax_headers["uid"] = str(new_uid)
            if "gid" in pax_headers:
                pax_headers["gid"] = str(new_gid)

            # ---- Numeric ids inside access / default POSIX ACL records.
            stats.acl_ids_remapped += rewrite_pax_acl_headers(
                pax_headers, bridge, member.name
            )

            # ---- Stream payload (regular files only) in bounded chunks.
            source = None
            if member.isreg():
                extracted = tin.extractfile(member)
                if extracted is None:  # pragma: no cover - isreg guarantees one
                    raise ArchiveFormatError(f"无法读取成员数据: {member.name}")

                def _on_chunk(_done: int) -> None:
                    state["bytes_copied"] = stats.bytes_copied + _reader.bytes_read
                    state["compressed_bytes"] = counting_in.bytes_read
                    emit()

                _reader = _ChunkCountingReader(
                    extracted, _on_chunk, report_interval=max(chunk_size, 1 << 18)
                )
                source = _reader

            tout.addfile(member, source)

            if member.isreg():
                # addfile copies exactly member.size payload bytes; account for
                # the final chunk count and refresh compressed position.
                stats.bytes_copied += source.bytes_read
                state["bytes_copied"] = stats.bytes_copied
                state["compressed_bytes"] = counting_in.bytes_read
                emit(fraction=max(0.0, min(0.999, state["compressed_bytes"] / compressed_total)) if compressed_total else 0.0)

        tout.close()
        tout = None
        gz_out.close()
        gz_out = None
        raw_out.flush()
        os.fsync(raw_out.fileno())
        raw_out.close()
        raw_out = None
        tin.close()
        tin = None
        gz_in.close()
        gz_in = None
        raw_in.close()
        raw_in = None

        stats.output_size = output_path.stat().st_size
        emit(fraction=1.0)

        if verify:
            verify_archive(output_path)
            stats.verified = True

        return stats

    except MigrationError:
        # Expected, structured failure - leave the partial tmp file for the
        # job layer to remove and do not wrap it.
        raise
    except (tarfile.TarError, gzip.BadGzipFile, OSError, EOFError, zlib.error) as exc:
        raise ArchiveFormatError(
            f"转换过程中读取/写入 tar.gz 失败: {type(exc).__name__}: {exc}"
        ) from exc
    finally:
        # Best-effort cleanup of open handles on every exit path.
        for handle in (tout, gz_out, tin, gz_in, raw_out, raw_in):
            if handle is not None:
                try:
                    handle.close()
                except Exception:  # noqa: BLE001 - cleanup must not mask errors
                    pass


def _locate(exc: MigrationError, path: str, field: str) -> MigrationError:
    """Annotate a mapping error with the archive member being processed."""
    if hasattr(exc, "with_location"):
        return exc.with_location(path=path, field=field)
    exc.details.append({"path": path, "field": field})
    return exc


def verify_archive(path: str | Path) -> dict:
    """Re-read a produced archive fully to prove it is complete and valid.

    Every regular-file payload is streamed through in chunks (no whole-file
    read).  Returns a small summary.  Raises :class:`ArchiveFormatError` if
    the archive is truncated or unreadable.
    """
    path = Path(path)
    members = 0
    files = 0
    directories = 0
    payload_bytes = 0
    try:
        with tarfile.open(path, mode="r|gz") as tf:
            for member in tf:
                members += 1
                if member.isdir():
                    directories += 1
                elif member.isreg():
                    files += 1
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    while True:
                        chunk = src.read(DEFAULT_CHUNK_SIZE)
                        if not chunk:
                            break
                        payload_bytes += len(chunk)
    except (tarfile.TarError, gzip.BadGzipFile, OSError, EOFError, zlib.error) as exc:
        raise ArchiveFormatError(
            f"输出包完整性校验失败: {type(exc).__name__}: {exc}"
        ) from exc

    return {
        "members": members,
        "files": files,
        "directories": directories,
        "payload_bytes": payload_bytes,
        "size": path.stat().st_size,
    }
