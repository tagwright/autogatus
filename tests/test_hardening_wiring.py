"""Level 2: a bad label value costs only its own endpoint (C6, C7).

Each value the 2026-12-01 sweep found (``b5-evidence/bugs/g_*.sh`` and
``r1_r2.py``) goes on one container, beside a healthy endpoint on the same
container and a healthy neighbour, and the cycle runs through the real ``_tick``.
What the value costs depends on its class:

- a value Gatus would refuse (C7) skips its endpoint with one WARN;
- a duration autogatus parses itself (C6) falls back to its default with one
  WARN, and the endpoint stays;
- a bad alert option (B5-P9) drops only that option.

In every case the rest of the file is written and every other push goes out.
"""

from __future__ import annotations

import logging

import pytest
import yaml
from fakes import FakeContainer, Rig
from gatusport import dollar_runs, gatus_reads

from autogatus import config as config_mod
from autogatus import monitor as monitor_mod
from autogatus.monitor import _gatus_key

NEIGHBOUR = "steady"

TIER1_BASE = {
    "gatus.enable": "true",
    "gatus.ok.url": "http://svc:80/health",
    "gatus.site.url": "http://svc:80/",
}

# A value Gatus refuses: the endpoint carrying it is skipped.
SKIPPED = [
    ("gatus.site.interval", "5 minutes"),
    ("gatus.site.interval", "inf"),
    ("gatus.site.interval", "nan"),
    ("gatus.site.interval", "1e400"),
    ("gatus.site.interval", "-5m"),
    ("gatus.site.interval", "0"),
    ("gatus.site.interval", "720h0m1s"),
    ("gatus.site.url", "myapp:3000/health"),
    ("gatus.site.url", "HTTP://svc:80/"),
    ("gatus.site.conditions.0", "[STATUS] = 200"),
    ("gatus.site.conditions.0", "[STATUS]==200"),
    ("gatus.site.name", 'say "hi"'),
    ("gatus.site.group", "back\\slash"),
]


def _messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def _skip_lines(caplog, ref):
    return [m for m in _messages(caplog, logging.WARNING) if m.startswith(f"skipped {ref} on ")]


def _assert_rest_intact(cycle, bad_name):
    # The bad container's healthy tier-1 sibling is written.
    assert cycle.tier1("ok") is not None, "the healthy sibling endpoint went missing"
    # Both containers keep their liveness endpoint and are pushed.
    for name in (bad_name, NEIGHBOUR):
        assert cycle.ext(name) is not None, f"{name} lost its liveness endpoint"
        assert cycle.pushes_for(_gatus_key(name, name)), f"{name} was not pushed"


@pytest.mark.parametrize(("key", "value"), SKIPPED)
def test_bad_label_value_skips_one_endpoint(tmp_path, caplog, key, value):
    caplog.set_level(logging.INFO, logger="autogatus")
    bad = FakeContainer("hw-bad", labels={**TIER1_BASE, key: value})
    rig = Rig(tmp_path, [bad, FakeContainer(NEIGHBOUR)])
    for _ in range(2):
        cycle = rig.tick()
        _assert_rest_intact(cycle, "hw-bad")
        assert not [e for e in cycle.endpoints if e["url"] == TIER1_BASE["gatus.site.url"]]
        assert len(cycle.endpoints) == 1
    # One WARN for the two cycles, naming the container and the endpoint.
    assert len([m for m in _messages(caplog, logging.WARNING) if "skipped" in m]) == 1


CHECK = {"autogatus.check.p.exec": "true"}

# A duration autogatus parses: the default is used, the endpoint stays.
DEFAULTED = [
    ("autogatus.check.p.interval", "inf", "45s"),
    ("autogatus.check.p.interval", "nan", "45s"),
    ("autogatus.check.p.interval", "1e400", "45s"),
    ("autogatus.check.p.interval", "1e10", "45s"),
    ("autogatus.check.p.interval", "-30s", "45s"),
    ("autogatus.check.p.interval", "1" * 400 + "s", "45s"),
    ("autogatus.check.p.timeout", "inf", "45s"),
    ("autogatus.check.p.timeout", "1e400", "45s"),
]


