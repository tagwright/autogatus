"""Level 3: the b5 hardening guards, each beside a committed negative fixture.

Each guard takes the code under test and raises AssertionError when its
invariant breaks. Each runs twice: on the shipped code, where it holds, and on
its known-bad variant in ``tests/b5_negative.py``, where it must go red. The
guarded classes are the Testing Standard's own: a write failure fails closed
and surfaces, and every label suffix is consulted or warned. The first three
guard the Gatus file itself (#3494, #3491, #3493, #1083, #3492).

The fleet generator draws label values from every bad-value class the
2026-12-01 sweep found (``b5-evidence/bugs/g_*.sh``, ``r1_r2.py``) plus the
collision, ``$``, unproven-key and unknown-field classes and the Docker faults,
each class at least once per fleet, beside healthy containers.
"""

from __future__ import annotations

import logging
import random
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from b5_negative import (
    PassThroughParser,
    PlainRender,
    SilentDropParser,
    SwallowingWriter,
    UncaughtMonitor,
)
from fakes import FakeContainer, FaultWriter, Rig
from gatusport import dollar_runs, gatus_reads

from autogatus import __main__ as entry
from autogatus import labels as labels_mod
from autogatus import reconcile
from autogatus import render as render_mod
from autogatus.gatuskey import gatus_key
from autogatus.monitor import ContainerMonitor
from autogatus.validate import tier1_problem, tier2_problem

SEEDS = range(12)
ENV = {"SECRETX": "hunter2", "x": "X", "k": "K", "1": "one"}

# --- the fleet generator ------------------------------------------------------

TIER1_BAD = [
    ("interval", "5 minutes"),
    ("interval", "inf"),
    ("interval", "nan"),
    ("interval", "1e400"),
    ("interval", "-5m"),
    ("interval", "0"),
    ("interval", "720h0m1s"),
    ("url", "myapp:3000/health"),
    ("url", "HTTP://svc:80/"),
    ("url", "ftp://svc/"),
    ("url", "http://a b/"),
    ("url", "http://[::1/"),
    ("conditions.0", "[STATUS] = 200"),
    ("conditions.0", "[STATUS]==200"),
    ("conditions.0", "[DOMAIN_EXPIRATION] > 720h"),
    ("name", 'say "hi"'),
    ("group", "back\\slash"),
    ("method", "GET POST"),
    ("alerts.0.minimum-reminder-interval", "1m"),
    ("alerts.0.failure-threshold", "9223372036854775808"),
    ("alerts.0.send-on-resolved", "maybe"),
]


def _tier1_bad(rng, name, i):
    field, value = rng.choice(TIER1_BAD)
    out = {
        "gatus.enable": "true",
        f"gatus.e{i}.url": "http://svc:80/",
        f"gatus.e{i}.{field}": value,
        f"gatus.ok{i}.url": "http://svc:80/health",
    }
    if field.startswith("alerts.0."):
        out[f"gatus.e{i}.alerts.0.type"] = "custom"
    if value.startswith("[DOMAIN_EXPIRATION]"):
        out[f"gatus.e{i}.interval"] = "1m"
    return out


def _missing_url(rng, name, i):
    return {"gatus.enable": "true", f"gatus.m{i}.interval": "60s", "gatus.web.url": "http://x/"}


def _case_collide(rng, name, i):
    return {"gatus.enable": "true", "gatus.Api.url": "http://svc/", "gatus.api.url": "http://s/b"}


def _cross_tier(rng, name, i):
    return {"gatus.enable": "true", f"gatus.{name}.url": "http://svc:80/"}


def _shared_group(rng, name, i):
    return {"gatus.enable": "true", "gatus.web.url": "http://x/", "gatus.web.group": "shared"}


def _dollar(rng, name, i):
    return {
        "gatus.enable": "true",
        f"gatus.d{i}.url": "http://svc/$x?q=${SECRETX}",
        f"gatus.d{i}.name": rng.choice(["leak-${SECRETX}-end", "costs-$5", "$$", "a$"]),
        f"gatus.d{i}.headers.X-$k": "v$1",
        f"gatus.d{i}.conditions.0": "[BODY] == ${SECRETX}",
        "autogatus.check.dl.exec": "true",
        "autogatus.check.dl.name": "chk-$1",
    }


