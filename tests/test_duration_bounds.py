"""Level 1: every duration autogatus parses itself is finite, not negative and at
most 30 days, or the caller's default (C6, B5-P6)."""

from __future__ import annotations

import logging
import math

import pytest

from autogatus import duration
from autogatus.duration import MAX_SECONDS, parse_duration_seconds

DEFAULT = 7.0

# Each takes the default, on the bare-number path or the unit path.
OUT_OF_BOUNDS = [
    "inf",
    "-inf",
    "nan",
    "NaN",
    "infinity",
    "1e400",
    "-5",
    "-5s",
    "745h",  # 31 days and a bit
    "720h1s",
    "2592001",
    "2592000.5",
    "1" * 400,  # bare number, float() gives inf
    "1" * 400 + "s",  # unit path, the digit run overflows to inf
    "1" * 400 + "ms",
    "9" * 309 + "h",
    "43201m",
    float("inf"),
    float("nan"),
    -1,
    10**400,
]

IN_BOUNDS = [
    ("0", 0.0),
    ("0s", 0.0),
    ("15", 15.0),
    ("2592000", 2592000.0),
    ("720h", 2592000.0),
    ("719h59m59s", 2591999.0),
    ("43200m", 2592000.0),
    ("500ms", 0.5),
    ("1h30m", 5400.0),
    (20, 20.0),
]


@pytest.mark.parametrize("value", OUT_OF_BOUNDS)
def test_finite_bounded(value):
    got = parse_duration_seconds(value, DEFAULT)
    assert got == DEFAULT, f"{value!r} -> {got!r}"


@pytest.mark.parametrize(("value", "want"), IN_BOUNDS)
def test_in_bounds_kept(value, want):
    assert parse_duration_seconds(value, DEFAULT) == want


def test_invariant_over_generated_values():
    # Whatever the input, the result is the default or a finite value in range.
    rng = __import__("random").Random(5)
    parts = ["", "0", "1", "9" * 30, "9" * 330, ".", "5", "e", "e400", "-", "inf", "nan"]
    units = ["", "ms", "s", "m", "h", "x", " "]
    for _ in range(4000):
        value = "".join(rng.choice(parts) + rng.choice(units) for _ in range(rng.randint(1, 3)))
        got = parse_duration_seconds(value, DEFAULT)
        assert got == DEFAULT or (math.isfinite(got) and 0 <= got <= MAX_SECONDS), (value, got)


def test_bad_value_warns_once_per_source_and_value(caplog):
    duration.duration_notes.reset()
    caplog.set_level(logging.WARNING, logger="autogatus")
    for _ in range(3):
        parse_duration_seconds("inf", DEFAULT, source="autogatus.snooze on dur-a", owner="dur-a")
    parse_duration_seconds("nan", DEFAULT, source="autogatus.snooze on dur-a", owner="dur-a")
    parse_duration_seconds("inf", DEFAULT, source="autogatus.snooze on dur-b", owner="dur-b")
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 3, lines
    assert all("autogatus.snooze on dur-" in m for m in lines)
    # Absent and empty values are not bad values.
    parse_duration_seconds(None, DEFAULT, source="x", owner="dur-a")
    parse_duration_seconds("  ", DEFAULT, source="x", owner="dur-a")
    assert len(caplog.records) == 3
    # Pruned to present containers: dur-a gone and back warns again.
    duration.duration_notes.prune({"dur-b"})
    parse_duration_seconds("inf", DEFAULT, source="autogatus.snooze on dur-a", owner="dur-a")
    parse_duration_seconds("inf", DEFAULT, source="autogatus.snooze on dur-b", owner="dur-b")
    assert len(caplog.records) == 4
