"""Rewrite numeric ids inside PAX POSIX ACL records.

GNU tar stores POSIX access/default ACLs in PAX extended-header keywords
``SCHILY.acl.access`` and ``SCHILY.acl.default``.  Observed real output
(GNU tar 1.34, ``--format=pax --acls --numeric-owner``) looks like::

    SCHILY.acl.access =
        user::rw-
        user:100001:r--
        group::r--
        group:100002:r-x
        mask::r-x
        other::---

i.e. ACEs are newline separated (a trailing newline is present), each ACE is
``<tag>:<id>:<perms>`` with an empty id for the base entries.  Other
producers may join ACEs with commas, so both separators are accepted and the
original separator style (including a trailing separator) is preserved.

Only *numeric* user/group ids are remapped -- user ACEs through the uid map
chain and group ACEs through the gid map chain.  Symbolic names such as
``user:alice:r--`` are left untouched because the task asks for numeric
identity conversion and no name database is part of the input.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from .errors import UnmappedIdentity

#: PAX keywords carrying the access ACL and the default ACL.
ACL_KEYWORDS = ("SCHILY.acl.access", "SCHILY.acl.default")

_USER_TAGS = {"user", "u"}
_GROUP_TAGS = {"group", "g"}

#: An ACE with three colon fields: tag : id-field : perms.
_ACE_3 = re.compile(r"^([^:]+):([^:]*):(\S*)$")
#: An ACE with two colon fields (tag : perms) for producers that omit ids.
_ACE_2 = re.compile(r"^([^:]+):(\S+)$")
_NUMERIC_ID = re.compile(r"^\d+$")

Bridge = Callable[[int], int]


def rewrite_acl_text(
    raw: str,
    bridge: Bridge,
    path: str,
    keyword: str,
) -> tuple[str, int]:
    """Rewrite numeric ids in an ACL string using one fixed bridge.

    The bridge is selected by the caller (e.g. a uid-only mapping).  This
    helper is also convenient for unit tests.  Separators (newline/comma)
    and trailing separators are preserved.
    """
    pieces = re.split(r"([\n,])", raw)
    remapped = 0
    for index in range(0, len(pieces), 2):
        new_ace, count = _rewrite_ace_with_bridge(
            pieces[index], bridge, path, keyword
        )
        pieces[index] = new_ace
        remapped += count
    return "".join(pieces), remapped


def _rewrite_ace_with_bridge(
    ace: str, bridge: Bridge, path: str, keyword: str
) -> tuple[str, int]:
    if not ace:
        return ace, 0

    match = _ACE_3.match(ace)
    if match:
        tag, id_field, perms = match.groups()
    else:
        match2 = _ACE_2.match(ace)
        if not match2:
            # Unrecognised ACE spelling: preserve verbatim rather than risk
            # corrupting the ACL.
            return ace, 0
        tag, perms = match2.groups()
        id_field = None

    tag_lower = tag.strip().lower()
    if tag_lower not in _USER_TAGS and tag_lower not in _GROUP_TAGS:
        # mask / other / unknown tags never carry a user/group numeric id.
        return ace, 0
    if id_field is None or not _NUMERIC_ID.match(id_field):
        # Empty id (base ACE) or a symbolic name: nothing numeric to remap.
        return ace, 0

    old_id = int(id_field)
    try:
        new_id = bridge(old_id)
    except UnmappedIdentity as exc:
        raise exc.with_location(path=path, field=keyword, ace=ace) from exc

    return f"{tag}:{new_id}:{perms}", 1


def rewrite_pax_acl_headers(pax_headers: dict[str, str], bridge, path: str) -> int:
    """Rewrite both ACL keywords in one member's PAX header dictionary.

    User ACEs are bridged with the uid translation, group ACEs with the gid
    translation (the :class:`~app.maps.IdentityBridge` selects the mapping
    chain).  Returns the total number of numeric ACE ids remapped.
    """
    total = 0
    for keyword in ACL_KEYWORDS:
        value = pax_headers.get(keyword)
        if value is None:
            continue
        new_value, count = _rewrite_tag_aware(value, bridge, path, keyword)
        pax_headers[keyword] = new_value
        total += count
    return total


def _rewrite_tag_aware(
    raw: str, bridge, path: str, keyword: str
) -> tuple[str, int]:
    """Split the ACL string and pick uid/gid bridge per ACE tag."""
    pieces = re.split(r"([\n,])", raw)
    remapped = 0
    for index in range(0, len(pieces), 2):
        ace = pieces[index]
        if not ace:
            continue

        match = _ACE_3.match(ace)
        if match:
            tag, id_field, perms = match.groups()
        else:
            match2 = _ACE_2.match(ace)
            if not match2:
                continue
            tag, perms = match2.groups()
            id_field = None

        tag_lower = tag.strip().lower()
        if tag_lower in _USER_TAGS:
            translate = bridge.uid
        elif tag_lower in _GROUP_TAGS:
            translate = bridge.gid
        else:
            continue

        if id_field is None or not _NUMERIC_ID.match(id_field):
            continue

        old_id = int(id_field)
        try:
            new_id = translate(old_id)
        except UnmappedIdentity as exc:
            raise exc.with_location(path=path, field=keyword, ace=ace) from exc

        pieces[index] = f"{tag}:{new_id}:{perms}"
        remapped += 1
    return "".join(pieces), remapped
