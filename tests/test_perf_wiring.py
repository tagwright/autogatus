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


# --- one-shot stats and the push rule (C24, C25, C32) ---


def _key(name: str) -> str:
    return f"{name}_{name}"


def test_one_shot_stats_and_cpu_from_previous(tmp_path):
    # C24. Every stats call is a one-shot read, and CPU percent comes from this
    # sample against the previous cycle's, never from the sample's own
    # precpu_stats (which a one-shot read leaves zeroed).
    c = FakeContainer("w")
    rig = Rig(tmp_path, [c], push_interval=0)
    assert rig.monitor is not None and rig.store is not None
    rig.monitor.thresholds.cpu_percent = 5.0
    key = _key("w")

    def cpu_now():
        return rig.store.get(key)["health"].cpu_percent

    c.cpu_sample = (1000, 10000, 2)
    first = rig.tick()
    assert c.stats_calls and all(
        call == {"stream": False, "one_shot": True} for call in c.stats_calls
    )
    # No earlier sample: unknown, and the threshold cannot fire on it.
    assert cpu_now() is None
    assert first.pushes_for(key)[0].success is True
    c.cpu_sample = (1050, 11000, 2)  # 50 / 1000 * 2 cores
    second = rig.tick()
    assert cpu_now() == 10.0
    push = second.pushes_for(key)[0]
    assert push.success is False and push.error.startswith("cpu 10.0%>=5.0%")
    # A counter that went down (a restart) is unknown for that cycle and the
    # new value is the next baseline.
    c.cpu_sample = (500, 20000, 2)
    third = rig.tick()
    assert cpu_now() is None
    assert third.pushes_for(key)[0].success is True
    c.cpu_sample = (550, 21000, 2)
    rig.tick()
    assert cpu_now() == 10.0
    # The cache holds only present containers.
    assert c.id in rig.monitor._cpu_prev
    rig.client.fleet = []
    rig.tick()
    assert rig.monitor._cpu_prev == {}


def test_cpu_unknown_after_a_gap(tmp_path):
    # A container that stops loses its baseline, so the first sample after it
    # runs again reads unknown instead of spanning the gap.
    c = FakeContainer("g")
    rig = Rig(tmp_path, [c], push_interval=0)
    assert rig.monitor is not None and rig.store is not None
    c.cpu_sample = (1000, 10000, 1)
    rig.tick()
    c.set_state("exited", exit_code=1)
    rig.tick()
    c.set_state("running")
    c.cpu_sample = (2000, 20000, 1)
    rig.tick()
    assert rig.store.get(_key("g"))["health"].cpu_percent is None


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _push_rig(tmp_path, fleet, clock):
    rig = Rig(tmp_path, fleet)
    assert rig.monitor is not None
    rig.monitor._clock = clock
    return rig


def _pushed(rig, key, step=1.0, clock=None) -> bool:
    if clock is not None:
        clock.t += step
    return bool(rig.tick().pushes_for(key))


