#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Record what a real Gatus v5.36.0 does with condition, duration and endpoint
values, so ``autogatus/validate.py`` is tested against Gatus itself.

Run by hand from the repo root, never from pytest (it needs Docker):

    python3 tests/vectors/record_gatus_validation.py

It writes three files beside itself, one per kind, which the Level 1 tests in
``tests/test_validate.py`` read without needing Gatus:

- ``gatus_conditions_v5.36.0.json``: one endpoint condition per vector.
- ``gatus_durations_v5.36.0.json``: one duration per vector, in the tier-1
  ``interval``, an external endpoint's ``heartbeat.interval`` or an alert's
  ``minimum-reminder-interval``.
- ``gatus_endpoints_v5.36.0.json``: one endpoint ``url``, ``method`` or alert
  threshold per vector.

Each vector is one Gatus container started on a config that holds only that
value, rendered by autogatus's own ``render_stable``, so the YAML Gatus reads is
the YAML autogatus writes. A vector is ``accepted`` when Gatus loads the config
and is still running a second after it starts listening, ``rejected`` when it
exits before listening (its panic line is kept), and ``crashed`` when it exits
after listening.

Safety, as the b5 build document's notes require: every container carries
``--label autogatus.enable=false`` (so the homelab's autogatus never declares
it), runs on an ``--internal`` network created for this run and removed after
it, publishes no port and mounts nothing. The config goes in through
``docker cp`` from a tar stream on stdin. Nothing touches a running Gatus.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))

from autogatus.render import render_stable  # noqa: E402

IMAGE = "ghcr.io/twin/gatus:v5.36.0"
WORKERS = 8
LISTEN_TIMEOUT = 20.0
SETTLE = 1.0

BASE = """storage:
  type: memory
alerting:
  custom:
    url: http://127.0.0.1:1/alert
"""

DAY = 24 * 3600

# --- the corpora -------------------------------------------------------------

DURATIONS_INTERVAL = [
    # Shapes Go's time.ParseDuration should take.
    "60s",
    "1m",
    "5m",
    "90s",
    "1h",
    "1h30m",
    "1.5h",
    ".5h",
    "5.m",
    "1.s",
    "500ms",
    "1500ms",
    "300000ms",
    "5000000us",
    "1µs",  # micro sign
    "1μs",  # Greek small mu
    "1ns",
    "300000000000ns",
    "+5m",
    "-5m",
    "-1s",
    "0",
    "+0",
    "-0",
    "0s",
    "0.0s",
    "00s",
    "007m",
    "1h1h",
    "1s1ms",
    "1.0000000000000000001s",
    "720h",
    "719h59m59s",
    "720h0m1s",
    "721h",
    "2562047h",
    "2562048h",
    "9223372036854775807ns",
    "9223372036854775808ns",
    "18446744073709551616ns",
    # Shapes it should refuse.
    "5 minutes",
    "5 m",
    "1h 30m",
    "5M",
    "5S",
    "5H",
    "5MS",
    "5sec",
    "5mins",
    "1d",
    "1w",
    "60",
    "5",
    "1.5",
    "1e3s",
    "1e3",
    "inf",
    "nan",
    "infs",
    "-inf",
    "-",
    "+",
    "",
    ".",
    ".s",
    "s",
    "ms",
    "0x10s",
    "1h30",
    "1..5s",
    "5s5",
    "--5s",
    "+-5s",
    "1_000s",
    "١s",  # Arabic-Indic digit one
    "５s",  # fullwidth digit five
    "1µ",
    "5s ",
    "5s\t",
]

DURATIONS_HEARTBEAT = [
    "0",
    "0s",
    "1µs",
    "9s",
    "9999ms",
    "10s",
    "-10s",
    "90s",
    "720h",
    "2562047h",
    "30000000000s",
]

DURATIONS_REMINDER = [
    "0",
    "1s",
    "4m59s",
    "5m",
    "300s",
    "-5m",
    "10m",
    "720h",
    "10 minutes",
]

