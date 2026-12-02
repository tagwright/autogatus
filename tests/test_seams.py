"""Level 2: the cycle and the production loop, driven through ``_tick`` and
``run(deps)`` with the shared fakes (C1, C3)."""

from __future__ import annotations

import os

from fakes import FakeClient, FakeContainer, Rig, make_deps

from autogatus import __main__ as entry

TIER1 = {
    "gatus.enable": "true",
    "gatus.site.url": "http://web:80/health",
}


def _fleet():
    return [FakeContainer("web", labels=TIER1), FakeContainer("worker"), FakeContainer("db")]


def test_one_listing_per_cycle(tmp_path):
    rig = Rig(tmp_path, _fleet())
    first = rig.tick()
    assert rig.client.list_calls == 1
    # Both tiers saw the same listing: the tier-1 endpoint and the tier-2
    # declarations come from it.
    assert first.tier1("site") is not None
    assert first.ext("worker") is not None
    rig.tick()
    rig.tick()
    assert rig.client.list_calls == 3


def test_one_listing_per_cycle_without_monitoring(tmp_path):
    rig = Rig(tmp_path, _fleet(), monitoring=False)
    rig.tick()
    assert rig.client.list_calls == 1


def test_listing_failure_writes_nothing_and_keeps_last_file(tmp_path):
    rig = Rig(tmp_path, _fleet())
    good = rig.tick()
    assert good.text
    rig.client.list_error = RuntimeError("daemon gone")
    failed = rig.tick()
    assert failed.pushes == []
    assert failed.text == good.text
    assert rig.client.list_calls == 2


def test_token_reused_after_restart(tmp_path):
    first = make_deps(tmp_path, _fleet(), stop_after=1)
    assert first.run() == 0
    t1 = first.tokens[0]
    assert t1
    assert (tmp_path / "out" / ".autogatus-token").read_text().strip() == t1
    # A new process over the same directory reuses it.
    second = make_deps(tmp_path, _fleet(), stop_after=1)
    assert second.run() == 0
    assert second.tokens == [t1]


def test_explicit_token_wins_and_is_not_persisted(tmp_path):
    h = make_deps(tmp_path, _fleet(), env={"AUTOGATUS_PUSH_TOKEN": "given"}, stop_after=1)
    assert h.run() == 0
    assert h.tokens == ["given"]
    assert not os.path.exists(tmp_path / "out" / ".autogatus-token")


def test_monitor_kept_across_reconnect(tmp_path, monkeypatch):
    real_tick = entry._tick
    ticks = []

    def tick_failing_once(*args, **kwargs):
        ticks.append(1)
        if len(ticks) == 1:
            raise RuntimeError("Docker connection lost")  # the failure was one cycle only
        return real_tick(*args, **kwargs)

    # The first cycle raises out of _tick, which is a loop error, so run()
    # reconnects. (A failed config write no longer is one, C5.)
    monkeypatch.setattr(entry, "_tick", tick_failing_once)
    h = make_deps(tmp_path, _fleet(), stop_after=4)
    assert h.run() == 0
    assert len(h.clients) == 2, "run() should have reconnected once"
    assert len(h.monitors) == 1, "the monitor must survive a reconnect"
    assert h.monitors[0].client is h.clients[1]
    assert h.clients[0].closed


def test_stop_event_ends_run(tmp_path):
    # A stop set before run() starts: no cycle at all, exit 0.
    h = make_deps(tmp_path, _fleet())
    h.deps.stop.set()
    assert h.run() == 0
    assert all(c.list_calls == 0 for c in h.clients)
    # A stop set during a cycle's sleep ends the loop after that cycle.
    h = make_deps(tmp_path, _fleet(), stop_after=2)
    assert h.run() == 0
    assert sum(c.list_calls for c in h.clients) == 2


def test_run_without_monitoring_builds_no_monitor(tmp_path):
    h = make_deps(tmp_path, _fleet(), env={"AUTOGATUS_MONITOR_CONTAINERS": "false"}, stop_after=1)
    assert h.run() == 0
    assert h.monitors == []
    assert h.pushers == []
    assert isinstance(h.clients[0], FakeClient)
