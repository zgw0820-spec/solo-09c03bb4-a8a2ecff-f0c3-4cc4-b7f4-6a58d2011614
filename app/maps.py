"""Parsing and bridging of rootless-container ``uid_map`` / ``gid_map``.

File format
-----------
The four uploaded files use the standard ``/proc/<pid>/uid_map`` (or
``gid_map``) layout::

    <container-inner-start> <host-outer-start> <length>

For example ``0 100000 65536`` means container ids ``[0, 65536)`` map
bijectively to host ids ``[100000, 165536)``.  Blank lines and lines whose
first non-space character is ``#`` are ignored.  Multiple extents are
supported.

Migration chain implemented here
-------------------------------
The archive was produced by GNU tar on the *old* host, so the numeric ids
stored in it are old-host **outer** ids (the on-disk owners of the volume
files).  The conversion pivots through the portable container identity:

    old archive id (old outer)
        -- old map, reverse extent lookup --> container-inner id
        -- new map, forward extent lookup --> new-host outer id

The rewritten tar therefore carries numeric ids in the **new host outer
space**, ready for host-side restoration into the new rootless volume.  The
new rootless container's own map then presents the same in-container
identity to the application as before.

The pure functions in this module are deliberately independent of FastAPI
and tarfile so they are easy to unit-test.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .errors import MapParseError, UnmappedIdentity

#: Labels used in user-facing error payloads.
OLD_UID = "old_uid_map"
OLD_GID = "old_gid_map"
NEW_UID = "new_uid_map"
NEW_GID = "new_gid_map"

MAP_LABELS = (OLD_UID, OLD_GID, NEW_UID, NEW_GID)


@dataclass(frozen=True)
class IdRange:
    """One contiguous mapping extent ``inner[inner, inner+length)``."""

    inner: int
    outer: int
    length: int

    def __post_init__(self) -> None:
        if self.inner < 0 or self.outer < 0 or self.length <= 0:
            raise MapParseError(
                "映射区间的起始编号必须非负且长度大于 0: "
                f"inner={self.inner}, outer={self.outer}, length={self.length}"
            )

    @property
    def inner_end(self) -> int:
        return self.inner + self.length

    @property
    def outer_end(self) -> int:
        return self.outer + self.length

    def contains_outer(self, value: int) -> bool:
        return self.outer <= value < self.outer_end

    def contains_inner(self, value: int) -> bool:
        return self.inner <= value < self.inner_end

    def outer_to_inner(self, outer_id: int) -> int:
        return self.inner + (outer_id - self.outer)

    def inner_to_outer(self, inner_id: int) -> int:
        return self.outer + (inner_id - self.inner)


@dataclass(frozen=True)
class IdMap:
    """A parsed uid_map or gid_map (possibly several extents)."""

    label: str
    ranges: tuple[IdRange, ...]

    def outer_to_inner(self, outer_id: int) -> int:
        """Translate an old-host outer id to the shared container inner id."""
        for extent in self.ranges:
            if extent.contains_outer(outer_id):
                return extent.outer_to_inner(outer_id)
        raise UnmappedIdentity(
            identity=outer_id,
            map_label=self.label,
            stage="旧机外层编号 -> 容器内身份",
        )

    def inner_to_outer(self, inner_id: int) -> int:
        """Translate a container inner id to the new-host outer id."""
        for extent in self.ranges:
            if extent.contains_inner(inner_id):
                return extent.inner_to_outer(inner_id)
        raise UnmappedIdentity(
            identity=inner_id,
            map_label=self.label,
            stage="容器内身份 -> 新机外层编号",
        )

    def describe(self) -> list[dict[str, int]]:
        return [
            {"inner_start": r.inner, "outer_start": r.outer, "length": r.length}
            for r in self.ranges
        ]


def parse_map_text(text: str, label: str) -> IdMap:
    """Parse the textual content of a uid_map/gid_map file."""
    ranges: list[IdRange] = []
    seen_inner: list[tuple[int, int]] = []
    seen_outer: list[tuple[int, int]] = []

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Tolerate "key:value" style comments? No - reject clearly instead.
        tokens = line.split()
        if len(tokens) != 3 or not all(t.lstrip("+-").isdigit() for t in tokens):
            raise MapParseError(
                f"{label} 第 {line_no} 行格式无法识别: {raw_line!r}。"
                "应为三列数字：<容器内起始编号> <宿主机外层起始编号> <长度>，"
                "例如 '0 100000 65536'；以 # 开头的行是注释。"
            )
        inner_s, outer_s, length_s = tokens
        try:
            inner = int(inner_s)
            outer = int(outer_s)
            length = int(length_s)
        except ValueError as exc:  # pragma: no cover - guarded by isdigit
            raise MapParseError(f"{label} 第 {line_no} 行包含非数字编号") from exc

        extent = IdRange(inner=inner, outer=outer, length=length)

        for start, end in seen_inner:
            if inner < end and start < extent.inner_end:
                raise MapParseError(
                    f"{label} 第 {line_no} 行的容器内区间与已有区间 "
                    f"[{start}, {end}) 重叠"
                )
        for start, end in seen_outer:
            if outer < end and start < extent.outer_end:
                raise MapParseError(
                    f"{label} 第 {line_no} 行的宿主机外层区间与已有区间 "
                    f"[{start}, {end}) 重叠"
                )
        seen_inner.append((extent.inner, extent.inner_end))
        seen_outer.append((extent.outer, extent.outer_end))
        ranges.append(extent)

    if not ranges:
        raise MapParseError(
            f"{label} 中没有任何有效映射区间；请上传包含至少一行 "
            "'<容器内起始> <外层起始> <长度>' 的 uid_map/gid_map。"
        )
    return IdMap(label=label, ranges=tuple(ranges))


def parse_map_file(path: str | Path, label: str) -> IdMap:
    """Read and parse a map file from disk (UTF-8, tolerating BOM/CRLF)."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise MapParseError(f"无法读取 {label} 文件 {p}: {exc}") from exc
    return parse_map_text(text, label)


