# SPDX-License-Identifier: Apache-2.0
"""What Gatus v5.36.0 does to a config file's text before it parses it, ported
for the tests (C8, item 5 of the build document's Gatus mechanics).

``config/config.go`` turns every ``$$`` into a placeholder, runs Go's
``os.ExpandEnv`` over the whole text, then turns the placeholder into a literal
``$``. ``go_expand`` is Go's ``os.Expand`` (go1.26, ``os/env.go``), which reads
bytes, and every byte it tests for is ASCII, so reading characters is the same.
"""

from __future__ import annotations

PLACEHOLDER = "__GATUS_LITERAL_DOLLAR_SIGN__"

_SPECIAL = set("*#$@!?-0123456789")


def _is_alnum(c: str) -> bool:
    return c == "_" or "0" <= c <= "9" or "a" <= c <= "z" or "A" <= c <= "Z"


def _shell_name(s: str) -> tuple[str, int]:
    """Go's ``getShellName``: the variable name after a ``$`` and how many
    characters it spans."""
    if s[0] == "{":
        if len(s) > 2 and s[1] in _SPECIAL and s[2] == "}":
            return s[1:2], 3
        for i in range(1, len(s)):
            if s[i] == "}":
                if i == 1:
                    return "", 2  # bad syntax, eat "${}"
                return s[1:i], i + 1
        return "", 1  # bad syntax, eat "${"
    if s[0] in _SPECIAL:
        return s[0:1], 1
    i = 0
    while i < len(s) and _is_alnum(s[i]):
        i += 1
    return s[:i], i


def go_expand(s: str, env: dict) -> str:
    """Go's ``os.Expand(s, os.Getenv)`` with ``env`` as the environment."""
    buf: list[str] | None = None
    i = 0
    j = 0
    while j < len(s):
        if s[j] == "$" and j + 1 < len(s):
            if buf is None:
                buf = []
            buf.append(s[i:j])
            name, w = _shell_name(s[j + 1 :])
            if name == "" and w > 0:
                pass  # invalid syntax, the characters are eaten
            elif name == "":
                buf.append(s[j])  # a $ not followed by a name stays
            else:
                buf.append(env.get(name, ""))
            j += w
            i = j + 1
        j += 1
    if buf is None:
        return s
    return "".join(buf) + s[i:]


def gatus_reads(text: str, env: dict) -> str:
    """The text Gatus parses after its ``$$`` and environment handling."""
    text = text.replace("$$", PLACEHOLDER)
    text = go_expand(text, env)
    return text.replace(PLACEHOLDER, "$")


def dollar_runs(text: str) -> list[int]:
    """The length of every maximal run of ``$`` in ``text``."""
    runs = []
    n = 0
    for c in text:
        if c == "$":
            n += 1
        elif n:
            runs.append(n)
            n = 0
    if n:
        runs.append(n)
    return runs
