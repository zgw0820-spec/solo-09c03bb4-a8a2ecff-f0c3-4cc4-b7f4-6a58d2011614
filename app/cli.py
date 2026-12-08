"""Command-line wrapper around the streaming converter.

Example:

    python -m app.cli convert \\
        --archive volume.tar.gz \\
        --old-uid-map old_uid.map --old-gid-map old_gid.map \\
        --new-uid-map new_uid.map --new-gid-map new_gid.map \\
        --output volume.new-host.tar.gz --json

Exit code 0 on success; exit code 2 when the archive cannot be converted
(e.g. an unmappable identity), with a structured JSON error on stderr.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .converter import convert_archive
from .errors import MigrationError
from .maps import (
    ID_SPACE_MODES,
    ID_SPACE_OLD_OUTER,
    NEW_GID,
    NEW_UID,
    OLD_GID,
    OLD_UID,
    MapSet,
    build_bridge,
    parse_map_file,
)

_MAP_ARGS = (
    ("--old-uid-map", OLD_UID),
    ("--old-gid-map", OLD_GID),
    ("--new-uid-map", NEW_UID),
    ("--new-gid-map", NEW_GID),
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="按两端 uid_map/gid_map 换算 PAX tar.gz 中的数字属主与 POSIX ACL。",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    convert = sub.add_parser("convert", help="转换一个 tar.gz 归档")
    convert.add_argument("--archive", required=True, help="旧机 GNU tar 生成的 PAX tar.gz")
    for flag, label in _MAP_ARGS:
        convert.add_argument(flag, required=True, help=f"{label} 文件路径")
    convert.add_argument("--output", "-o", required=True, help="输出 tar.gz 路径（先写临时文件，成功后可自行替换）")
    convert.add_argument(
        "--id-space", choices=ID_SPACE_MODES, default=ID_SPACE_OLD_OUTER,
        help="归档编号空间：old_outer=旧机外层编号经两端 map 桥接（默认）；"
             "inner=归档已是容器内编号，仅经新机 map 换算到新机外层",
    )
    convert.add_argument("--no-verify", action="store_true", help="跳过输出包回读校验")
    convert.add_argument("--json", action="store_true", help="以 JSON 打印结果")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command != "convert":  # pragma: no cover - argparse enforces
        return 2

    maps = MapSet(
        old_uid=parse_map_file(args.old_uid_map, OLD_UID),
        old_gid=parse_map_file(args.old_gid_map, OLD_GID),
        new_uid=parse_map_file(args.new_uid_map, NEW_UID),
        new_gid=parse_map_file(args.new_gid_map, NEW_GID),
    )
    bridge = build_bridge(maps, args.id_space)

    try:
        result = convert_archive(
            input_path=args.archive,
            output_path=args.output,
            bridge=bridge,
            verify=not args.no_verify,
        )
    except MigrationError as exc:
        # Remove the partial output so callers never mistake it for a result.
        try:
            Path(args.output).unlink()
        except OSError:
            pass
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    payload = {
        "ok": True,
        "id_space": args.id_space,
        "output": str(Path(args.output).resolve()),
        "stats": asdict(result),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"转换完成: {args.output}\n"
            f"  成员 {result.members}（普通文件 {result.files}，目录 {result.directories}）\n"
            f"  载荷字节 {result.bytes_copied}，ACL 数字条目换算 {result.acl_ids_remapped} 个\n"
            f"  输出大小 {result.output_size} 字节，回读校验: {'通过' if result.verified else '跳过'}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
