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
from fakes import FakeContainer, Rig, normalize
from gatusport import dollar_runs, gatus_reads

from autogatus import config as config_mod
from autogatus import monitor as monitor_mod
from autogatus.monitor import _gatus_key
from autogatus.push import GatusPusher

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
    rig = Rig(tmp_path, [bad, FakeContainer(NEIGHBOUR)], push_interval=0)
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
    rig = Rig(tmp_path, [bad, FakeContainer(NEIGHBOUR)], push_interval=0)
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


# --- C10: only proven keys are pushed, and a late 404 is a WARN ---------------

UNPROVEN = {
    "autogatus.check.one.exec": "echo one",
    "autogatus.check.one.name": "café",
    "autogatus.check.two.exec": "echo two",
    "autogatus.check.two.name": "redis:6379",
    "autogatus.check.three.exec": "echo three",
    "autogatus.check.three.name": "a?b",
}


def test_unproven_key_skipped(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="autogatus")
    chk = FakeContainer("hw-keys", labels=UNPROVEN)
    rig = Rig(tmp_path, [chk, FakeContainer(NEIGHBOUR)], push_interval=0)
    for n in range(2):
        cycle = rig.tick()
        # Not written, never pushed, never run.
        assert cycle.ext("café") is None and cycle.ext("a?b") is None
        for key in cycle.pushed_keys():
            assert "é" not in key and "?" not in key, key
        # The proven sibling and the neighbour are untouched. A check is pushed
        # on the cycles it runs, the first one here.
        assert cycle.ext("redis:6379") is not None
        assert len(cycle.pushes_for(_gatus_key("hw-keys", "redis:6379"))) == (1 if n == 0 else 0)
        _assert_rest_intact_no_tier1(cycle, "hw-keys")
    ran = " ".join(str(call) for call in chk.exec_calls)
    assert "two" in ran and "one" not in ran and "three" not in ran
    # One WARN each across both cycles, naming the container, the endpoint and
    # the characters no vector proves.
    (cafe,) = _skip_lines(caplog, "hw-keys/café")
    assert "hw-keys" in cafe and "'é'" in cafe
    (query,) = _skip_lines(caplog, "hw-keys/a?b")
    assert "'?'" in query


def _assert_rest_intact_no_tier1(cycle, bad_name):
    for name in (bad_name, NEIGHBOUR):
        assert cycle.ext(name) is not None, f"{name} lost its liveness endpoint"
        assert cycle.pushes_for(_gatus_key(name, name)), f"{name} was not pushed"


class _Resp:
    def __init__(self, status):
        self.status_code = status
        self.text = ""


class _Session:
    def __init__(self):
        self.status = 404

    def post(self, url, params=None, headers=None, timeout=None):
        return _Resp(self.status)


def _late_404_lines(caplog, key):
    prefix = f"push {key} -> HTTP 404"
    return [m for m in _messages(caplog, logging.WARNING) if m.startswith(prefix)]


def test_404_warns_after_window(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="autogatus")
    now = [1000.0]
    pusher = GatusPusher("http://gatus:8080", "tok", clock=lambda: now[0])
    session = _Session()
    pusher._session = session
    rig = Rig(tmp_path, [FakeContainer("hw-404")], push_interval=0)
    assert rig.monitor is not None
    rig.monitor.pusher = pusher
    key = _gatus_key("hw-404", "hw-404")

    def tick_at(t):
        now[0] = t
        caplog.clear()
        rig.tick()

    tick_at(1000.0)  # written now: a 404 is "not registered yet", at DEBUG
    assert not _late_404_lines(caplog, key)
    assert any("not registered yet" in r.getMessage() for r in caplog.records)
    tick_at(1060.0)  # exactly 60 s: still inside the window
    assert not _late_404_lines(caplog, key)
    tick_at(1061.0)  # past two Gatus config checks: WARN
    assert len(_late_404_lines(caplog, key)) == 1
    tick_at(1090.0)  # once per key
    assert not _late_404_lines(caplog, key)
    session.status = 200
    tick_at(1100.0)  # a push succeeds, which re-arms the WARN
    session.status = 404
    tick_at(1110.0)
    assert len(_late_404_lines(caplog, key)) == 1

    # A key the file does not hold yet (its write failed) is not late.
    rig.client.fleet.append(FakeContainer("hw-late"))
    late = _gatus_key("hw-late", "hw-late")
    rig.writer.write_error = OSError("disk full")
    tick_at(1120.0)
    tick_at(1200.0)
    assert not _late_404_lines(caplog, late)
    rig.writer.write_error = None
    tick_at(1210.0)  # now written
    assert not _late_404_lines(caplog, late)
    tick_at(1271.0)
    assert len(_late_404_lines(caplog, late)) == 1


