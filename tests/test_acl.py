"""Tests for PAX SCHILY ACL numeric-id rewriting."""

from __future__ import annotations

import pytest

from app.acl import rewrite_acl_text, rewrite_pax_acl_headers
from app.errors import UnmappedIdentity
from tests.conftest import simple_bridge

# Exact SCHILY.acl.access value captured from real GNU tar 1.34
# (tar --format=pax --acls --numeric-owner), including newline separators
# and the trailing newline.
REAL_ACCESS_ACL = (
    "user::rw-\n"
    "user:100001:r--\n"
    "group::r--\n"
    "group:100002:r-x\n"
    "mask::r-x\n"
    "other::---\n"
)

REAL_DEFAULT_ACL = (
    "user::rwx\n"
    "user:100003:rwx\n"
    "group::r-x\n"
    "group:100004:r-x\n"
    "mask::rwx\n"
    "other::---\n"
)


def bridge_uid(x: int) -> int:
    return x + 100000  # old outer 100000-range -> new 200000-range (inner 0 pivot)


def bridge_gid(x: int) -> int:
    return x + 200000  # gid layout old 100000 -> new 300000


def test_rewrite_real_gnu_access_acl_newline_style_preserved():
    out, count = rewrite_acl_text(REAL_ACCESS_ACL, bridge_uid, "data/app.conf",
                                  "SCHILY.acl.access")
    # The generic single-bridge helper remaps every numeric user/group ACE
    # (both the user and the group entry here).
    assert count == 2
    assert out.startswith("user::rw-\n")
    assert "user:200001:r--\n" in out
    # With the fixed uid-style bridge the group id is shifted by the same
    # helper; the tag-aware header pass selects the gid map and yields 300002.
    assert "group:200002:r-x\n" in out
    assert out.endswith("other::---\n")
    assert out.count("\n") == REAL_ACCESS_ACL.count("\n")


def test_tag_aware_header_rewrite_uses_uid_and_gid_maps():
    bridge = simple_bridge()  # uid +100000 pivot offset; gid +200000
    headers = {
        "SCHILY.acl.access": REAL_ACCESS_ACL,
        "SCHILY.acl.default": REAL_DEFAULT_ACL,
        "mtime": "1796676642.114",
    }
    count = rewrite_pax_acl_headers(headers, bridge, "data/sub")
    assert count == 4
    access = headers["SCHILY.acl.access"]
    assert "user:200001:r--" in access
    assert "group:300002:r-x" in access
    assert "mask::r-x" in access
    assert "other::---" in access
    default = headers["SCHILY.acl.default"]
    assert "user:200003:rwx" in default
    assert "group:300004:r-x" in default
    # Non-ACL PAX keywords are untouched.
    assert headers["mtime"] == "1796676642.114"


def test_comma_separated_and_named_entries_preserved():
    raw = "user::rwx,user:alice:r--,user:101000:r--,group::r-x,group:staff:r-x,group:101000:r-x,mask::rwx,other::---"
    headers = {"SCHILY.acl.access": raw}
    rewrite_pax_acl_headers(headers, simple_bridge(), "x")
    out = headers["SCHILY.acl.access"]
    assert out.startswith("user::rwx,")
    assert "user:alice:r--" in out          # symbolic name untouched
    assert "user:201000:r--" in out          # numeric remapped via inner pivot
    assert "group:staff:r-x" in out         # symbolic group untouched
    assert "group:301000:r-x" in out         # numeric gid remapped
    assert "mask::rwx" in out and "other::---" in out


def test_short_tag_spelling_is_supported():
    raw = "u::rwx,u:100001:r--,g::r-x,g:100002:r-x,o::---"
    headers = {"SCHILY.acl.access": raw}
    rewrite_pax_acl_headers(headers, simple_bridge(), "short")
    out = headers["SCHILY.acl.access"]
    assert "u:200001:r--" in out
    assert "g:300002:r-x" in out


def test_unmappable_acl_id_reports_path_field_and_ace():
    raw = "user::rw-\nuser:999999:r--\nother::---\n"
    headers = {"SCHILY.acl.access": raw}
    with pytest.raises(UnmappedIdentity) as ei:
        rewrite_pax_acl_headers(headers, simple_bridge(), "data/acl-bad.conf")
    err = ei.value
    assert err.identity == 999999
    assert err.path == "data/acl-bad.conf"
    assert err.field == "SCHILY.acl.access"
    assert "user:999999:r--" == err.ace
    assert err.details[0]["identity"] == 999999


def test_acl_without_numeric_ids_is_unchanged():
    raw = "user::rwx\ngroup::r-x\nother::---\n"
    headers = {"SCHILY.acl.access": raw}
    assert rewrite_pax_acl_headers(headers, simple_bridge(), "d") == 0
    assert headers["SCHILY.acl.access"] == raw