def test_push_rule(tmp_path):
    # C25, one clause at a time on a scripted sequence. The default keepalive
    # is a quarter of the 90 s heartbeat, 22.5 s.
    clock = Clock()
    svc = FakeContainer("svc")
    rig = _push_rig(tmp_path, [svc], clock)
    key = _key("svc")
    # The key has never been pushed by this process.
    assert _pushed(rig, key)
    # A steady success inside the keepalive is not pushed, even when its CPU
    # and memory figures move.
    svc.cpu_sample = (10, 100, 1)
    assert not _pushed(rig, key, 5, clock)
    svc.cpu_sample = (20, 200, 1)
    assert not _pushed(rig, key, 5, clock)
    # No push has succeeded within the keepalive interval.
    assert _pushed(rig, key, 13, clock)  # 23 s since the last push
    assert not _pushed(rig, key, 5, clock)

    # A failing verdict is pushed every cycle it fails.
    svc.set_state("exited", exit_code=1)
    for _ in range(3):
        assert _pushed(rig, key, 1, clock)
    # Then for 10 cycles after the last failure, with the verdict green again.
    svc.set_state("running")
    for n in range(10):
        assert _pushed(rig, key, 1, clock), f"cycle {n + 1} after the failure"
    assert not _pushed(rig, key, 1, clock), "cycle 11 after the failure"
    assert not _pushed(rig, key, 1, clock)

    # A change of the status line other than its CPU and memory figures.
    svc.attrs["State"]["Health"] = {"Status": "starting", "Log": []}
    assert _pushed(rig, key, 1, clock)
    assert not _pushed(rig, key, 1, clock)

    # The last push failed: it is retried every cycle until one succeeds.
    rig.pusher.fail_keys = {key}
    svc.attrs["State"]["Health"] = {"Status": "healthy", "Log": []}
    assert _pushed(rig, key, 1, clock)  # a change, and it fails
    assert _pushed(rig, key, 1, clock)  # retried although nothing changed
    assert _pushed(rig, key, 1, clock)
    rig.pusher.fail_keys = set()
    assert _pushed(rig, key, 1, clock)  # succeeds
    assert not _pushed(rig, key, 1, clock)

    # A new process has pushed nothing yet.
    rig.restart()
    assert rig.monitor is not None
    rig.monitor._clock = clock
    assert _pushed(rig, key, 1, clock)
    assert not _pushed(rig, key, 1, clock)


def test_push_rule_interval_zero_pushes_every_cycle(tmp_path):
    svc = FakeContainer("svc")
    rig = Rig(tmp_path, [svc], push_interval=0)
    for _ in range(5):
        assert rig.tick().pushes_for(_key("svc"))


def test_failing_state_drives_the_failing_clause(tmp_path):
    # The failing clause on its own: a container that keeps failing is pushed
    # every cycle even long after any 10-cycle tail would have ended.
    clock = Clock()
    svc = FakeContainer("svc", status="exited", exit_code=1)
    rig = _push_rig(tmp_path, [svc], clock)
    for _ in range(25):
        assert _pushed(rig, _key("svc"), 1, clock)


def test_check_pushes_are_one_per_run(tmp_path, monkeypatch):
    # Check pushes are not under the rule: one per run, whatever the verdict.
    spy = RunCheckSpy()
    monkeypatch.setattr(monitor_mod, "run_check", spy)
    clock = Clock()
    svc = FakeContainer("svc", labels={PROBE: "true"})
    rig = _push_rig(tmp_path, [svc], clock)
    check_key = "svc_svc-probe"
    first = rig.tick()
    assert first.pushes_for(check_key)
    clock.t += 1
    again = rig.tick()
    assert not again.pushes_for(check_key)  # not due
    assert not again.pushes_for(_key("svc"))  # liveness held back
    assert rig.monitor is not None
    for k in rig.monitor._check_last_run:
        rig.monitor._check_last_run[k] -= 1000
    clock.t += 1
    third = rig.tick()
    assert third.pushes_for(check_key)  # ran again, pushed again
    assert not third.pushes_for(_key("svc"))


def test_push_interval_setting():
    from autogatus.config import load_config

    base = {"AUTOGATUS_HEARTBEAT_INTERVAL": "90s"}
    assert load_config(base).push_interval == 22.5
    assert load_config({}).push_interval == 22.5  # a quarter of the 90 s default
    assert load_config({"AUTOGATUS_HEARTBEAT_INTERVAL": "20m"}).push_interval == 300.0
    s = load_config({**base, "AUTOGATUS_PUSH_INTERVAL": "10s"})
    assert s.push_interval == 10.0 and s.config_warnings == ()
    assert load_config({**base, "AUTOGATUS_PUSH_INTERVAL": "0"}).push_interval == 0
    # At or above the heartbeat: clamped to a quarter of it, with a WARN.
    for raw in ("90s", "2m"):
        s = load_config({**base, "AUTOGATUS_PUSH_INTERVAL": raw})
        assert s.push_interval == 22.5
        assert any("AUTOGATUS_PUSH_INTERVAL" in w and "22.5" in w for w in s.config_warnings)
    # A value that does not parse takes the default, with the usual WARN.
    s = load_config({**base, "AUTOGATUS_PUSH_INTERVAL": "soon"})
    assert s.push_interval == 22.5
    assert any("AUTOGATUS_PUSH_INTERVAL" in w for w in s.config_warnings)


