"""Streaming converter tests: identity rewrite, ACLs, content, failures."""

from __future__ import annotations

import hashlib
import tarfile

import pytest

from app.converter import convert_archive, verify_archive
from app.errors import ArchiveFormatError, UnmappedIdentity, UnsupportedArchiveMember
from app.maps import MapSet, build_bridge, parse_map_text
from tests.conftest import (
    Entry,
    build_archive,
    read_archive,
    simple_bridge,
    simple_map_set,
)

ACCESS_ACL = (
    "user::rw-\nuser:100001:r--\n"
    "group::r--\ngroup:100002:r-x\nmask::r-x\nother::---\n"
)
DEFAULT_ACL = (
    "user::rwx\nuser:100003:rwx\n"
    "group::r-x\ngroup:100004:r-x\nmask::rwx\nother::---\n"
)


def test_convert_tree_remaps_owners_acls_modes_and_content(tmp_path):
    src = tmp_path / "in.tar.gz"
    dst = tmp_path / "out.tar.gz"
    payload = b"hello-volume\n" * 100
    build_archive(src, [
        Entry("data", kind="dir", uid=100000, gid=100000, mode=0o755),
        Entry("data/app.conf", uid=100000, gid=100002, mode=0o640,
              content=payload, pax={"SCHILY.acl.access": ACCESS_ACL}),
        Entry("data/run", kind="dir", uid=100000, gid=100000, mode=0o750,
              pax={"SCHILY.acl.access": "user::rwx\ngroup::r-x\nother::---\n",
                   "SCHILY.acl.default": DEFAULT_ACL}),
        Entry("data/run/log.txt", uid=100000, gid=100000, mode=0o644,
              content=b"log line\n"),
    ])

    events = []
    result = convert_archive(
        input_path=src, output_path=dst, bridge=simple_bridge(),
        progress_cb=events.append, chunk_size=4096,
    )

    assert result.verified is True
    assert result.files == 2
    assert result.directories == 2
    assert result.members == 4
    assert result.acl_ids_remapped == 4  # 2 access ACEs + 2 default ACEs
    assert result.bytes_copied == len(payload) + len(b"log line\n")
    assert events and events[-1].fraction == 1.0

    members = read_archive(dst)
    assert set(members) == {"data", "data/app.conf", "data/run", "data/run/log.txt"}

    root = members["data"]
    assert root.uid == 200000 and root.gid == 300000
    assert root.mode == 0o755

    app = members["data/app.conf"]
    assert app.uid == 200000          # 100000 -> inner 0 -> new uid 200000
    assert app.gid == 300002          # 100002 -> inner 2 -> new gid 300002
    assert app.mode == 0o640          # permission bits preserved
    access = app.pax_headers["SCHILY.acl.access"]
    assert "user:200001:r--" in access
    assert "group:300002:r-x" in access
    assert "user::rw-" in access and "mask::r-x" in access and "other::---" in access

    run_dir = members["data/run"]
    assert run_dir.mode == 0o750
    default = run_dir.pax_headers["SCHILY.acl.default"]
    assert "user:200003:rwx" in default
    assert "group:300004:r-x" in default

    with tarfile.open(dst, mode="r:gz") as tf:
        assert tf.extractfile("data/app.conf").read() == payload
        assert tf.extractfile("data/run/log.txt").read() == b"log line\n"

    # The output must itself be a valid gzip+PAX archive.
    verify_archive(dst)


def test_large_payload_streams_with_identical_hash(tmp_path):
    src = tmp_path / "big.tar.gz"
    dst = tmp_path / "big.out.tar.gz"
    # 12 MiB deterministic content; chunk size deliberately small.
    content = bytes((i * 17 + 3) & 0xFF for i in range(12 * 1024 * 1024))
    build_archive(src, [Entry("data/blob.bin", uid=100000, gid=100000,
                              mode=0o600, content=content)])
    result = convert_archive(input_path=src, output_path=dst,
                             bridge=simple_bridge(), chunk_size=64 * 1024)
    assert result.bytes_copied == len(content)
    with tarfile.open(dst, mode="r:gz") as tf:
        out = tf.extractfile("data/blob.bin").read()
    assert hashlib.sha256(out).hexdigest() == hashlib.sha256(content).hexdigest()


def test_large_ids_use_and_rewrite_pax_uid_gid_keywords(tmp_path):
    """IDs beyond ustar's 8-octal field must travel via PAX uid/gid records."""
    old_uid = parse_map_text("0 100000 4294967295\n", "old_uid_map")
    new_uid = parse_map_text("0 200000 4294967295\n", "new_uid_map")
    old_gid = parse_map_text("0 100000 4294967295\n", "old_gid_map")
    new_gid = parse_map_text("0 300000 4294967295\n", "new_gid_map")
    maps = MapSet(old_uid=old_uid, old_gid=old_gid, new_uid=new_uid, new_gid=new_gid)
    bridge = build_bridge(maps)

    src = tmp_path / "bigids.tar.gz"
    dst = tmp_path / "bigids.out.tar.gz"
    build_archive(src, [Entry("data/f", uid=3_000_000, gid=4_000_000,
                              mode=0o644, content=b"x")])
    convert_archive(input_path=src, output_path=dst, bridge=bridge)

    members = read_archive(dst)
    f = members["data/f"]
    assert f.uid == 3_100_000   # 3_000_000 -> inner 2_900_000 -> +200000
    assert f.gid == 4_200_000
    # The PAX override keywords must agree with the header numeric fields.
    assert f.pax_headers.get("uid") == str(3_100_000)
    assert f.pax_headers.get("gid") == str(4_200_000)


