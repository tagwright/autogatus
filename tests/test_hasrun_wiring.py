# SPDX-License-Identifier: Apache-2.0
"""Level 2: eligibility from Docker state, the done branch and the HRN-D5 line,
wired through the real cycle (#1460 (a)+(c), C14 to C22).

Every test drives ``__main__._tick`` through the shared ``tests/fakes.py`` Rig
(a real ContainerMonitor, a real Writer, a scripted Docker client and a
recording pusher). ``rig.restart()`` stands for an autogatus restart. Nothing
here carries state between cycles that a fresh monitor would not have.

Every test was red under its named one-line mutation (the build report lists
each with its output).
"""

from __future__ import annotations

import json
import logging
import pathlib

import yaml
from fakes import OLD_START, FakeContainer, Rig, drop_snooze_alerts, run_no_label_fleet

from autogatus.offline import OFFLINE_LABEL

COMPLETED = "completed: exited (0), restart policy "
FAILED_START = 'exec: "/nonexistent": stat /nonexistent: no such file or directory'


def _key(name: str) -> str:
    return f"{name}_{name}"


def _only(cycle, name):
    pushes = cycle.pushes_for(_key(name))
    assert len(pushes) == 1, f"{name}: {len(pushes)} pushes"
    return pushes[0]


def _alerts(name: str) -> list:
    return [{"type": "custom", "description": f"{name} ({name})"}]


def _messages(caplog, level=None) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "autogatus" and (level is None or r.levelno == level)
    ]


def test_stopped_service_declared_after_restart(tmp_path):
    svc = FakeContainer("svc")
    rig = Rig(tmp_path, [svc])
    assert _only(rig.tick(), "svc").success is True
    svc.set_state("exited", exit_code=137)
    for restart in (False, True):
        if restart:
            rig.restart()
        cycle = rig.tick()
        assert cycle.ext("svc") is not None
        assert "enabled" not in cycle.ext("svc")
        push = _only(cycle, "svc")
        assert push.success is False
        assert push.error.startswith("exited (137)")


def test_reboot_restore_shape_declared(tmp_path):
    # Moby restores a container that was running at shutdown as stopped with
    # exit code 255 and its StartedAt kept (M3).
    svc = FakeContainer("svc", status="exited", exit_code=255, started_at=OLD_START)
    rig = Rig(tmp_path, [svc])
    cycle = rig.tick()
    assert cycle.ext("svc") is not None
    push = _only(cycle, "svc")
    assert push.success is False
    assert push.error.startswith("exited (255)")


def test_failed_start_declared(tmp_path):
    made = FakeContainer("svc", status="created", error=FAILED_START, exit_code=127)
    rig = Rig(tmp_path, [made])
    for restart in (False, False, True):
        if restart:
            rig.restart()
        cycle = rig.tick()
        decl = cycle.ext("svc")
        assert decl is not None
        assert "enabled" not in decl
        assert decl["alerts"] == _alerts("svc")
        push = _only(cycle, "svc")
        assert push.success is False
        assert "created" in push.error


def test_never_started_not_declared_no_memory(tmp_path):
    svc = FakeContainer("svc")
    rig = Rig(tmp_path, [svc])
    assert rig.tick().ext("svc") is not None
    # Compose recreates it under the same name, created and never started.
    rig.client.fleet = [FakeContainer("svc", status="created", cid="svc-id2")]
    for restart in (False, True):
        if restart:
            rig.restart()
        cycle = rig.tick()
        assert cycle.ext("svc") is None
        assert cycle.pushes == []


def test_done_one_shot_green(tmp_path):
    job = FakeContainer("job", status="exited", exit_code=0, restart_policy="no")
    rig = Rig(tmp_path, [job], push_interval=0)
    for restart in (False, False, True):
        if restart:
            rig.restart()
        cycle = rig.tick()
        decl = cycle.ext("job")
        assert decl is not None
        assert "enabled" not in decl
        assert decl["alerts"] == _alerts("job")
        push = _only(cycle, "job")
        assert push.success is True
        assert push.error.startswith(COMPLETED + "no | state=exited ")
        stored = rig.store.get(_key("job"))
        assert stored["verdict"].success is True
        assert stored["verdict"].error.startswith(COMPLETED + "no")


def test_done_on_failure_exit_zero(tmp_path):
    ok = FakeContainer("ok", status="exited", exit_code=0, restart_policy="on-failure")
    # on-failure:2 that exhausted its retries, exit 1: failing, not done.
    bad = FakeContainer(
        "bad", status="exited", exit_code=1, restart_policy="on-failure", restart_count=2
    )
    rig = Rig(tmp_path, [ok, bad])
    cycle = rig.tick()
    good = _only(cycle, "ok")
    assert good.success is True
    assert good.error.startswith(COMPLETED + "on-failure | ")
    failing = _only(cycle, "bad")
    assert failing.success is False
    assert failing.error.startswith("exited (1)")