def bridge_identity(old_id: int, old_map: IdMap, new_map: IdMap) -> int:
    """Bridge one numeric id through the canonical container identity.

    ``old_id`` is an old-host outer id; the result is the corresponding
    new-host outer id.
    """
    inner_id = old_map.outer_to_inner(old_id)
    return new_map.inner_to_outer(inner_id)


@dataclass(frozen=True)
class MapSet:
    """The four maps required for one conversion job."""

    old_uid: IdMap
    old_gid: IdMap
    new_uid: IdMap
    new_gid: IdMap

    def bridge_uid(self, old_uid: int) -> int:
        return bridge_identity(old_uid, self.old_uid, self.new_uid)

    def bridge_gid(self, old_gid: int) -> int:
        return bridge_identity(old_gid, self.old_gid, self.new_gid)

    def describe(self) -> dict[str, list[dict[str, int]]]:
        return {
            OLD_UID: self.old_uid.describe(),
            OLD_GID: self.old_gid.describe(),
            NEW_UID: self.new_uid.describe(),
            NEW_GID: self.new_gid.describe(),
        }


#: Archive id spaces accepted by the upload form / CLI.
ID_SPACE_OLD_OUTER = "old_outer"
ID_SPACE_INNER = "inner"
ID_SPACE_MODES = (ID_SPACE_OLD_OUTER, ID_SPACE_INNER)


@dataclass(frozen=True)
class IdentityBridge:
    """The uid/gid translation actually applied to one conversion job."""

    uid: Callable[[int], int]
    gid: Callable[[int], int]
    mode: str

    def describe(self) -> dict[str, str]:
        return {"id_space": self.mode}


def build_bridge(maps: MapSet, id_space: str = ID_SPACE_OLD_OUTER) -> IdentityBridge:
    """Build the numeric-id bridge for the chosen archive id space.

    * ``old_outer`` (default): the tar stores old-host outer ids (GNU tar run
      on the old host against the volume directory).  Each id pivots through
      the container inner identity using the old map, then reaches the new
      host outer space through the new map.  All four maps participate.
    * ``inner``: the tar already stores container-inner ids (GNU tar run inside
      the old container / its user namespace).  Container identities are
      portable by convention, so the id is mapped straight to the new-host
      outer space with the new map.  The old maps are still parsed and stored
      for the record but do not participate in the translation.
    """
    if id_space == ID_SPACE_OLD_OUTER:
        return IdentityBridge(uid=maps.bridge_uid, gid=maps.bridge_gid, mode=id_space)
    if id_space == ID_SPACE_INNER:
        return IdentityBridge(
            uid=maps.new_uid.inner_to_outer,
            gid=maps.new_gid.inner_to_outer,
            mode=id_space,
        )
    raise MapParseError(
        f"未知的归档编号空间 {id_space!r}；可选值: {', '.join(ID_SPACE_MODES)}"
    )
