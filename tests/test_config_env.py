"""C2: ``load_config(environ)`` and the one allowlist resolver."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from pathlib import Path

import pytest
from fakes import FakeContainer, Rig

from autogatus import __main__ as entry
from autogatus.config import Settings, load_config

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "autogatus"


def test_enable_exec_precedence():
    # A set AUTOGATUS_ENABLE_EXEC wins over the legacy name in both directions.
    off = {"AUTOGATUS_ENABLE_EXEC": "false", "AUTOGATUS_EXEC_CHECKS": "true"}
    on = {"AUTOGATUS_ENABLE_EXEC": "true", "AUTOGATUS_EXEC_CHECKS": "false"}
    assert load_config(off).enable_exec is False
    assert load_config(on).enable_exec is True
    # Only the legacy name set: it applies, and is flagged deprecated.
    legacy = load_config({"AUTOGATUS_EXEC_CHECKS": "true"})
    assert legacy.enable_exec is True and legacy.legacy_exec_env is True
    # The new name set: not legacy, even with the old one beside it.
    both = load_config({"AUTOGATUS_ENABLE_EXEC": "true", "AUTOGATUS_EXEC_CHECKS": "true"})
    assert both.legacy_exec_env is False
    assert load_config({}).enable_exec is False


def test_resync_floor_from_environ():
    assert load_config({"AUTOGATUS_RESYNC_INTERVAL": "500ms"}).resync_interval == 1
    assert load_config({"AUTOGATUS_RESYNC_INTERVAL": "0s"}).resync_interval == 1
    assert load_config({"AUTOGATUS_RESYNC_INTERVAL": "1.9s"}).resync_interval == 1
    assert load_config({"AUTOGATUS_RESYNC_INTERVAL": "2m"}).resync_interval == 120
    assert load_config({}).resync_interval == 15


@pytest.fixture
def applied(monkeypatch):
    """Apply a Settings to the cycle's process-wide state, restored at teardown."""
    names = ("DEFAULT_GROUP", "INTERVAL", "GATUS_CONFIG_PATH", "ALERT_TYPES", "OUTPUT_BASENAME")
    for name in names:
        monkeypatch.setattr(entry, name, getattr(entry, name))
    monkeypatch.setattr(entry, "_cached_allowlist", None)
    monkeypatch.setattr(entry, "_warned_stale_config", False)
    monkeypatch.setattr(entry, "_last_allowlist", None)
    return entry._apply_settings


def test_alert_types_fallback_via_tick(tmp_path, applied):
    # No Gatus config is mounted, so AUTOGATUS_ALERT_TYPES is the allowlist: a
    # container asking for ntfy keeps it. Without it the allowlist is {custom}.
    applied(load_config({"AUTOGATUS_ALERT_TYPES": "custom,ntfy"}))
    fleet = [FakeContainer("svc", labels={"autogatus.alerts": "ntfy"})]
    cycle = Rig(tmp_path, fleet).tick()
    assert [a["type"] for a in cycle.ext("svc")["alerts"]] == ["ntfy"]

    applied(load_config({}))
    entry._last_allowlist = None
    cycle = Rig(tmp_path / "b", [FakeContainer("svc", labels={"autogatus.alerts": "ntfy"})]).tick()
    assert "alerts" not in cycle.ext("svc")


def test_alert_types_do_not_override_a_read_gatus_config(tmp_path, applied):
    cfg = tmp_path / "gatus.yaml"
    cfg.write_text("alerting:\n  custom: {}\n")
    applied(load_config({"AUTOGATUS_ALERT_TYPES": "ntfy", "AUTOGATUS_GATUS_CONFIG": str(cfg)}))
    assert entry._resolve_allowlist()[0] == {"custom"}


class _Spy(Mapping):
    """An environment that records every name read from it."""

    def __init__(self, data):
        self._data = dict(data)
        self.seen: set[str] = set()

    def __getitem__(self, k):
        self.seen.add(k)
        return self._data[k]

    def __contains__(self, k):
        self.seen.add(k)
        return k in self._data

    def get(self, k, default=None):
        self.seen.add(k)
        return self._data.get(k, default)

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)


def _readme_vars() -> set[str]:
    text = (ROOT / "README.md").read_text()
    return set(re.findall(r"^\| `(AUTOGATUS_[A-Z_]+)` \|", text, re.M))


