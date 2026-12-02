"""Parse time values into seconds.

Everything time-valued in autogatus takes a Go-style duration string (``30s``,
``5m``, ``1h30m``), the same format Gatus uses in its own config, so a homelab
owner never switches formats between the two. A bare number is still read as
seconds so old configs keep working.

A value is only used when it is finite, not negative and at most 30 days
(``MAX_SECONDS``). Anything else, including a value that does not parse, takes
the caller's default. A caller that names the value's ``source`` gets one WARN
per (source, value), kept for as long as the value is there.
"""

from __future__ import annotations

import logging
import math
import re

logger = logging.getLogger("autogatus")

# The ceiling on any duration autogatus reads or writes (B5-P6).
MAX_SECONDS = 30 * 24 * 3600.0

# One or more <number><unit> parts, e.g. "90s", "1h30m", "500ms". A bare number
# (no unit) is treated as seconds.
_PART = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h)?")
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "": 1.0}


def _in_bounds(seconds: float) -> bool:
    return math.isfinite(seconds) and 0.0 <= seconds <= MAX_SECONDS


def read_duration_seconds(value) -> float | None:
    """``value`` in seconds, or None when it is absent, does not parse, or is
    non-finite, negative or above ``MAX_SECONDS``."""
    s = str(value if value is not None else "").strip().lower()
    if not s:
        return None
    # A bare number stays seconds.
    try:
        bare = float(s)
    except ValueError:
        pass
    else:
        return bare if _in_bounds(bare) else None
    total = 0.0
    matched = False
    pos = 0
    for m in _PART.finditer(s):
        if m.start() != pos:  # a gap means junk between parts, reject the whole value
            return None
        pos = m.end()
        # A long digit run overflows float() to inf, which the bound catches.
        total += float(m.group(1)) * _UNIT_SECONDS[m.group(2) or ""]
        matched = True
    if not matched or pos != len(s):
        return None
    return total if _in_bounds(total) else None


def describe_bad(value, source: str, default) -> str:
    """The WARN text for a bad duration."""
    if isinstance(default, (int, float)):
        default = f"{default:g}s"
    return (
        f"invalid duration {value!r} for {source} (it must be finite, not negative "
        f"and at most 720h), using the default {default}"
    )


class DurationNotes:
    """Which bad (source, value) pairs have been warned about.

    ``owner`` is the container a label belongs to, or None for a setting.
    ``prune`` drops the pairs of containers that are gone, so a container that
    comes back with the same bad value warns again.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._seen: set[tuple] = set()

    def warn(self, source: str, value, default, owner: str | None) -> None:
        tag = (owner, source, str(value))
        if tag in self._seen:
            return
        self._seen.add(tag)
        logger.warning(describe_bad(value, source, default))

    def prune(self, present_names) -> None:
        present = set(present_names)
        self._seen = {t for t in self._seen if t[0] is None or t[0] in present}


# One per process, like the alert-drop warnings. A restart starts it empty.
duration_notes = DurationNotes()


def parse_duration_seconds(
    value, default: float, *, source: str | None = None, owner: str | None = None
) -> float:
    """Return ``value`` in seconds, or ``default`` if it is absent or invalid.

    Accepts a bare number (seconds), a single unit (``30s``, ``5m``, ``2h``,
    ``500ms``), or a compound Go duration (``1h30m``), finite, not negative and
    at most 30 days. With a ``source`` (the label or variable it came from), an
    invalid value logs one WARN per (source, value).
    """
    seconds = read_duration_seconds(value)
    if seconds is not None:
        return seconds
    if source is not None and str(value if value is not None else "").strip():
        duration_notes.warn(source, value, default, owner)
    return default