# --- C11: no two endpoints share a Gatus key, across both tiers ---------------


def _collision_lines(caplog):
    return [m for m in _messages(caplog, logging.WARNING) if "is already used by" in m]


def _all_keys(cycle):
    return [_gatus_key(e.get("group", ""), e["name"]) for e in cycle.endpoints + cycle.external]


def _route_case_only():
    labels = {
        "gatus.enable": "true",
        "gatus.Api.url": "http://svc:80/upper",
        "gatus.api.url": "http://svc:80/lower",
    }
    fleet = [FakeContainer("web", labels=labels)]
    want = "skipped web/api on web: Gatus key web_api is already used by web/Api on web"
    return fleet, want, "web_api"


def _route_across_tiers():
    labels = {"gatus.enable": "true", "gatus.whoami.url": "http://whoami:80/"}
    fleet = [FakeContainer("whoami", labels=labels)]
    want = (
        "skipped whoami/whoami on whoami: Gatus key whoami_whoami is already used by "
        "whoami/whoami on whoami"
    )
    return fleet, want, "whoami_whoami"


def _route_sanitize_alike():
    fleet = [FakeContainer("foo_bar"), FakeContainer("foo-bar")]
    want = (
        "skipped foo_bar/foo_bar on foo_bar: Gatus key foo-bar_foo-bar is already used by "
        "foo-bar/foo-bar on foo-bar"
    )
    return fleet, want, "foo-bar_foo-bar"


def _route_shared_id_and_group():
    labels = {"gatus.enable": "true", "gatus.web.url": "http://x:80/", "gatus.web.group": "shared"}
    fleet = [FakeContainer("a2", labels=labels), FakeContainer("a1", labels=labels)]
    want = "skipped shared/web on a2: Gatus key shared_web is already used by shared/web on a1"
    return fleet, want, "shared_web"


def _route_check_over_later_liveness():
    # The lower container name wins before the liveness-first rule applies.
    labels = {
        "autogatus.check.c.exec": "true",
        "autogatus.check.c.name": "beta",
        "autogatus.check.c.group": "beta",
    }
    fleet = [FakeContainer("beta"), FakeContainer("alpha", labels=labels)]
    want = "skipped beta/beta on beta: Gatus key beta_beta is already used by beta/beta on alpha"
    return fleet, want, "beta_beta"


def _route_liveness_over_own_check():
    labels = {
        "autogatus.check.c.exec": "true",
        "autogatus.check.c.name": "solo",
    }
    fleet = [FakeContainer("solo", labels=labels)]
    want = "skipped solo/solo on solo: Gatus key solo_solo is already used by solo/solo on solo"
    return fleet, want, "solo_solo"


ROUTES = {
    "case_only": _route_case_only,
    "across_tiers": _route_across_tiers,
    "sanitize_alike": _route_sanitize_alike,
    "shared_id_and_group": _route_shared_id_and_group,
    "check_over_later_liveness": _route_check_over_later_liveness,
    "liveness_over_own_check": _route_liveness_over_own_check,
}


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_collision_routes(tmp_path, caplog, route):
    caplog.set_level(logging.INFO, logger="autogatus")
    fleet, want, key = ROUTES[route]()
    rig = Rig(tmp_path, [*fleet, FakeContainer(NEIGHBOUR)], push_interval=0)
    for n in range(2):
        cycle = rig.tick()
        keys = _all_keys(cycle)
        assert len(keys) == len(set(keys)), keys
        assert keys.count(key) == 1
        # The key is pushed once on the first cycle (a check survivor runs then
        # and not again inside its interval), at most once a cycle, and never
        # to a tier-1 survivor.
        tier1_keys = {_gatus_key(e["group"], e["name"]) for e in cycle.endpoints}
        pushes = len(cycle.pushes_for(key))
        if key in tier1_keys:
            assert pushes == 0
        else:
            assert pushes == 1 if n == 0 else pushes <= 1
        assert cycle.pushes_for(_gatus_key(NEIGHBOUR, NEIGHBOUR))
    assert _collision_lines(caplog) == [want]