CONDITIONS = [
    ("[STATUS] == 200", "5m"),
    ("[STATUS] != 500", "5m"),
    ("[RESPONSE_TIME] < 500", "5m"),
    ("[RESPONSE_TIME] <= 500", "5m"),
    ("[RESPONSE_TIME] > 1", "5m"),
    ("[RESPONSE_TIME] >= 1", "5m"),
    ("[CONNECTED] == true", "5m"),
    ("[BODY].status == UP", "5m"),
    ("[BODY].data[0].name == john", "5m"),
    ("len([BODY].items) > 0", "5m"),
    ("len([BODY]) == 0", "5m"),
    ("has([BODY].errors) == false", "5m"),
    ("[IP] == pat(192.168.*)", "5m"),
    ("[STATUS] == any(200, 201)", "5m"),
    ("[BODY] == pat(*ok*)", "5m"),
    ("[CERTIFICATE_EXPIRATION] > 48h", "5m"),
    ("[DNS_RCODE] == NOERROR", "5m"),
    ("[status] == 200", "5m"),
    ("[STATUS]  ==  200", "5m"),
    (" [STATUS] == 200 ", "5m"),
    ("a == b == c", "5m"),
    (" == ", "5m"),
    ("[STATUS] == ", "5m"),
    ("== 200", "5m"),
    ("x < y", "5m"),
    ("x > y", "5m"),
    ('[BODY] == "quoted"', "5m"),
    ("[BODY] == back\\slash", "5m"),
    ("[STATUS] == ２００", "5m"),
    ("[STATUS] = 200", "5m"),
    ("[STATUS]==200", "5m"),
    ("[STATUS] ==200", "5m"),
    ("[STATUS]== 200", "5m"),
    ("[STATUS] === 200", "5m"),
    ("[STATUS] !== 200", "5m"),
    ("[STATUS] =< 200", "5m"),
    ("[STATUS] => 200", "5m"),
    ("[STATUS] <> 200", "5m"),
    ("[STATUS] eq 200", "5m"),
    ("[STATUS]\t==\t200", "5m"),
    ("[STATUS] == 200", "5m"),
    ("[STATUS] ==\n200", "5m"),
    ("true", "5m"),
    ("", "5m"),
    ("[CONNECTED]", "5m"),
    ("[DOMAIN_EXPIRATION] > 720h", "5m"),
    ("[DOMAIN_EXPIRATION] > 720h", "4m59s"),
    ("[DOMAIN_EXPIRATION] > 720h", "1m"),
    ("[domain_expiration] > 720h", "1m"),
    ("[STATUS] == 200 && [DOMAIN_EXPIRATION] > 720h", "1m"),
]

URLS = [
    "http://127.0.0.1:1/",
    "https://127.0.0.1:1/x?y=1#z",
    "HTTP://127.0.0.1:1/",
    "Http://127.0.0.1:1/",
    "http:/127.0.0.1:1/",
    "http:127.0.0.1",
    "127.0.0.1:1",
    "myapp:3000/health",
    "ftp://127.0.0.1:1/",
    "tcp://127.0.0.1:1",
    "tcp://127.0.0.1",
    "tcp://127.0.0.1:abc",
    "udp://127.0.0.1:53",
    "icmp://127.0.0.1",
    "sctp://127.0.0.1:1",
    "tls://127.0.0.1:443",
    "starttls://127.0.0.1:587",
    "grpc://127.0.0.1:1",
    "grpcs://127.0.0.1:1",
    "ws://127.0.0.1:1/",
    "wss://127.0.0.1:1/",
    "ssh://127.0.0.1:22",
    "http://",
    "http:///path",
    "http://127.0.0.1:/",
    "http://127.0.0.1:99999/",
    "http://127.0.0.1:port/",
    "http://127.0.0.1:1:2/",
    "http://[::1]:1/",
    "http://[::1/",
    "http://[::1]x/",
    "http://[fe80::1%25en0]:1/",
    "http://[fe80::1%en0]:1/",
    "http://[notipv6]:1/",
    "http://[127.0.0.1]:1/",
    "http://x[::1]:1/",
    "http://a b/",
    "http://127.0.0.1:1/a b",
    "http://127.0.0.1:1/%zz",
    "http://127.0.0.1:1/%2",
    "http://127.0.0.1:1/?q=%zz",
    "http://127.0.0.1:1/#%zz",
    "http://ho%41st:1/",
    "http://ho%c3%a9st:1/",
    "http://exämple:1/",
    "http://ex_ample:1/",
    "http://exa{mple:1/",
    'http://exa"mple:1/',
    "http://user@127.0.0.1:1/",
    "http://us er@127.0.0.1:1/",
    "http://user:pa%zz@127.0.0.1:1/",
    "http://user:p@ss@127.0.0.1:1/",
    "http://u{ser@127.0.0.1:1/",
    "http://127.0.0.1:1/\x7f",
    "http://127.0.0.1:1/\x01",
    "http://127.0.0.1:1\t/",
    "http://127.0.0.1:1/#a\x01b",
    "http://127.0.0.1:1?x",
    "http://127.0.0.1:1?",
    "tcp://127.0.0.1:1:2",
    "http://[::ffff:127.0.0.1]:1/",
    "http://[fe80::1%25]:1/",
    "http://[1:2:3:4:5:6:7:8:9]:1/",
    "http://[::1]:/",
    "http://[::1]:abc/",
    "http://[::1%25%41]:1/",
    "http://[::1%25%7B]:1/",
    "http://[::1%25%20]:1/",
    "http://[::1%25a{b]:1/",
    "http://[::1%25a~b]:1/",
    "http://h%25:1/",
    "http://h%e9:1/",
    "http://h%7e:1/",
    "http://u%41@127.0.0.1:1/",
    "http://u%zz@127.0.0.1:1/",
    "http://127.0.0.1:1/%e9",
    "http://127.0.0.1:1/\u00fc",
]

