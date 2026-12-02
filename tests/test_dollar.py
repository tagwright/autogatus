"""Level 1: every ``$`` autogatus writes reaches Gatus as a literal ``$`` (C8).

Gatus expands its environment over the whole config file, so a single ``$`` in
a label would read Gatus's own variables, its secrets included (#3493). The
renderer doubles every ``$`` in every string and map key. Over generated
payloads, the rendered text holds only even runs of ``$``, and what Gatus reads
back after its ``$$`` and env handling (``tests/gatusport.py``) parses to the
payload as it was before doubling, whatever the environment holds.
"""

from __future__ import annotations

import random

import yaml
from gatusport import PLACEHOLDER, dollar_runs, gatus_reads

from autogatus.render import render, render_stable

PIECES = ["$", "$$", "$$$", "${X}", "${SECRETX}", "$5", "${}", "${", "$X", "$_", "$*", "}"]
CHARS = list("abcXYZ019_-{}()*#@!?/ :.=\"'\\") + ["é", "\t"]
ENV_NAMES = ["X", "SECRETX", "5", "_", "*", "a", "abc", "HOME", "PATH"]


def _text(rng: random.Random) -> str:
    parts = []
    for _ in range(rng.randint(0, 6)):
        parts.append(rng.choice(PIECES) if rng.random() < 0.5 else rng.choice(CHARS))
    if rng.random() < 0.1:
        parts.append("x " * 80)  # long enough for the dumper to fold
        parts.append(rng.choice(PIECES))
    return "".join(parts)


def _endpoint(rng: random.Random) -> dict:
    ep = {
        "name": _text(rng) or "n",
        "group": _text(rng),
        "url": "http://svc/" + _text(rng),
        "interval": "60s",
        "conditions": [f"[BODY] == {_text(rng)}" for _ in range(rng.randint(1, 3))],
    }
    if rng.random() < 0.7:
        ep["headers"] = {_text(rng) or "H": _text(rng) for _ in range(rng.randint(1, 3))}
    if rng.random() < 0.5:
        ep["body"] = _text(rng)
    if rng.random() < 0.5:
        ep["alerts"] = [{"type": "custom", "description": _text(rng), "failure-threshold": 3}]
    return ep


def _external(rng: random.Random) -> dict:
    return {
        "name": _text(rng) or "n",
        "group": _text(rng),
        "token": _text(rng) or "tok",
        "heartbeat": {"interval": "90s"},
        "alerts": [{"type": "custom", "description": _text(rng)}],
    }


def _env(rng: random.Random) -> dict:
    # Values may hold anything, a $ included: nothing should be expanded.
    return {n: rng.choice(["", "hunter2", "$X", "${SECRETX}", "a b"]) for n in ENV_NAMES}


def _sorted(items: list) -> list:
    return sorted(items, key=lambda x: (x.get("group", ""), x.get("name", "")))


def test_even_runs_and_roundtrip():
    rng = random.Random(3493)
    for _ in range(400):
        endpoints = [_endpoint(rng) for _ in range(rng.randint(0, 3))]
        external = [_external(rng) for _ in range(rng.randint(0, 3))]
        flat = repr((endpoints, external))
        # Gatus maps its placeholder back to "$" whatever autogatus does, so a
        # payload holding the placeholder itself cannot round-trip (it never
        # reads a secret either). The generator never builds one.
        assert PLACEHOLDER not in flat
        expected: dict = {}
        if endpoints:
            expected["endpoints"] = _sorted(endpoints)
        if external:
            expected["external-endpoints"] = _sorted(external)
        for text in (render(endpoints, external), render_stable(endpoints, external)):
            assert all(n % 2 == 0 for n in dollar_runs(text)), text
            read = gatus_reads(text, _env(rng))
            assert "hunter2" not in read
            doc = yaml.safe_load(read)
            if not expected:
                assert doc in (None, {"endpoints": []})
                continue
            assert doc == expected, (text, read)


def test_port_matches_recorded_gatus():
    # The undoubled text the 2026-12-01 sweep fed a real Gatus with
    # SECRETX=hunter2 (b5-evidence/bugs/g_run1.out): Gatus listed these names.
    env = {"SECRETX": "hunter2"}
    assert gatus_reads("leak-${SECRETX}-end", env) == "leak-hunter2-end"
    assert gatus_reads("costs-$5-a-month", env) == "costs--a-month"
    # And with the doubling autogatus now writes, both come back verbatim.
    assert gatus_reads("leak-$${SECRETX}-end", env) == "leak-${SECRETX}-end"
    assert gatus_reads("costs-$$5-a-month", env) == "costs-$5-a-month"
