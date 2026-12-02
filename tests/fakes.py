# SPDX-License-Identifier: Apache-2.0
"""Shared fakes for the wiring tests that drive ``__main__._tick``.

- ``FakeContainer``: a container with ``status`` and a full ``attrs["State"]``
  shaped like ``docker inspect`` output, plus ``stats`` and ``exec_run``.
- Fault knobs on ``FakeContainer``: ``stats_error`` makes ``stats`` raise,
  ``exec_error`` makes ``exec_run`` raise, and ``exec_hang`` makes ``exec_run``
  block until ``release_hung()`` (or ``HANG_CAP`` seconds, so a broken timeout
  fails a test instead of hanging it). ``health`` is the ``State.Health.Status``
  the container reports (``None`` for an image with no HEALTHCHECK), with the
  last probe's text in ``health_output``.
- ``FakeClient``: a scripted Docker client. ``list_error`` is the fault knob on
  the listing, set it to an exception and every ``containers.list`` raises it.
  It also answers ``ping``, ``version`` and ``close`` as ``run()`` calls them.
- ``FaultWriter``: a ``Writer`` with the fault knob ``write_error``, an exception
  raised by every ``reconcile`` while it is set, as a failed file write would.
- ``RecordingPusher``: records every push attempt. ``fail_keys`` is the fault
  knob on the push, a push to a key in it returns False as a failed HTTP push
  would.
- ``RunCheckSpy``: stands in for ``checks.run_check`` and records each call.
- ``Rig``: one autogatus process as ``run()`` builds it (a ``ContainerMonitor``
  and a ``Writer`` on a temp path), driven one cycle at a time through the real
  ``_tick``. ``restart()`` builds a new monitor and writer the way ``run()`` does
  on startup, keeping the client, pusher and output file.

Older test files keep their own fakes. These are for the offline-label tests
and the no-label golden.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

import yaml

from autogatus import __main__ as entry
from autogatus import duration, reconcile
from autogatus.health import Thresholds, Verdict
from autogatus.monitor import ContainerMonitor
from autogatus.reconcile import Writer
from autogatus.store import Store

HANG_CAP = 5.0
ZERO_TIME = "0001-01-01T00:00:00Z"
OLD_START = "2026-01-01T00:00:00.000000000Z"

_LIVE = {"running", "restarting", "paused"}


def started_now() -> str:
    """A StartedAt of this instant, in Docker's nanosecond RFC3339 form."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")


class FakeExecResult:
    def __init__(self, exit_code: int = 0, output: bytes = b"ok"):
        self.exit_code = exit_code
        self.output = output


