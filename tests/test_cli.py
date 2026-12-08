"""Tests for the ``python -m app.cli convert`` entry point."""

from __future__ import annotations

import json

import pytest

from app.cli import main
from tests.conftest import (
    SIMPLE_MAPS_TEXT,
    Entry,
    build_archive,
)
from app.maps import NEW_GID, NEW_UID, OLD_GID, OLD_UID


def _write_maps(dir_path):
    paths = {}
    for label, text in SIMPLE_MAPS_TEXT.items():
        p = dir_path / f"{label}.map"
        p.write_text(text, encoding="utf-8")
        paths[label] = p
    return paths


def test_cli_convert_success_json(tmp_path, capsys):
    maps = _write_maps(tmp_path)
    archive = build_archive(tmp_path / "in.tar.gz", [
        Entry("data", kind="dir", uid=100000, gid=100000, mode=0o755),
        Entry("data/f", uid=100000, gid=100000, content=b"cli\n"),
    ])
    output = tmp_path / "out.tar.gz"

    rc = main([
        "convert", "--archive", str(archive),
        "--old-uid-map", str(maps[OLD_UID]),
        "--old-gid-map", str(maps[OLD_GID]),
        "--new-uid-map", str(maps[NEW_UID]),
        "--new-gid-map", str(maps[NEW_GID]),
        "--output", str(output), "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["stats"]["verified"] is True
    assert output.is_file()


def test_cli_convert_rejection_exit_2_and_no_output(tmp_path, capsys):
    maps = _write_maps(tmp_path)
    archive = build_archive(tmp_path / "bad.tar.gz", [
        Entry("data/f", uid=999999, gid=100000, content=b"x"),
    ])
    output = tmp_path / "partial.tar.gz"

    rc = main([
        "convert", "--archive", str(archive),
        "--old-uid-map", str(maps[OLD_UID]),
        "--old-gid-map", str(maps[OLD_GID]),
        "--new-uid-map", str(maps[NEW_UID]),
        "--new-gid-map", str(maps[NEW_GID]),
        "--output", str(output),
    ])
    assert rc == 2
    captured = capsys.readouterr()
    error = json.loads(captured.err)
    assert error["code"] == "unmapped_identity"
    assert error["details"][0]["identity"] == 999999
    assert not output.exists()  # partial output removed by the CLI


def test_cli_inner_id_space_flag(tmp_path, capsys):
    maps = _write_maps(tmp_path)
    archive = build_archive(tmp_path / "inner.tar.gz", [
        Entry("data/f", uid=0, gid=0, content=b"x"),
    ])
    output = tmp_path / "inner.out.tar.gz"
    rc = main([
        "convert", "--archive", str(archive),
        "--old-uid-map", str(maps[OLD_UID]),
        "--old-gid-map", str(maps[OLD_GID]),
        "--new-uid-map", str(maps[NEW_UID]),
        "--new-gid-map", str(maps[NEW_GID]),
        "--output", str(output), "--id-space", "inner", "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["id_space"] == "inner"

    import tarfile
    with tarfile.open(output, "r:gz") as tf:
        assert tf.getmember("data/f").uid == 200000