def test_unless_stopped_exit_zero_pages(tmp_path):
    svc = FakeContainer("svc", status="exited", exit_code=0, restart_policy="unless-stopped")
    rig = Rig(tmp_path, [svc])
    cycle = rig.tick()
    assert cycle.ext("svc")["alerts"] == _alerts("svc")
    push = _only(cycle, "svc")
    assert push.success is False
    assert push.error.startswith("exited (0)")


def test_done_skips_latch(tmp_path):
    job = FakeContainer("job", status="running", restart_policy="on-failure")
    rig = Rig(tmp_path, [job], push_interval=0)
    assert _only(rig.tick(), "job").success is True
    # One restart (count 0 to 1) and it finishes in the same cycle.
    job.set_state("exited", exit_code=0, restart_count=1)
    for _ in range(4):
        push = _only(rig.tick(), "job")
        assert push.success is True
        assert push.error.startswith(COMPLETED + "on-failure")
    assert "job" not in rig.monitor._latched
    assert rig.monitor._prev_restart["job"] == 1


def test_done_drops_an_armed_latch(tmp_path):
    job = FakeContainer("job", status="running", restart_policy="on-failure")
    rig = Rig(tmp_path, [job])
    rig.tick()
    job.set_state("running", restart_count=1)
    assert _only(rig.tick(), "job").success is False  # latch armed
    assert "job" in rig.monitor._latched
    job.set_state("exited", exit_code=0, restart_count=1)
    push = _only(rig.tick(), "job")
    assert push.success is True
    assert "job" not in rig.monitor._latched


def test_failing_one_shot_then_completes(tmp_path):
    job = FakeContainer("job", status="exited", exit_code=1, restart_policy="no")
    rig = Rig(tmp_path, [job])
    cycle = rig.tick()
    assert _only(cycle, "job").success is False
    # A re-run with a new StartedAt exits 0.
    job.set_state("exited", exit_code=0, started_at="2026-12-01T00:00:00.000000000Z")
    cycle = rig.tick()
    assert cycle.ext("job")["alerts"] == _alerts("job")
    assert "enabled" not in cycle.ext("job")
    push = _only(cycle, "job")
    assert push.success is True
    assert push.error.startswith(COMPLETED + "no")


def test_one_shot_transitions(tmp_path):
    job = FakeContainer("job", status="running", restart_policy="no")
    rig = Rig(tmp_path, [job])
    seen = []
    for state in (
        {"status": "running"},
        {"status": "exited", "exit_code": 0},
        {"status": "running"},
        {"status": "exited", "exit_code": 1},
    ):
        job.set_state(state.pop("status"), **state)
        seen.append(_only(rig.tick(), "job"))
    assert [p.success for p in seen] == [True, True, True, False]
    assert [p.error.startswith(COMPLETED) for p in seen] == [False, True, False, False]
    assert seen[3].error.startswith("exited (1)")


def test_offline_label_precedes_done(tmp_path):
    ran = FakeContainer(
        "ran", status="exited", exit_code=0, restart_policy="no", labels={OFFLINE_LABEL: "true"}
    )
    parked = FakeContainer(
        "parked", status="created", restart_policy="no", labels={OFFLINE_LABEL: "true"}
    )
    rig = Rig(tmp_path, [ran, parked])
    cycle = rig.tick()
    push = _only(cycle, "ran")
    assert push.success is False
    assert "re-park" in push.error
    assert COMPLETED not in push.error
    assert cycle.ext("parked")["enabled"] is False
    assert cycle.pushes_for(_key("parked")) == []


def test_excluded_and_opted_out_unchanged(tmp_path):
    fleet = [
        FakeContainer("skipme", status="exited", exit_code=0, restart_policy="no"),
        FakeContainer("skipme-too", status="exited", exit_code=137),
        FakeContainer(
            "optout",
            status="exited",
            exit_code=137,
            labels={"autogatus.enable": "false"},
        ),
        FakeContainer(
            "optout-done",
            status="exited",
            exit_code=0,
            restart_policy="no",
            labels={"autogatus.enable": "false"},
        ),
    ]
    rig = Rig(tmp_path, fleet, excludes=["skipme"])
    cycle = rig.tick()
    assert cycle.external == []
    assert cycle.pushes == []


