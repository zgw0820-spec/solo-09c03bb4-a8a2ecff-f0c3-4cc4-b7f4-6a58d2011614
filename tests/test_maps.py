"""Tests for uid_map/gid_map parsing and the two-hop identity bridge."""

from __future__ import annotations

import pytest

from app.errors import MapParseError, UnmappedIdentity
from app.maps import (
    NEW_GID,
    NEW_UID,
    OLD_GID,
    OLD_UID,
    MapSet,
    parse_map_text,
)
from app.samples import SAMPLE_MAPS


def test_parse_basic_triple_and_comments():
    m = parse_map_text("# comment\n\n  0   100000   65536  \n", OLD_UID)
    assert m.label == OLD_UID
    assert len(m.ranges) == 1
    r = m.ranges[0]
    assert (r.inner, r.outer, r.length) == (0, 100000, 65536)
    assert r.outer_to_inner(100000) == 0
    assert r.outer_to_inner(101234) == 1234
    assert r.inner_to_outer(1234) == 101234


def test_identity_map_full_range():
    m = parse_map_text("0 0 4294967295\n", OLD_UID)
    assert m.outer_to_inner(0) == 0
    assert m.outer_to_inner(4_294_967_294) == 4_294_967_294


def test_multiple_extents_and_non_overlap_validation():
    text = "0 1000 1\n1 100000 65535\n"
    m = parse_map_text(text, OLD_UID)
    assert m.outer_to_inner(1000) == 0
    assert m.outer_to_inner(100000) == 1
    assert m.outer_to_inner(101000) == 1001
    assert m.inner_to_outer(0) == 1000
    assert m.inner_to_outer(1) == 100000


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "# only a comment\n",
        "0 100000\n",            # missing length
        "0 100000 65536 extra",  # too many columns
        "a 100000 65536",        # non numeric
        "0 100000 0",            # zero length
        "0 100000 65536\n0 200000 10",  # overlapping inner extents
        "0 100000 65536\n50000 100000 10",  # overlapping outer extents
    ],
)
def test_parse_rejects_malformed(bad):
    with pytest.raises(MapParseError):
        parse_map_text(bad, OLD_UID)


def test_unmapped_outer_and_inner_raise_structured_error():
    old = parse_map_text("0 100000 65536\n", OLD_UID)
    with pytest.raises(UnmappedIdentity) as ei:
        old.outer_to_inner(999999)
    err = ei.value
    assert err.identity == 999999
    assert err.map_label == OLD_UID
    assert "容器内身份" in err.stage

    new = parse_map_text("0 200000 65536\n", NEW_UID)
    with pytest.raises(UnmappedIdentity) as ei2:
        new.inner_to_outer(999999)
    assert ei2.value.map_label == NEW_UID


def test_sample_map_chain_bridges_through_inner_pivot():
    """The shipped sample maps have deliberately different layouts."""
    maps = MapSet(
        old_uid=parse_map_text(SAMPLE_MAPS[OLD_UID], OLD_UID),
        old_gid=parse_map_text(SAMPLE_MAPS[OLD_GID], OLD_GID),
        new_uid=parse_map_text(SAMPLE_MAPS[NEW_UID], NEW_UID),
        new_gid=parse_map_text(SAMPLE_MAPS[NEW_GID], NEW_GID),
    )
    # host-user extent
    assert maps.bridge_uid(1000) == 2000
    assert maps.bridge_gid(1000) == 3000
    # subordinate range base
    assert maps.bridge_uid(100000) == 200000
    assert maps.bridge_gid(100000) == 300000
    # offset inside the subordinate range
    assert maps.bridge_uid(101000) == 201000
    assert maps.bridge_uid(101001) == 201001
    assert maps.bridge_uid(100001) == 200001
    assert maps.bridge_gid(100002) == 300002
    assert maps.bridge_uid(100003) == 200003
    assert maps.bridge_gid(100004) == 300004
    # The chain is not a constant delta: 1000 -> +1000, 100000 -> +100000
    assert maps.bridge_uid(1000) - 1000 != maps.bridge_uid(100000) - 100000


def test_sample_reject_id_is_unmappable():
    maps = MapSet(
        old_uid=parse_map_text(SAMPLE_MAPS[OLD_UID], OLD_UID),
        old_gid=parse_map_text(SAMPLE_MAPS[OLD_GID], OLD_GID),
        new_uid=parse_map_text(SAMPLE_MAPS[NEW_UID], NEW_UID),
        new_gid=parse_map_text(SAMPLE_MAPS[NEW_GID], NEW_GID),
    )
    with pytest.raises(UnmappedIdentity) as ei:
        maps.bridge_uid(999999)
    assert ei.value.identity == 999999
