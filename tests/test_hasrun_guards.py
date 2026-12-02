# SPDX-License-Identifier: Apache-2.0
"""Level 3: the has-run guards, each beside a committed negative fixture.

The guarded class is the Testing Standard's first: a failure fails closed and
surfaces, never silently proceeds. For a monitoring tool that means a container
that stopped keeps paging, and a container shown as done is one that finished
cleanly. Each guard takes the code under test as a parameter. One test runs it
on the shipped code and passes, the other runs it on the known-bad variant
committed in tests/hasrun_negative.py and asserts the guard goes red.
"""

from __future__ import annotations

import itertools
from unittest import mock

import pytest
from fakes import FakeContainer, Rig
from hasrun_negative import (
    FreezesDoneMonitor,
    SeenRunningGateMonitor,
    defaulting_is_done,
    exit_zero_is_done,
)

from autogatus import lifecycle
from autogatus import monitor as monitor_mod
from autogatus.monitor import ContainerMonitor

FAILED_START = 'exec: "/nonexistent": stat /nonexistent: no such file or directory'
POLICIES = ["no", "on-failure", "always", "unless-stopped"]


def _fleet_states():
    """(status, exit code, policy, error) over the shapes a stopped container
    takes. The first two columns of statuses are stopped, the rest are not."""
    for status, code, policy in itertools.product(
        ["exited", "dead", "running", "paused", "restarting"], [0, 1, 137, 255], POLICIES
    ):
        yield status, code, policy, ""
    for code, policy in itertools.product([0, 127], POLICIES):
        yield "created", code, policy, FAILED_START
        yield "exited", code, policy, "boom"


def _name(i: int) -> str:
    return f"c{i}"


# --- guard_has_run_always_declared --------------------------------------------


def guard_has_run_always_declared(monitor_cls, tmp_path) -> None:
    """With offline class none, every container that is running, has run or is a
    failed start is declared on a fresh monitor's first ``_tick``, whatever its
    status, exit code or policy. One that was only created is not."""
    fleet = []
    expected = {}
    for i, (status, code, policy, error) in enumerate(_fleet_states()):
        fleet.append(
            FakeContainer(
                _name(i), status, exit_code=code, restart_policy=policy, error=error, cid=_name(i)
            )
        )
        expected[_name(i)] = True
    fleet.append(FakeContainer("never", "created"))  # not vacuous: this one is not declared
    rig = Rig(tmp_path, fleet, monitor_cls=monitor_cls)
    cycle = rig.tick()
    declared = {d["name"] for d in cycle.external}
    missing = sorted(n for n in expected if n not in declared)
    assert not missing, f"stopped containers that have run were not declared: {missing[:5]}"
    assert "never" not in declared


def test_guard_has_run_always_declared_shipped(tmp_path):
    guard_has_run_always_declared(ContainerMonitor, tmp_path)


def test_guard_has_run_always_declared_catches_seen_running_gate(tmp_path):
    with pytest.raises(AssertionError):
        guard_has_run_always_declared(SeenRunningGateMonitor, tmp_path)


# --- guard_done_only_when_finished_clean ---------------------------------------


def _finished_clean(status, code, policy, error, oom) -> bool:
    """Done, written out on its own: exited, exit 0, no error, no OOM, and a
    policy that restarts nothing that exited 0."""
    stopped_clean = status == "exited" and code == 0 and not error and not oom
    return stopped_clean and policy in ("no", "on-failure")


def guard_done_only_when_finished_clean(is_done_fn, tmp_path) -> None:
    """Over status times exit code times policy times error times OOM, a stopped
    container that has run is pushed success true only when it finished clean.
    Every other one is pushed failing."""
    fleet = []
    cases = {}
    combos = itertools.product(
        ["exited", "dead", "removing"],
        [0, 1, 137],
        POLICIES,
        ["", "boom"],
        [False, True],
    )
    for i, (status, code, policy, error, oom) in enumerate(combos):
        fleet.append(
            FakeContainer(
                _name(i),
                status,
                exit_code=code,
                restart_policy=policy,
                error=error,
                oom=oom,
                cid=_name(i),
            )
        )
        cases[_name(i)] = _finished_clean(status, code, policy, error, oom)
    assert any(cases.values()) and not all(cases.values())  # not vacuous
    with mock.patch.object(monitor_mod, "is_done", is_done_fn):
        cycle = Rig(tmp_path, fleet).tick()
    pushed = {p.key: p.success for p in cycle.pushes}
    for name, clean in cases.items():
        got = pushed[f"{name}_{name}"]
        assert got is clean, f"{name}: pushed success={got}, finished clean={clean}"


