#!/usr/bin/env python3
"""Refuse a release unless the live harness passed every scenario.

Reads test/integration/LAST-RUN and checks the lines under `operator_run:`.
The harness writes the file even on a failed run, with the failing scenario
reading FAIL and every later one `not run`, so the release check has to read
the results and not only the sha. The release is refused unless there is at
least one scenario line and every one reads `pass`.

Standard library only. Exits 0 when accepted. Otherwise it prints one
`::error::` line per problem, in the form GitHub Actions shows, and exits 1.
"""

from __future__ import annotations

import re
import sys

SCENARIO = re.compile(r"^\s+(\S+):\s+(.*?)\s*(?:#.*)?$")


def check(text: str) -> list[str]:
    """Return the error messages, empty when the run is accepted."""
    in_section = False
    seen = False
    errors: list[str] = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            in_section = line.strip() == "operator_run:"
            continue
        if not in_section:
            continue
        m = SCENARIO.match(line)
        if not m:
            continue
        seen = True
        if m.group(2) != "pass":
            errors.append(
                f"scenario {m.group(1)} reads '{m.group(2)}' in test/integration/LAST-RUN, "
                "every scenario must read pass"
            )
    if not seen:
        errors.append("test/integration/LAST-RUN has no scenario lines under operator_run:")
    return errors


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else "test/integration/LAST-RUN"
    with open(path, encoding="utf-8") as f:
        errors = check(f.read())
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
