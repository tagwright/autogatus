"""Container monitoring: collect health for every container, declare external
endpoints in the Gatus config, and push per-container verdicts.

Behaviour that keeps the dashboard honest:
- A container is monitored when Docker's own state says it has run (see
  lifecycle.py): running, or stopped with a StartedAt, or a start that failed.
  That is read fresh each cycle with nothing remembered, so a stopped service
  keeps its endpoint and flips to failing (with a heartbeat backstop) across an
  autogatus or host restart. A container that was created and never started is
  not monitored. A one-shot that exited 0 under a restart policy of no or
  on-failure is done: declared normally and pushed a completed verdict, not down.
- A container labeled autogatus.offline=true is always declared, even one never
  started, so its Gatus history survives an autogatus restart. While it is
  parked (created by docker compose up --no-start and never started since) its
  liveness and check endpoints are frozen: declared with enabled: false and no
  alerts, and nothing is pushed to them. Running, restarting or paused with the
  label is drift and pages. Any other state with the label (it has run since it
  was created) is monitored normally, with a hint on how to re-park it.
- If a container is removed entirely, its declaration is dropped.
- Stats are one-shot reads, and CPU percent is the change since the previous
  cycle's sample of the same container (``_cpu_prev``), unknown on a first one.
- A liveness verdict is pushed only when the push rule says so (``_push_due``):
  every cycle it fails and for 10 after, on any change, on a keepalive at
  ``push_interval``, and whenever the last push failed. Checks push once per run.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from typing import Any

from .alerts import build_alerts, filter_alerts, parse_alerts
from .checks import MAX_CHECK_TIMEOUT, parse_container_checks, run_check
from .collector import _uptime_seconds, collect_health
from .duration import duration_notes, parse_duration_seconds
from .gatuskey import CollisionNotes, KeyOwners, gatus_key, unproven_chars
from .health import Thresholds, Verdict, evaluate
from .lifecycle import (
    auto_removed,
    completed_verdict,
    failed_start,
    has_run,
    is_done,
    restart_policy,
)
from .lifecycle import status as state_status
from .offline import LIVE, NONE, PARKED, RAN, classify, drift_verdict, parked_verdict, ran_verdict
from .reconcile import CONTAINED_LOG, auto_remove_notes, done_notes, list_containers
from .validate import SkipNotes, go_duration_ns, tier2_problem

logger = logging.getLogger("autogatus")

# Per-container override of alert channels (distinct from the gatus.* opt-in
# namespace used to declare probe endpoints).
ALERTS_LABEL = "autogatus.alerts"
# Per-container opt-out of tier-2 auto monitoring. Note the polarity: gatus.enable
# opts a container INTO tier-1 probed endpoints, autogatus.enable=false opts it OUT
# of tier-2 auto monitoring. Declared autogatus.check.* checks still run regardless.
# autogatus.offline=true (see offline.py) is separate again: it never adds a
# liveness endpoint to an opted-out or excluded container, but it still freezes
# that container's checks while it is parked and drops its tier-1 alerts.
ENABLE_LABEL = "autogatus.enable"
_FALSE = {"false", "0", "no", "off"}
_TRUE = {"true", "1", "yes", "on"}
# Per-container threshold overrides for tier-2 evaluation (percent, none disables).
MEM_THRESHOLD_LABEL = "autogatus.mem-threshold"
CPU_THRESHOLD_LABEL = "autogatus.cpu-threshold"
# Startup grace: suppress a container's alerts while its uptime is under this.
SNOOZE_LABEL = "autogatus.snooze"

_SAFE = re.compile(r"[^a-zA-Z0-9_-]+")

# The push key is Gatus's own key (gatuskey.gatus_key). The old name stays as an
# alias of the one key function.
_gatus_key = gatus_key


def _safe(s: str) -> str:
    return _SAFE.sub("-", s).strip("-") or "unknown"


@dataclass
class _Candidate:
    """One auto endpoint that Gatus would accept and autogatus can push to,
    waiting on the collision pass. ``order`` is its place in the survivor rule
    (C11): container name, then the liveness endpoint before checks, checks by
    check id."""

    container: Any
    key: str
    decl: dict
    order: tuple
    stack: str = ""
    running: bool = False
    oclass: str = NONE
    chk: Any = None
    run_secs: float = 0.0
    frozen: bool = False
    due: bool = False

    @property
    def ref(self) -> str:
        return f"{self.decl.get('group', '')}/{self.decl.get('name', '')}"


# A failing verdict keeps the next cycles pushed too (C25), so Gatus's failure
# and success thresholds see a run of results and not one.
FAIL_TAIL_CYCLES = 10

# Pushes to Gatus go out from this many workers (C26, B5-P8).
PUSH_WORKERS = 8

# The CPU and memory figures of a status line change every cycle and Gatus does
# not keep a success push's text, so they are not a change worth a push.
_VOLATILE = re.compile(r"\scpu=\S+\smem=\S+")


@dataclass
class _PushState:
    sig: tuple
    last_ok: float | None = None
    last_failed: bool = False
    last_fail_cycle: int | None = None


def _signature(v: Verdict) -> tuple:
    return (v.success, _VOLATILE.sub("", v.error))


class ContainerMonitor:
    def __init__(
        self,
        client,
        pusher,
        token: str,
        stack_map: dict,
        thresholds: Thresholds,
        excludes,
        headline_metric: str = "mem_percent",
        heartbeat_interval: str = "90s",
        default_group: str = "",
        max_workers: int = 16,
        store=None,
        default_alert_types=None,
        exec_enabled=False,
        resync_interval: int = 15,
        failure_latch: int = 3,
        push_interval: float | None = None,
        push_timeout: float = 15.0,
        clock=time.monotonic,
    ):
        self.client = client
        self.pusher = pusher
        self.token = token
        self.stack_map = stack_map or {}
        self.thresholds = thresholds
        self.excludes = list(excludes or [])
        self.headline_metric = headline_metric
        self.heartbeat_interval = heartbeat_interval
        self.default_group = default_group
        self.max_workers = max_workers
        self.store = store
        # Default alert channels for auto-monitored containers, overridable per
        # container via the autogatus.alerts label.
        self.default_alert_types = list(default_alert_types) if default_alert_types else ["custom"]
        self.exec_enabled = exec_enabled
        self.resync_interval = resync_interval
        self.failure_latch = failure_latch
        # How long a liveness push may be held back while nothing changes (C25).
        # None is a quarter of the heartbeat, 0 pushes every cycle.
        quarter = (go_duration_ns(heartbeat_interval) or 90e9) / 1e9 / 4
        if push_interval is None or push_interval >= quarter * 4:
            push_interval = quarter
        self.push_interval = push_interval
        # The push phase ends at the larger of the push timeout and a quarter of
        # the heartbeat (C26, B5-P8), and a push not sent by then is due again.
        self.push_deadline = max(float(push_timeout), quarter)
        # How many verdicts the push rule held back in the last ``push_all``.
        self.last_held = 0
        self._clock = clock
        # The push rule's memory, per liveness key: what was last pushed, when a
        # push last succeeded, whether the last one failed, and the cycle of the
        # last failing push. ``_live_keys`` names the keys this cycle's liveness
        # verdicts carry, which the rule covers and a check's key never is.
        self._cycle = 0
        self._push_state: dict[str, _PushState] = {}
        self._live_keys: set[str] = set()
        # Keys whose container is snoozed this cycle: a failing verdict for one
        # is held back at push time (C27). The WARN for a window at or above the
        # heartbeat is kept once per (container, endpoint).
        self._snoozed_keys: set[str] = set()
        self._warned_snooze: set[tuple] = set()
        # Each container's CPU counters from the last cycle that read them, by
        # container id, so CPU percent is the change since then (C24).
        self._cpu_prev: dict[str, tuple] = {}
        self._warned_exec_disabled = False
        # Point-in-time failures (OOM, a restart bump) show for one cycle then
        # recover, so Gatus's default failure-threshold of 3 never fires. Latch
        # them failing for a few cycles. name -> [remaining_cycles, reason].
        self._latched: dict[str, list] = {}
        self._warned_bad_threshold: set[str] = set()
        self._prev_restart: dict[str, int] = {}
        # Checks run on their own cadence, so remember when each last ran and its
        # last verdict (reused between runs so the endpoint stays in the store).
        self._check_last_run: dict[str, float] = {}
        self._check_last_verdict: dict = {}
        # A wedged exec check leaves its worker thread running. We track those by
        # key so we do not launch another run on top of it (which would pile up
        # orphan processes in the target container). Warnings are deduped.
        self._check_inflight: dict = {}
        self._warned_inflight: set[str] = set()
        # Checks run after the cycle's liveness pushes (C23). ``defer_checks``
        # asks the next ``reconcile`` to leave them for ``run_checks``. A check
        # that outlives the phase bound finishes on its own and its verdict
        # waits in ``_late`` for a later cycle's push.
        self._defer = False
        self._pending: tuple | None = None
        self._late: set[str] = set()
        self._warned_capped: set[tuple] = set()
        self._lock = threading.Lock()
        self._abandoned_now: set[str] = set()
        # Auto endpoints that lose a Gatus key to another endpoint (C11), warned
        # once per (key, loser) while the collision lasts.
        self._collisions = CollisionNotes()
        # The cycle's shared container listing and the keys the tier-1 pass
        # already holds, set by offer_listing.
        self._offered: list | None = None
        self._claimed: dict | None = None
        # Auto endpoints Gatus would refuse, skipped with one WARN each while
        # the cause lasts.
        self._skips = SkipNotes()

    def _excluded(self, name: str) -> bool:
        return any(pat and pat in name for pat in self.excludes)

    @staticmethod
    def _contained(container, err: Exception) -> None:
        """Log an error that cost one container its endpoints this cycle."""
        logger.warning(CONTAINED_LOG, getattr(container, "name", "?"), type(err).__name__, err)

    def _skip_invalid(self, container, decl: dict) -> bool:
        """True, with one WARN while the cause lasts, when Gatus would refuse
        ``decl``. The caller then neither declares nor pushes it."""
        problem = tier2_problem(decl)
        if problem is None:
            return False
        ref = f"{decl.get('group', '')}/{decl.get('name', '')}"
        self._skips.skip(container.name, ref, problem)
        return True

    def _skip_unproven(self, container, decl: dict, key: str) -> bool:
        """True, with one WARN while the cause lasts, when no recorded Gatus
        vector proves a push to ``key`` arrives (C10, B5-P10). The caller then
        neither declares nor pushes it."""
        bad = unproven_chars(key)
        if not bad:
            return False
        shown = ", ".join(repr(c) for c in bad)
        ref = f"{decl.get('group', '')}/{decl.get('name', '')}"
        self._skips.skip(
            container.name,
            ref,
            f"Gatus key {key!r} holds {shown}, which no recorded Gatus v5.36.0 push "
            "proves reaches it, so it is never pushed",
        )
        return True

    @staticmethod
    def _offline_class(container) -> str:
        return classify(container.labels or {}, getattr(container, "attrs", None))

    def _eligible(self, container, oclass: str) -> bool:
        """Whether a container gets a liveness endpoint this cycle, from its
        offline class and Docker's own state alone (#1460). A container declared
        offline always does, in every class. Any other does when it is running,
        has run (a StartedAt Docker never clears), or failed to start. A
        container that was only created gets none. Nothing is remembered, so a
        fresh monitor reads the same as a long-running one."""
        if oclass != NONE:
            return True
        attrs = getattr(container, "attrs", None)
        return state_status(attrs) == "running" or has_run(attrs) or failed_start(attrs)

    def _auto_removed(self, container) -> bool:
        """True for a ``--rm`` container that has not opted in with
        autogatus.enable=true (B5-F5). It gets no liveness endpoint, because each
        one that comes and goes rewrites the config and restarts Gatus."""
        val = (container.labels or {}).get(ENABLE_LABEL)
        if val is not None and str(val).strip().lower() in _TRUE:
            return False
        return auto_removed(getattr(container, "attrs", None))

    @staticmethod
    def _frozen(oclass: str) -> bool:
        """A parked container's liveness and check endpoints are frozen:
        declared with enabled: false and no alerts, and never pushed."""
        return oclass == PARKED

    def _monitor_disabled(self, container) -> bool:
        """True if the container opted out of tier-2 monitoring with
        autogatus.enable=false. Checks are unaffected, they are a separate opt-in."""
        val = (container.labels or {}).get(ENABLE_LABEL)
        return val is not None and str(val).strip().lower() in _FALSE

    def _stack_for(self, container) -> str:
        service = (container.labels or {}).get("com.docker.compose.service", "")
        if service and service in self.stack_map:
            return _safe(self.stack_map[service])
        if self.default_group:
            return _safe(self.default_group)
        return _safe(container.name)

    def _threshold_label(self, labels, key, default):
        if key not in labels:
            return default
        raw = str(labels[key]).strip().lower()
        if raw in {"", "none", "off", "disabled"}:
            return None
        try:
            return float(raw)
        except ValueError:
            if key not in self._warned_bad_threshold:
                logger.warning("bad %s=%r, using the global default", key, labels[key])
                self._warned_bad_threshold.add(key)
            return default

    def _thresholds_for(self, container):
        """The container's Thresholds, with autogatus.mem-threshold /
        autogatus.cpu-threshold overriding the globals when present."""
        labels = container.labels or {}
        mem = self._threshold_label(labels, MEM_THRESHOLD_LABEL, self.thresholds.mem_percent)
        cpu = self._threshold_label(labels, CPU_THRESHOLD_LABEL, self.thresholds.cpu_percent)
        if mem == self.thresholds.mem_percent and cpu == self.thresholds.cpu_percent:
            return self.thresholds
        return Thresholds(
            mem_percent=mem,
            cpu_percent=cpu,
            fail_on_restart=self.thresholds.fail_on_restart,
            fail_on_unhealthy=self.thresholds.fail_on_unhealthy,
        )

    def _snooze_window(self, container) -> float:
        """The container's autogatus.snooze window in seconds, 0 when it has none."""
        val = (container.labels or {}).get(SNOOZE_LABEL)
        if not val or str(val).strip().lower() in {"", "none", "0"}:
            return 0.0
        return parse_duration_seconds(
            val, 0.0, source=f"{SNOOZE_LABEL} on {container.name}", owner=container.name
        )

    def _snoozed(self, container) -> bool:
        """True while a container's uptime is under its autogatus.snooze window,
        so a deploy or restart does not page during the settling period."""
        window = self._snooze_window(container)
        if window <= 0:
            return False
        state = (getattr(container, "attrs", None) or {}).get("State", {}) or {}
        up = _uptime_seconds(state.get("StartedAt", ""))
        return up is not None and up < window

    def _hold_while_snoozed(self, c, key: str, heartbeat: str) -> None:
        """Snooze acts at push time (C27, B5-F4): the declaration is never
        changed, and while the container is snoozed a failing verdict for this
        key is held back (``push_all``). A window at or above the endpoint's
        heartbeat lets the heartbeat expire inside it, so that is a WARN, once
        for each (container, endpoint)."""
        window = self._snooze_window(c)
        if window <= 0:
            return
        beat = (go_duration_ns(heartbeat) or 0) / 1e9
        tag = (c.name, key)
        if beat and window >= beat and tag not in self._warned_snooze:
            self._warned_snooze.add(tag)
            logger.warning(
                "%s on %s: %s %gs is at least the heartbeat %gs, so Gatus can report "
                "no update received while failing pushes are held back",
                key,
                c.name,
                SNOOZE_LABEL,
                window,
                beat,
            )
        if self._snoozed(c):
            self._snoozed_keys.add(key)

    def _apply_latch(self, name, health, prev_restart, verdict):
        """Arm a latch on a point-in-time event (OOM or a restart bump) and, while
        a latch is active, force the verdict failing so Gatus's threshold can fire."""
        restarted = prev_restart is not None and health.restart_count > prev_restart
        oom = health.state == "running" and health.oom_killed
        if (restarted or oom) and self.failure_latch > 0:
            reason = "OOMKilled" if oom else f"restarted ({prev_restart}->{health.restart_count})"
            self._latched[name] = [self.failure_latch, reason]
        latch = self._latched.get(name)
        if not latch:
            return verdict
        latch[0] -= 1
        if latch[0] <= 0:
            self._latched.pop(name, None)
        if verdict.success:
            reason = latch[1]
            return Verdict(
                False, f"{reason} (latched) | {verdict.error}", verdict.headline, [reason]
            )
        return verdict

    @staticmethod
    def _container_alert_fields(labels: dict) -> dict:
        """Pull the autogatus.alerts config (scalar and indexed) into a field
        dict parse_alerts understands, keyed without the autogatus. prefix."""
        out = {}
        for k, v in (labels or {}).items():
            if k == ALERTS_LABEL or k.startswith(ALERTS_LABEL + "."):
                out[k[len("autogatus.") :]] = v
        return out

    def _alerts_for(self, container) -> list:
        """Resolve a container's requested alerts as full Gatus alert dicts: its
        autogatus.alerts (shorthand or structured) if present, else the global
        default expanded from AUTOGATUS_ALERT_TYPES."""
        name = container.name
        stack = self._stack_for(container)
        fields = self._container_alert_fields(container.labels or {})
        alerts = parse_alerts(
            fields, default_description=f"{name} ({stack})", context=f"container {name}"
        )
        if alerts is None:
            alerts = build_alerts(self.default_alert_types, f"{name} ({stack})")
        return alerts

    def _liveness_candidate(self, c, stack, running, oclass, allowlist) -> _Candidate | None:
        """One container's liveness declaration, or None when Gatus would refuse
        it (C7) or no vector proves its key (C10), which is skipped. Its verdict
        waits on the collision pass and the stats read."""
        name = c.name
        key = gatus_key(stack, name)
        decl: dict = {
            "name": name,
            "group": stack,
            "token": self.token,
            "heartbeat": {"interval": self.heartbeat_interval},
        }
        if self._frozen(oclass):
            # Parked: still declared, so Gatus keeps the endpoint and its
            # history, but disabled (no heartbeat check) with no alerts, and
            # nothing is pushed, so the row holds its last result and pages
            # nobody.
            decl["enabled"] = False
        else:
            # Snooze never changes the declaration (C27): failing pushes are
            # held back at push time instead.
            self._hold_while_snoozed(c, key, self.heartbeat_interval)
            requested = self._alerts_for(c)
            alerts = (
                filter_alerts(requested, allowlist, key) if allowlist is not None else requested
            )
            if alerts:
                decl["alerts"] = alerts
        if self._skip_invalid(c, decl) or self._skip_unproven(c, decl, key):
            return None
        return _Candidate(c, key, decl, (name, 0, ""), stack=stack, running=running, oclass=oclass)

    def _liveness(self, cand: _Candidate, health, now, declarations, push_verdicts, declared_keys):
        """Declare a liveness endpoint that kept its key and queue its verdict."""
        c, key, stack, name = cand.container, cand.key, cand.stack, cand.container.name
        if self._frozen(cand.oclass):
            # The latch is not armed and nothing is pushed. The store shows why.
            self._prev_restart[name] = health.restart_count
            declarations.append(cand.decl)
            declared_keys.add(key)
            if self.store is not None:
                self.store.update(key, stack, name, health, parked_verdict(), now)
            return
        prev_restart = self._prev_restart.get(name)
        verdict = evaluate(
            health,
            self._thresholds_for(c),
            prev_restart_count=prev_restart,
            headline_metric=self.headline_metric,
        )
        attrs = getattr(c, "attrs", None)
        if is_done(attrs, cand.oclass):
            # A finished one-shot: shown as completed, never latched failing,
            # and any latch armed before it finished is dropped. The restart
            # count is still recorded so a later re-run compares fairly.
            policy = restart_policy(attrs) or ""
            self._latched.pop(name, None)
            verdict = completed_verdict(verdict, policy)
            done_notes.observe(c, policy)
        else:
            verdict = self._apply_latch(name, health, prev_restart, verdict)
        self._prev_restart[name] = health.restart_count
        if cand.oclass == LIVE:
            verdict = drift_verdict(verdict, health.state)
        elif cand.oclass == RAN:
            verdict = ran_verdict(verdict)
        declarations.append(cand.decl)
        declared_keys.add(key)
        push_verdicts.append((key, verdict))
        self._live_keys.add(key)
        if self.store is not None:
            self.store.update(key, stack, name, health, verdict, now)

    def _check_candidate(self, chk, c, classes, allowlist) -> _Candidate | None:
        """One check's declaration, run cadence and derived heartbeat, or None
        when Gatus would refuse it (C7) or no vector proves its key (C10). The
        heartbeat is a multiple of the run interval, so one skipped cycle does
        not false-alarm but a stopped check still goes down."""
        key = gatus_key(chk.group, chk.name)
        run_secs = parse_duration_seconds(
            chk.interval,
            float(self.resync_interval),
            source=f"autogatus.check.{chk.id}.interval on {c.name}",
            owner=c.name,
        )
        heartbeat = f"{max(int(run_secs * 3), 30)}s"
        base = {
            "name": chk.name,
            "group": chk.group,
            "token": self.token,
            "heartbeat": {"interval": heartbeat},
        }
        if self._skip_invalid(c, base):
            return None  # never run, declared or pushed
        frozen = self._frozen(classes.get(c.name, NONE))
        decl: dict = {**base, "heartbeat": {"interval": heartbeat}}
        if frozen:
            decl["enabled"] = False
        else:
            self._hold_while_snoozed(c, key, heartbeat)
            requested = chk.alerts or []
            alerts = (
                filter_alerts(requested, allowlist, key) if allowlist is not None else requested
            )
            if alerts:
                decl["alerts"] = alerts
        if self._skip_invalid(c, decl) or self._skip_unproven(c, decl, key):
            return None
        return _Candidate(
            c, key, decl, (c.name, 1, chk.id), chk=chk, run_secs=run_secs, frozen=frozen
        )

    def _declare_check(self, cand: _Candidate, declarations, declared_keys):
        """Declare a check that kept its key. A parked check also shows as
        parked in the store, since it will not run."""
        declarations.append(cand.decl)
        declared_keys.add(cand.key)
        if cand.frozen and self.store is not None:
            chk = cand.chk
            self.store.update(cand.key, chk.group, chk.name, None, parked_verdict(), time.time())

    def _settle_check(self, cand: _Candidate, now, push_verdicts):
        """Queue a check's verdict if it ran this cycle, or finished late from an
        earlier one. Between runs the last verdict keeps it in the store."""
        chk, key = cand.chk, cand.key
        late = key in self._late
        self._late.discard(key)
        verdict = self._check_last_verdict.get(key)
        if (cand.due or late) and verdict is not None and key not in self._abandoned_now:
            push_verdicts.append((key, verdict))
        if self.store is not None and verdict is not None:
            self.store.update(key, chk.group, chk.name, None, verdict, now)

    def offer_listing(self, containers, claimed: dict | None = None) -> None:
        """Hand the monitor the cycle's one container listing
        (``reconcile.list_containers``), which the next ``reconcile`` consumes
        instead of listing again, and the Gatus keys the tier-1 endpoints hold
        (``gather_endpoints``' ``claims``), which every auto endpoint yields to
        (C11). A separate call keeps ``reconcile``'s signature what its callers
        and subclasses use."""
        self._offered = containers
        self._claimed = claimed

    def defer_checks(self) -> None:
        """Ask the next ``reconcile`` to declare this cycle's checks but not run
        them, so the caller can push the liveness verdicts first and then call
        ``run_checks`` (C23)."""
        self._defer = True

    def mark_written(self, declarations) -> None:
        """Tell the pusher which keys the file Gatus reads now holds, so a 404
        that outlives Gatus's reload is a WARN, not a DEBUG (C10)."""
        mark = getattr(self.pusher, "mark_written", None)
        if mark is not None:
            mark({gatus_key(d.get("group", ""), d.get("name", "")) for d in declarations})

    def reconcile(self, allowlist=None):
        """Return ``(declarations, verdicts)``.

        ``declarations`` are Gatus external-endpoint dicts; ``verdicts`` is a list
        of ``(key, Verdict)`` to push after Gatus has loaded the declarations.
        ``allowlist`` is the set of providers Gatus has configured; requested
        alert channels not in it are dropped with a warning. Raises
        ``DockerListError`` if the daemon cannot be listed, so the caller keeps
        the last-good config instead of writing an empty one. Uses the listing
        ``offer_listing`` handed over, else lists here.

        No two endpoints in the result share a Gatus key, and none shares one
        with a tier-1 endpoint ``offer_listing`` named (C11): the loser is
        skipped with one WARN, before its stats are read or its check runs.
        """
        containers, self._offered = self._offered, None
        claimed, self._claimed = self._claimed, None
        if containers is None:
            containers = list_containers(self.client)

        listed = containers
        present = {c.name for c in containers}
        now = time.time()
        declarations: list = []
        push_verdicts: list = []
        declared_keys: set[str] = set()

        self._skips.begin()
        self._collisions.begin()
        self._cycle += 1
        self._live_keys = set()
        self._snoozed_keys = set()

        # The autogatus.offline class of every container, read fresh each cycle
        # from the label and Docker's own state. Nothing about it is remembered.
        # Every per-container step below catches its own errors (C6): one
        # container that cannot be built is logged and skipped this cycle, and
        # the cycle goes on for every other container.
        classes: dict[str, str] = {}
        for c in containers:
            try:
                classes[c.name] = self._offline_class(c)
            except Exception as e:
                self._contained(c, e)
        containers = [c for c in containers if c.name in classes]

        candidates: list[_Candidate] = []

        # --- Liveness: every non-excluded container that has not opted out ---
        # Eligibility is cheap (labels/status); do it sequentially.
        for c in containers:
            try:
                if self._excluded(c.name) or self._monitor_disabled(c):
                    continue
                if self._auto_removed(c):
                    auto_remove_notes.observe(c)
                    continue  # a --rm container: no liveness endpoint (B5-F5)
                running = c.status == "running"
                if not self._eligible(c, classes[c.name]):
                    continue  # created and never started: nothing to monitor yet
                cand = self._liveness_candidate(
                    c, self._stack_for(c), running, classes[c.name], allowlist
                )
                if cand is not None:
                    candidates.append(cand)
            except Exception as e:
                self._contained(c, e)

        # --- Checks: exec/tcp probes autogatus runs, on their own cadence. These
        # are additional to liveness and apply to any container carrying the
        # labels, even one excluded or opted out of liveness monitoring. A check's
        # alert channels cascade: its own .alerts, else the container's
        # autogatus.alerts, else the global default. ---
        default_check_interval = f"{self.resync_interval}s"
        check_items = []
        saw_disabled_exec = False
        for c in containers:
            try:
                checks, disabled = parse_container_checks(
                    c.labels or {},
                    c.name,
                    self._stack_for(c),
                    default_alerts=self._alerts_for(c),
                    default_interval=default_check_interval,
                    exec_enabled=self.exec_enabled,
                )
            except Exception as e:
                self._contained(c, e)
                continue
            saw_disabled_exec = saw_disabled_exec or disabled
            for chk in checks:
                check_items.append((chk, c))

        if saw_disabled_exec and not self._warned_exec_disabled:
            logger.warning(
                "exec checks present but AUTOGATUS_ENABLE_EXEC is off; ignoring them "
                "(exec runs commands in containers, so it is opt-in)"
            )
            self._warned_exec_disabled = True

        for chk, c in check_items:
            try:
                cand = self._check_candidate(chk, c, classes, allowlist)
            except Exception as e:
                self._contained(c, e)
                continue
            if cand is not None:
                candidates.append(cand)

        # --- Collisions (C11): one endpoint per Gatus key across both tiers. A
        # tier-1 endpoint keeps its key, then the lower container name, then the
        # liveness endpoint before checks, checks by id. A loser is skipped
        # before it costs a stats read or a check run, so it can never write
        # over the survivor's check state, which is keyed by the Gatus key. ---
        # The claims go in survivor order, and the survivors then keep the
        # listing order, so the push order is what it was.
        owners = KeyOwners(self._collisions, claimed)
        kept = {
            id(cand)
            for cand in sorted(candidates, key=lambda x: x.order)
            if owners.claim(cand.key, cand.ref, cand.container.name)
        }
        live = [cand for cand in candidates if cand.chk is None and id(cand) in kept]
        kept_checks = [cand for cand in candidates if cand.chk is not None and id(cand) in kept]

        # Stats collection is the slow part (one daemon call per container), so
        # fan it out across a thread pool. Each call is an independent request.
        def _collect(cand):
            try:
                health = collect_health(
                    cand.container,
                    cand.stack,
                    with_stats=cand.running,
                    prev_cpu=self._cpu_prev.get(getattr(cand.container, "id", None)),
                )
                return cand, health, None
            except Exception as e:
                return cand, None, e

        healths = []
        if live:
            workers = min(self.max_workers, len(live))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                healths = list(pool.map(_collect, live))

        for cand, health, err in healths:
            if err is not None:
                self._contained(cand.container, err)
                continue
            self._remember_cpu(cand, health)
            try:
                self._liveness(cand, health, now, declarations, push_verdicts, declared_keys)
            except Exception as e:
                self._contained(cand.container, e)

        # Decide which checks are due. A parked container's checks never run (an
        # exec into a created container fails and a dial would only report the
        # stop). Its last-run time is dropped rather than advanced, so each check
        # is due on the first cycle after the container stops being parked.
        # Run the due checks concurrently, but skip any whose previous run is
        # still wedged (its exec thread has not returned), so a hung command does
        # not stack orphan processes in the target container.
        to_run = []
        for cand in kept_checks:
            key = cand.key
            cand.chk = self._capped(cand.chk, cand.container.name)
            if cand.frozen:
                self._check_last_run.pop(key, None)
                continue
            cand.due = (now - self._check_last_run.get(key, 0.0)) >= cand.run_secs
            if not cand.due:
                continue
            prev = self._check_inflight.get(key)
            if prev is not None and prev.is_alive():
                if key not in self._warned_inflight:
                    logger.warning(
                        "check %s is still running from a previous cycle, skipping this run", key
                    )
                    self._warned_inflight.add(key)
                continue
            self._warned_inflight.discard(key)
            to_run.append((cand.chk, cand.container, key))

        # Declare every check that kept its key. Its verdict, if it runs now, is
        # pushed by ``run_checks``.
        for cand in kept_checks:
            try:
                self._declare_check(cand, declarations, declared_keys)
            except Exception as e:
                self._contained(cand.container, e)
        defer, self._defer = self._defer, False
        self._pending = (kept_checks, to_run, now)

        if self.store is not None:
            self.store.prune(declared_keys)
        self._skips.end()
        self._collisions.end()
        duration_notes.prune(present)

        # Forget containers and checks that no longer exist.
        done_notes.prune(listed)
        auto_remove_notes.prune(listed)
        listed_ids = {getattr(c, "id", None) for c in listed}
        self._cpu_prev = {k: v for k, v in self._cpu_prev.items() if k in listed_ids}
        self._push_state = {k: v for k, v in self._push_state.items() if k in declared_keys}
        self._prev_restart = {k: v for k, v in self._prev_restart.items() if k in present}
        self._latched = {k: v for k, v in self._latched.items() if k in present}
        self._check_last_run = {k: v for k, v in self._check_last_run.items() if k in declared_keys}
        self._check_last_verdict = {
            k: v for k, v in self._check_last_verdict.items() if k in declared_keys
        }
        self._warned_inflight &= declared_keys
        self._late &= declared_keys
        self._warned_capped = {t for t in self._warned_capped if t[0] in present}
        self._warned_snooze = {t for t in self._warned_snooze if t[0] in present}
        if not defer:
            push_verdicts.extend(self.run_checks())
        return declarations, push_verdicts

    def _remember_cpu(self, cand: _Candidate, health) -> None:
        """Keep this cycle's CPU counters as the next cycle's baseline. A
        container that is not running has no baseline, so the first sample
        after it runs again is unknown instead of spanning the gap."""
        cid = getattr(cand.container, "id", None)
        if cid is None:
            return
        if not cand.running:
            self._cpu_prev.pop(cid, None)
        elif health.cpu_sample is not None:
            self._cpu_prev[cid] = health.cpu_sample

    def _capped(self, chk, container_name: str):
        """The check with its timeout held to MAX_CHECK_TIMEOUT (B5-P4), one WARN
        for each (container, check)."""
        if chk.timeout <= MAX_CHECK_TIMEOUT:
            return chk
        tag = (container_name, chk.id)
        if tag not in self._warned_capped:
            self._warned_capped.add(tag)
            logger.warning(
                "check %s on %s: timeout %gs is over the %gs limit, capped at %gs",
                chk.id,
                container_name,
                chk.timeout,
                MAX_CHECK_TIMEOUT,
                MAX_CHECK_TIMEOUT,
            )
        return replace(chk, timeout=MAX_CHECK_TIMEOUT)

    def run_checks(self) -> list:
        """Run the checks the last ``reconcile`` found due and return their
        verdicts as ``(key, Verdict)`` to push. Waits for them at most the
        largest capped timeout plus 1 s. A check still running then is not
        waited for: it stays in the in-flight registry and its verdict is pushed
        on a later cycle (C23)."""
        pending, self._pending = self._pending, None
        push_verdicts: list = []
        if pending is None:
            return push_verdicts
        kept_checks, to_run, now = pending
        batch: dict = {"closed": False, "results": {}}
        self._abandoned_now = set()

        def _run(item):
            chk, c, key = item
            try:
                verdict, err = run_check(chk, c, registry=self._check_inflight, reg_key=key), None
            except Exception as e:
                verdict, err = None, e
            with self._lock:
                if not batch["closed"]:
                    batch["results"][key] = (c, verdict, err)
                    return
            # Past the phase bound: record the result for a later cycle's push.
            if err is not None:
                self._contained(c, err)
                return
            self._check_last_run[key] = now
            self._check_last_verdict[key] = verdict
            self._late.add(key)

        if to_run:
            bound = max(chk.timeout for chk, _, _ in to_run) + 1.0
            workers = min(self.max_workers, len(to_run))
            pool = ThreadPoolExecutor(max_workers=workers)
            futures = [pool.submit(_run, item) for item in to_run]
            wait(futures, timeout=bound)
            with self._lock:
                batch["closed"] = True
                results = dict(batch["results"])
            # Queued work that never started is dropped, and runs when next due.
            pool.shutdown(wait=False, cancel_futures=True)
            self._abandoned_now = {key for _, _, key in to_run if key not in results}
            for key, (c, verdict, err) in results.items():
                if err is not None:
                    self._contained(c, err)
                    continue
                self._check_last_run[key] = now
                self._check_last_verdict[key] = verdict

        for cand in kept_checks:
            if cand.frozen:
                continue
            try:
                self._settle_check(cand, now, push_verdicts)
            except Exception as e:
                self._contained(cand.container, e)
        self._abandoned_now = set()
        return push_verdicts

    def _push_due(self, key: str, v: Verdict) -> bool:
        """The push rule for a liveness verdict (C25, B5-F3). Due when it is
        failing, a failing one was pushed in the last ``FAIL_TAIL_CYCLES``
        cycles, it differs from the last one pushed, no push has succeeded
        within ``push_interval``, the last push failed, or this process has not
        pushed the key yet. An interval of 0 pushes every cycle."""
        if self.push_interval <= 0:
            return True
        st = self._push_state.get(key)
        if st is None or st.last_failed or not v.success:
            return True
        if st.last_fail_cycle is not None and self._cycle - st.last_fail_cycle <= FAIL_TAIL_CYCLES:
            return True
        if st.sig != _signature(v):
            return True
        return st.last_ok is None or self._clock() - st.last_ok >= self.push_interval

    def _record_push(self, key: str, v: Verdict, ok: bool) -> None:
        st = self._push_state.get(key)
        if st is None:
            st = self._push_state[key] = _PushState(_signature(v))
        st.sig = _signature(v)
        st.last_failed = not ok
        if ok:
            st.last_ok = self._clock()
        if not v.success:
            st.last_fail_cycle = self._cycle

    def push_all(self, verdicts) -> int:
        """Push ``(key, verdict)`` pairs and return how many were accepted. A
        liveness verdict goes only when the push rule says so, a check's always
        does. The return counts what was sent and accepted, and ``last_held``
        counts the verdicts the rule held back.

        The pushes go out from ``PUSH_WORKERS`` workers. Each result is recorded
        here, on the calling thread, so the push rule's state is never written
        from two threads. The phase ends at ``push_deadline``: a push not sent
        by then is not recorded, so it is due again next cycle (C26)."""
        self.last_held = 0
        todo: list[tuple[str, Verdict, bool]] = []
        for key, v in verdicts:
            if key in self._snoozed_keys and not v.success:
                # Snoozed (C27): a failing verdict waits out the window. It is
                # not recorded, so it is due when the window ends.
                self.last_held += 1
                continue
            live = key in self._live_keys
            if live and not self._push_due(key, v):
                self.last_held += 1
                continue
            todo.append((key, v, live))
        if not todo:
            return 0

        def send(item: tuple[str, Verdict, bool]) -> bool:
            key, v, _ = item
            try:
                return bool(self.pusher.push(key, v.success, v.error, v.headline))
            except Exception as e:
                logger.warning("push failed for %s: %s", key, e)
                return False

        started = time.monotonic()
        pool = ThreadPoolExecutor(
            max_workers=min(PUSH_WORKERS, len(todo)), thread_name_prefix="autogatus-push"
        )
        futures = [pool.submit(send, item) for item in todo]
        wait(futures, timeout=self.push_deadline)
        # Whatever has not finished is abandoned: a queued push never starts and
        # a running one ends on its own request timeout.
        pool.shutdown(wait=False, cancel_futures=True)
        pushed = 0
        unsent = 0
        for (key, v, live), fut in zip(todo, futures, strict=True):
            if not fut.done() or fut.cancelled():
                unsent += 1
                continue
            ok = fut.result()
            if live:
                self._record_push(key, v, ok)
            if ok:
                pushed += 1
        if unsent:
            logger.warning(
                "push deadline reached after %.1fs, %d pushes not sent",
                time.monotonic() - started,
                unsent,
            )
        return pushed
