# SPDX-License-Identifier: Apache-2.0
"""Has a container run, did it fail to start, and is it done (#1460).

The pure core of the lifecycle rule. Every answer is read from a container's
``docker inspect`` attrs alone, so nothing about a container is remembered
between cycles and a restart of autogatus or of the host changes nothing. No
Docker import, no I/O, no clock, so each predicate is tested over its whole
input space, malformed attrs included.

- **has run**: ``State.StartedAt`` is present, not blank, and does not begin
  ``0001-01-01``. Docker sets it when a process starts and never clears it on a
  stop. A value that does not parse as a time still counts as has run, so
  anything unreadable is monitored, never skipped.
- **failed start**: status ``created`` with a non-empty ``State.Error``. A start
  was tried and the process never began.
- **auto-removed**: ``HostConfig.AutoRemove`` is the boolean ``true`` (a ``--rm``
  container). Anything else, a string included, is not.
- **restart policy**: the name at ``HostConfig.RestartPolicy.Name``. ``no`` and
  the empty string both mean no policy. A missing or unrecognised value is
  unknown.
- **done**: a one-shot that finished cleanly. Offline class ``none``, status
  exactly ``exited``, has run, exit code the integer 0, no ``State.Error``, not
  OOM killed, and a restart policy of ``no`` or ``on-failure``. An unknown policy
  is never done, so anything unreadable keeps paging.

A cleanly stopped ``restart: no`` service reads as done. Docker records no
difference between a stop and an exit, so this module does not try to tell them
apart.
"""

from __future__ import annotations

from .health import Verdict

# offline.NONE, written out because offline imports this module. A test pins
# that the two agree.
NO_OFFLINE_CLASS = "none"

_ZERO_TIME = "0001-01-01"

# The restart policy names Docker reports. "" is a container made with no
# policy, and means the same as "no".
NO_POLICY = "no"
_KNOWN_POLICIES = frozenset({"", "no", "on-failure", "always", "unless-stopped"})
# The policies under which a container that exited 0 is finished, not stopped.
_DONE_POLICIES = frozenset({"no", "on-failure"})

COMPLETED_PREFIX = "completed: exited (0), restart policy "
DONE_LOG = "%s finished (exited 0, restart policy %s), shown as completed"
AUTO_REMOVE_LOG = "%s skipped (auto-remove), label autogatus.enable=true to monitor it"


def _state(attrs) -> dict:
    state = attrs.get("State") if isinstance(attrs, dict) else None
    return state if isinstance(state, dict) else {}


def status(attrs):
    """``State.Status``, or None when attrs do not carry one."""
    return _state(attrs).get("Status")


def has_run(attrs) -> bool:
    """Whether a process was ever started in this container."""
    started = _state(attrs).get("StartedAt")
    if started is None:
        return False
    text = str(started).strip()
    return text != "" and not text.startswith(_ZERO_TIME)


def auto_removed(attrs) -> bool:
    """A ``--rm`` container: ``HostConfig.AutoRemove`` is exactly True."""
    host = attrs.get("HostConfig") if isinstance(attrs, dict) else None
    return isinstance(host, dict) and host.get("AutoRemove") is True


def failed_start(attrs) -> bool:
    """A start was attempted and the process never began."""
    state = _state(attrs)
    error = state.get("Error")
    return state.get("Status") == "created" and isinstance(error, str) and error != ""


def restart_policy(attrs) -> str | None:
    """The restart policy: ``no`` (also for an empty name), or the Docker
    policy name, or None when it is missing or not one Docker names."""
    host = attrs.get("HostConfig") if isinstance(attrs, dict) else None
    policy = host.get("RestartPolicy") if isinstance(host, dict) else None
    name = policy.get("Name") if isinstance(policy, dict) else None
    if not isinstance(name, str) or name not in _KNOWN_POLICIES:
        return None
    return NO_POLICY if name == "" else name


def is_done(attrs, oclass: str) -> bool:
    """A finished one-shot, as the module docstring defines it. ``oclass`` is
    the container's offline class, and only ``none`` can be done."""
    if oclass != NO_OFFLINE_CLASS:
        return False
    state = _state(attrs)
    if state.get("Status") != "exited" or not has_run(attrs):
        return False
    code = state.get("ExitCode")
    if type(code) is not int or code != 0:  # False == 0, so test the type
        return False
    error = state.get("Error")
    if error is not None and error != "":
        return False
    oom = state.get("OOMKilled")
    if oom is not None and oom is not False:
        return False
    return restart_policy(attrs) in _DONE_POLICIES


def completed_verdict(real: Verdict, policy: str) -> Verdict:
    """What a done container is pushed: success, with the status line of the
    verdict ``evaluate`` built for its exited state kept after the prefix."""
    _, sep, line = real.error.rpartition(" | ")
    status_line = line if sep else real.error
    text = f"{COMPLETED_PREFIX}{policy} | {status_line}"
    return Verdict(True, text, real.headline, [])