def test_run_passes_the_push_interval(tmp_path, caplog):
    from fakes import make_deps

    caplog.set_level(logging.WARNING, logger="autogatus")
    h = make_deps(
        tmp_path,
        [FakeContainer("a")],
        env={"AUTOGATUS_PUSH_INTERVAL": "5m", "AUTOGATUS_HEARTBEAT_INTERVAL": "90s"},
        stop_after=1,
    )
    h.run()
    assert h.monitors[0].push_interval == 22.5
    assert any("AUTOGATUS_PUSH_INTERVAL" in m for m in _messages(caplog))
    h2 = make_deps(
        tmp_path, [FakeContainer("a")], env={"AUTOGATUS_PUSH_INTERVAL": "0"}, stop_after=1
    )
    h2.run()
    assert h2.monitors[0].push_interval == 0


def test_golden_with_push_every_cycle(tmp_path):
    # C32. With the interval at 0 and nothing the b5 hardening touches, the
    # file and the pushes are b4's committed golden, apart from the two rows
    # the has-run change adds. The golden is not edited.
    import json
    import pathlib

    import yaml
    from fakes import drop_snooze_alerts, run_no_label_fleet

    golden = json.loads(
        (pathlib.Path(__file__).parent / "golden" / "no_label_fleet.json").read_text()
    )["cycles"]
    added = {"job", "probed"}
    keys = {_key(n) for n in added}
    records = run_no_label_fleet(tmp_path, push_interval=0)
    assert len(records) == len(golden) == 2
    for got, want in zip(records, golden, strict=True):
        doc = drop_snooze_alerts(yaml.safe_load(got["file"]))
        doc["external-endpoints"] = [d for d in doc["external-endpoints"] if d["name"] not in added]
        assert doc == yaml.safe_load(want["file"])
        assert [p for p in got["pushes"] if p[0] not in keys] == want["pushes"]
    # With the default interval the same second cycle is quieter, which is the
    # change the 0 setting exists to undo.
    quiet = run_no_label_fleet(tmp_path / "default")
    assert len(quiet[1]["pushes"]) < len(records[1]["pushes"])


class SlowPusher:
    """A pusher whose push sleeps, and whose chosen keys hang until released.
    It records the most pushes in flight at once and which keys it finished."""

    def __init__(self, delay: float = 0.0, hang=()):
        self.delay = delay
        self.hang = set(hang)
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.inflight = 0
        self.peak = 0
        self.started: list[str] = []
        self.done: list[str] = []
        self.pushes: list = []
        self.fail_keys: set[str] = set()

    def push(self, key, success, error="", duration=None):
        with self.lock:
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            self.started.append(key)
        try:
            if key in self.hang:
                self.release.wait(10)
            else:
                time.sleep(self.delay)
        finally:
            with self.lock:
                self.inflight -= 1
                self.done.append(key)
                self.pushes.append(key)
        return key not in self.fail_keys


def _pool_rig(tmp_path, n, pusher, *, deadline=None, push_interval=None):
    rig = Rig(tmp_path, [FakeContainer(f"c{i:02d}") for i in range(n)], push_interval=push_interval)
    rig.monitor.pusher = pusher  # type: ignore[union-attr]
    if deadline is not None:
        rig.monitor.push_deadline = deadline  # type: ignore[union-attr]
    return rig


