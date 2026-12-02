"""autogatus entrypoint.

Two subsystems, both writing into one generated Gatus config file that Gatus
hot-reloads:

  1. Label discovery (always on): containers with gatus.* labels become normal
     Gatus endpoints (Gatus probes them).
  2. Container monitoring (opt-in via AUTOGATUS_MONITOR_CONTAINERS): every
     container becomes a pushed external endpoint carrying liveness + health +
     resource thresholds, grouped by stack. autogatus does the evaluation and
     pushes the verdict; Gatus is the dashboard.
"""

from __future__ import annotations

import logging
import os
import secrets
import signal
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import docker

from .alerts import resolve_allowlist
from .config import Settings, load_config
from .health import Thresholds
from .logging_setup import register_secret, setup_logging
from .monitor import ContainerMonitor
from .push import GatusPusher
from .reconcile import DockerListError, Writer, gather_endpoints, list_containers
from .stackmap import load_stack_map
from .store import Store

logger = logging.getLogger("autogatus")

# Process-wide settings the cycle reads. They hold the defaults until run()
# applies the Settings it was given (_apply_settings), so importing this module
# reads no environment.
DEFAULT_GROUP = ""
INTERVAL = 15
GATUS_CONFIG_PATH = ""
ALERT_TYPES: list[str] = []
OUTPUT_BASENAME = "autogatus.yaml"

_last_allowlist = None
# The last allowlist we successfully derived from Gatus's config. If a later read
# transiently fails (config mid-write, briefly unreadable), we reuse this instead
# of dropping to the fallback, which would strip every alert and churn a reload.
_cached_allowlist = None
_warned_stale_config = False


def _apply_settings(settings: Settings) -> None:
    global DEFAULT_GROUP, INTERVAL, GATUS_CONFIG_PATH, ALERT_TYPES, OUTPUT_BASENAME
    DEFAULT_GROUP = settings.default_group
    INTERVAL = settings.resync_interval
    GATUS_CONFIG_PATH = settings.gatus_config
    ALERT_TYPES = list(settings.alert_types)
    OUTPUT_BASENAME = settings.output_basename


def _start_web(store, settings: Settings) -> None:
    from waitress import serve

    from .web import init

    app = init(store, access_log_level=settings.access_log_level)

    def _serve():
        logger.info("serving container detail view on :%s (/details)", settings.web_port)
        serve(app, host="0.0.0.0", port=settings.web_port, _quiet=True)

    threading.Thread(target=_serve, daemon=True, name="web").start()


def _acquire_token(settings: Settings, token_dir: str) -> str:
    """Stable push token. Explicit env wins; otherwise persist a generated token
    in ``token_dir`` so it survives restarts and Gatus never sees a token
    change (which would 401 pushes until it reloaded)."""
    if settings.push_token:
        return settings.push_token
    token_path = os.path.join(token_dir or ".", ".autogatus-token")
    try:
        with open(token_path) as f:
            tok = f.read().strip()
        if tok:
            logger.info("reusing persisted push token from %s", token_path)
            return tok
    except FileNotFoundError:
        pass
    tok = secrets.token_urlsafe(24)
    try:
        os.makedirs(token_dir or ".", exist_ok=True)
        with open(token_path, "w") as f:
            f.write(tok)
            f.flush()
            os.fsync(f.fileno())
        logger.info("generated and persisted a new push token to %s", token_path)
    except Exception as e:
        logger.warning("could not persist token (%s); using an in-memory one", e)
    return tok


@dataclass
class Deps:
    """What ``run`` needs from the outside, so a test can hand in fakes for the
    Docker client, the clock and the Gatus pusher and drive the real loop."""

    settings: Settings
    docker_factory: Callable[[], Any]
    stop: threading.Event
    writer: Writer
    pusher_factory: Callable[..., Any]
    token_dir: str
    # Wait up to ``seconds``, waking early on stop. Defaults to ``stop.wait``.
    sleep: Callable[[float], Any] | None = None
    monitor_factory: Callable[..., Any] = ContainerMonitor
    store_factory: Callable[[], Any] = Store
    start_web: Callable[..., None] = _start_web
    extra: dict = field(default_factory=dict)


