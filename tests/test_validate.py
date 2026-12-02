"""Level 1: ``autogatus.validate`` agrees with a real Gatus v5.36.0 (C7).

The vectors in ``tests/vectors/`` were recorded by
``tests/vectors/record_gatus_validation.py``, one throwaway Gatus per value,
with the value rendered by autogatus's own renderer. These tests read only the
JSON and never need Gatus.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autogatus import validate as v
from autogatus.alerts import parse_alerts

VECTORS = Path(__file__).parent / "vectors"
SECOND = 10**9


def _load(kind: str) -> list[dict]:
    doc = json.loads((VECTORS / f"gatus_{kind}_v5.36.0.json").read_text())
    # Recorded from the pinned image, and every vector got a verdict.
    assert doc["gatus_image"] == "ghcr.io/twin/gatus:v5.36.0"
    assert any(d.startswith("ghcr.io/twin/gatus@sha256:") for d in doc["repo_digests"])
    assert doc["vectors"], f"no {kind} vectors"
    for vec in doc["vectors"]:
        assert vec["outcome"] in ("accepted", "rejected", "crashed"), vec
    return doc["vectors"]


def _gatus_loads(vec) -> bool:
    """Gatus loaded the config. "crashed" loaded it and then fell over at run
    time (a negative interval panics NewTicker), which autogatus must also
    never write, but which the YAML decode and validation accepted."""
    return vec["outcome"] in ("accepted", "crashed")


def _tier1(**over):
    ep = {
        "name": "v",
        "group": "vec",
        "url": "http://127.0.0.1:1/",
        "interval": "5m",
        "conditions": ["[STATUS] == 200"],
    }
    ep.update(over)
    return ep


# --- conditions -------------------------------------------------------------


def test_conditions_match_gatus():
    vectors = _load("conditions")
    assert {"accepted", "rejected"} <= {x["outcome"] for x in vectors}
    for vec in vectors:
        ep = _tier1(interval=vec["interval"], conditions=[vec["condition"]])
        problem = v.tier1_problem(ep)
        assert (problem is None) == (vec["outcome"] == "accepted"), (vec, problem)


# --- durations --------------------------------------------------------------


def test_go_duration_grammar():
    vectors = _load("durations")
    fields = {x["field"] for x in vectors}
    assert fields == {
        "endpoint.interval",
        "external-endpoint.heartbeat.interval",
        "alert.minimum-reminder-interval",
    }
    for vec in vectors:
        ns = v.go_duration_ns(vec["value"])
        decode_failed = "cannot unmarshal" in vec["gatus_error"]
        # The port parses exactly what Gatus's YAML decode (Go's ParseDuration)
        # parses, on every field.
        assert (ns is None) == decode_failed, (vec, ns)
        if ns is None:
            assert not _gatus_loads(vec)
            continue
        # Each field's own Gatus rule, on top of the parse.
        field = vec["field"]
        if field == "endpoint.interval":
            assert _gatus_loads(vec), vec
            assert (vec["outcome"] == "crashed") == (ns < 0), vec
        elif field == "external-endpoint.heartbeat.interval":
            assert _gatus_loads(vec) == (ns == 0 or ns >= 10 * SECOND), vec
        else:
            assert _gatus_loads(vec) == (ns == 0 or ns >= 300 * SECOND), vec
        # Whatever autogatus would write in that field, Gatus loads and runs.
        value = vec["value"]
        if field == "endpoint.interval":
            ours = v.tier1_problem(_tier1(interval=value)) is None
        elif field == "external-endpoint.heartbeat.interval":
            ours = v.tier2_problem(_ext(heartbeat={"interval": value})) is None
        else:
            ours = v.alert_problem({"type": "custom", "minimum-reminder-interval": value}) is None
        if ours:
            assert vec["outcome"] == "accepted", vec
    values = {x["value"] for x in vectors if x["outcome"] == "rejected"}
    assert {"5 minutes", "60", "1d", "inf", "2562048h"} <= values


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("720h", True),
        ("719h59m59s", True),
        ("43200m", True),
        ("2592000s", True),
        ("1ns", True),
        ("720h0m1s", False),  # Gatus takes it, autogatus's ceiling does not
        ("721h", False),
        ("2562047h", False),
        ("0", False),  # Gatus reads 0 as "unset", autogatus wants above 0
        ("0s", False),
        ("-5m", False),
        ("5 minutes", False),
        ("", False),
        (None, False),
        (90, False),  # a YAML int is not a Go duration string
    ],
)
def test_thirty_day_ceiling(value, valid):
    assert v.valid_gatus_duration(value) is valid


# --- endpoint rules ---------------------------------------------------------

# Every value the sweep fed to Gatus (b5-evidence/bugs/g_*.sh, gen_configs.py)
# plus each rule's edges. None means valid, a string is part of the reason.
TIER1_CASES = [
    (_tier1(), None),
    (_tier1(interval="5 minutes"), "interval"),  # g_badinterval
    (_tier1(url="myapp:3000/health", conditions=[]), "no condition"),  # g_noscheme
    (_tier1(url="myapp:3000/health"), "scheme"),
    (_tier1(conditions=["[STATUS] = 200"]), "does not match"),  # g_badcond
    (
        _tier1(
            alerts=[
                {"type": "custom", "minimum-reminder-interval": "10 minutes", "description": "d"}
            ]
        ),
        "minimum-reminder-interval",
    ),  # g_alertopt
    (_tier1(name="leak-${SECRETX}-end"), None),  # g_dollarcond names, a step 3 matter
    (_tier1(name="costs-$5-a-month"), None),
    (_tier1(name="whoami", group="whoami"), None),  # g_collide, valid one at a time
    (_tier1(name="Api", group="web"), None),  # g_casecollide
    (_tier1(name="a..b"), None),
    (_tier1(name="café"), None),
    (_tier1(name="redis:6379"), None),
    (_tier1(name="db (primary)"), None),
    (_tier1(name=""), "no name"),
    (_tier1(name='a"b'), '"'),
    (_tier1(group="a\\b"), '"'),
    (_tier1(url=""), "no url"),
    (_tier1(url="HTTP://web/"), "scheme"),
    (_tier1(url="ftp://web/"), "scheme"),
    (_tier1(url="tcp://db:5432", conditions=["[CONNECTED] == true"]), None),
    (_tier1(url="http://a b/"), "does not parse"),
    (_tier1(method="GET POST"), "method"),
    (_tier1(method="PATCH"), None),
    (_tier1(interval="0"), "interval"),
    (_tier1(interval="-5m"), "interval"),
    (_tier1(interval="720h0m1s"), "interval"),
    (_tier1(interval="720h"), None),
    (_tier1(interval="4m59s", conditions=["[DOMAIN_EXPIRATION] > 720h"]), "DOMAIN_EXPIRATION"),
    (_tier1(interval="5m", conditions=["[DOMAIN_EXPIRATION] > 720h"]), None),
    (_tier1(alerts=[{"type": "custom", "failure-threshold": 2**63}]), "64-bit"),
    (_tier1(alerts=[{"type": "custom", "failure-threshold": True}]), "64-bit"),
    (_tier1(alerts=[{"type": "custom", "enabled": "yes"}]), "true or false"),
    (_tier1(alerts=[{"type": "custom", "repeat": "3"}]), "does not know"),
    (_tier1(alerts=[{"type": "custom", "description": 'say "hi"'}]), "description"),
    (_tier1(alerts=[{"type": ""}]), "no type"),
]


@pytest.mark.parametrize(("endpoint", "want"), TIER1_CASES)
def test_tier1_rules(endpoint, want):
    problem = v.tier1_problem(endpoint)
    if want is None:
        assert problem is None, problem
    else:
        assert problem is not None and want in problem, problem


def _ext(**over):
    d = {"name": "v", "group": "vec", "token": "tok", "heartbeat": {"interval": "90s"}}
    d.update(over)
    return d


@pytest.mark.parametrize(
    ("decl", "want"),
    [
        (_ext(), None),
        (_ext(heartbeat={"interval": "10s"}), None),
        (_ext(heartbeat={"interval": "9999ms"}), "heartbeat"),
        (_ext(heartbeat={"interval": "0"}), "heartbeat"),
        (_ext(heartbeat={"interval": "30000000000s"}), "heartbeat"),  # g_bigheartbeat
        (_ext(heartbeat={"interval": "7776000s"}), "heartbeat"),  # 90 days
        (_ext(heartbeat={}), "heartbeat"),
        (_ext(token=""), "token"),
        (_ext(name='x"y'), '"'),
        (_ext(enabled=False), None),
        (_ext(enabled="false"), "enabled"),
        (_ext(alerts=[{"type": "custom", "description": "d"}]), None),
        (_ext(alerts=[{"type": "custom", "minimum-reminder-interval": "1m"}]), "5m"),
    ],
)
def test_tier2_rules(decl, want):
    problem = v.tier2_problem(decl)
    if want is None:
        assert problem is None, problem
    else:
        assert problem is not None and want in problem, problem


def test_url_and_method_match_gatus():
    # http.NewRequest (endpoint.go:259) parses the method and URL of every
    # endpoint; a value it refuses fails the config like any other rule.
    vectors = _load("endpoints")
    urls = [x for x in vectors if x["field"] == "url"]
    methods = [x for x in vectors if x["field"] == "method"]
    assert len(urls) > 100 and len(methods) >= 10
    for vec in urls:
        ep = _tier1(url=vec["value"], conditions=["[CONNECTED] == true"])
        problem = v.tier1_problem(ep)
        assert (problem is None) == (vec["outcome"] == "accepted"), (vec, problem)
    for vec in methods:
        assert v.method_ok(vec["value"]) == (vec["outcome"] == "accepted"), vec


def test_alert_ints_match_gatus():
    # Every threshold autogatus writes is one Gatus decodes. Gatus also takes
    # one value autogatus does not (-2**63-1 rounds through a float), which is
    # the safe direction.
    vectors = [x for x in _load("endpoints") if x["field"].startswith("alert.")]
    assert vectors
    for vec in vectors:
        if v.int64_ok(vec["value"]):
            assert vec["outcome"] == "accepted", vec
        if vec["outcome"] == "rejected":
            assert not v.int64_ok(vec["value"]), vec


# --- alert subfields (B5-P9) -------------------------------------------------


def test_alert_subfields():
    fields = {
        "alerts.0.type": "custom",
        "alerts.0.failure-threshold": " 5 ",
        "alerts.0.success-threshold": "x",
        "alerts.0.send-on-resolved": "yes",
        "alerts.0.enabled": "maybe",
        "alerts.0.minimum-reminder-interval": "10m",
        "alerts.0.description": 'say "hi"\\',
        "alerts.0.repeat": "3",
        "alerts.0.provider-override.url": "http://x/",
        "alerts.1.type": "ntfy",
        "alerts.1.minimum-reminder-interval": "1m",
        "alerts.1.failure-threshold": str(2**63),
        "alerts.2.type": "email",
        "alerts.2.minimum-reminder-interval": "10 minutes",
    }
    first, second, third = parse_alerts(fields, default_description="d", context="t")
    assert first == {
        "type": "custom",
        "failure-threshold": 5,
        "send-on-resolved": True,
        "minimum-reminder-interval": "10m",
        "description": "say hi",
    }
    assert second == {"type": "ntfy", "description": "d"}
    assert third == {"type": "email", "description": "d"}
    # What parse_alerts writes is always an alert Gatus accepts.
    for alert in (first, second, third):
        assert v.alert_problem(alert) is None