def _wait_for(pred, secs=5.0) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_push_pool_deadline(tmp_path, caplog):
    # C26. Sixteen pushes of 0.25 s: serial is 4 s, eight workers are two
    # rounds. Never more than eight in flight, and every result is recorded on
    # the monitor, so the second cycle holds all of them back.
    caplog.set_level(logging.INFO, logger="autogatus")
    pusher = SlowPusher(delay=0.25)
    rig = _pool_rig(tmp_path, 16, pusher)
    t0 = time.monotonic()
    rig.tick()
    took = time.monotonic() - t0
    assert len(pusher.pushes) == 16
    assert took < 1.5, took
    assert 2 <= pusher.peak <= 8, pusher.peak
    assert not [m for m in _messages(caplog) if "push deadline" in m]
    # Recorded: nothing is due on the next cycle.
    before = len(pusher.pushes)
    rig.tick()
    assert len(pusher.pushes) == before


def test_push_pool_deadline_reached(tmp_path, caplog):
    # C26. Three pushes hang. The cycle ends at the deadline, one WARN names
    # the count, those pushes are counted failed, and they are due again next
    # cycle while the others are not.
    caplog.set_level(logging.INFO, logger="autogatus")
    hung = {"c00_c00", "c01_c01", "c02_c02"}
    pusher = SlowPusher(delay=0.0, hang=hung)
    rig = _pool_rig(tmp_path, 10, pusher, deadline=0.4)
    try:
        t0 = time.monotonic()
        rig.tick()
        took = time.monotonic() - t0
        assert took < 3.0, took
        warns = [m for m in _messages(caplog) if "push deadline reached" in m]
        assert len(warns) == 1, warns
        assert warns[0].startswith("push deadline reached after 0."), warns
        assert warns[0].endswith("s, 3 pushes not sent"), warns
        summary = [m for m in _messages(caplog) if m.startswith("reconcile:")]
        assert summary == ["reconcile: 10 monitored, 7 pushed, 3 failed, config written"], summary
    finally:
        pusher.release.set()
    assert _wait_for(lambda: len(pusher.done) == 10)
    pusher.pushes.clear()
    pusher.hang = set()
    rig.tick()
    assert sorted(pusher.pushes) == sorted(hung)


def test_push_pool_deadline_queued_pushes(tmp_path, caplog):
    # C26. More pushes than workers, and eight hang. The four queued behind
    # them never start, and all twelve are not sent.
    caplog.set_level(logging.INFO, logger="autogatus")
    hung = {f"c{i:02d}_c{i:02d}" for i in range(8)}
    pusher = SlowPusher(hang=hung)
    rig = _pool_rig(tmp_path, 12, pusher, deadline=0.4)
    try:
        rig.tick()
        warns = [m for m in _messages(caplog) if "push deadline reached" in m]
        assert len(warns) == 1 and warns[0].endswith("s, 12 pushes not sent"), warns
        assert pusher.peak == 8
    finally:
        pusher.release.set()
    assert _wait_for(lambda: len(pusher.done) == 8)
    time.sleep(0.2)
    # The queued four were cancelled, not pushed late.
    assert len(pusher.started) == 8, pusher.started
    pusher.pushes.clear()
    pusher.hang = set()
    rig.tick()
    assert len(pusher.pushes) == 12


def test_push_deadline_default(tmp_path):
    # The deadline is the larger of the push timeout and a quarter of the
    # heartbeat (B5-P8).
    from autogatus.health import Thresholds
    from autogatus.monitor import ContainerMonitor

    def make(hb, timeout):
        return ContainerMonitor(
            client=None,
            pusher=None,
            token="t",
            stack_map={},
            thresholds=Thresholds(mem_percent=95.0, cpu_percent=None),
            excludes=[],
            heartbeat_interval=hb,
            push_timeout=timeout,
        )

    assert make("90s", 15.0).push_deadline == 22.5
    assert make("20s", 15.0).push_deadline == 15.0
    assert make("90s", 30.0).push_deadline == 30.0