def test_removed_dropped(tmp_path):
    svc = FakeContainer("svc", status="exited", exit_code=137)
    job = FakeContainer("job", status="exited", exit_code=0, restart_policy="no")
    rig = Rig(tmp_path, [svc, job])
    assert rig.tick().ext("svc") is not None
    assert rig.store.get(_key("svc")) is not None
    rig.client.fleet = [job]
    cycle = rig.tick()
    assert cycle.ext("svc") is None
    assert cycle.ext("job") is not None
    assert rig.store.get(_key("svc")) is None


def test_no_record_of_seen_containers(tmp_path):
    # C14: nothing on the monitor remembers a container it has seen.
    assert not hasattr(Rig(tmp_path, []).monitor, "_seen_running")
    steady = FakeContainer("svc")
    fleet = [
        steady,
        FakeContainer("dead", status="exited", exit_code=137),
        FakeContainer("job", status="exited", exit_code=0, restart_policy="no"),
        FakeContainer("made", status="created"),
        FakeContainer("failed", status="created", error=FAILED_START, exit_code=127),
    ]
    long_run = Rig(tmp_path / "a", fleet, push_interval=0)
    for _ in range(4):
        last = long_run.tick()
    fresh = Rig(tmp_path / "b", fleet, push_interval=0).tick()
    assert [d["name"] for d in last.external] == [d["name"] for d in fresh.external]
    assert sorted(d["name"] for d in fresh.external) == ["dead", "failed", "job", "svc"]
    assert [(p.key, p.success) for p in last.pushes] == [(p.key, p.success) for p in fresh.pushes]


def test_done_logs_once_per_id(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="autogatus")
    job = FakeContainer("job", status="exited", exit_code=0, restart_policy="no", cid="id1")
    onfail = FakeContainer("of", status="exited", restart_policy="on-failure")
    rig = Rig(tmp_path, [job, onfail])
    rig.tick()
    rig.tick()
    lines = [m for m in _messages(caplog) if "finished (exited 0" in m]
    assert sorted(lines) == [
        "job finished (exited 0, restart policy no), shown as completed",
        "of finished (exited 0, restart policy on-failure), shown as completed",
    ]
    # A recreate gives a new id, and it is logged again once.
    caplog.clear()
    rig.client.fleet = [FakeContainer("job", status="exited", restart_policy="no", cid="id2")]
    rig.tick()
    rig.tick()
    again = [m for m in _messages(caplog) if "finished (exited 0" in m]
    assert again == ["job finished (exited 0, restart policy no), shown as completed"]
    # Removal prunes the record: the same id coming back logs afresh.
    rig.client.fleet = []
    rig.tick()
    caplog.clear()
    rig.client.fleet = [FakeContainer("job", status="exited", restart_policy="no", cid="id2")]
    rig.tick()
    assert len([m for m in _messages(caplog) if "finished (exited 0" in m]) == 1
    # No other new per-cycle line.
    caplog.clear()
    rig.tick()
    assert [m for m in _messages(caplog) if "finished" in m or "completed" in m] == []


def test_failed_completed_push_counted(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="autogatus")
    job = FakeContainer("job", status="exited", exit_code=0, restart_policy="no")
    rig = Rig(tmp_path, [job])
    rig.pusher.fail_keys = {_key("job")}
    rig.tick()
    summaries = [m for m in _messages(caplog) if m.startswith("reconcile:")]
    assert summaries == ["reconcile: 1 monitored, 0 pushed, 1 failed, config written"]


GOLDEN = pathlib.Path(__file__).parent / "golden" / "no_label_fleet.json"
STOPPED_ROWS = {"job", "probed"}


def test_has_run_adds_only_stopped_rows(tmp_path):
    # C32 for the lifecycle: b4's no-label golden is not edited, and the only
    # rows this build adds to it are the two stopped containers that have run.
    records = run_no_label_fleet(tmp_path, push_interval=0)
    golden = json.loads(GOLDEN.read_text())["cycles"]
    assert len(records) == len(golden) == 2
    for got, want in zip(records, golden, strict=True):
        doc = drop_snooze_alerts(yaml.safe_load(got["file"]))
        assert {d["name"] for d in doc["external-endpoints"]} >= STOPPED_ROWS
        doc["external-endpoints"] = [
            d for d in doc["external-endpoints"] if d["name"] not in STOPPED_ROWS
        ]
        assert doc == yaml.safe_load(want["file"])
        for d in doc["external-endpoints"]:
            assert "enabled" not in d
        keys = {f"{n}_{n}" for n in STOPPED_ROWS}
        assert [p for p in got["pushes"] if p[0] not in keys] == want["pushes"]
        added = {p[0]: p for p in got["pushes"] if p[0] in keys}
        assert added["job_job"][1] is True
        assert added["job_job"][2].startswith(COMPLETED + "no | ")
        assert added["probed_probed"][1] is False
        assert added["probed_probed"][2].startswith("exited (1)")
