"""Level 2 fault knobs: each one set, and the failure asserted to surface
through ``_tick`` (never a silent success, never a cycle that dies)."""

from __future__ import annotations

import logging
import pathlib
import time

from fakes import FakeContainer, FaultWriter, Rig, make_deps

from autogatus import reconcile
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


def test_write_error_surfaces(tmp_path, caplog):
    # C5, B5-P13: a failed config write is an ERROR each cycle, naming the path
    # and the error. The last file stays, the cycle's verdicts are still
    # pushed, the summary ends "config write FAILED", and nothing escapes _tick.
    caplog.set_level(logging.INFO, logger="autogatus")
    rig = Rig(tmp_path, [FakeContainer("wf-a"), FakeContainer("wf-b")], push_interval=0)
    rig.tick()
    before = pathlib.Path(rig.output).read_bytes()
    rig.client.fleet.append(FakeContainer("wf-c"))  # a change that needs a write
    rig.writer.write_error = OSError(28, "No space left on device")
    caplog.clear()
    for n in range(1, 3):
        cycle = rig.tick()
        assert pathlib.Path(rig.output).read_bytes() == before
        assert sorted(cycle.pushed_keys()) == ["wf-a_wf-a", "wf-b_wf-b", "wf-c_wf-c"]
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == n, errors
        assert rig.output in errors[-1] and "No space left on device" in errors[-1]
        summaries = [r.getMessage() for r in caplog.records if r.msg.startswith("reconcile:")]
        assert len(summaries) == n
        assert summaries[-1].endswith("config write FAILED"), summaries[-1]

    # The knob cleared, the next cycle writes the change it could not write.
    rig.writer.write_error = None
    caplog.clear()
    cycle = rig.tick()
    assert cycle.ext("wf-c") is not None
    summaries = [r.getMessage() for r in caplog.records if r.msg.startswith("reconcile:")]
    assert summaries == ["reconcile: 3 monitored, 3 pushed, 0 failed, config written"]
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


def test_write_error_is_not_a_loop_error(tmp_path, caplog):
    # Through run(): the loop does not treat a write failure as a Docker error,
    # so there is no reconnect and every cycle still pushes.
    caplog.set_level(logging.INFO, logger="autogatus")
    writer = FaultWriter(str(tmp_path / "out" / "autogatus.yaml"))
    writer.write_error = PermissionError(13, "Permission denied")
    h = make_deps(
        tmp_path,
        [FakeContainer("wf-x")],
        env={"AUTOGATUS_PUSH_INTERVAL": "0"},
        stop_after=3,
        writer=writer,
    )
    assert h.run() == 0
    assert len(h.clients) == 1, "a write failure must not reconnect"
    assert [p.key for p in h.pushers[0].pushes] == ["wf-x_wf-x"] * 3
    assert not [r for r in caplog.records if r.getMessage().startswith("loop error")]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 3


def test_real_write_failure_keeps_last_file(tmp_path, monkeypatch, caplog):
    # The real atomic write failing at its rename leaves the old file and no
    # temp file behind, and surfaces the same way.
    caplog.set_level(logging.INFO, logger="autogatus")
    rig = Rig(tmp_path, [FakeContainer("wf-r")])
    rig.tick()
    before = pathlib.Path(rig.output).read_bytes()
    rig.client.fleet.append(FakeContainer("wf-s"))

    def no_rename(src, dst):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(reconcile.os, "replace", no_rename)
    cycle = rig.tick()
    assert pathlib.Path(rig.output).read_bytes() == before
    assert sorted(p.name for p in pathlib.Path(rig.output).parent.iterdir()) == ["autogatus.yaml"]
    assert "wf-s_wf-s" in cycle.pushed_keys()
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "Read-only file system" in errors[0]


def _liveness(cycle, name):
    (push,) = [p for p in cycle.pushes if p.key == f"{name}_{name}"]
    return push


def test_unhealthy_container_pages(tmp_path):
    # #3467, M7. A running container whose HEALTHCHECK says unhealthy is pushed
    # failing with the probe's own text. Healthy and still-starting ones are not.
    # Reading the wrong key out of State (`health` for `Health`) leaves all three
    # green.
    sick = FakeContainer("sick")
    sick.health, sick.health_output = "unhealthy", "conn refused\n"
    sick.apply_health()
    well = FakeContainer("well")
    well.health = "healthy"
    well.apply_health()
    warming = FakeContainer("warming")
    warming.health = "starting"
    warming.apply_health()
    plain = FakeContainer("plain")  # no HEALTHCHECK in the image
    cycle = Rig(tmp_path, [sick, well, warming, plain]).tick()
    push = _liveness(cycle, "sick")
    assert push.success is False
    assert "unhealthy: conn refused" in push.error
    assert "health=unhealthy" in push.error
    for name in ("well", "warming", "plain"):
        assert _liveness(cycle, name).success is True, name