def test_summary_counts_held_back_as_unchanged(tmp_path, caplog):
    # A verdict the push rule holds back is not a failure. Show it as unchanged,
    # right after the pushed count.
    caplog.set_level(logging.INFO, logger="autogatus")
    fleet = [FakeContainer("a"), FakeContainer("b"), FakeContainer("c")]
    rig = Rig(tmp_path, fleet)
    rig.tick()
    caplog.clear()
    # One push fails, the other two are held back.
    fleet[0].set_state("exited", exit_code=1)
    rig.pusher.fail_keys = {_key("a")}
    rig.tick()
    summary = [m for m in _messages(caplog) if m.startswith("reconcile:")]
    assert summary == ["reconcile: 3 monitored, 0 pushed, 2 unchanged, 1 failed"], summary
    # A config write beside held-back verdicts reports no failure. The failing
    # container is still inside its tail, so it is pushed with the new one.
    caplog.clear()
    rig.pusher.fail_keys = set()
    rig.client.fleet.append(FakeContainer("d"))
    rig.tick()
    summary = [m for m in _messages(caplog) if m.startswith("reconcile:")]
    assert summary == ["reconcile: 4 monitored, 2 pushed, 2 unchanged, 0 failed, config written"], (
        summary
    )


# --- snooze at push time (C27, B5-F4) ---

SNOOZE = "autogatus.snooze"
CHECK_TIMED_OUT = Verdict(False, "probe failed", None)


def _ago(seconds: float) -> str:
    from datetime import datetime, timedelta, timezone

    t = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f000Z")


def test_snooze_never_rewrites(tmp_path, caplog):
    # C27. The file is the same whether the container is snoozed or not, alerts
    # included, so a restart of a snoozed container rewrites nothing. A failing
    # verdict is held back while it is snoozed, a success goes by the push rule,
    # the store keeps the real verdict, and the held verdict counts as unchanged.
    caplog.set_level(logging.DEBUG, logger="autogatus")  # a quiet summary is DEBUG
    svc = FakeContainer("svc", labels={SNOOZE: "10m"}, started_at=_ago(3600))
    rig = Rig(tmp_path, [svc])
    assert rig.monitor is not None and rig.store is not None
    key = _key("svc")
    settled = rig.tick()
    assert settled.pushes_for(key)  # never pushed: a success goes by the rule
    assert settled.ext("svc").get("alerts")
    assert not rig.monitor._snoozed(svc)

    # The container restarts and crashes inside its window.
    svc.set_state("exited", started_at=_ago(5), exit_code=1)
    assert rig.monitor._snoozed(svc)
    caplog.clear()
    snoozed = rig.tick()
    assert snoozed.text == settled.text  # the same file, alerts included
    assert snoozed.pushes_for(key) == []  # the failing verdict is held back
    assert rig.store.get(key)["verdict"].success is False  # the store is honest
    # Held is unchanged, never a failure: the cycle stays on the quiet line.
    summary = [m for m in _messages(caplog) if m.startswith("reconcile:")]
    assert summary == ["reconcile: 1 monitored, 0 pushed (no change)"], summary
    assert rig.tick().pushes_for(key) == []  # and again next cycle
    # Beside a config write the held verdict is reported as unchanged.
    caplog.clear()
    rig.client.fleet.append(FakeContainer("other"))
    rig.tick()
    summary = [m for m in _messages(caplog) if m.startswith("reconcile:")]
    assert summary == ["reconcile: 2 monitored, 1 pushed, 1 unchanged, 0 failed, config written"]
    rig.client.fleet.pop()
    rig.tick()

    # A success while snoozed goes out when the push rule says so.
    svc.set_state("running", started_at=_ago(5))
    assert rig.monitor._snoozed(svc)
    assert rig.tick().pushes_for(key) == []  # the push rule: same as the last push
    svc.attrs["State"]["Health"] = {"Status": "starting", "Log": []}
    sent = rig.tick().pushes_for(key)  # its text changed, so the rule pushes it
    assert len(sent) == 1 and sent[0].success is True

    # The window ends: a failing verdict is pushed again, the file unchanged.
    svc.set_state("exited", started_at=_ago(5000), exit_code=1)
    assert not rig.monitor._snoozed(svc)
    after = rig.tick()
    assert after.text == settled.text
    assert after.pushes_for(key)[0].success is False


