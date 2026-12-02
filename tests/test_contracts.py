"""Contracts the shipped behavior is held to (C22, #3472)."""

from __future__ import annotations

import socket

from fakes import FakeContainer, Rig

from autogatus.checks import evaluate_tcp
from autogatus.labels import parse_container
from autogatus.monitor import _gatus_key


def test_exclude_is_substring(tmp_path):
    # AUTOGATUS_EXCLUDE matches by substring, as it always has (Nate's
    # 2026-10-07 "leave it" ruling): `minecraft` excludes `tailscale-minecraft`
    # and `minecraft-backup` as well as `minecraft`. A name that merely sits
    # beside them is still monitored. An exact-match rewrite fails the first
    # two assertions.
    fleet = [
        FakeContainer("minecraft"),
        FakeContainer("tailscale-minecraft"),
        FakeContainer("minecraft-backup"),
        FakeContainer("whoami"),
    ]
    rig = Rig(tmp_path, fleet, excludes=["minecraft"])
    cycle = rig.tick()
    for name in ("minecraft", "tailscale-minecraft", "minecraft-backup"):
        assert cycle.ext(name) is None, name
        assert [p for p in cycle.pushes if name in p.key] == [], name
    assert cycle.ext("whoami") is not None
    assert len([p for p in cycle.pushes if "whoami" in p.key]) == 1


def test_icmp_default_condition(tmp_path):
    # #3472, M13. An icmp tier-1 endpoint with no explicit condition gets
    # `[CONNECTED] == true`, as tcp and udp do. With no default it has no
    # condition at all, which Gatus refuses, so autogatus skips the endpoint.
    labels = {"gatus.enable": "true", "gatus.ping.url": "icmp://10.0.0.1"}
    (ep,) = parse_container(labels, "net")
    assert ep["conditions"] == ["[CONNECTED] == true"]
    cycle = Rig(tmp_path, [FakeContainer("net", labels=labels)]).tick()
    written = cycle.tier1("ping")
    assert written is not None, "the icmp endpoint was skipped"
    assert written["conditions"] == ["[CONNECTED] == true"]
    assert written["url"] == "icmp://10.0.0.1"


def test_tcp_check_connects_up(tmp_path):
    # #3472, M4. A tcp check against a port that accepts the connection is up,
    # directly and through a cycle's push. A closed port stays down (the
    # existing evaluate_tcp test), so the pair pins both directions.
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        ok, detail = evaluate_tcp("127.0.0.1", port, 2)
        assert ok is True
        assert detail == f"connected 127.0.0.1:{port}"
        c = FakeContainer("svc", labels={"autogatus.check.web.tcp": f"127.0.0.1:{port}"})
        cycle = Rig(tmp_path, [c]).tick()
        decl = next(d for d in cycle.external if d["name"] == "svc-web")
        (push,) = cycle.pushes_for(_gatus_key(decl["group"], decl["name"]))
        assert push.success is True, push.error
