"""Level 2 wiring for the performance step: the checks of a cycle run after its
liveness pushes (C23, #3495)."""

from __future__ import annotations

import logging
import threading
import time

from fakes import FakeContainer, Rig, RunCheckSpy

from autogatus import monitor as monitor_mod
from autogatus.health import Verdict

PROBE = "autogatus.check.probe.exec"
TIMEOUT = "autogatus.check.probe.timeout"


def _messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "autogatus"]


def test_liveness_before_checks(tmp_path):
    # The R2 shape: an exec check that takes a while (1.5 s here, 6 s in the
    # sweep) must not delay any liveness push. The recorded time of each push
    # says when it left, and the check's own endpoint is pushed after.
    slow = FakeContainer("slow", labels={PROBE: "true", TIMEOUT: "1h"})
    slow.exec_hang = True
    fleet = [slow, FakeContainer("a"), FakeContainer("b")]
    rig = Rig(tmp_path, fleet)
    sent: list[tuple[str, float]] = []
    inner = rig.pusher.push

    def recording(key, success, error="", duration=None):
        sent.append((key, time.monotonic()))
        return inner(key, success, error, duration)

    rig.pusher.push = recording  # type: ignore[method-assign]
    timer = threading.Timer(1.5, slow.release_hung)
    t0 = time.monotonic()
    timer.start()
    try:
        cycle = rig.tick()
    finally:
        timer.cancel()
        slow.release_hung()
    total = time.monotonic() - t0
    assert total >= 1.4  # the check really did take its time
    liveness = {"slow_slow", "a_a", "b_b"}
    live_sent = [(k, t) for k, t in sent if k in liveness]
    assert {k for k, _ in live_sent} == liveness
    assert all(t - t0 < 0.9 for _, t in live_sent), [(k, t - t0) for k, t in live_sent]
    check_keys = [k for k, _ in sent if k not in liveness]
    assert len(check_keys) == 1
    # Every liveness push is ahead of the check's.
    order = [k for k, _ in sent]
    assert order.index(check_keys[0]) == len(order) - 1
    assert len(cycle.pushes) == 4


def test_check_endpoint_declared_before_push(tmp_path):
    # Check endpoints are declared in the same write as the liveness ones, before
    # any push, though the check has not run yet.
    c = FakeContainer("svc", labels={PROBE: "true"})
    rig = Rig(tmp_path, [c])
    seen: dict = {}
    inner = rig.pusher.push

    def recording(key, success, error="", duration=None):
        seen.setdefault("file", rig.read())
        return inner(key, success, error, duration)

    rig.pusher.push = recording  # type: ignore[method-assign]
    rig.tick()
    assert "svc-probe" in seen["file"]


def test_timeout_capped(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="autogatus")
    spy = RunCheckSpy()
    timeouts: dict = {}

    def run(check, container, registry=None, reg_key=None):
        timeouts[check.id] = check.timeout
        return spy(check, container, registry=registry, reg_key=reg_key)

    monkeypatch.setattr(monitor_mod, "run_check", run)
    labels = {
        PROBE: "true",
        TIMEOUT: "1h",
        "autogatus.check.edge.exec": "true",
        "autogatus.check.edge.timeout": "60s",
        "autogatus.check.over.exec": "true",
        "autogatus.check.over.timeout": "61s",
        "autogatus.check.short.exec": "true",
        "autogatus.check.short.timeout": "7s",
    }
    rig = Rig(tmp_path, [FakeContainer("svc", labels=labels)])
    rig.tick()
    rig.tick()
    assert timeouts == {"probe": 60.0, "edge": 60.0, "over": 60.0, "short": 7.0}
    warned = [m for m in _messages(caplog) if "limit, capped" in m]
    # Once for each capped check across both cycles, none for 60 s or 7 s.
    assert len(warned) == 2, warned
    assert any("probe" in m and "svc" in m for m in warned)
    assert any("over" in m and "svc" in m for m in warned)


def test_check_phase_bound(tmp_path, monkeypatch):
    # The cycle waits for its checks at most the largest capped timeout plus
    # 1 s. A check still running then is not waited for, and its result is
    # pushed on a later cycle.
    monkeypatch.setattr(monitor_mod, "MAX_CHECK_TIMEOUT", 0.5)
    release = threading.Event()
    calls: list[str] = []

    def run(check, container, registry=None, reg_key=None):
        calls.append(check.id)
        release.wait(10)
        return Verdict(True, "late ok", None)

    monkeypatch.setattr(monitor_mod, "run_check", run)
    c = FakeContainer("svc", labels={PROBE: "true", TIMEOUT: "1h"})
    rig = Rig(tmp_path, [c])
    t0 = time.monotonic()
    try:
        first = rig.tick()
        elapsed = time.monotonic() - t0
        assert calls == ["probe"]
        assert elapsed < 3.0, elapsed  # 0.5 s cap plus 1 s, not the 10 s hold
        assert [p.key for p in first.pushes] == ["svc_svc"]  # liveness only
        release.set()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not rig.monitor._late:
            time.sleep(0.02)
        second = rig.tick()
    finally:
        release.set()
    check_pushes = [p for p in second.pushes if p.key != "svc_svc"]
    assert len(check_pushes) == 1
    assert check_pushes[0].success is True
    assert "late ok" in check_pushes[0].error or check_pushes[0].error == ""
