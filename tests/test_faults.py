"""Level 2 fault knobs: each one set, and the failure asserted to surface
through ``_tick`` (never a silent success, never a cycle that dies)."""

from __future__ import annotations

import time

from fakes import FakeContainer, Rig

from autogatus.monitor import _gatus_key

EXEC_CHECK = {"autogatus.check.probe.exec": "true"}


def _check_push(cycle, container):
    """The push for ``container``'s one exec check, found through the file."""
    decl = next(d for d in cycle.external if d["name"] == f"{container}-probe")
    key = _gatus_key(decl["group"], decl["name"])
    pushes = cycle.pushes_for(key)
    assert len(pushes) == 1
    return pushes[0]


def test_stats_error_contained(tmp_path):
    bad = FakeContainer("bad")
    bad.stats_error = RuntimeError("stats timed out")
    good = FakeContainer("good")
    rig = Rig(tmp_path, [bad, good, FakeContainer("other")])
    cycle = rig.tick()
    # The failing container is still declared and still pushed, with no stats.
    assert cycle.ext("bad") is not None
    bad_pushes = [p for p in cycle.pushes if "bad" in p.key]
    assert len(bad_pushes) == 1
    assert bad_pushes[0].duration is None
    # Every other container is declared and pushed with its stats.
    for name in ("good", "other"):
        assert cycle.ext(name) is not None
        (push,) = [p for p in cycle.pushes if name in p.key]
        assert push.success is True
        assert push.duration is not None


def test_exec_error_surfaces(tmp_path):
    c = FakeContainer("svc", labels=EXEC_CHECK)
    c.exec_error = RuntimeError("no such container")
    cycle = Rig(tmp_path, [c]).tick()
    push = _check_push(cycle, "svc")
    assert push.success is False
    assert "exec error" in push.error


def test_exec_hang_bounded(tmp_path):
    c = FakeContainer("svc", labels={**EXEC_CHECK, "autogatus.check.probe.timeout": "1s"})
    c.exec_hang = True
    rig = Rig(tmp_path, [c])
    try:
        t0 = time.monotonic()
        cycle = rig.tick()
        elapsed = time.monotonic() - t0
    finally:
        c.release_hung()
    push = _check_push(cycle, "svc")
    assert push.success is False
    assert "timed out" in push.error
    # The check's own timeout is 1 s, so the hung exec must not hold the cycle
    # anywhere near the fake's 5 s hang.
    assert elapsed < 2.5
