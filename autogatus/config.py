"""Settings: every AUTOGATUS_* variable, read in one place.

``load_config(environ)`` is the only function in the package that reads the
process environment. Everything else takes a ``Settings``. That keeps the
README's Configuration table and the code in one-to-one view, and lets a test
hand in a plain dict.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from .alerts import parse_type_list
from .duration import describe_bad, read_duration_seconds
from .validate import MIN_HEARTBEAT_NS, go_duration_ns, valid_gatus_duration

_TRUE = ("true", "1", "yes", "on")


def _bool(environ: Mapping[str, str], name: str, default: bool) -> bool:
    return environ.get(name, str(default)).strip().lower() in _TRUE


def _float_or_none(environ: Mapping[str, str], name: str) -> float | None:
    v = environ.get(name, "").strip()
    if not v or v.lower() in ("none", "off", "disabled"):
        return None
    try:
        return float(v)
    except ValueError:
        return None


@dataclass(frozen=True)
class Settings:
    output: str = "/output/autogatus.yaml"
    default_group: str = ""
    # Whole seconds, floored at 1.
    resync_interval: int = 15
    log_level: str = "INFO"
    log_format: str = "text"
    access_log_level: str = "INFO"
    monitor: bool = False
    gatus_url: str = "http://gatus:8080"
    push_token: str = ""
    stack_map_path: str = ""
    headline_metric: str = "mem_used_mb"
    heartbeat_interval: str = "90s"
    push_timeout: float = 15.0
    # Seconds a liveness push may be held back while nothing changes (C25). 0
    # pushes every cycle. Always below the heartbeat, a quarter of it by default.
    push_interval: float = 22.5
    enable_exec: bool = False
    # True when only the deprecated AUTOGATUS_EXEC_CHECKS name is set.
    legacy_exec_env: bool = False
    web: bool = True
    web_port: int = 8080
    excludes: list[str] = field(default_factory=lambda: ["autogatus", "claude-code"])
    mem_threshold: float | None = 95.0
    cpu_threshold: float | None = None
    failure_latch: int = 3
    gatus_config: str = ""
    alert_types: list[str] = field(default_factory=list)
    # A WARN for each variable that held a bad value and fell back to its
    # default. load_config reads, it does not log, so run() logs these.
    config_warnings: tuple[str, ...] = ()

    @property
    def output_basename(self) -> str:
        return os.path.basename(self.output)


def load_config(environ: Mapping[str, str] | None = None) -> Settings:
    """Build ``Settings`` from ``environ`` (the process environment when None)."""
    env = os.environ if environ is None else environ
    warnings: list[str] = []

    def seconds(name: str, default: float) -> float:
        raw = env.get(name)
        got = read_duration_seconds(raw)
        if got is not None:
            return got
        if raw is not None and raw.strip():
            warnings.append(describe_bad(raw, name, default))
        return default

    def heartbeat(name: str, default: str) -> str:
        # Written into every liveness declaration as a Gatus heartbeat, so it
        # must be a Go duration Gatus takes: from 10s to 720h (C7).
        raw = env.get(name, default)
        ns = go_duration_ns(raw)
        if ns is not None and valid_gatus_duration(raw) and ns >= MIN_HEARTBEAT_NS:
            return raw
        warnings.append(
            f"invalid {name}={raw!r} (it must be a Go duration from 10s to 720h), using {default}"
        )
        return default

    resync = seconds("AUTOGATUS_RESYNC_INTERVAL", 15)
    heartbeat_interval = heartbeat("AUTOGATUS_HEARTBEAT_INTERVAL", "90s")
    quarter = (go_duration_ns(heartbeat_interval) or 90e9) / 1e9 / 4
    push_interval = seconds("AUTOGATUS_PUSH_INTERVAL", quarter)
    if push_interval >= quarter * 4:
        warnings.append(
            f"AUTOGATUS_PUSH_INTERVAL={env.get('AUTOGATUS_PUSH_INTERVAL')!r} is not below "
            f"AUTOGATUS_HEARTBEAT_INTERVAL={heartbeat_interval}, using a quarter of it "
            f"({quarter:g}s)"
        )
        push_interval = quarter
    return Settings(
        output=env.get("AUTOGATUS_OUTPUT", "/output/autogatus.yaml"),
        default_group=env.get("AUTOGATUS_DEFAULT_GROUP", ""),
        # Floor at 1s: a sub-second value (e.g. 500ms -> 0) would busy-loop on dockerd.
        resync_interval=max(1, int(resync)),
        log_level=env.get("AUTOGATUS_LOG_LEVEL", "INFO").upper(),
        log_format=env.get("AUTOGATUS_LOG_FORMAT", "text").lower(),
        access_log_level=env.get("AUTOGATUS_ACCESS_LOG_LEVEL", "INFO").upper(),
        monitor=_bool(env, "AUTOGATUS_MONITOR_CONTAINERS", False),
        gatus_url=env.get("AUTOGATUS_GATUS_URL", "http://gatus:8080"),
        push_token=env.get("AUTOGATUS_PUSH_TOKEN", "").strip(),
        stack_map_path=env.get("AUTOGATUS_STACK_MAP", ""),
        headline_metric=env.get("AUTOGATUS_HEADLINE_METRIC", "mem_used_mb"),
        heartbeat_interval=heartbeat_interval,
        push_interval=push_interval,
        # Generous by default: a slow disk (raid scrub, backup window) can stall
        # Gatus for several seconds, and a timed-out push is a missed heartbeat.
        push_timeout=seconds("AUTOGATUS_PUSH_TIMEOUT", 15.0),
        # AUTOGATUS_ENABLE_EXEC is the on/off switch for exec checks. The old name
        # AUTOGATUS_EXEC_CHECKS stays as a deprecated alias through beta, and a set
        # AUTOGATUS_ENABLE_EXEC wins over it in both directions.
        enable_exec=_bool(env, "AUTOGATUS_ENABLE_EXEC", _bool(env, "AUTOGATUS_EXEC_CHECKS", False)),
        legacy_exec_env=("AUTOGATUS_ENABLE_EXEC" not in env and "AUTOGATUS_EXEC_CHECKS" in env),
        web=_bool(env, "AUTOGATUS_WEB", True),
        web_port=int(env.get("AUTOGATUS_WEB_PORT", "8080")),
        excludes=[
            x.strip()
            for x in env.get("AUTOGATUS_EXCLUDE", "autogatus,claude-code").split(",")
            if x.strip()
        ],
        mem_threshold=(
            _float_or_none(env, "AUTOGATUS_MEM_THRESHOLD")
            if "AUTOGATUS_MEM_THRESHOLD" in env
            else 95.0
        ),
        cpu_threshold=_float_or_none(env, "AUTOGATUS_CPU_THRESHOLD"),
        # Cycles to hold a point-in-time failure (OOM, restart bump) failing so
        # Gatus's default failure-threshold of 3 can fire on it.
        failure_latch=max(0, int(env.get("AUTOGATUS_FAILURE_LATCH", "3"))),
        # The allowlist is derived from Gatus's own configured providers when
        # AUTOGATUS_GATUS_CONFIG points at its config. alert_types is both the
        # tier-2 default channels and the fallback allowlist when none is mounted.
        gatus_config=env.get("AUTOGATUS_GATUS_CONFIG", ""),
        alert_types=parse_type_list(env.get("AUTOGATUS_ALERT_TYPES")) or [],
        config_warnings=tuple(warnings),
    )