def test_snooze_holds_a_failing_check_push(tmp_path, monkeypatch):
    # The same holds for a check: its declaration keeps its alerts and its failing
    # verdict waits out the window.
    monkeypatch.setattr(monitor_mod, "run_check", lambda *a, **k: CHECK_TIMED_OUT)
    svc = FakeContainer("svc", labels={SNOOZE: "10m", PROBE: "true"}, started_at=_ago(5))
    rig = Rig(tmp_path, [svc], push_interval=0)
    first = rig.tick()
    assert first.pushes_for("svc_svc-probe") == []
    assert first.ext("svc-probe").get("alerts")
    assert rig.store.get("svc_svc-probe")["verdict"].success is False
    # Out of its window the same failing check is pushed.
    svc.attrs["State"]["StartedAt"] = _ago(5000)
    rig.monitor._check_last_run.clear()
    assert rig.tick().pushes_for("svc_svc-probe")[0].success is False


def test_snooze_window_at_heartbeat_warns_once(tmp_path, caplog, monkeypatch):
    # C27. A window at or above an endpoint's heartbeat warns once per (container,
    # endpoint): the liveness heartbeat is 90 s, a check's is three runs (45 s here).
    monkeypatch.setattr(monitor_mod, "run_check", RunCheckSpy())
    caplog.set_level(logging.WARNING, logger="autogatus")
    long = FakeContainer("long", labels={SNOOZE: "2m", PROBE: "true"})
    short = FakeContainer("short", labels={SNOOZE: "30s", PROBE: "true"})
    plain = FakeContainer("plain", labels={PROBE: "true"})
    edge = FakeContainer("edge", labels={SNOOZE: "90s"})  # exactly the heartbeat
    rig = Rig(tmp_path, [long, short, plain, edge], push_interval=0)

    def warns():
        return [m for m in _messages(caplog) if "heartbeat" in m and SNOOZE in m]

    for _ in range(3):
        rig.tick()
    found = warns()
    assert len(found) == 3, found  # long's liveness and check, and edge's, once each
    assert any(m.startswith("edge_edge on edge:") for m in found)
    assert any(m.startswith("long_long on long:") for m in found)
    assert any("long_long-probe" in m for m in found)
    assert not any("short" in m or "plain" in m for m in found)
    # The record follows the containers: one that goes and comes back warns again.
    rig.client.fleet = [short, plain]
    rig.tick()
    rig.client.fleet = [long, short, plain, edge]
    caplog.clear()
    rig.tick()
    assert len(warns()) == 3


# --- auto-removed containers (C28, #3489, B5-F5) ---

OFFLINE = "autogatus.offline"
ENABLE = "autogatus.enable"


def _skip_lines(caplog, name: str | None = None) -> list[str]:
    return [
        m
        for m in _messages(caplog)
        if "skipped (auto-remove)" in m and (name is None or m.startswith(f"{name} "))
    ]