class FakeContainer:
    """A container as docker-py hands it back from a non-sparse list."""

    def __init__(
        self,
        name: str,
        status: str = "running",
        labels: dict | None = None,
        *,
        started_at: str | None = None,
        error: str = "",
        exit_code: int | None = None,
        restart_count: int = 0,
        cid: str | None = None,
        oom: bool = False,
        restart_policy: str = "unless-stopped",
        auto_remove: bool = False,
    ):
        self.name = name
        self.restart_policy = restart_policy
        self.auto_remove = auto_remove
        self.id = cid or f"{name}-id"
        self.labels = dict(labels or {})
        self.exec_calls: list = []
        # Fault knobs, see the module docstring.
        self.stats_error: Exception | None = None
        self.exec_error: Exception | None = None
        self.exec_hang: bool = False
        # The container's healthcheck, as `docker inspect` reports it.
        self.health: str | None = None
        self.health_output: str = ""
        # Fault/script knob on stats: the (total_usage, system_cpu_usage,
        # online_cpus) the next samples report, and a record of every call.
        self.cpu_sample: tuple | None = None
        self.stats_calls: list[dict] = []
        self._release = threading.Event()
        self.attrs: dict = {}
        self.set_state(
            status,
            started_at=started_at,
            error=error,
            exit_code=exit_code,
            restart_count=restart_count,
            oom=oom,
        )

    def set_state(
        self,
        status: str,
        *,
        started_at: str | None = None,
        error: str = "",
        exit_code: int | None = None,
        restart_count: int | None = None,
        oom: bool = False,
    ) -> None:
        if started_at is None:
            started_at = ZERO_TIME if status == "created" else OLD_START
        if exit_code is None:
            exit_code = 0
        if restart_count is None:
            restart_count = self.attrs.get("RestartCount", 0)
        self.attrs = {
            "Id": self.id,
            "State": {
                "Status": status,
                "Running": status in _LIVE,
                "Paused": status == "paused",
                "Restarting": status == "restarting",
                "OOMKilled": oom,
                "Dead": status == "dead",
                "Pid": 4242 if status in _LIVE else 0,
                "ExitCode": exit_code,
                "Error": error,
                "StartedAt": started_at,
                "FinishedAt": ZERO_TIME if status in _LIVE or status == "created" else OLD_START,
            },
            "RestartCount": restart_count,
            "HostConfig": {
                "RestartPolicy": {"Name": self.restart_policy, "MaximumRetryCount": 0},
                "AutoRemove": self.auto_remove,
            },
        }
        self.apply_health()

    def apply_health(self) -> None:
        """Write ``health`` and ``health_output`` into ``attrs["State"]["Health"]``.
        Call it after changing either, ``set_state`` calls it too."""
        state = self.attrs["State"]
        if self.health is None:
            state.pop("Health", None)
        else:
            state["Health"] = {
                "Status": self.health,
                "FailingStreak": 3 if self.health == "unhealthy" else 0,
                "Log": [{"ExitCode": 1, "Output": self.health_output}]
                if self.health_output
                else [],
            }

    @property
    def status(self):
        # Same as docker-py's Container.status.
        state = self.attrs["State"]
        if isinstance(state, dict):
            return state["Status"]
        return state

    def release_hung(self) -> None:
        """Let any hung ``exec_run`` return."""
        self._release.set()

    def stats(self, stream=False, one_shot=False):
        self.stats_calls.append({"stream": stream, "one_shot": one_shot})
        if self.stats_error is not None:
            raise self.stats_error
        # 64 MiB used of a 512 MiB limit, so the headline and status line carry
        # real numbers. CPU reads as unknown until ``cpu_sample`` is set.
        out: dict = {"memory_stats": {"usage": 64 * 1024 * 1024, "limit": 512 * 1024 * 1024}}
        if self.cpu_sample is not None:
            total, system, online = self.cpu_sample
            out["cpu_stats"] = {
                "cpu_usage": {"total_usage": total},
                "system_cpu_usage": system,
                "online_cpus": online,
            }
            # A one-shot read has no earlier sample inside it: Docker leaves
            # precpu_stats zeroed, so reading it gives a figure that is wrong.
            out["precpu_stats"] = {"cpu_usage": {"total_usage": 0}, "system_cpu_usage": 0}
        return out

    def exec_run(self, cmd, demux=False):
        self.exec_calls.append(cmd)
        if self.exec_error is not None:
            raise self.exec_error
        if self.exec_hang:
            self._release.wait(HANG_CAP)
        return FakeExecResult()


class _Collection:
    def __init__(self, client: FakeClient):
        self._client = client

    def list(self, all=False, ignore_removed=False):
        self._client.list_calls += 1
        if self._client.list_error is not None:
            raise self._client.list_error
        return list(self._client.fleet)


class FakeClient:
    def __init__(self, fleet=()):
        self.fleet = list(fleet)
        # Fault knob: an exception raised by every containers.list call.
        self.list_error: Exception | None = None
        self.list_calls = 0
        self.closed = False
        self.containers = _Collection(self)

    def ping(self):
        return True

    def version(self):
        return {"Version": "fake"}

    def close(self):
        self.closed = True


@dataclass
class Push:
    key: str
    success: bool
    error: str
    duration: object


class RecordingPusher:
    def __init__(self):
        self.pushes: list[Push] = []
        # Fault knob: a push to one of these keys fails.
        self.fail_keys: set[str] = set()

    def push(self, key, success, error="", duration=None):
        self.pushes.append(Push(key, success, error, duration))
        return key not in self.fail_keys


class FaultWriter(Writer):
    """A ``Writer`` whose file write can fail. ``write_error`` is the fault knob,
    an exception raised by every ``reconcile`` while it is set."""

    def __init__(self, output_path: str):
        super().__init__(output_path)
        self.write_error: Exception | None = None

    def reconcile(self, endpoints, external_endpoints=None):
        if self.write_error is not None:
            raise self.write_error
        return super().reconcile(endpoints, external_endpoints)


class RunCheckSpy:
    def __init__(self):
        self.calls: list[tuple] = []

    def __call__(self, check, container, registry=None, reg_key=None):
        self.calls.append((reg_key, check.kind, container.name))
        return Verdict(True, f"{check.kind} ok", None)


_STAMP = re.compile(r"rendered: \S+")


def normalize(text: str) -> str:
    """The generated file without its timestamp."""
    return _STAMP.sub("rendered: <stamp>", text)