def test_settings_hold_every_readme_variable():
    names = _readme_vars()
    assert "AUTOGATUS_OUTPUT" in names and "AUTOGATUS_ALERT_TYPES" in names
    spy = _Spy({})
    assert isinstance(load_config(spy), Settings)
    assert names <= spy.seen, f"load_config never reads {sorted(names - spy.seen)}"


def test_settings_reflect_each_variable():
    s = load_config(
        {
            "AUTOGATUS_OUTPUT": "/o/x.yaml",
            "AUTOGATUS_DEFAULT_GROUP": "g",
            "AUTOGATUS_LOG_LEVEL": "debug",
            "AUTOGATUS_LOG_FORMAT": "JSON",
            "AUTOGATUS_MONITOR_CONTAINERS": "yes",
            "AUTOGATUS_PUSH_TOKEN": " tok ",
            "AUTOGATUS_PUSH_TIMEOUT": "7s",
            "AUTOGATUS_MEM_THRESHOLD": "none",
            "AUTOGATUS_CPU_THRESHOLD": "80",
            "AUTOGATUS_FAILURE_LATCH": "-4",
            "AUTOGATUS_EXCLUDE": "a, b,,",
            "AUTOGATUS_WEB": "off",
            "AUTOGATUS_WEB_PORT": "9000",
        }
    )
    assert (s.output, s.output_basename, s.default_group) == ("/o/x.yaml", "x.yaml", "g")
    assert (s.log_level, s.log_format, s.monitor) == ("DEBUG", "json", True)
    assert (s.push_token, s.push_timeout) == ("tok", 7.0)
    assert (s.mem_threshold, s.cpu_threshold, s.failure_latch) == (None, 80.0, 0)
    assert (s.excludes, s.web, s.web_port) == (["a", "b"], False, 9000)
    d = load_config({})
    assert (d.mem_threshold, d.excludes) == (95.0, ["autogatus", "claude-code"])


def environ_reads(source: str) -> list[str]:
    """Where ``source`` reads the process environment: ``os.environ``,
    ``os.getenv``, or ``environ``/``getenv`` imported from os."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv"):
            if isinstance(node.value, ast.Name) and node.value.id == "os":
                hits.append(f"os.{node.attr} at line {node.lineno}")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for a in node.names:
                if a.name in ("environ", "getenv"):
                    hits.append(f"from os import {a.name}")
    return hits


def _load_config_span(source: str) -> range:
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name == "load_config":
            return range(node.lineno, (node.end_lineno or node.lineno) + 1)
    raise AssertionError("no load_config in config.py")


def guard_environ_only_in_load_config(root: Path) -> None:
    """Nothing under ``root`` reads the environment except ``load_config``."""
    offenders = []
    for path in sorted(root.rglob("*.py")):
        source = path.read_text()
        allowed = _load_config_span(source) if path.name == "config.py" else range(0)
        for hit in environ_reads(source):
            line = int(re.search(r"line (\d+)", hit).group(1)) if "line" in hit else 0
            if line not in allowed:
                offenders.append(f"{path.name}: {hit}")
    assert not offenders, offenders


def test_nothing_reads_environ_outside_load_config():
    guard_environ_only_in_load_config(PKG)


def test_environ_guard_goes_red_on_a_stray_read(tmp_path):
    good = "import os\n\ndef load_config(e=None):\n    return os.environ\n"
    (tmp_path / "config.py").write_text(good)
    guard_environ_only_in_load_config(tmp_path)  # inside load_config: fine
    (tmp_path / "other.py").write_text("import os\nX = os.environ.get('AUTOGATUS_X')\n")
    with pytest.raises(AssertionError):
        guard_environ_only_in_load_config(tmp_path)
    (tmp_path / "other.py").write_text("from os import getenv\n")
    with pytest.raises(AssertionError):
        guard_environ_only_in_load_config(tmp_path)


def test_one_allowlist_resolver():
    # alerts.resolve_allowlist is the precedence; __main__ must not duplicate it.
    src = (PKG / "__main__.py").read_text()
    assert "resolve_allowlist(" in src.split("def _resolve_allowlist")[1].split("\ndef ")[0]