def test_guard_done_only_when_finished_clean_shipped(tmp_path):
    guard_done_only_when_finished_clean(lifecycle.is_done, tmp_path)


def test_guard_done_only_when_finished_clean_catches_exit_zero_is_done(tmp_path):
    with pytest.raises(AssertionError):
        guard_done_only_when_finished_clean(exit_zero_is_done, tmp_path)


# --- guard_done_declared_normally ----------------------------------------------

ALERT_LABELS = [{}, {"autogatus.alerts": "custom"}, {"autogatus.alerts": "none"}]


def guard_done_declared_normally(monitor_cls, tmp_path) -> None:
    """Every done shape, with and without autogatus.alerts, is declared with no
    ``enabled`` key and with the alerts the same container would get failing."""
    for n, (policy, labels) in enumerate(itertools.product(["no", "on-failure"], ALERT_LABELS)):
        done = FakeContainer("job", "exited", labels, exit_code=0, restart_policy=policy)
        failing = FakeContainer("job", "exited", labels, exit_code=137, restart_policy="always")
        got = Rig(tmp_path / f"d{n}", [done], monitor_cls=monitor_cls).tick()
        want = Rig(tmp_path / f"f{n}", [failing], monitor_cls=monitor_cls).tick()
        decl = got.ext("job")
        assert decl is not None, (policy, labels)
        assert "enabled" not in decl, (policy, labels, decl)
        assert decl.get("alerts") == want.ext("job").get("alerts"), (policy, labels)
        if labels.get("autogatus.alerts") != "none":
            assert decl.get("alerts"), (policy, labels)
        assert got.pushes[0].success is True


def test_guard_done_declared_normally_shipped(tmp_path):
    guard_done_declared_normally(ContainerMonitor, tmp_path)


def test_guard_done_declared_normally_catches_frozen_done(tmp_path):
    with pytest.raises(AssertionError):
        guard_done_declared_normally(FreezesDoneMonitor, tmp_path)


# --- guard_unreadable_never_done -----------------------------------------------


class _Raw:
    """A container whose attrs hold whatever the test hands it."""

    def __init__(self, name, attrs, status="exited"):
        self.name = name
        self.id = name
        self.labels: dict = {}
        self.attrs = attrs
        self.status = status

    def stats(self, stream=False, one_shot=False):
        return {}


def _unreadable_attrs():
    def base():
        return FakeContainer("x", "exited", exit_code=0, restart_policy="no").attrs

    def without(path):
        a = base()
        node = a
        for part in path[:-1]:
            node = node[part]
        del node[path[-1]]
        return a

    def setto(path, value):
        a = base()
        node = a
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = value
        return a

    return [
        without(("HostConfig",)),
        without(("HostConfig", "RestartPolicy")),
        without(("HostConfig", "RestartPolicy", "Name")),
        without(("State", "ExitCode")),
        without(("State", "StartedAt")),
        setto(("HostConfig",), None),
        setto(("HostConfig", "RestartPolicy"), "no"),
        setto(("HostConfig", "RestartPolicy", "Name"), 0),
        setto(("HostConfig", "RestartPolicy", "Name"), ["no"]),
        setto(("State", "ExitCode"), "0"),
        setto(("State", "ExitCode"), False),
        setto(("State", "ExitCode"), None),
        setto(("State", "StartedAt"), None),
        setto(("State", "Error"), ["x"]),
        {"State": "exited"},
        {"State": None},
        {"State": []},
        {},
    ]


def guard_unreadable_never_done(is_done_fn, tmp_path) -> None:
    """For attrs missing HostConfig, RestartPolicy, ExitCode or State, or holding
    wrong types, a stopped container is never pushed success true."""
    fleet = [_Raw(_name(i), a) for i, a in enumerate(_unreadable_attrs())]
    with mock.patch.object(monitor_mod, "is_done", is_done_fn):
        cycle = Rig(tmp_path, fleet).tick()
    for p in cycle.pushes:
        assert p.success is False, f"{p.key} was shown as completed from unreadable attrs"
    # Not vacuous: the same container with readable attrs is done.
    sane = FakeContainer("sane", "exited", exit_code=0, restart_policy="no")
    with mock.patch.object(monitor_mod, "is_done", is_done_fn):
        ok = Rig(tmp_path / "sane", [sane]).tick()
    assert ok.pushes[0].success is True


def test_guard_unreadable_never_done_shipped(tmp_path):
    guard_unreadable_never_done(lifecycle.is_done, tmp_path)


def test_guard_unreadable_never_done_catches_defaulting_predicate(tmp_path):
    with pytest.raises(AssertionError):
        guard_unreadable_never_done(defaulting_is_done, tmp_path)