@dataclass
class Cycle:
    """What one ``_tick`` produced: the file on disk after it and its pushes."""

    text: str
    pushes: list[Push] = field(default_factory=list)

    @property
    def doc(self) -> dict:
        return yaml.safe_load(self.text) or {}

    @property
    def endpoints(self) -> list:
        return self.doc.get("endpoints") or []

    @property
    def external(self) -> list:
        return self.doc.get("external-endpoints") or []

    def ext(self, name: str) -> dict | None:
        found = [d for d in self.external if d["name"] == name]
        assert len(found) <= 1, f"{name} declared {len(found)} times"
        return found[0] if found else None

    def tier1(self, name: str) -> dict | None:
        found = [d for d in self.endpoints if d["name"] == name]
        return found[0] if found else None

    def pushed_keys(self) -> list[str]:
        return [p.key for p in self.pushes]

    def pushes_for(self, key: str) -> list[Push]:
        return [p for p in self.pushes if p.key == key]


class Rig:
    """One autogatus process, built the way ``run()`` builds it, ticked by hand."""

    def __init__(
        self,
        tmp_path,
        fleet=(),
        *,
        excludes=(),
        exec_enabled: bool = True,
        stack_map: dict | None = None,
        monitor_cls=ContainerMonitor,
        monitoring: bool = True,
        push_interval: float | None = None,
    ):
        self.push_interval = push_interval
        self.client = FakeClient(fleet)
        self.pusher = RecordingPusher()
        self.output = str(tmp_path / "out" / "autogatus.yaml")
        self.excludes = list(excludes)
        self.exec_enabled = exec_enabled
        self.stack_map = dict(stack_map or {})
        self.monitor_cls = monitor_cls
        self.monitoring = monitoring
        self.store: Store | None = None
        self.monitor: ContainerMonitor | None = None
        self.writer: FaultWriter
        self.restart()

    def restart(self) -> None:
        """A new monitor, store and writer, as run() makes them on startup. The
        process-wide log notes (offline, tier-1 skips, bad durations) start
        empty too, as in a new process."""
        for name in (
            "offline_notes",
            "done_notes",
            "auto_remove_notes",
            "tier1_skips",
            "tier1_collisions",
            "unconsumed_notes",
        ):
            notes = getattr(reconcile, name, None)
            if notes is not None:
                notes.reset()
        duration_notes = getattr(duration, "duration_notes", None)
        if duration_notes is not None:
            duration_notes.reset()
        self.writer = FaultWriter(self.output)
        if not self.monitoring:
            self.store = None
            self.monitor = None
            return
        self.store = Store()
        self.monitor = self.monitor_cls(
            client=self.client,
            pusher=self.pusher,
            token="tok",
            stack_map=self.stack_map,
            thresholds=Thresholds(mem_percent=95.0, cpu_percent=None),
            excludes=self.excludes,
            headline_metric="mem_used_mb",
            heartbeat_interval="90s",
            default_group="",
            store=self.store,
            default_alert_types=["custom"],
            exec_enabled=self.exec_enabled,
            resync_interval=15,
            failure_latch=3,
        )
        # The keepalive interval (C25). None keeps the monitor's default, a
        # quarter of the heartbeat. 0 pushes every cycle, as before b5.
        if self.push_interval is not None:
            self.monitor.push_interval = self.push_interval

    def read(self) -> str:
        try:
            with open(self.output) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def tick(self) -> Cycle:
        self.pusher.pushes = []
        entry._tick(self.client, self.writer, self.monitor)
        return Cycle(self.read(), list(self.pusher.pushes))


class RunawayLoop(BaseException):
    """Raised by the scripted sleep when ``run()`` is still going long after a
    test expected it to stop. A BaseException, so ``run()``'s own ``except
    Exception`` cannot swallow it and spin."""


class RunHarness:
    """What ``make_deps`` built: the ``Deps`` plus the fakes it wired in."""

    def __init__(self, deps, clients, pushers, monitors, sleeps):
        self.deps = deps
        self.clients: list[FakeClient] = clients
        self.pushers: list = pushers
        self.monitors: list = monitors
        self.sleeps: list[float] = sleeps
        self.tokens: list[str] = []

    def run(self) -> int:
        return entry.run(self.deps)