def default_deps(settings: Settings, stop: threading.Event) -> Deps:
    return Deps(
        settings=settings,
        docker_factory=docker.from_env,
        stop=stop,
        writer=Writer(settings.output),
        pusher_factory=lambda url, token, timeout: GatusPusher(url, token, timeout=timeout),
        token_dir=os.path.dirname(settings.output) or ".",
    )


def _connect(deps: Deps):
    client = deps.docker_factory()
    client.ping()
    logger.info("connected to Docker daemon (engine %s)", client.version().get("Version", "?"))
    return client


def _close(client) -> None:
    try:
        client.close()
    except Exception:
        pass


def _build_monitor(deps: Deps, client, store, token):
    s = deps.settings
    return deps.monitor_factory(
        client=client,
        pusher=deps.pusher_factory(s.gatus_url, token, s.push_timeout),
        token=token,
        stack_map=load_stack_map(s.stack_map_path),
        thresholds=Thresholds(mem_percent=s.mem_threshold, cpu_percent=s.cpu_threshold),
        excludes=s.excludes,
        headline_metric=s.headline_metric,
        heartbeat_interval=s.heartbeat_interval,
        push_interval=s.push_interval,
        push_timeout=s.push_timeout,
        default_group=s.default_group,
        store=store,
        default_alert_types=s.alert_types or ["custom"],
        exec_enabled=s.enable_exec,
        resync_interval=s.resync_interval,
        failure_latch=s.failure_latch,
    )


def run(deps: Deps) -> int:
    """The production loop. ``main`` builds the real ``Deps`` and calls this."""
    s = deps.settings
    sleep = deps.sleep or deps.stop.wait
    _apply_settings(s)
    for warning in s.config_warnings:
        logger.warning(warning)
    if s.legacy_exec_env:
        logger.warning(
            "AUTOGATUS_EXEC_CHECKS is deprecated and will be removed at 1.0, "
            "use AUTOGATUS_ENABLE_EXEC"
        )
    logger.info(
        "autogatus starting: output=%s interval=%ss monitor_containers=%s",
        s.output,
        s.resync_interval,
        s.monitor,
    )

    # Long-lived state lives OUTSIDE the reconnect loop. A Docker reconnect swaps
    # only the client, so the monitor keeps its restart history and check cadence.
    store = None
    monitor = None
    token = ""
    if s.monitor:
        store = deps.store_factory()
        token = _acquire_token(s, deps.token_dir)
        register_secret(token)
        if s.web:
            deps.start_web(store, s)
        logger.info(
            "container monitoring on: gatus=%s thresholds(mem=%s,cpu=%s) headline=%s "
            "excludes=%s exec-checks=%s",
            s.gatus_url,
            s.mem_threshold,
            s.cpu_threshold,
            s.headline_metric,
            s.excludes,
            s.enable_exec,
        )

    client = None
    while not deps.stop.is_set():
        try:
            new_client = _connect(deps)
        except Exception as e:
            logger.warning("cannot reach Docker (%s); retrying in %ss", e, s.resync_interval)
            sleep(s.resync_interval)
            continue

        # Close the old client before swapping so connection pools do not leak.
        if client is not None:
            _close(client)
        client = new_client

        if s.monitor:
            if monitor is None:
                monitor = _build_monitor(deps, client, store, token)
            else:
                monitor.client = client

        try:
            while not deps.stop.is_set():
                _tick(client, deps.writer, monitor)
                sleep(s.resync_interval)
        except Exception as e:
            logger.warning("loop error (%s); reconnecting", e)
            sleep(min(s.resync_interval, 10))

    if client is not None:
        _close(client)
    logger.info("autogatus stopped")
    return 0


def main() -> int:
    settings = load_config()
    setup_logging(level=settings.log_level, fmt=settings.log_format)
    stop = threading.Event()

    def _on_signal(signum, _frame):
        logger.info("received signal %s, shutting down", signum)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _on_signal)
    return run(default_deps(settings, stop))