def test_unmappable_owner_fails_with_path_and_number(tmp_path):
    src = tmp_path / "bad.tar.gz"
    dst = tmp_path / "bad.out.tar.gz"
    build_archive(src, [
        Entry("data", kind="dir"),
        Entry("data/secret.txt", uid=999999, gid=100000, content=b"x"),
    ])
    with pytest.raises(UnmappedIdentity) as ei:
        convert_archive(input_path=src, output_path=dst, bridge=simple_bridge())
    err = ei.value
    assert err.path == "data/secret.txt"
    assert err.field == "uid"
    assert err.identity == 999999
    assert err.map_label == "old_uid_map"
    # Structured payload is JSON-serializable for the API layer.
    payload = err.to_dict()
    assert payload["code"] == "unmapped_identity"
    assert payload["details"][0]["path"] == "data/secret.txt"


def test_unmappable_acl_id_fails_with_ace_location(tmp_path):
    src = tmp_path / "badacl.tar.gz"
    dst = tmp_path / "badacl.out.tar.gz"
    bad_acl = "user::rw-\nuser:888888:r--\nother::---\n"
    build_archive(src, [
        Entry("data/acl.conf", uid=100000, gid=100000,
              pax={"SCHILY.acl.access": bad_acl}),
    ])
    with pytest.raises(UnmappedIdentity) as ei:
        convert_archive(input_path=src, output_path=dst, bridge=simple_bridge())
    assert ei.value.path == "data/acl.conf"
    assert ei.value.field == "SCHILY.acl.access"
    assert ei.value.identity == 888888


def test_symlink_member_is_rejected(tmp_path):
    src = tmp_path / "link.tar.gz"
    dst = tmp_path / "link.out.tar.gz"
    build_archive(src, [
        Entry("data/real", content=b"real"),
        Entry("data/link", kind="symlink", linkname="real"),
    ])
    with pytest.raises(UnsupportedArchiveMember) as ei:
        convert_archive(input_path=src, output_path=dst, bridge=simple_bridge())
    assert "data/link" in ei.value.message
    assert ei.value.details[0]["path"] == "data/link"


def test_non_gzip_input_is_rejected(tmp_path):
    plain = tmp_path / "plain.tar"
    with tarfile.open(plain, mode="w") as tf:
        info = tarfile.TarInfo("a")
        info.size = 1
        tf.addfile(info, __import__("io").BytesIO(b"x"))
    with pytest.raises(ArchiveFormatError):
        convert_archive(input_path=plain, output_path=tmp_path / "o.gz",
                         bridge=simple_bridge())


def test_truncated_output_fails_verification(tmp_path):
    good = tmp_path / "good.tar.gz"
    build_archive(good, [Entry("a", content=b"abc")])
    out = tmp_path / "trunc.tar.gz"
    raw = good.read_bytes()
    out.write_bytes(raw[: len(raw) // 2])
    with pytest.raises(ArchiveFormatError):
        verify_archive(out)


def test_long_path_pax_record_is_preserved(tmp_path):
    long_name = "data/" + "x" * 120 + "/" + "f" * 120 + ".txt"
    src = tmp_path / "long.tar.gz"
    dst = tmp_path / "long.out.tar.gz"
    build_archive(src, [Entry(long_name, uid=100000, gid=100000, content=b"n")])
    convert_archive(input_path=src, output_path=dst, bridge=simple_bridge())
    members = read_archive(dst)
    assert long_name in members
    assert members[long_name].uid == 200000


def test_inner_id_space_maps_container_ids_directly_to_new_outer(tmp_path):
    """When the tar already stores container-inner ids, only the new map is used."""
    maps = simple_map_set()  # new uid 0->200000, new gid 0->300000
    bridge = build_bridge(maps, "inner")

    inner_acl = (
        "user::rwx\nuser:1:r--\ngroup::r-x\ngroup:2:r-x\n"
        "mask::rwx\nother::---\n"
    )
    src = tmp_path / "inner.tar.gz"
    dst = tmp_path / "inner.out.tar.gz"
    build_archive(src, [
        Entry("data", kind="dir", uid=0, gid=0, mode=0o755),
        Entry("data/app", uid=0, gid=0, mode=0o640, content=b"x",
              pax={"SCHILY.acl.access": inner_acl}),
    ])
    convert_archive(input_path=src, output_path=dst, bridge=bridge)

    members = read_archive(dst)
    assert members["data"].uid == 200000
    assert members["data"].gid == 300000
    acl = members["data/app"].pax_headers["SCHILY.acl.access"]
    assert "user:200001:r--" in acl   # inner uid 1 -> new outer 200001
    assert "group:300002:r-x" in acl  # inner gid 2 -> new outer 300002


def test_inner_id_space_rejects_id_outside_new_map(tmp_path):
    maps = simple_map_set()  # new ranges only cover inner [0, 65536)
    bridge = build_bridge(maps, "inner")
    src = tmp_path / "inner-bad.tar.gz"
    dst = tmp_path / "inner-bad.out.tar.gz"
    build_archive(src, [Entry("data/x", uid=70000, gid=0, content=b"x")])
    with pytest.raises(UnmappedIdentity) as ei:
        convert_archive(input_path=src, output_path=dst, bridge=bridge)
    assert ei.value.map_label == "new_uid_map"
    assert ei.value.identity == 70000
    assert ei.value.path == "data/x"

