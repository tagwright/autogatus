# SPDX-License-Identifier: Apache-2.0
"""Level 1: the pure lifecycle predicates over their whole input space (C13).

``lifecycle`` reads a container's ``docker inspect`` attrs and nothing else, so
each test walks a corpus that includes malformed attrs (no ``State``, ``State``
not a dict, missing and wrongly typed fields) and checks the answer against the
Vocabulary's definition, written out here independently of the code.

Every test was red under its named one-line mutation (the build report lists
each with its output).
"""

from __future__ import annotations

import itertools

import pytest

from autogatus import lifecycle, offline
from autogatus.health import Verdict
from autogatus.lifecycle import (
    NO_OFFLINE_CLASS,
    completed_verdict,
    failed_start,
    has_run,
    is_done,
    restart_policy,
)

STARTED = [
    None,
    "",
    "   ",
    "\t\n",
    "0001-01-01T00:00:00Z",
    "0001-01-01",
    " 0001-01-01T00:00:00Z ",
    "2026-10-06T20:57:01.123456789Z",
    "2026-10-06T20:57:01+02:00",
    "garbage",
    "0000-00-00",
    12345,
]
RUN_ANSWER = {
    None: False,
    "": False,
    "   ": False,
    "\t\n": False,
    "0001-01-01T00:00:00Z": False,
    "0001-01-01": False,
    " 0001-01-01T00:00:00Z ": False,
}
STATUSES = ["exited", "dead", "removing", "created", "running", "paused", "restarting", None, 7]
ERRORS = ["", None, "boom", " ", 0, False, ["x"]]
EXITS = [0, 1, 137, 255, False, True, "0", None, 0.0]
OOMS = [False, None, True, "true", 1, 0]
POLICIES = ["no", "", "on-failure", "always", "unless-stopped", "No", "weird", None, 0, ["no"]]
MALFORMED = [None, {}, {"State": None}, {"State": "exited"}, {"State": []}, "x", 5]


def attrs(
    status="exited", started="2026-01-01T00:00:00Z", error="", exit_code=0, oom=False, policy="no"
):
    state = {
        "Status": status,
        "StartedAt": started,
        "Error": error,
        "ExitCode": exit_code,
        "OOMKilled": oom,
    }
    host = {"RestartPolicy": {"Name": policy}}
    return {"State": state, "HostConfig": host}


def test_has_run_partition():
    for started in STARTED:
        want = RUN_ANSWER.get(started, True)  # anything else, garbage included, has run
        assert has_run({"State": {"StartedAt": started}}) is want, repr(started)
        assert has_run({"State": {"Status": "exited", "StartedAt": started}}) is want
    for bad in MALFORMED:
        assert has_run(bad) is False
    assert has_run({"State": {"Status": "running"}}) is False  # no StartedAt at all


def test_failed_start_partition():
    for status, error in itertools.product(STATUSES, ERRORS):
        want = status == "created" and isinstance(error, str) and error != ""
        got = failed_start({"State": {"Status": status, "Error": error}})
        assert got is want, (status, error)
    for bad in MALFORMED:
        assert failed_start(bad) is False
    assert failed_start({"State": {"Status": "created"}}) is False


def test_restart_policy_read():
    def host(name):
        return {"HostConfig": {"RestartPolicy": {"Name": name}}}

    unknown = [
        {},
        None,
        {"HostConfig": None},
        {"HostConfig": {}},
        {"HostConfig": {"RestartPolicy": None}},
        {"HostConfig": {"RestartPolicy": {}}},
        {"HostConfig": "x"},
        host(None),
        host(0),
        host(["no"]),
        host("No"),
        host("weird"),
    ]
    for a in unknown:
        assert restart_policy(a) is None, a
    assert restart_policy(host("")) == "no"
    assert restart_policy(host("no")) == "no"
    for name in ("on-failure", "always", "unless-stopped"):
        assert restart_policy(host(name)) == name


def _expected_done(status, started, exit_code, error, oom, policy, oclass):
    """The Vocabulary's conjunction, written out on its own."""
    if oclass != "none" or status != "exited":
        return False
    if started in (None, "", "   ", "\t\n", "0001-01-01T00:00:00Z"):
        return False
    if not (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code == 0):
        return False
    if not (error is None or (isinstance(error, str) and error == "")):
        return False
    if not (oom is None or oom is False):
        return False
    return policy in ("no", "", "on-failure")


def test_done_partition():
    zero_or_real = ["0001-01-01T00:00:00Z", "2026-01-01T00:00:00Z"]
    seen_done = 0
    for status, exit_code, policy, error, oom, started in itertools.product(
        STATUSES, EXITS, POLICIES, ERRORS, OOMS, zero_or_real
    ):
        a = attrs(status, started, error, exit_code, oom, policy)
        want = _expected_done(status, started, exit_code, error, oom, policy, "none")
        assert is_done(a, "none") is want, (status, exit_code, policy, error, oom, started)
        assert is_done(a, "parked") is False
        seen_done += want
        # No unknown policy and no non-int exit code is ever done.
        if restart_policy(a) is None or type(exit_code) is not int:
            assert is_done(a, "none") is False
    assert seen_done > 0  # not vacuous
    for oclass in ("parked", "live", "ran", "", "None"):
        assert is_done(attrs(), oclass) is False
    assert is_done(attrs(), "none") is True
    for bad in MALFORMED:
        assert is_done(bad, "none") is False
    assert is_done({"State": {"Status": "exited"}}, "none") is False  # nothing readable


def test_unset_oom_and_error_do_not_block_done():
    a = attrs()
    del a["State"]["OOMKilled"]
    del a["State"]["Error"]
    assert is_done(a, "none") is True


def test_completed_verdict_text():
    real = Verdict(False, "exited (0) | state=exited cpu=?% mem=?/?(?%) restarts=0 health=n/a", 3.5)
    for policy in ("no", "on-failure"):
        v = completed_verdict(real, policy)
        assert v.success is True
        assert v.error == f"completed: exited (0), restart policy {policy} | " + (
            "state=exited cpu=?% mem=?/?(?%) restarts=0 health=n/a"
        )
        assert v.headline == 3.5
        assert v.reasons == []
    # A verdict with no separator keeps its whole text as the status line.
    assert completed_verdict(Verdict(False, "odd", None), "no").error.endswith("| odd")


def test_no_offline_class_matches_offline_module():
    assert NO_OFFLINE_CLASS == offline.NONE
    assert lifecycle.COMPLETED_PREFIX == "completed: exited (0), restart policy "


@pytest.mark.parametrize("started", STARTED)
def test_offline_parked_uses_has_run(started):
    # A declared, created, error-free container is parked iff it has not run.
    labels = {offline.OFFLINE_LABEL: "true"}
    a = {"State": {"Status": "created", "StartedAt": started, "Error": ""}}
    want = offline.RAN if has_run(a) else offline.PARKED
    assert offline.classify(labels, a) == want
    assert (want == offline.PARKED) is (RUN_ANSWER.get(started, True) is False)