def make_deps(
    tmp_path,
    fleet=(),
    *,
    env: dict | None = None,
    stop_after: int | None = None,
    on_sleep=None,
    token_dir=None,
    writer=None,
    max_sleeps: int = 50,
) -> RunHarness:
    """``Deps`` for ``entry.run`` with a fake Docker client, pusher and clock.

    ``stop_after`` sets the stop event on that many calls to the sleep, so the
    loop runs that many cycles. ``on_sleep(n)`` runs first on the nth sleep. The
    sleep raises ``RunawayLoop`` past ``max_sleeps`` so a loop that ignores the stop
    event cannot hang it. ``env`` goes through ``load_config``.
    """
    out = str(tmp_path / "out" / "autogatus.yaml")
    environ = {
        "AUTOGATUS_OUTPUT": out,
        "AUTOGATUS_MONITOR_CONTAINERS": "true",
        "AUTOGATUS_WEB": "false",
        "AUTOGATUS_RESYNC_INTERVAL": "15s",
        **(env or {}),
    }
    settings = entry.load_config(environ)
    stop = threading.Event()
    clients: list[FakeClient] = []
    pushers: list = []
    monitors: list = []
    sleeps: list[float] = []

    def docker_factory():
        if len(clients) > max_sleeps:
            raise RunawayLoop("run() reconnected without ever stopping")
        c = FakeClient(fleet)
        clients.append(c)
        return c

    harness: RunHarness

    def pusher_factory(url, token, timeout):
        p = RecordingPusher()
        pushers.append(p)
        harness.tokens.append(token)
        return p

    def monitor_factory(**kw):
        m = ContainerMonitor(**kw)
        monitors.append(m)
        return m

    def sleep(seconds):
        sleeps.append(seconds)
        n = len(sleeps)
        if n > max_sleeps:
            raise RunawayLoop("run() never stopped")
        if on_sleep is not None:
            on_sleep(n)
        if stop_after is not None and n >= stop_after:
            stop.set()
        return stop.is_set()

    deps = entry.Deps(
        settings=settings,
        docker_factory=docker_factory,
        stop=stop,
        writer=writer or FaultWriter(out),
        pusher_factory=pusher_factory,
        token_dir=token_dir or str(tmp_path / "out"),
        sleep=sleep,
        monitor_factory=monitor_factory,
    )
    harness = RunHarness(deps, clients, pushers, monitors, sleeps)
    return harness


def cycle_record(cycle: Cycle) -> dict:
    """A JSON-able record of one cycle, for the golden."""
    return {
        "file": normalize(cycle.text),
        "pushes": [[p.key, p.success, p.error, p.duration] for p in cycle.pushes],
    }


def no_label_fleet() -> list[FakeContainer]:
    """A mixed fleet that carries no autogatus.offline label anywhere."""
    return [
        FakeContainer(
            "web",
            labels={
                "com.docker.compose.service": "web",
                "gatus.enable": "true",
                "gatus.site.url": "http://web:80/health",
                "gatus.site.alerts": "custom",
            },
        ),
        FakeContainer("worker"),
        FakeContainer("job", status="exited", exit_code=0, restart_policy="no"),
        FakeContainer("made", status="created"),
        FakeContainer("crashy"),
        FakeContainer("quiet", labels={"autogatus.alerts": "none"}),
        FakeContainer(
            "structured",
            labels={
                "autogatus.alerts.0.type": "custom",
                "autogatus.alerts.0.failure-threshold": "5",
                "autogatus.alerts.0.send-on-resolved": "true",
            },
        ),
        FakeContainer(
            "optout",
            labels={"autogatus.enable": "false", "autogatus.check.ping.exec": "true"},
        ),
        FakeContainer("skipme", labels={"autogatus.check.port.exec": "true"}),
        FakeContainer("sleepy", labels={"autogatus.snooze": "2m"}),
        FakeContainer("fresh", labels={"autogatus.snooze": "1h"}, started_at=started_now()),
        FakeContainer("restarter"),
        FakeContainer("pauser"),
        FakeContainer(
            "probed",
            status="exited",
            exit_code=1,
            labels={"gatus.enable": "true", "gatus.api.url": "tcp://probed:9"},
        ),
    ]


def run_no_label_fleet(tmp_path, push_interval: float | None = None) -> list[dict]:
    """Two cycles over ``no_label_fleet``. Between them crashy exits, restarter
    bumps its restart count and pauser pauses."""
    fleet = no_label_fleet()
    rig = Rig(
        tmp_path,
        fleet,
        excludes=["skipme"],
        stack_map={"web": "apps"},
        push_interval=push_interval,
    )
    records = [cycle_record(rig.tick())]
    by_name = {c.name: c for c in fleet}
    by_name["crashy"].set_state("exited", exit_code=1)
    by_name["restarter"].set_state("running", restart_count=1)
    by_name["pauser"].set_state("paused")
    records.append(cycle_record(rig.tick()))
    return records


def drop_snooze_alerts(doc: dict) -> dict:
    """b4's golden holds ``fresh`` (snoozed) without the alerts b4 stripped while
    it was snoozed. C27 stopped stripping them, so the one difference between the
    golden and today's file is that row's alerts block. This asserts it is there
    and removes it, so the rest of the file is compared to the golden unedited."""
    for d in doc["external-endpoints"]:
        if d["name"] == "fresh":
            assert d.get("alerts"), "a snoozed container keeps its alerts (C27)"
            del d["alerts"]
    return doc


def dump_golden(records) -> str:
    return json.dumps({"cycles": records}, indent=2, sort_keys=True) + "\n"
