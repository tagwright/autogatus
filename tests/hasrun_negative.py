# SPDX-License-Identifier: Apache-2.0
"""Committed negative fixtures for the has-run guards.

Each is a known-bad variant of the shipped code. tests/test_hasrun_guards.py
feeds each one to its guard and asserts the guard goes red, so the proof that
the guard can catch its violation re-runs on every CI.
"""

from __future__ import annotations

from autogatus import lifecycle
from autogatus.lifecycle import has_run
from autogatus.monitor import ContainerMonitor
from autogatus.offline import NONE


class SeenRunningGateMonitor(ContainerMonitor):
    """For guard_has_run_always_declared: b4's eligibility, a name set filled by
    observed ``running``, so a fresh monitor drops every stopped container."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._seen: set[str] = set()

    def _eligible(self, container, oclass: str) -> bool:
        if container.status == "running":
            self._seen.add(container.name)
        return oclass != NONE or container.name in self._seen


def exit_zero_is_done(attrs, oclass):
    """For guard_done_only_when_finished_clean: done means exit code 0, whatever
    the policy, status or error (the rule that hides a manual stop)."""
    state = (attrs or {}).get("State") or {}
    return oclass == NONE and state.get("ExitCode") == 0 and state.get("Status") == "exited"


def defaulting_is_done(attrs, oclass):
    """For guard_unreadable_never_done: a done predicate that defaults a missing
    policy to ``no`` and a missing exit code to 0."""
    state = (attrs or {}).get("State")
    state = state if isinstance(state, dict) else {}
    host = (attrs or {}).get("HostConfig") if isinstance(attrs, dict) else None
    policy = ((host or {}).get("RestartPolicy") or {}).get("Name") or "no"
    return (
        oclass == NONE
        and state.get("Status", "exited") == "exited"
        and has_run(attrs)
        and state.get("ExitCode", 0) == 0
        and policy in ("no", "on-failure")
    )


class FreezesDoneMonitor(ContainerMonitor):
    """For guard_done_declared_normally: declares a done container like a parked
    one (``enabled: false``, no alerts), the rejected HRN-O1 C."""

    def _liveness_candidate(self, c, stack, running, oclass, allowlist):
        cand = super()._liveness_candidate(c, stack, running, oclass, allowlist)
        if cand is not None and lifecycle.is_done(getattr(c, "attrs", None), oclass):
            cand.decl["enabled"] = False
            cand.decl.pop("alerts", None)
        return cand
