"""Contracts the shipped behavior is held to (C22, #3472)."""

from __future__ import annotations

from fakes import FakeContainer, Rig


def test_exclude_is_substring(tmp_path):
    # AUTOGATUS_EXCLUDE matches by substring, as it always has (Nate's
    # 2026-10-07 "leave it" ruling): `minecraft` excludes `tailscale-minecraft`
    # and `minecraft-backup` as well as `minecraft`. A name that merely sits
    # beside them is still monitored. An exact-match rewrite fails the first
    # two assertions.
    fleet = [
        FakeContainer("minecraft"),
        FakeContainer("tailscale-minecraft"),
        FakeContainer("minecraft-backup"),
        FakeContainer("whoami"),
    ]
    rig = Rig(tmp_path, fleet, excludes=["minecraft"])
    cycle = rig.tick()
    for name in ("minecraft", "tailscale-minecraft", "minecraft-backup"):
        assert cycle.ext(name) is None, name
        assert [p for p in cycle.pushes if name in p.key] == [], name
    assert cycle.ext("whoami") is not None
    assert len([p for p in cycle.pushes if "whoami" in p.key]) == 1