# Every printable ASCII punctuation character, once in the host and once in the
# userinfo, so the port's two character sets are pinned by Gatus itself.
PUNCT = "".join(chr(c) for c in range(0x20, 0x7F) if not chr(c).isalnum())
URLS += [f"http://a{c}b:1/" for c in PUNCT]
URLS += [f"http://u{c}v@127.0.0.1:1/" for c in PUNCT]

METHODS = [
    "GET",
    "get",
    "POST",
    "PATCH",
    "M-SEARCH",
    "*",
    "GET POST",
    'GE"T',
    "GE(T",
    "GÉT",
    "GET\t",
    "G/T",
]

ALERT_INTS = [
    ("failure-threshold", -1),
    ("failure-threshold", 0),
    ("failure-threshold", 3),
    ("failure-threshold", 2**63 - 1),
    ("failure-threshold", 2**63),
    ("success-threshold", -(2**63)),
    ("success-threshold", -(2**63) - 1),
]


# --- building one config -----------------------------------------------------


def _endpoint(**over):
    ep = {
        "name": "v",
        "group": "vec",
        "url": "http://127.0.0.1:1/",
        "interval": "5m",
        "conditions": ["[STATUS] == 200"],
    }
    ep.update(over)
    return ep


def _config(endpoints=(), external=()) -> str:
    return BASE + render_stable(list(endpoints), list(external))


def duration_cases():
    for v in DURATIONS_INTERVAL:
        yield {"field": "endpoint.interval", "value": v}, _config([_endpoint(interval=v)])
    for v in DURATIONS_HEARTBEAT:
        # Gatus refuses a config with no endpoint at all, so a valid one rides along.
        ext = {"name": "v", "group": "vec", "token": "tok", "heartbeat": {"interval": v}}
        cfg = _config([_endpoint(name="base")], [ext])
        yield {"field": "external-endpoint.heartbeat.interval", "value": v}, cfg
    for v in DURATIONS_REMINDER:
        alert = {"type": "custom", "minimum-reminder-interval": v, "description": "d"}
        ep = _endpoint(alerts=[alert])
        yield {"field": "alert.minimum-reminder-interval", "value": v}, _config([ep])


def condition_cases():
    for cond, interval in CONDITIONS:
        ep = _endpoint(interval=interval, conditions=[cond])
        yield {"condition": cond, "interval": interval}, _config([ep])


