#!/usr/bin/env python3
"""Measure peak RSS and throughput of the streaming converter.

Usage (from the repository root, with the project importable)::

    PYTHONPATH=. python3 scripts/measure_rss.py \
        --archive /path/big.tar.gz --output /path/big.out.tar.gz \
        --old-uid-map old_uid.map --old-gid-map old_gid.map \
        --new-uid-map new_uid.map --new-gid-map new_gid.map

Prints JSON with peak resident set size (Linux ru_maxrss, KiB), elapsed
seconds and copied payload bytes.  The converter itself never buffers a whole
member; this script is the evidence that memory stays bounded for large
files.
"""

from __future__ import annotations

import argparse
import json
import resource
import sys
import time
from pathlib import Path

# Allow running directly from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.converter import convert_archive  # noqa: E402
from app.maps import (  # noqa: E402
    NEW_GID,
    NEW_UID,
    OLD_GID,
    OLD_UID,
    MapSet,
    build_bridge,
    parse_map_file,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--old-uid-map", required=True)
    parser.add_argument("--old-gid-map", required=True)
    parser.add_argument("--new-uid-map", required=True)
    parser.add_argument("--new-gid-map", required=True)
    parser.add_argument("--chunk-size", type=int, default=1 << 20)
    args = parser.parse_args()

    maps = MapSet(
        old_uid=parse_map_file(args.old_uid_map, OLD_UID),
        old_gid=parse_map_file(args.old_gid_map, OLD_GID),
        new_uid=parse_map_file(args.new_uid_map, NEW_UID),
        new_gid=parse_map_file(args.new_gid_map, NEW_GID),
    )
    bridge = build_bridge(maps)

    last = {"events": 0}

    def progress(_p) -> None:
        last["events"] += 1

    started = time.monotonic()
    result = convert_archive(
        input_path=args.archive,
        output_path=args.output,
        bridge=bridge,
        progress_cb=progress,
        chunk_size=args.chunk_size,
    )
    elapsed = time.monotonic() - started
    peak_rss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    print(json.dumps({
        "elapsed_seconds": round(elapsed, 2),
        "payload_bytes": result.bytes_copied,
        "payload_mib": round(result.bytes_copied / (1024 * 1024), 1),
        "throughput_mib_s": round(result.bytes_copied / (1024 * 1024) / max(elapsed, 1e-9), 1),
        "peak_rss_mib": round(peak_rss_kib / 1024, 1),
        "progress_events": last["events"],
        "members": result.members,
        "verified": result.verified,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