def test_collision_survivor_details(tmp_path):
    # Case only: the lower gatus.<id> ("Api" sorts before "api") keeps its url.
    fleet, _, _ = _route_case_only()
    cycle = Rig(tmp_path / "case", fleet).tick()
    assert [e["url"] for e in cycle.endpoints] == ["http://svc:80/upper"]
    # Across tiers: the tier-1 endpoint stays and the liveness endpoint goes.
    fleet, _, _ = _route_across_tiers()
    cycle = Rig(tmp_path / "tiers", fleet).tick()
    assert cycle.tier1("whoami") is not None and cycle.ext("whoami") is None
    # A collision that ends warns again if it comes back.
    labels = {"gatus.enable": "true", "gatus.whoami.url": "http://whoami:80/"}
    target = FakeContainer("whoami", labels=labels)
    rig = Rig(tmp_path / "again", [target])
    rig.tick()
    target.labels = {}
    assert rig.tick().ext("whoami") is not None
    target.labels = labels
    assert rig.tick().ext("whoami") is None


# --- C12: every unconsumed gatus.* label is named once ------------------------

UNREAD = {
    "gatus.enable": "true",
    "gatus.web.url": "http://svc:80/",
    "gatus.web.intervl": "30s",
    "gatus.web.alerts.0.type": "custom",
    "gatus.web.alerts.0.typo": "1",
    "gatus.foo": "bar",
    # A tier-2 alert option autogatus does not know keeps its own WARN (B5-P9).
    "autogatus.alerts.0.type": "custom",
    "autogatus.alerts.0.typo": "1",
}

UNREAD_LINES = [
    "unconsumed label gatus.foo on hw-unread (endpoint none): autogatus does not read it, "
    "so Gatus never sees it",
    "unconsumed label gatus.web.alerts.0.typo on hw-unread (endpoint hw-unread/web): "
    "autogatus does not read it, so Gatus never sees it",
    "unconsumed label gatus.web.intervl on hw-unread (endpoint hw-unread/web): autogatus "
    "does not read it, so Gatus never sees it",
]


def _unconsumed_lines(caplog):
    return sorted(m for m in _messages(caplog, logging.WARNING) if m.startswith("unconsumed"))


def test_unconsumed_warns_once(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="autogatus")
    unread = ("gatus.web.intervl", "gatus.foo", "gatus.web.alerts.0.typo")
    read = {k: v for k, v in UNREAD.items() if k not in unread}
    control = Rig(tmp_path / "b", [FakeContainer("hw-unread", labels=read)])
    expected = [normalize(control.tick().text) for _ in range(3)]
    target = FakeContainer("hw-unread", labels=dict(UNREAD))
    rig = Rig(tmp_path / "a", [target])  # a new process: the notes start empty
    caplog.clear()
    for n in range(3):
        # It never changes what is written.
        assert normalize(rig.tick().text) == expected[n]
    assert _unconsumed_lines(caplog) == UNREAD_LINES
    # The tier-1 unknown alert option has C12's line as its only line, and the
    # tier-2 one keeps its own.
    known = [m for m in _messages(caplog, logging.WARNING) if "is not one autogatus knows" in m]
    assert known and all(m.startswith("alerts: container hw-unread:") for m in known), known
    # Gone, then back: it warns again, as the cause is new.
    caplog.clear()
    target.labels.pop("gatus.foo")
    rig.tick()
    assert _unconsumed_lines(caplog) == []
    target.labels["gatus.foo"] = "bar"
    rig.tick()
    assert _unconsumed_lines(caplog) == [UNREAD_LINES[0]]