def _unproven_check(rng, name, i):
    return {
        "autogatus.check.u.exec": "true",
        "autogatus.check.u.name": rng.choice(["café", "a?b", "a\tb", "日本", "100%", "a{b}"]),
    }


def _check_bad_duration(rng, name, i):
    return {
        "autogatus.check.t.exec": "true",
        "autogatus.check.t.interval": rng.choice(["inf", "1e400", "-30s", "1" * 400 + "s", "241h"]),
        "autogatus.check.t.timeout": rng.choice(["inf", "1e400", "nan"]),
    }


def _check_bad_name(rng, name, i):
    return {"autogatus.check.q.exec": "true", "autogatus.check.q.name": rng.choice(['a"b', "a\\b"])}


def _unknown_fields(rng, name, i):
    return {
        "gatus.enable": "true",
        f"gatus.f{i}.url": "http://svc/",
        f"gatus.f{i}.intervl": "30s",
        f"gatus.f{i}.alerts.0.type": "custom",
        f"gatus.f{i}.alerts.0.typo": "1",
        "gatus.foo": "bar",
    }


def _tier2_bad(rng, name, i):
    return {
        "autogatus.alerts.0.type": "custom",
        "autogatus.alerts.0.failure-threshold": "many",
        "autogatus.alerts.0.typo": "1",
        "autogatus.snooze": rng.choice(["inf", "1e400", "-5m"]),
        "autogatus.mem-threshold": rng.choice(["nan", "lots"]),
    }


LABEL_CLASSES = [
    _tier1_bad,
    _missing_url,
    _case_collide,
    _cross_tier,
    _shared_group,
    _dollar,
    _unproven_check,
    _check_bad_duration,
    _check_bad_name,
    _unknown_fields,
    _tier2_bad,
]


def _stats_fault(c):
    c.stats_error = RuntimeError("stats went away")


def _exec_fault(c):
    c.labels["autogatus.check.x.exec"] = "true"
    c.exec_error = RuntimeError("exec went away")


def _bad_state(c):
    c.attrs = {"State": "garbage"}


FAULTS = [_stats_fault, _exec_fault, _bad_state]


class _NoConfig(FakeContainer):
    """A container whose inspect data has no ``Config``, so docker-py's
    ``Container.labels`` raises KeyError (it reads ``attrs['Config']``). Only a
    per-container catch keeps it from ending the cycle."""

    @property
    def labels(self):
        raise KeyError("Config")

    @labels.setter
    def labels(self, value):
        pass


HEALTHY = [f"ok-{n}" for n in range(3)]


def bad_fleet(seed: int) -> list[FakeContainer]:
    """Healthy containers beside bad ones: every label class and every Docker
    fault at least once, then random extra draws."""
    rng = random.Random(seed)
    fleet = [FakeContainer(name) for name in HEALTHY]
    draws = list(LABEL_CLASSES) + [rng.choice(LABEL_CLASSES) for _ in range(4)]
    for i, cls in enumerate(draws):
        name = f"bad-{i}"
        labels: dict = {}
        for extra in [cls, *rng.sample(LABEL_CLASSES, rng.randint(0, 2))]:
            labels.update(extra(rng, name, i))
        fleet.append(FakeContainer(name, labels=labels))
    for j, fault in enumerate(FAULTS):
        c = FakeContainer(f"bad-fault-{j}", labels=_tier1_bad(rng, f"bad-fault-{j}", 100 + j))
        fault(c)
        fleet.append(c)
    fleet.append(_NoConfig("bad-noconfig"))
    # Container names that sanitize alike.
    fleet += [FakeContainer("bad_alike"), FakeContainer("bad-alike")]
    rng.shuffle(fleet)
    return fleet