@pytest.mark.parametrize(("key", "value", "heartbeat"), DEFAULTED)
def test_bad_check_duration_takes_default(tmp_path, caplog, key, value, heartbeat):
    caplog.set_level(logging.INFO, logger="autogatus")
    bad = FakeContainer("hw-chk", labels={**TIER1_BASE, **CHECK, key: value})
    rig = Rig(tmp_path, [bad, FakeContainer(NEIGHBOUR)])
    for _ in range(2):
        cycle = rig.tick()
        _assert_rest_intact(cycle, "hw-chk")
        decl = cycle.ext("hw-chk-p")
        assert decl is not None, "the check endpoint went missing"
        assert decl["heartbeat"]["interval"] == heartbeat
    label = key.split(".", 3)[3]
    lines = [m for m in _messages(caplog, logging.WARNING) if f"autogatus.check.p.{label}" in m]
    assert len(lines) == 1, lines
    assert "hw-chk" in lines[0]


def test_check_heartbeat_past_ceiling_skips_the_check(tmp_path, caplog):
    # A 241h run interval makes a 723h heartbeat, past Gatus-parsed 30 days.
    caplog.set_level(logging.INFO, logger="autogatus")
    labels = {**CHECK, "autogatus.check.p.interval": "241h"}
    rig = Rig(tmp_path, [FakeContainer("hw-long", labels=labels), FakeContainer(NEIGHBOUR)])
    for _ in range(2):
        cycle = rig.tick()
        assert cycle.ext("hw-long-p") is None
        assert not cycle.pushes_for(_gatus_key("hw-long", "hw-long-p"))
        assert cycle.ext("hw-long") is not None and cycle.ext(NEIGHBOUR) is not None
    assert len(_skip_lines(caplog, "hw-long/hw-long-p")) == 1


# A bad alert option: that option is dropped, the endpoint and its alert stay.
DROPPED = [
    ("minimum-reminder-interval", "10 minutes"),
    ("minimum-reminder-interval", "1m"),
    ("minimum-reminder-interval", "inf"),
    ("failure-threshold", "9223372036854775808"),
    ("failure-threshold", "many"),
    ("send-on-resolved", "maybe"),
]


@pytest.mark.parametrize(("field", "value"), DROPPED)
def test_bad_alert_option_dropped(tmp_path, field, value):
    labels = {
        **TIER1_BASE,
        "gatus.site.alerts.0.type": "custom",
        f"gatus.site.alerts.0.{field}": value,
    }
    rig = Rig(tmp_path, [FakeContainer("hw-alert", labels=labels), FakeContainer(NEIGHBOUR)])
    cycle = rig.tick()
    _assert_rest_intact(cycle, "hw-alert")
    site = [e for e in cycle.endpoints if e["url"] == TIER1_BASE["gatus.site.url"]]
    assert len(site) == 1
    (alert,) = site[0]["alerts"]
    assert alert["type"] == "custom"
    assert field not in alert


def test_missing_url_keeps_siblings(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="autogatus")
    labels = {
        "gatus.enable": "true",
        "gatus.ok.url": "http://svc:80/health",
        "gatus.nourl.interval": "60s",
        "gatus.zz.url": "tcp://svc:5432",
    }
    rig = Rig(tmp_path, [FakeContainer("hw-nourl", labels=labels)])
    for _ in range(2):
        cycle = rig.tick()
        assert sorted(e["name"] for e in cycle.endpoints) == ["ok", "zz"]
    lines = _skip_lines(caplog, "hw-nourl/nourl")
    assert len(lines) == 1
    assert "gatus.nourl.url" in lines[0]