def endpoint_cases():
    for url in URLS:
        ep = _endpoint(url=url, conditions=["[CONNECTED] == true"])
        yield {"field": "url", "value": url}, _config([ep])
    for method in METHODS:
        yield {"field": "method", "value": method}, _config([_endpoint(method=method)])
    for field, value in ALERT_INTS:
        alert = {"type": "custom", field: value, "description": "d"}
        yield {"field": f"alert.{field}", "value": value}, _config([_endpoint(alerts=[alert])])


# --- running one Gatus -------------------------------------------------------


def _docker(*args, stdin: bytes | None = None, check: bool = True) -> str:
    proc = subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, check=False, timeout=60
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {proc.stderr.decode(errors='replace')}")
    return proc.stdout.decode(errors="replace") + proc.stderr.decode(errors="replace")


def _tar(config: str) -> bytes:
    data = config.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        d = tarfile.TarInfo("cfg")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        t.addfile(d)
        f = tarfile.TarInfo("cfg/config.yaml")
        f.size = len(data)
        f.mode = 0o644
        t.addfile(f, io.BytesIO(data))
    return buf.getvalue()


def _error_lines(logs: str) -> str:
    """The panic line and the detail lines under it, without timestamps."""
    out = []
    lines = logs.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("panic:"):
            out.append(line)
            for nxt in lines[i + 1 :]:
                if nxt.startswith("\t") and nxt.strip():
                    out.append(nxt.strip())
                else:
                    break
            break
    return "\n".join(out)


def run_one(name: str, network: str, config: str) -> tuple[str, str]:
    _docker(
        "create",
        "--label",
        "autogatus.enable=false",
        "--network",
        network,
        "--name",
        name,
        "-e",
        "GATUS_CONFIG_PATH=/cfg/config.yaml",
        IMAGE,
    )
    try:
        _docker("cp", "-", f"{name}:/", stdin=_tar(config))
        _docker("start", name)
        deadline = time.monotonic() + LISTEN_TIMEOUT
        while time.monotonic() < deadline:
            logs = _docker("logs", name)
            if "Listening on" in logs:
                time.sleep(SETTLE)
                running = _docker("inspect", "-f", "{{.State.Running}}", name).strip()
                if running == "true":
                    return "accepted", ""
                return "crashed", _error_lines(_docker("logs", name))
            state = _docker("inspect", "-f", "{{.State.Status}}", name).strip()
            if state == "exited":
                return "rejected", _error_lines(_docker("logs", name))
            time.sleep(0.2)
        return "timeout", ""
    finally:
        _docker("rm", "-f", name, check=False)


def record(kind: str, cases, network: str, prefix: str) -> dict:
    cases = list(cases)

    def work(item):
        i, (vector, config) = item
        outcome, error = run_one(f"{prefix}-{kind}-{i}", network, config)
        return {
            **vector,
            "rendered": render_part(config),
            "outcome": outcome,
            "gatus_error": error,
        }

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        vectors = list(pool.map(work, enumerate(cases)))
    return {"kind": kind, "vectors": vectors}


def render_part(config: str) -> str:
    return config[len(BASE) :]


def main() -> int:
    image_id = _docker("image", "inspect", "-f", "{{.Id}}", IMAGE).strip()
    digests = _docker("image", "inspect", "-f", "{{json .RepoDigests}}", IMAGE).strip()
    prefix = f"autogatus-vec-{os.getpid()}"
    network = f"{prefix}-net"
    _docker("network", "create", "--internal", network)
    try:
        started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        results = {
            "conditions": record("conditions", condition_cases(), network, prefix),
            "durations": record("durations", duration_cases(), network, prefix),
            "endpoints": record("endpoints", endpoint_cases(), network, prefix),
        }
    finally:
        _docker("network", "rm", network, check=False)
    meta = {
        "gatus_image": IMAGE,
        "image_id": image_id,
        "repo_digests": json.loads(digests),
        "recorded_at": started,
        "recorder": "tests/vectors/record_gatus_validation.py",
        "base_config": BASE,
    }
    for kind, body in results.items():
        path = HERE / f"gatus_{kind}_v5.36.0.json"
        doc = {**meta, **body}
        path.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
        counts: dict[str, int] = {}
        for v in body["vectors"]:
            counts[v["outcome"]] = counts.get(v["outcome"], 0) + 1
        print(f"{path.name}: {len(body['vectors'])} vectors {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
