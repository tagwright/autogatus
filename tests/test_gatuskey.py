"""Level 1: ``autogatus.gatuskey`` is Gatus v5.36.0's key, and only keys a real
Gatus answered are pushed (C9, C10, B5-P10).

The vectors in ``tests/vectors/gatus_keys_v5.36.0.json`` were recorded by
``tests/vectors/record_gatus_keys.py`` from a throwaway Gatus and the tree's own
pusher. These tests read only the JSON and never need Gatus. The request target
is re-captured here from the real ``GatusPusher`` with the installed requests and
urllib3, stopped at ``http.client``'s ``putrequest`` before any connection.
"""

from __future__ import annotations

import http.client
import json
import random
import sys
from pathlib import Path

from autogatus import gatuskey
from autogatus.gatuskey import PROVEN_CHARS, gatus_key, pushable, sanitize, unproven_chars
from autogatus.push import GatusPusher

VECTORS = Path(__file__).parent / "vectors" / "gatus_keys_v5.36.0.json"

# Written out from Gatus's config/key/key.go, not imported, so a change to the
# module's own set cannot move the test with it.
REPLACED = frozenset("/_., #+&")
# strings.TrimSpace over ASCII.
ASCII_SPACE = "\t\n\v\f\r "

# The corpus C9 names, each of which must be a recorded name.
REQUIRED = [
    "web",
    "MyApp",
    "a..b",
    "a._b",
    "redis:6379",
    "db (primary)",
    "café",
    "İstanbul",
    "x/y",
    "a&b",
    "a+b",
    "a#b",
    "a,b",
    " lead",
    "trail ",
    "a\tb",
    "100%",
    "a?b",
    "a;b",
    "a=b",
]


def _doc() -> dict:
    doc = json.loads(VECTORS.read_text())
    assert doc["gatus_image"] == "ghcr.io/twin/gatus:v5.36.0"
    assert any(d.startswith("ghcr.io/twin/gatus@sha256:") for d in doc["repo_digests"])
    assert doc["vectors"]
    for vec in doc["vectors"]:
        assert isinstance(vec["gatus_key"], str), vec
        assert vec["status"] in (200, 404), vec
    return doc


class _Captured(Exception):
    pass


def _request_target(key: str) -> str:
    """The request target ``GatusPusher.push`` puts on the wire for ``key``."""
    seen: list[str] = []
    real = http.client.HTTPConnection.putrequest

    def capture(self, method, url, *args, **kwargs):
        seen.append(url)
        raise _Captured

    http.client.HTTPConnection.putrequest = capture
    try:
        GatusPusher("http://127.0.0.1:1", "tok", timeout=1).push(key, True)
    finally:
        http.client.HTTPConnection.putrequest = real
    assert len(seen) == 1, seen
    return seen[0]


def _verbatim(vec) -> bool:
    return vec["request_target"] == f"/api/v1/endpoints/{vec['gatus_key']}/external?success=true"


def _proven_by_vectors(vectors) -> set[str]:
    """Every character of a key whose push URL carried it unchanged to a 200."""
    proven: set[str] = set()
    for vec in vectors:
        if vec["status"] == 200 and _verbatim(vec):
            proven |= set(vec["gatus_key"])
    return proven


def test_matches_vectors():
    doc = _doc()
    vectors = doc["vectors"]
    names = {v["name"] for v in vectors}
    assert set(REQUIRED) <= names, set(REQUIRED) - names
    for vec in vectors:
        key = gatus_key(vec["group"], vec["name"])
        assert key == vec["gatus_key"], (vec, key)
        target = _request_target(key)
        assert target == vec["request_target"], (vec, target)
        assert doc["push_base"] + target == vec["push_url"], vec


def _gen_ascii(rng: random.Random) -> str:
    alphabet = [chr(c) for c in range(0x00, 0x80)]
    weighted = alphabet + list(REPLACED) * 4 + [" ", "\t"] * 4
    return "".join(rng.choice(weighted) for _ in range(rng.randint(0, 24)))


def _go_trimmed(s: str) -> str:
    return s.lower().strip(ASCII_SPACE)


def test_sanitize_invariants():
    rng = random.Random(3492)
    samples = [chr(c) for c in range(0x80)] + [_gen_ascii(rng) for _ in range(5000)]
    samples += ["a" + c + "b" for c in REPLACED] + [" " + c + " " for c in REPLACED]
    for s in samples:
        trimmed = _go_trimmed(s)
        out = sanitize(s)
        # Output length equals the trimmed input's length: no run collapsing.
        assert len(out) == len(trimmed), (s, out)
        # The eight characters never survive.
        assert not set(out) & REPLACED, (s, out)
        # Every other character is kept, in place, lowercased.
        for before, after in zip(trimmed, out, strict=True):
            assert after == ("-" if before in REPLACED else before), (s, out)
        assert out == out.lower()
    # The key joins the two halves with the one "_" sanitize can never emit.
    for _ in range(500):
        g, n = _gen_ascii(rng), _gen_ascii(rng)
        assert gatus_key(g, n) == f"{sanitize(g)}_{sanitize(n)}"
        assert gatus_key(g, n).count("_") == 1


def test_go_lower_and_trim_differ_from_python_where_go_does():
    # Go lowers U+0130 to a plain "i" and lowers a capital sigma alone, where
    # Python's full mapping gives "i" plus U+0307 and a final sigma.
    assert sanitize("İstanbul") == "istanbul"
    assert sanitize("ΟΔΟΣ") == "οδοσ"
    # Go's TrimSpace keeps U+001C to U+001F, which Python's strip() removes.
    assert sanitize("\x1csep\x1f") == "\x1csep\x1f"
    assert sanitize("\xa0nbsp\u3000") == "nbsp"
    # Lowering one character at a time gives one character everywhere but
    # U+0130, so no other code point needs a simple-mapping override.
    multi = [c for c in map(chr, range(sys.maxunicode + 1)) if len(c.lower()) != 1]
    assert multi == ["İ"]


def test_unproven_rejected():
    vectors = _doc()["vectors"]
    proven = _proven_by_vectors(vectors)
    # PROVEN_CHARS is exactly what the vectors prove, in both directions.
    assert PROVEN_CHARS == frozenset(proven), (
        sorted(PROVEN_CHARS - proven),
        sorted(proven - PROVEN_CHARS),
    )
    # The rule is per character, so it must never pass a key a vector shows
    # Gatus did not answer with 200 at the URL autogatus sends.
    for vec in vectors:
        if pushable(vec["gatus_key"]):
            assert vec["status"] == 200 and _verbatim(vec), vec
    # Every printable ASCII character and a spread of others: a name holding a
    # character no vector proves gives a key that is not pushable, naming it.
    candidates = [chr(c) for c in range(0x20, 0x7F)] + ["é", "İ", "\t", "\n", "日", "\u200b"]
    for c in candidates:
        key = gatus_key("grp", f"a{c}b")
        bad = set(key) - proven
        assert pushable(key) == (not bad), (c, key)
        assert set(unproven_chars(key)) == bad, (c, key)
    assert unproven_chars("chk_café") == "é"
    assert unproven_chars("g_a?b%") == "?%"
    assert pushable("whoami_whoami") and pushable("chk_redis:6379")
    assert pushable("chk_db-(primary)")


def test_monitor_key_is_the_gatus_key():
    # B5-F7 item 14: the old import name stays, as the one key function.
    from autogatus import monitor

    assert monitor._gatus_key is gatuskey.gatus_key