def _resolve_allowlist():
    """Derive the alert-provider allowlist, caching the last good read from Gatus's
    config so a transient read failure does not strip alerts. Returns
    ``(allowlist, source)``. The precedence itself is ``alerts.resolve_allowlist``."""
    global _cached_allowlist, _warned_stale_config
    allowlist, source = resolve_allowlist(GATUS_CONFIG_PATH, ALERT_TYPES, OUTPUT_BASENAME)
    if source.startswith("gatus-config"):
        _cached_allowlist = allowlist
        _warned_stale_config = False
        return allowlist, source
    if GATUS_CONFIG_PATH and _cached_allowlist is not None:
        if not _warned_stale_config:
            logger.warning(
                "gatus config at %s is unreadable or has no alerting providers; "
                "reusing the last known allowlist rather than stripping alerts",
                GATUS_CONFIG_PATH,
            )
            _warned_stale_config = True
        return _cached_allowlist, "gatus-config (cached)"
    # Never read successfully yet, so the startup fallback.
    return allowlist, source


def _tick(client, writer: Writer, monitor) -> None:
    global _last_allowlist
    # Re-derive each cycle so adding a provider to Gatus self-heals with no
    # restart. Log only when the resolved set changes.
    allowlist, source = _resolve_allowlist()
    if allowlist != _last_allowlist:
        logger.info("alert allowlist (%s): %s", source, ", ".join(sorted(allowlist)) or "(none)")
        _last_allowlist = allowlist

    # A Docker listing failure aborts the cycle WITHOUT writing, so the last-good
    # config survives a daemon restart or hiccup. Writing an empty config here
    # would make Gatus drop every endpoint and its heartbeat alerts.
    try:
        # One listing per cycle, shared by both tiers.
        containers = list_containers(client)
        # The Gatus keys the tier-1 endpoints hold, which every auto endpoint
        # yields to (C11).
        claims: dict = {}
        endpoints = gather_endpoints(
            client,
            default_group=DEFAULT_GROUP,
            allowlist=allowlist,
            containers=containers,
            claims=claims,
        )
        declarations, verdicts = ([], [])
        if monitor is not None:
            monitor.offer_listing(containers, claimed=claims)
            # Checks run after this cycle's liveness pushes, so a slow one
            # delays none of them (C23).
            monitor.defer_checks()
            declarations, verdicts = monitor.reconcile(allowlist=allowlist)
    except DockerListError as e:
        logger.warning("docker listing failed (%s); keeping last config this cycle", e)
        return

    # Write declarations first so Gatus loads them before we push their statuses.
    # A failed write is not a Docker error (C5, B5-P13): it is logged at ERROR
    # every cycle it fails, the last file stays where it is, and the cycle's
    # verdicts are still pushed, which keeps the endpoints Gatus already loaded
    # alive. The Writer keeps its last content, so the next cycle tries again.
    write_failed = False
    try:
        wrote = writer.reconcile(endpoints, external_endpoints=declarations)
    except Exception as e:
        wrote = False
        write_failed = True
        logger.error(
            "config write to %s FAILED (%s: %s); Gatus keeps the last file, "
            "pushing this cycle's verdicts anyway",
            getattr(writer, "output_path", "the generated file"),
            type(e).__name__,
            e,
        )
    status = ", config write FAILED" if write_failed else ", config written" if wrote else ""

    if monitor is not None:
        # The file Gatus reads now holds these keys (unless the write failed,
        # when it still holds the last ones), which times the 404 WARN (C10).
        if not write_failed:
            monitor.mark_written(declarations)
        pushed = monitor.push_all(verdicts)
        held = monitor.last_held
        total = len(verdicts)
        check_verdicts = monitor.run_checks()
        pushed += monitor.push_all(check_verdicts)
        held += monitor.last_held
        total += len(check_verdicts)
        # A verdict the push rule held back is unchanged, never a failure.
        failed = total - pushed - held
        unchanged = f", {held} unchanged" if held else ""
        # Keep a healthy INFO run quiet: only surface a summary when the config
        # changed, a write or a push failed. Steady-state cycles stay at DEBUG.
        if wrote or failed or write_failed:
            logger.info(
                "reconcile: %d monitored, %d pushed%s, %d failed%s",
                total,
                pushed,
                unchanged,
                failed,
                status,
            )
        else:
            logger.debug("reconcile: %d monitored, %d pushed (no change)", total, pushed)
    elif write_failed:
        logger.info("reconcile: 0 monitored, 0 pushed, 0 failed%s", status)


if __name__ == "__main__":
    sys.exit(main())