# --- helpers --------------------------------------------------------------------


@contextmanager
def _swapped(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


@contextmanager
def _records():
    logger = logging.getLogger("autogatus")
    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Keep(level=logging.DEBUG)
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def _tick(rig):
    try:
        return rig.tick()
    except Exception as e:  # a raise out of the cycle is the violation
        raise AssertionError(f"the cycle raised {type(e).__name__}: {e}") from e


def _parsed(text: str) -> dict:
    return yaml.safe_load(gatus_reads(text, ENV)) or {}


# --- the guards -----------------------------------------------------------------


def guard_file_always_valid(gatherer) -> None:
    """Every endpoint in the written file passes Gatus's rules, and no Gatus
    key repeats across both tiers."""
    with _swapped(entry, "gather_endpoints", gatherer.gather_endpoints):
        for seed in SEEDS:
            with tempfile.TemporaryDirectory() as tmp:
                rig = Rig(Path(tmp), bad_fleet(seed))
                for _ in range(2):
                    doc = _parsed(_tick(rig).text)
                    endpoints = doc.get("endpoints") or []
                    external = doc.get("external-endpoints") or []
                    for ep in endpoints:
                        problem = tier1_problem(ep)
                        assert problem is None, (seed, ep, problem)
                    for decl in external:
                        problem = tier2_problem(decl)
                        assert problem is None, (seed, decl, problem)
                    keys = [gatus_key(e.get("group", ""), e["name"]) for e in endpoints + external]
                    repeated = sorted({k for k in keys if keys.count(k) > 1})
                    assert not repeated, (seed, repeated)


def guard_one_label_cannot_stop_the_fleet(monitor_cls) -> None:
    """Every healthy container is still declared and pushed, every cycle."""
    for seed in SEEDS:
        with tempfile.TemporaryDirectory() as tmp:
            rig = Rig(Path(tmp), bad_fleet(seed), monitor_cls=monitor_cls, push_interval=0)
            for _ in range(3):
                cycle = _tick(rig)
                for name in HEALTHY:
                    assert cycle.ext(name) is not None, (seed, name, "not declared")
                    assert cycle.pushes_for(gatus_key(name, name)), (seed, name, "not pushed")


def guard_no_single_dollar(renderer) -> None:
    """Every maximal run of $ in the written file is even, so Gatus expands
    nothing in it."""
    with (
        _swapped(reconcile, "render", renderer.render),
        _swapped(reconcile, "render_stable", renderer.render_stable),
    ):
        for seed in SEEDS:
            with tempfile.TemporaryDirectory() as tmp:
                text = _tick(Rig(Path(tmp), bad_fleet(seed))).text
                assert "$" in text, seed  # the generator put $ in the file
                odd = [n for n in dollar_runs(text) if n % 2]
                assert not odd, (seed, odd)


SUFFIXES = [
    # Every field autogatus reads, in its indexed forms.
    "url",
    "name",
    "group",
    "interval",
    "method",
    "body",
    "alert-description",
    "alerts",
    "conditions.0",
    "conditions.7",
    "headers.X-Api-Key",
    "alerts.0.type",
    "alerts.0.description",
    "alerts.0.failure-threshold",
    "alerts.0.success-threshold",
    "alerts.0.send-on-resolved",
    "alerts.0.enabled",
    "alerts.0.minimum-reminder-interval",
    "alerts.3.type",
    # Gatus fields autogatus does not read, and typos.
    "enabled",
    "conditions",
    "headers",
    "graphql",
    "dns.query-name",
    "ssh.username",
    "client.timeout",
    "ui.hide-url",
    "maintenance-windows.0.start",
    "extra-labels.team",
    "token",
    "heartbeat.interval",
    "intervl",
    "Interval",
    "URL",
    "conditions.x",
    "condition.0",
    "header.X",
    "alert.0.type",
    "alerts.x.type",
    "alerts.0",
    "alerts.0.typo",
    "alerts.0.provider-override.url",
    "alerts.0.failure_threshold",
    "name.x",
    "",
]
BARE = ["gatus.foo", "gatus.", "gatus.Enable", "gatus..url", "gatus.enable.x"]
VALUES = ["5", "a", "b", "true", "false", "60s", "5m", "GET", "POST", "custom", "ntfy"]


def _suffix_keys(rng: random.Random) -> list[str]:
    keys = [f"gatus.web.{s}" for s in SUFFIXES] + BARE
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789.-_"
    for _ in range(60):
        keys.append("gatus.web." + "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 12))))
    return keys


def guard_every_suffix_consulted_or_warned(parser) -> None:
    """Every gatus.* label is either read into the endpoint (some value of it
    changes what is parsed) or warned as unconsumed, and never both. Each
    suffix is tried in the smallest label set that would put it to use."""
    rng = random.Random(3474)
    for key in _suffix_keys(rng):
        base = {"gatus.enable": "true", "gatus.web.url": "http://svc:80/"}
        rest = key[len("gatus.web.") :] if key.startswith("gatus.web.") else ""
        head, _, tail = rest.partition(".")
        index = tail.partition(".")[0]
        if head == "alerts" and index.isdigit() and tail != f"{index}.type":
            base[f"gatus.web.alerts.{index}.type"] = "custom"
        # What is written: the endpoints, not the url-less ones skipped.
        outputs = [repr(parser.parse_container_endpoints(base, "box")[0])]
        for value in VALUES:
            labels = {**base, key: value}
            outputs.append(repr(parser.parse_container_endpoints(labels, "box")[0]))
        consulted = len(set(outputs)) > 1
        warned = key in dict(parser.unconsumed_keys({**base, key: "5"}, "box"))
        assert consulted != warned, (key, "read" if consulted else "unread", "warned", warned)


def guard_write_failure_surfaces(writer_cls) -> None:
    """A write fault yields an ERROR record naming the file and a cycle summary
    marked failed, never a silent success, with monitoring on or off."""
    for monitoring in (True, False):
        with tempfile.TemporaryDirectory() as tmp:
            rig = Rig(Path(tmp), [FakeContainer(name) for name in HEALTHY], monitoring=monitoring)
            rig.writer = writer_cls(rig.output)
            rig.writer.write_error = OSError("disk full")
            with _records() as records:
                _tick(rig)
            errors = [r.getMessage() for r in records if r.levelno == logging.ERROR]
            assert any(rig.output in m and "disk full" in m for m in errors), errors
            summaries = [r.getMessage() for r in records if r.getMessage().startswith("reconcile:")]
            assert summaries, "no cycle summary"
            assert all(m.endswith("config write FAILED") for m in summaries), summaries


# --- the tests: each guard on the shipped code, then on its fixture -------------


def test_guard_file_always_valid():
    guard_file_always_valid(reconcile)


def test_guard_file_always_valid_negative():
    with pytest.raises(AssertionError):
        guard_file_always_valid(PassThroughParser)


def test_guard_one_label_cannot_stop_the_fleet():
    guard_one_label_cannot_stop_the_fleet(ContainerMonitor)


def test_guard_one_label_cannot_stop_the_fleet_negative():
    with pytest.raises(AssertionError):
        guard_one_label_cannot_stop_the_fleet(UncaughtMonitor)


def test_guard_no_single_dollar():
    guard_no_single_dollar(render_mod)


def test_guard_no_single_dollar_negative():
    with pytest.raises(AssertionError):
        guard_no_single_dollar(PlainRender)


def test_guard_every_suffix_consulted_or_warned():
    guard_every_suffix_consulted_or_warned(labels_mod)


def test_guard_every_suffix_consulted_or_warned_negative():
    with pytest.raises(AssertionError):
        guard_every_suffix_consulted_or_warned(SilentDropParser)


def test_guard_write_failure_surfaces():
    guard_write_failure_surfaces(FaultWriter)


def test_guard_write_failure_surfaces_negative():
    with pytest.raises(AssertionError):
        guard_write_failure_surfaces(SwallowingWriter)