def test_one_container_error_contained(tmp_path, caplog, monkeypatch):
    # Any exception while building one container's endpoints is caught per
    # container (C6): logged at WARN with its name, every other container goes on.
    real = monitor_mod.ContainerMonitor._alerts_for

    def boom(self, container):
        if container.name == "hw-boom":
            raise RuntimeError("label went sideways")
        return real(self, container)

    monkeypatch.setattr(monitor_mod.ContainerMonitor, "_alerts_for", boom)
    caplog.set_level(logging.INFO, logger="autogatus")
    fleet = [FakeContainer("hw-boom", labels=CHECK), FakeContainer(NEIGHBOUR)]
    rig = Rig(tmp_path, fleet)
    cycle = rig.tick()
    assert cycle.ext(NEIGHBOUR) is not None
    assert cycle.pushes_for(_gatus_key(NEIGHBOUR, NEIGHBOUR))
    warned = [m for m in _messages(caplog, logging.WARNING) if "hw-boom" in m]
    assert warned and any("label went sideways" in m for m in warned), warned


def test_bad_env_durations_fall_back_with_a_startup_warn():
    s = config_mod.load_config(
        {
            "AUTOGATUS_HEARTBEAT_INTERVAL": "5 minutes",
            "AUTOGATUS_RESYNC_INTERVAL": "inf",
            "AUTOGATUS_PUSH_TIMEOUT": "1e400",
        }
    )
    assert (s.heartbeat_interval, s.resync_interval, s.push_timeout) == ("90s", 15, 15.0)
    joined = " | ".join(s.config_warnings)
    for name in (
        "AUTOGATUS_HEARTBEAT_INTERVAL",
        "AUTOGATUS_RESYNC_INTERVAL",
        "AUTOGATUS_PUSH_TIMEOUT",
    ):
        assert name in joined, joined
    # A heartbeat Gatus would refuse (under 10 s) also falls back.
    assert config_mod.load_config({"AUTOGATUS_HEARTBEAT_INTERVAL": "5s"}).heartbeat_interval == (
        "90s"
    )
    clean = config_mod.load_config({"AUTOGATUS_HEARTBEAT_INTERVAL": "2m"})
    assert (clean.heartbeat_interval, clean.config_warnings) == ("2m", ())


# --- C8: every $ reaches Gatus as a literal $ ---------------------------------

DOLLAR_LABELS = {
    "gatus.enable": "true",
    "gatus.site.url": "http://svc:80/$path?q=${HOME}",
    "gatus.site.name": "leak-${SECRETX}-end",
    "gatus.site.headers.X-$Key": "v$1",
    "gatus.site.conditions.0": "[BODY] == $$5",
    "gatus.site.body": '{"a": "$b"}',
    "gatus.site.alert-description": "costs $5 a month",
    "autogatus.check.p.exec": "true",
    "autogatus.check.p.name": "costs-$5",
}


def test_dollar_in_file(tmp_path):
    rig = Rig(tmp_path, [FakeContainer("dollar", labels=DOLLAR_LABELS), FakeContainer(NEIGHBOUR)])
    cycle = rig.tick()
    assert all(n % 2 == 0 for n in dollar_runs(cycle.text)), cycle.text
    env = {"SECRETX": "hunter2", "HOME": "/root", "path": "P", "Key": "K", "1": "one", "b": "B"}
    read = gatus_reads(cycle.text, env)
    assert "hunter2" not in read
    doc = yaml.safe_load(read)
    (site,) = [e for e in doc["endpoints"] if e["name"] == "leak-${SECRETX}-end"]
    assert site["url"] == "http://svc:80/$path?q=${HOME}"
    assert site["headers"] == {"X-$Key": "v$1"}
    assert site["conditions"] == ["[BODY] == $$5"]
    assert site["body"] == '{"a": "$b"}'
    assert site["alerts"][0]["description"] == "costs $5 a month"
    (check,) = [d for d in doc["external-endpoints"] if d["name"] == "costs-$5"]
    assert check["group"] == "dollar"
    # The check is still declared and pushed under its key.
    assert cycle.pushes_for(_gatus_key("dollar", "costs-$5"))
    assert cycle.pushes_for(_gatus_key(NEIGHBOUR, NEIGHBOUR))