def test_auto_removed_skipped(tmp_path, caplog, monkeypatch):
    # C28. A --rm container gets no liveness endpoint in any state, with one INFO
    # line per container id, and its record is pruned to present ids. Its tier-1
    # endpoints and checks are unchanged, and autogatus.enable=true opts it in.
    monkeypatch.setattr(monitor_mod, "run_check", RunCheckSpy())
    caplog.set_level(logging.INFO, logger="autogatus")
    keep = FakeContainer("keep")
    job = FakeContainer("job", auto_remove=True)
    stopped = FakeContainer("stopped-job", status="exited", auto_remove=True)
    parked = FakeContainer("parked-job", labels={OFFLINE: "true"}, auto_remove=True)
    optin = FakeContainer("optin", labels={ENABLE: "true"}, auto_remove=True)
    optout = FakeContainer("optout", labels={ENABLE: "false"}, auto_remove=True)
    maybe = FakeContainer("maybe", labels={ENABLE: "maybe"}, auto_remove=True)  # not a yes
    rig = Rig(tmp_path, [keep, job, stopped, parked, optin, optout, maybe], push_interval=0)

    first = rig.tick()
    assert first.ext("keep") and first.ext("optin")
    for gone in ("job", "stopped-job", "parked-job", "optout", "maybe"):
        assert first.ext(gone) is None, gone
        assert first.pushes_for(_key(gone)) == [], gone
    assert first.pushes_for(_key("optin"))
    # One INFO line each for the four skipped, none for the opted in or out.
    lines = _skip_lines(caplog)
    assert sorted(lines) == sorted(
        f"{n} skipped (auto-remove), label autogatus.enable=true to monitor it"
        for n in ("job", "stopped-job", "parked-job", "maybe")
    ), lines
    levels = {r.levelno for r in caplog.records if "skipped (auto-remove)" in r.getMessage()}
    assert levels == {logging.INFO}

    # Still skipped next cycle, and the line is not repeated.
    caplog.clear()
    again = rig.tick()
    assert again.text == first.text
    assert _skip_lines(caplog) == []

    # The record is pruned to present ids: gone then back with the same id logs
    # again, and a recreate (a new id) is logged afresh.
    rig.client.fleet.remove(job)
    rig.tick()
    rig.client.fleet.append(job)
    caplog.clear()
    rig.tick()
    assert len(_skip_lines(caplog, "job")) == 1
    rig.client.fleet.remove(job)
    rig.client.fleet.append(FakeContainer("job", auto_remove=True, cid="job-id-2"))
    caplog.clear()
    rig.tick()
    assert len(_skip_lines(caplog, "job")) == 1

    # The label that opts in is read, not the value of AutoRemove alone: with it
    # removed the container is skipped again, and AutoRemove false is declared.
    plain = FakeContainer("plain", auto_remove=False)
    rig.client.fleet.append(plain)
    assert rig.tick().ext("plain")
    # AutoRemove is the boolean true only: any other value is not a --rm container.
    odd = FakeContainer("odd")
    odd.attrs["HostConfig"]["AutoRemove"] = "true"
    rig.client.fleet.append(odd)
    caplog.clear()
    assert rig.tick().ext("odd")
    assert _skip_lines(caplog, "odd") == []


def test_auto_removed_keeps_tier1_and_checks(tmp_path, monkeypatch):
    # C28. Only the liveness endpoint goes. A --rm container's own tier-1
    # endpoints and its autogatus.check.* checks are unchanged.
    monkeypatch.setattr(monitor_mod, "run_check", RunCheckSpy())
    job = FakeContainer(
        "job",
        labels={"gatus.enable": "true", "gatus.web.url": "http://job:80/", PROBE: "true"},
        auto_remove=True,
    )
    rig = Rig(tmp_path, [job], push_interval=0)
    cycle = rig.tick()
    assert cycle.ext("job") is None  # no liveness endpoint
    assert cycle.ext("job-probe") is not None  # the check is declared
    assert cycle.tier1("web") is not None  # the tier-1 endpoint is kept


def test_auto_removed_churn_writes_nothing(tmp_path):
    # C28. A transient --rm container that appears and goes away leaves the file
    # as it was, so Gatus is not restarted. The same container without --rm
    # changes it on every appearance and every removal.
    base = FakeContainer("base")
    rig = Rig(tmp_path, [base], push_interval=0)
    last = rig.tick().text
    changes = 0
    for i in range(6):
        extra = [FakeContainer(f"run-{i}", auto_remove=True)] if i % 2 == 0 else []
        rig.client.fleet[:] = [base] + extra
        text = rig.tick().text
        changes += int(text != last)
        last = text
    assert changes == 0
    for i in range(6):
        extra = [FakeContainer(f"keep-{i}")] if i % 2 == 0 else []
        rig.client.fleet[:] = [base] + extra
        text = rig.tick().text
        changes += int(text != last)
        last = text
    assert changes == 6
