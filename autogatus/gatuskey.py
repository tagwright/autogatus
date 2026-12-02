"""Gatus v5.36.0's endpoint key, and which keys autogatus can push to.

Gatus keys every endpoint and external endpoint by ``sanitize(group) + "_" +
sanitize(name)`` (``config/key/key.go``), and an external endpoint is pushed at
``/api/v1/endpoints/<key>/external``. Gatus lowercases the key in the URL before
it compares (``config/config.go``, ``ee.Key() == strings.ToLower(key)``), so a
push reaches the endpoint only when the key autogatus sends is Gatus's key and
the URL carries it unchanged. ``gatus_key`` is that function, ported exactly,
and keys the liveness and check endpoints, the tier-1 endpoints in the collision
pass, and the store.

A key is pushable only when every character in it is proven: a push vector
recorded from a real Gatus v5.36.0 (``tests/vectors/gatus_keys_v5.36.0.json``,
recorded by ``tests/vectors/record_gatus_keys.py``) carried that character in
the URL unchanged and got a 200 (B5-P10). ``tests/test_gatuskey.py`` derives the
proven set from the vectors and checks it equals ``PROVEN_CHARS``.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("autogatus")

# Go's unicode.IsSpace, which strings.TrimSpace trims: the Latin-1 six plus NEL
# and NBSP, and the White_Space property above Latin-1. Python's str.isspace()
# also counts U+001C to U+001F, which Go keeps.
GO_SPACE = frozenset(
    "\t\n\v\f\r \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)

# The eight characters sanitize replaces with "-", one at a time. Nothing else
# is replaced, and runs are not collapsed.
REPLACED = frozenset("/_., #+&")

# Go's unicode.ToLower is the simple case mapping. Python's str.lower() is the
# full mapping, which differs only for U+0130 (Python gives "i" plus U+0307) and
# for a word-final capital sigma (lowered one character at a time, as here, no
# context applies).
_SIMPLE_LOWER = {"\u0130": "i"}


def _lower_rune(c: str) -> str:
    low = c.lower()
    if len(low) == 1:
        return low
    return _SIMPLE_LOWER.get(c, c)


def go_lower(s: str) -> str:
    """Go's ``strings.ToLower``."""
    if s.isascii():
        return s.lower()
    return "".join(_lower_rune(c) for c in s)


def go_trim_space(s: str) -> str:
    """Go's ``strings.TrimSpace``."""
    i, j = 0, len(s)
    while i < j and s[i] in GO_SPACE:
        i += 1
    while j > i and s[j - 1] in GO_SPACE:
        j -= 1
    return s[i:j]


def sanitize(s: str) -> str:
    """Gatus's ``key.sanitize``: lowercase, trim, and each of the eight
    characters in ``REPLACED`` becomes ``-``."""
    return "".join("-" if c in REPLACED else c for c in go_trim_space(go_lower(s)))


def gatus_key(group: str, name: str) -> str:
    """Gatus v5.36.0's key for an endpoint (``key.ConvertGroupAndNameToKey``)."""
    return f"{sanitize(group)}_{sanitize(name)}"


# Every character a recorded push vector carried unchanged to a 200, as
# tests/vectors/gatus_keys_v5.36.0.json proves them. tests/test_gatuskey.py
# fails if this differs from what the vectors prove, in either direction.
PROVEN_CHARS = frozenset("!$'()*-0123456789:;=@_abcdefghijklmnopqrstuvwxyz~")


def unproven_chars(key: str) -> str:
    """The characters of ``key`` no vector proves, each once, in order of first
    appearance. Empty when the key is pushable."""
    seen: list[str] = []
    for c in key:
        if c not in PROVEN_CHARS and c not in seen:
            seen.append(c)
    return "".join(seen)


def pushable(key: str) -> bool:
    """Whether autogatus may push to ``key`` (B5-P10)."""
    return not unproven_chars(key)


# C11's line for an endpoint that lost its Gatus key to another endpoint.
COLLISION_LOG = "skipped %s on %s: Gatus key %s is already used by %s on %s"


class CollisionNotes:
    """One WARN per (key, loser) for as long as the collision lasts (C11).
    ``begin`` and ``end`` bracket a cycle, and a loser not seen in a cycle is
    forgotten, so a collision that comes back warns again and a removed
    container's record goes with it."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._live: set[tuple[str, str, str]] = set()
        self._seen: set[tuple[str, str, str]] = set()

    def begin(self) -> None:
        self._seen = set()

    def skip(self, key: str, container: str, ref: str, owner: tuple[str, str]) -> None:
        tag = (key, container, ref)
        self._seen.add(tag)
        if tag in self._live:
            return
        self._live.add(tag)
        logger.warning(COLLISION_LOG, ref, container, key, owner[0], owner[1])

    def end(self) -> None:
        self._live &= self._seen


class KeyOwners:
    """Which endpoint holds each Gatus key in the file being built. Claims are
    made in survivor order, so the first claim on a key keeps it and every later
    one is skipped with its ``CollisionNotes`` line. ``owners`` maps a key to
    the ``(<group>/<name>, container)`` holding it."""

    def __init__(self, notes: CollisionNotes, claimed: dict | None = None) -> None:
        self.notes = notes
        self.owners: dict[str, tuple[str, str]] = dict(claimed or {})

    def claim(self, key: str, ref: str, container: str) -> bool:
        owner = self.owners.get(key)
        if owner is None:
            self.owners[key] = (ref, container)
            return True
        self.notes.skip(key, container, ref, owner)
        return False
