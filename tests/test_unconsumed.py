"""Level 1: every ``gatus.*`` label tier-1 parsing does not read is named
(C12, #3474 warning half, B5-R4).

The field list is Gatus v5.36.0's own, from its README's endpoint and external
endpoint tables (research-artifacts/2026-12-01-autogatus-feature-scan/
gatus-readme-v5.36.0.txt, lines 289 to 319 and 340 to 346), each as a
``gatus.<id>.<field>`` label, plus the indexed forms Gatus takes, plus typos.
The fields autogatus reads are written out here from the build document's
Vocabulary, not imported, so the two lists are checked against each other.
"""

from __future__ import annotations

import pytest

from autogatus.labels import parse_container_endpoints, unconsumed_keys

GATUS_README_FIELDS = [
    "enabled",
    "name",
    "group",
    "url",
    "method",
    "conditions",
    "interval",
    "graphql",
    "body",
    "headers",
    "dns",
    "dns.query-type",
    "dns.query-name",
    "ssh",
    "ssh.username",
    "ssh.password",
    "alerts",
    "maintenance-windows",
    "client",
    "ui",
    "ui.hide-conditions",
    "ui.hide-hostname",
    "ui.hide-port",
    "ui.hide-url",
    "ui.hide-errors",
    "ui.dont-resolve-failed-conditions",
    "ui.resolve-successful-conditions",
    "ui.badge.response-time",
    "extra-labels",
    "always-run",
    "store",
    "token",
    "heartbeat",
    "heartbeat.interval",
]

# Indexed and nested forms of the same fields.
INDEXED = [
    "conditions.0",
    "conditions.12",
    "conditions.x",
    "conditions.",
    "headers.X-Api-Key",
    "headers.Authorization",
    "alerts.0.type",
    "alerts.0.failure-threshold",
    "alerts.0.success-threshold",
    "alerts.0.send-on-resolved",
    "alerts.0.enabled",
    "alerts.0.description",
    "alerts.0.minimum-reminder-interval",
    "alerts.0.provider-override.url",
    "alerts.0.repeat",
    "alerts.0",
    "alerts.x.type",
    "maintenance-windows.0.start",
    "client.timeout",
    "client.insecure",
    "client.ignore-redirect",
    "dns.query-name.x",
    "ui.badge.response-time.0",
]

TYPOS = [
    "intervall",
    "intervl",
    "Interval",
    "URL",
    "Url",
    "nmae",
    "grp",
    "methd",
    "condition.0",
    "conditons.0",
    "header.X-Api-Key",
    "alert.0.type",
    "alert-descripton",
    "alertdescription",
    "alerts.0.typo",
    "alerts.0.failure_threshold",
    "alerts.0.Type",
    "bodyy",
    "name.x",
    "url.0",
    "",
]

# The build document's Vocabulary, "unconsumed key": the fields tier-1 parsing
# reads, plus conditions.<n>, headers.<k> and a known alert option.
READ = {"url", "name", "group", "interval", "method", "body", "alert-description", "alerts"}
ALERT_OPTIONS = {
    "type",
    "description",
    "minimum-reminder-interval",
    "failure-threshold",
    "success-threshold",
    "enabled",
    "send-on-resolved",
}


def _read(field: str) -> bool:
    if field in READ or field.startswith("headers."):
        return True
    head, _, rest = field.partition(".")
    if head == "conditions" and rest.isdigit():
        return True
    if head == "alerts":
        index, _, option = rest.partition(".")
        return index.isdigit() and option in ALERT_OPTIONS
    return False


BASE = {"gatus.enable": "true", "gatus.web.url": "http://svc:80/", "gatus.web.name": "site"}


@pytest.mark.parametrize("field", GATUS_README_FIELDS + INDEXED + TYPOS)
def test_every_unread_suffix_warns(field):
    key = f"gatus.web.{field}"
    labels = {**BASE, "gatus.web.alerts.0.type": "custom", key: "5"}
    found = dict(unconsumed_keys(labels, "box"))
    if _read(field):
        assert key not in found, (field, found)
    else:
        assert found.get(key) == "box/site", (field, found)
    # Never anything else: the base labels are all read.
    assert set(found) <= {key}
    # It never changes what is parsed: without the key, the same endpoints.
    if key in found:
        without = {k: v for k, v in labels.items() if k != key}
        assert parse_container_endpoints(labels, "box") == parse_container_endpoints(without, "box")


@pytest.mark.parametrize("key", ["gatus.foo", "gatus.", "gatus.Enable", "gatus..url"])
def test_key_under_no_endpoint(key):
    labels = {**BASE, key: "x"}
    assert unconsumed_keys(labels, "box") == [(key, None)]


def test_endpoint_named_from_its_labels():
    labels = {
        "gatus.enable": "true",
        "gatus.db.url": "tcp://db:5432",
        "gatus.db.group": "data",
        "gatus.db.typo": "1",
        "gatus.other.typo": "1",
        "gatus.enable.x": "1",
        "traefik.enable": "true",
        "autogatus.check.p.typo": "1",
    }
    assert unconsumed_keys(labels, "box", default_group="stack") == [
        ("gatus.db.typo", "data/db"),
        ("gatus.enable.x", "stack/enable"),
        ("gatus.other.typo", "stack/other"),
    ]
    # gatus.enable itself, and a container that is not enabled, by field name.
    assert unconsumed_keys({"gatus.enable": "true"}, "box") == []
    assert unconsumed_keys({"gatus.web.url": "http://x/", "gatus.web.typo": "1"}, "box") == [
        ("gatus.web.typo", "box/web")
    ]
