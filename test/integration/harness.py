#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Live harness for autogatus, scenarios H1 to H28.

Operator-run. Starts one throwaway privileged docker:dind container named
autogatus-itest-dind (labeled autogatus.enable=false, so an autogatus on the
host ignores it) and runs everything inside that daemon, never on the host's:
real Gatus v5.36.0 with sqlite storage and a custom alert provider pointed at a
request-recording sink, the autogatus image built from the commit under test
(git archive HEAD) and started through the shipped examples/docker-compose.yml
with test/integration/compose.itest.yml on top, and target containers named
autogatus-itest-*. Every object lives inside the dind, which is removed with
its volumes at the end and on any failure.

H1 to H11 cover the autogatus.offline label. They push every cycle
(AUTOGATUS_PUSH_INTERVAL=0), the cadence they were written against. H12 starts
by recreating autogatus with the shipped default push rule, which H12 to H28
run under: container lifecycle across restarts, tier-1 endpoints, removal, the
push token, crashes, the failure latch, the alert allowlist, tcp checks, bad
label values, `$` in labels, key collisions, and config rewrites from snooze
and auto-removed containers. autogatus keeps the push token it generates in its
output volume, as the shipped example does.

Assertions go through Gatus's API (/api/v1/endpoints/<key>/statuses), the
generated file, autogatus's log, Gatus's log, the dind daemon's debug log and
the sink's request log. Each scenario waits for Gatus's reload after any
autogatus write before it asserts.

Needs python3 (standard library only), git and a docker CLI that may start a
privileged container. Usage:

    python3 test/integration/harness.py [--log PATH] [--no-last-run] [--allow-dirty]

On completion it writes test/integration/LAST-RUN with the sha, date and a
result per scenario, unless --no-last-run is given.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent

DIND = "autogatus-itest-dind"
DIND_IMAGE = os.environ.get("AUTOGATUS_ITEST_DIND_IMAGE", "docker:29.8.0-dind")
DIND_MEMORY = os.environ.get("AUTOGATUS_ITEST_DIND_MEMORY", "6g")
GATUS_IMAGE = "ghcr.io/twin/gatus:v5.36.0"
BASE_IMAGES = ["python:3.12-slim", "alpine:3.22"]
PROJECT = "autogatus-itest"
TPROJECT = "autogatus-itest-t"
AG = "autogatus-itest-ag"
GATUS = "autogatus-itest-gatus"
GATUS_PORT = 18080
SINK_PORT = 18081
RESYNC = 2
HEARTBEAT = 30

# Compose service names, and the container names they run under.
S0, S1, S2, S3 = ("t0", "t1", "t2", "t3")
T0, T1, T2, T3 = (f"autogatus-itest-{s}" for s in (S0, S1, S2, S3))

# The example compose project's network, which Gatus, the sink and autogatus
# share. A target joins it when Gatus or autogatus has to reach one of its ports.
NET = f"{PROJECT}_default"
# Where autogatus keeps the push token it generated (its output directory).
TOKEN_FILE = "/output/.autogatus-token"
GATUS_SECRET = "hunter2"  # planted in Gatus's environment as SECRETX, see H26


def key_of(group: str, name: str) -> str:
    """Gatus v5.36.0's key for a (group, name) pair, for ASCII names: lowercase,
    trim, and each of / _ . , space # + & becomes -, with no run collapsing
    (config/key/key.go, ported in autogatus/gatuskey.py)."""

    def sanitize(s: str) -> str:
        return "".join("-" if c in "/_., #+&" else c for c in s.lower().strip())

    return f"{sanitize(group)}_{sanitize(name)}"


def tname(service: str) -> str:
    return f"autogatus-itest-{service}"


def live_key(service: str) -> str:
    """The liveness key of a target: its group and name are its container name."""
    return key_of(tname(service), tname(service))


# autogatus's cycle summary. The unchanged count is there only when the push
# rule held a verdict back.
SUMMARY = re.compile(
    r"reconcile: (?P<monitored>\d+) monitored, (?P<pushed>\d+) pushed"
    r"(?:, (?P<unchanged>\d+) unchanged)?, (?P<failed>\d+) failed"
)


K0, K1, K2 = (key_of(n, n) for n in (T0, T1, T2))
K3_CHECK = key_of(T3, f"{T3}-alive")
K3_PROBE = key_of(T3, "probe")

DRIFT = "drift: declared offline (autogatus.offline=true) but the container is running"
HINT = (
    "not parked: started since it was created, "
    "re-park with docker compose up --no-start --force-recreate"
)
ZERO = "0001-01-01T00:00:00Z"


class HarnessFailure(AssertionError):
    pass


# --- plumbing ----------------------------------------------------------------

_LOG = None


def log(msg: str) -> None:
    line = f"{dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%S.%f')[:-3]} {msg}"
    print(line, flush=True)
    if _LOG is not None:
        _LOG.write(line + "\n")
        _LOG.flush()


def check(cond, msg: str) -> None:
    if not cond:
        raise HarnessFailure(msg)
    log(f"  ok: {msg}")


def run(args, *, input=None, check_rc=True, timeout=900) -> subprocess.CompletedProcess:
    r = subprocess.run(
        args,
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check_rc and r.returncode != 0:
        raise HarnessFailure(
            f"command failed ({r.returncode}): {' '.join(args[:6])}...\n{r.stdout[-2000:]}"
            f"\n{r.stderr[-2000:]}"
        )
    return r


def dx(*cmd, **kw) -> subprocess.CompletedProcess:
    """Run a command inside the dind container."""
    return run(["docker", "exec", "-i", DIND, *cmd], **kw)


def dd(*args, **kw) -> subprocess.CompletedProcess:
    """Run a docker command against the dind's own daemon."""
    return dx("docker", *args, **kw)


def write_in_dind(path: str, content: str) -> None:
    dx("sh", "-c", f"mkdir -p \"$(dirname '{path}')\" && cat > '{path}'", input=content)


def wait_until(fn, timeout: float, what: str, every: float = 1.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(every)
    raise HarnessFailure(f"timed out after {timeout:.0f}s waiting for {what}")


def hold(seconds: float, why: str) -> None:
    log(f"  hold {seconds:.0f}s: {why}")
    time.sleep(seconds)


# --- observation -------------------------------------------------------------


def _parse_ts(stamp: str) -> float:
    s = stamp.strip().replace("Z", "+00:00")
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(.*)$", s)
    if not m:
        raise ValueError(stamp)
    frac = (m.group(2) or ".0")[:7]
    return dt.datetime.fromisoformat(f"{m.group(1)}{frac}{m.group(3) or '+00:00'}").timestamp()


def container_logs(name: str, since: float) -> list[tuple[float, str]]:
    r = dd("logs", "--timestamps", "--since", f"{since:.3f}", name, check_rc=False)
    out = []
    for line in (r.stdout + r.stderr).splitlines():
        stamp, _, rest = line.partition(" ")
        try:
            out.append((_parse_ts(stamp), rest))
        except ValueError:
            continue
    out.sort(key=lambda t: t[0])
    return out


def dind_daemon_log(since: float) -> list[str]:
    r = run(["docker", "logs", "--since", f"{since:.3f}", DIND], check_rc=False)
    return (r.stdout + r.stderr).splitlines()


def http(path: str, port: int = GATUS_PORT):
    r = dx("wget", "-qO-", f"http://127.0.0.1:{port}{path}", check_rc=False)
    if r.returncode != 0:
        return None
    return json.loads(r.stdout) if r.stdout.strip() else None


def results(key: str):
    """Gatus's results for a key, oldest first, or None if the key is unknown."""
    st = http(f"/api/v1/endpoints/{key}/statuses?page=1&pageSize=5000")
    if st is None:
        return None
    res = st.get("results") or []
    return sorted(res, key=lambda r: _parse_ts(r["timestamp"]))


def listed_keys() -> set[str]:
    sts = http("/api/v1/endpoints/statuses?page=1&pageSize=1") or []
    return {s["key"] for s in sts}


def count_newest(key: str) -> tuple[int, str]:
    res = results(key)
    if res is None:
        raise HarnessFailure(f"{key} is not known to Gatus")
    return len(res), (res[-1]["timestamp"] if res else "")


def generated() -> dict:
    code = (
        "import json,yaml;print(json.dumps(yaml.safe_load(open('/output/autogatus.yaml')) or {}))"
    )
    r = dd("exec", AG, "python", "-c", code)
    return json.loads(r.stdout)


def ext_decl(name: str):
    for d in generated().get("external-endpoints") or []:
        if d["name"] == name:
            return d
    return None


def tier1_decl(group: str, name: str):
    for d in generated().get("endpoints") or []:
        if d["name"] == name and d["group"] == group:
            return d
    return None


def sink_alerts(since: float = 0.0, name: str | None = None, state: str | None = None) -> list:
    alerts = http("/_alerts", port=SINK_PORT) or []
    out = []
    for a in alerts:
        q = a.get("query") or {}
        if a["ts"] < since:
            continue
        if name is not None and q.get("name") != name:
            continue
        if state is not None and q.get("state") != state:
            continue
        out.append(a)
    return out


def inspect_state(name: str) -> dict:
    r = dd("inspect", name, "--format", "{{json .}}")
    return json.loads(r.stdout)


def wait_write(since: float, timeout: float = 30) -> float:
    """Wait for autogatus to write the generated file after ``since``."""

    def found():
        for ts, line in container_logs(AG, since):
            if " wrote " in line and "autogatus.yaml" in line:
                return ts
        return None

    ts = wait_until(found, timeout, "autogatus to write the generated file")
    log(f"  autogatus wrote the file at +{ts - since:.1f}s")
    return ts


def last_write(since: float) -> float:
    writes = [
        ts
        for ts, line in container_logs(AG, since)
        if " wrote " in line and "autogatus.yaml" in line
    ]
    if not writes:
        raise HarnessFailure("autogatus logged no write")
    return writes[-1]


def wait_decl(fetch, pred, since: float, what: str, timeout: float = 30):
    """Poll the generated file until ``fetch()`` returns a declaration that
    satisfies ``pred``. Returns ``(time of the write that produced it, decl)``.
    Polling, rather than reading the first write after an action, rides out the
    one-cycle phantom a compose recreate can cause."""

    def ok():
        d = fetch()
        return d if (d is not None and pred(d)) else None

    d = wait_until(ok, timeout, what)
    t_write = last_write(since)
    log(f"  file shows {what} (write at +{t_write - since:.1f}s)")
    return t_write, d


def frozen(d) -> bool:
    return d.get("enabled") is False and "alerts" not in d


def enabled_with_alerts(d) -> bool:
    return "enabled" not in d and bool(d.get("alerts"))


def wait_reload(after: float, timeout: float = 80) -> float:
    """Wait for Gatus to notice a file change made after ``after`` and finish
    reloading it. Returns the time the reload finished."""

    def found():
        modified = None
        for ts, line in container_logs(GATUS, after - 1):
            if modified is None and ts >= after and "Configuration file has been modified" in line:
                modified = ts
            elif modified is not None and "Total endpoint keys to preserve" in line:
                return ts
        return None

    ts = wait_until(found, timeout, "Gatus to reload its config")
    log(f"  Gatus reloaded at +{ts - after:.1f}s after the write")
    return ts


def gatus_lines(since: float, needle: str) -> list[str]:
    return [line for ts, line in container_logs(GATUS, since) if needle in line]


def gatus_push_lines(since: float, key: str) -> list[str]:
    return gatus_lines(since, f"external endpoint with key={key} and success=")


def ag_push_lines(since: float, key: str) -> list[str]:
    """autogatus's own log of push attempts for a key: failures, HTTP errors and
    not-registered retries (logged at DEBUG, which the harness runs at)."""
    pats = (f"push failed for {key}:", f"push {key} -> HTTP", f"endpoint {key} not registered")
    return [line for _, line in container_logs(AG, since) if any(p in line for p in pats)]


def ag_lines(since: float, needle: str) -> list[str]:
    return [line for _, line in container_logs(AG, since) if needle in line]


def writes_since(since: float) -> list[float]:
    """When autogatus wrote the generated file after ``since``."""
    return [
        ts
        for ts, line in container_logs(AG, since)
        if " wrote " in line and "autogatus.yaml" in line
    ]


def reloads_since(since: float) -> list[float]:
    """When Gatus noticed a changed config file after ``since``."""
    return [
        ts
        for ts, line in container_logs(GATUS, since)
        if "Configuration file has been modified" in line
    ]


def quiesce(timeout: float = 120) -> None:
    """Wait until autogatus has gone five cycles without a write and Gatus has
    loaded its last one, so a scenario that counts writes starts from rest."""
    start = time.time()

    def quiet():
        writes = writes_since(start - 600)
        if writes and time.time() - writes[-1] < 5 * RESYNC:
            return None
        return writes[-1] if writes else -1.0

    last = wait_until(quiet, timeout, "autogatus to stop writing")
    if last > 0:
        wait_reload(last)
    log("  quiet: no autogatus write for five cycles and Gatus has loaded the last one")


def raw_generated() -> str:
    return dd("exec", AG, "cat", "/output/autogatus.yaml").stdout


def file_keys() -> list[str]:
    """The Gatus key of every endpoint in the generated file, both tiers."""
    doc = generated()
    eps = (doc.get("endpoints") or []) + (doc.get("external-endpoints") or [])
    return [key_of(d.get("group", ""), d.get("name", "")) for d in eps]


def file_tokens() -> set[str]:
    return {d.get("token") for d in generated().get("external-endpoints") or []}


def gatus_up_since(started_at: str) -> bool:
    """Gatus's container is running and has not restarted since ``started_at``."""
    st = inspect_state(GATUS)["State"]
    return st["Running"] is True and st["StartedAt"] == started_at


def no_gatus_panic(since: float, started_at: str) -> None:
    panics = gatus_lines(since, "panic")
    check(panics == [], f"Gatus logged no panic ({panics[:2]})")
    check(gatus_up_since(started_at), "Gatus stayed up, never restarted")
    check(http("/health") is not None, "Gatus answers /health")


def failed_summary(after: float):
    """The first cycle summary at or after ``after`` with a non-zero failed
    count, or None."""
    for ts, line in container_logs(AG, after - 1):
        m = SUMMARY.search(line)
        if ts >= after and m and int(m.group("failed")) > 0:
            return line
    return None


def results_after(key: str, after: float, success: bool | None = None) -> list:
    out = _new_results(key, after)
    return out if success is None else [r for r in out if r["success"] is success]


# --- targets -----------------------------------------------------------------


def write_targets(t1_off=False, t2_off=True, t3_off=False) -> None:
    def svc(name, labels, command):
        lab = "".join(f'      {k}: "{v}"\n' for k, v in labels.items())
        return (
            f"  {name.rsplit('-', 1)[1]}:\n"
            f"    image: alpine:3.22\n"
            f"    pull_policy: never\n"
            f"    container_name: {name}\n"
            f"    network_mode: none\n"
            f"    restart: unless-stopped\n"
            f"    command: {json.dumps(command)}\n" + (f"    labels:\n{lab}" if labels else "")
        )

    off = {"autogatus.offline": "true"}
    t3_labels = {
        "autogatus.check.alive.exec": "true",
        "gatus.enable": "true",
        "gatus.probe.url": "tcp://127.0.0.1:9",
        "gatus.probe.interval": "5s",
        "gatus.probe.alerts": "custom",
    }
    doc = (
        "services:\n"
        + svc(T0, {"autogatus.alerts": "none"}, ["sleep", "infinity"])
        + svc(T1, off if t1_off else {}, ["sleep", "infinity"])
        + svc(T2, off if t2_off else {}, ["/nonexistent"])
        + svc(T3, {**t3_labels, **(off if t3_off else {})}, ["sleep", "infinity"])
    )
    write_in_dind("/work/targets.yml", doc)


def tup(*args, check_rc=True) -> subprocess.CompletedProcess:
    return dd("compose", "-p", TPROJECT, "-f", "/work/targets.yml", *args, check_rc=check_rc)


def _compose_scalar(value) -> str:
    """A compose-file value: every $ doubled, so compose's own interpolation
    hands the container the text as written, then JSON-quoted, which YAML reads
    as a double-quoted scalar (or a flow sequence for a list)."""
    if isinstance(value, list):
        return json.dumps([str(v).replace("$", "$$") for v in value])
    return json.dumps(str(value).replace("$", "$$"))


def write_scenario_targets(path: str, services: dict) -> None:
    """Write a compose file for the targets ``t4`` onward. Each service is
    ``{service: {"command": [...], "restart": ..., "image": ..., "labels": {...},
    "net": bool}}``. It joins the targets project, runs as
    autogatus-itest-<service>, and has no network unless ``net`` is set, when it
    joins the network Gatus and autogatus are on."""
    lines = ["services:"]
    joins = False
    for svc, spec in services.items():
        lines += [
            f"  {svc}:",
            f"    image: {spec.get('image', 'alpine:3.22')}",
            "    pull_policy: never",
            f"    container_name: {tname(svc)}",
            f"    restart: {_compose_scalar(spec.get('restart', 'unless-stopped'))}",
            f"    command: {_compose_scalar(spec['command'])}",
        ]
        if spec.get("net"):
            lines.append("    networks: [itest]")
            joins = True
        else:
            lines.append("    network_mode: none")
        labels = spec.get("labels") or {}
        if labels:
            lines.append("    labels:")
            lines += [
                f"      {_compose_scalar(k)}: {_compose_scalar(v)}" for k, v in labels.items()
            ]
    if joins:
        lines += ["networks:", "  itest:", f"    name: {NET}", "    external: true"]
    write_in_dind(path, "\n".join(lines) + "\n")


def tc(path: str, *args, check_rc=True) -> subprocess.CompletedProcess:
    """docker compose on one scenario's target file, in the targets project."""
    return dd("compose", "-p", TPROJECT, "-f", path, *args, check_rc=check_rc)


def labels_of(name: str) -> dict:
    return inspect_state(name)["Config"]["Labels"] or {}


def declared_and_loaded(name: str, since: float, what: str, pred=None):
    """Wait for ``name``'s external endpoint in the generated file, then for
    Gatus to load that write. Returns the declaration."""
    t_write, d = wait_decl(lambda: ext_decl(name), pred or (lambda d: True), since, what)
    wait_reload(t_write)
    return d


def restart_autogatus() -> float:
    """Restart autogatus and wait until its first write is loaded by Gatus. A
    new process always writes once, its writer starting with no last file."""
    t = time.time()
    dd("restart", AG)
    t_write = wait_write(t, timeout=60)
    wait_reload(t_write)
    return t


# --- setup and teardown --------------------------------------------------------


def log_memory_peak() -> None:
    r = run(["docker", "exec", DIND, "cat", "/sys/fs/cgroup/memory.peak"], check_rc=False)
    if r.returncode == 0 and r.stdout.strip().isdigit():
        log(f"dind memory peak {int(r.stdout) / 2**30:.2f} GiB, cap {DIND_MEMORY}")


def cleanup() -> None:
    r = run(["docker", "rm", "-f", "-v", DIND], check_rc=False)
    if r.returncode == 0:
        log(f"removed {DIND} and its volumes")


def setup(sha: str) -> None:
    cleanup()
    log(f"starting {DIND} ({DIND_IMAGE}), unix socket only, tmpfs store, daemon debug log on")
    run(
        [
            "docker",
            "run",
            "-d",
            "--privileged",
            "--name",
            DIND,
            "--label",
            "autogatus.enable=false",
            # Everything in the dind, its in-memory store included, counts
            # against this cap, so a runaway is killed in the dind instead of
            # starving the host.
            "--memory",
            DIND_MEMORY,
            "--memory-swap",
            DIND_MEMORY,
            # The dind's image and container store lives in memory, so a run is
            # not held up by slow disks and leaves nothing on them.
            "--tmpfs",
            "/var/lib/docker:rw,exec,size=6g",
            DIND_IMAGE,
            "dockerd",
            "--host=unix:///var/run/docker.sock",
            "--debug",
        ]
    )
    wait_until(lambda: dd("info", check_rc=False).returncode == 0, 90, "the dind daemon")
    log(f"dind engine {dd('version', '--format', '{{.Server.Version}}').stdout.strip()}")
    log(f"dind compose {dd('compose', 'version', '--short').stdout.strip()}")

    for image in BASE_IMAGES:
        have = run(["docker", "image", "inspect", image], check_rc=False).returncode == 0
        if have:
            saved = subprocess.run(["docker", "save", image], capture_output=True, check=True)
            subprocess.run(
                ["docker", "exec", "-i", DIND, "docker", "load"],
                input=saved.stdout,
                capture_output=True,
                check=True,
            )
            log(f"loaded {image} from the host")
        else:
            dd("pull", "-q", image)
            log(f"pulled {image}")
    dd("pull", "-q", GATUS_IMAGE)
    log(f"pulled {GATUS_IMAGE}")

    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", sha],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["docker", "exec", "-i", DIND, "sh", "-c", "mkdir -p /src && tar -x -C /src"],
        input=archive.stdout,
        capture_output=True,
        check=True,
    )
    log(f"shipped git archive {sha[:12]} to /src")
    # The harness's own assets come from beside this script, so they always
    # match the driver. On an attested run the tree is clean, so they are also
    # the committed ones.
    assets = subprocess.run(
        ["tar", "-C", str(HERE), "-cf", "-", "gatus-config.yaml", "compose.itest.yml", "sink.py"],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            DIND,
            "sh",
            "-c",
            "mkdir -p /src/test/integration && tar -x -C /src/test/integration",
        ],
        input=assets.stdout,
        capture_output=True,
        check=True,
    )
    tag = sha[:12]
    dd("build", "-q", "-t", f"autogatus-itest-ag:{tag}", "/src", timeout=1200)
    log(f"built autogatus-itest-ag:{tag} from the repo Dockerfile")

    dx(
        "sh",
        "-c",
        # The example compose mounts the config dir read-only and the generated
        # volume inside it, so the generated/ mountpoint has to exist already.
        "mkdir -p /work/gatus/generated && cp /src/test/integration/gatus-config.yaml /work/gatus/",
    )
    # H1 to H11 push every cycle (see the module docstring), H12 switches.
    compose_up(tag, push_interval="0", services="gatus sink autogatus")
    wait_until(lambda: http("/health") is not None, 90, "Gatus to answer /health")
    log("Gatus, sink and autogatus are up (shipped example compose plus override)")


def compose_up(tag: str, push_interval: str, services: str) -> None:
    """``docker compose up -d`` on the shipped example compose with the harness
    override, inside the dind. Run again with another push interval, it
    recreates autogatus with that setting and leaves the others alone."""
    write_in_dind("/work/itest.env", f"ITEST_TAG={tag}\nITEST_PUSH_INTERVAL={push_interval}\n")
    dx(
        "sh",
        "-c",
        f"cd /src/examples && docker compose -p {PROJECT} --env-file /work/itest.env "
        "-f docker-compose.yml -f /src/test/integration/compose.itest.yml "
        f"up -d {services}",
    )


# --- scenarios ------------------------------------------------------------------


class Run:
    def __init__(self, tag: str = ""):
        self.tag = tag  # the image tag of the autogatus under test
        self.t1_seen: set[str] = set()  # every result timestamp recorded for K1

    def remember(self) -> None:
        for r in results(K1) or []:
            self.t1_seen.add(r["timestamp"])


def _new_results(key: str, after: float) -> list:
    return [r for r in results(key) or [] if _parse_ts(r["timestamp"]) > after]


def _first_error(r) -> str:
    return (r.get("errors") or [""])[0]


def h1(ctx: Run) -> None:
    write_targets()
    t = time.time()
    tup("up", "-d", S0, S1)
    t_write, _ = wait_decl(lambda: ext_decl(T1), enabled_with_alerts, t, "t1 declared")
    wait_reload(t_write)
    wait_until(lambda: results(K1), 30, f"results for {K1}")
    hold(5 * RESYNC, "five unlabeled cycles")
    n0, newest0 = count_newest(K1)
    log(f"  unlabeled: {n0} results, newest {newest0}")
    check(n0 >= 3, f"{K1} gathered results while unlabeled ({n0})")

    write_targets(t1_off=True)
    t_park = time.time()
    tup("up", "--no-start", S1)
    st = inspect_state(T1)
    check(st["State"]["Status"] == "created", "up --no-start left the container created")
    check(st["State"]["StartedAt"].startswith("0001-01-01"), "StartedAt is the zero time")
    check(st["Config"]["Labels"].get("autogatus.offline") == "true", "the label is on it")
    t_write, d = wait_decl(lambda: ext_decl(T1), frozen, t_park, "t1 frozen")
    check(d.get("enabled") is False, "file declares the key enabled: false")
    check("alerts" not in d, "file declares the key with no alerts")
    t_reload = wait_reload(t_write)
    hold(3, "settle after the reload")
    n1, newest1 = count_newest(K1)
    ctx.remember()
    log(f"  frozen reference after the reload: {n1} results, newest {newest1}")
    hold(10 * RESYNC + HEARTBEAT + 5, "ten cycles plus one full heartbeat interval")
    n2, newest2 = count_newest(K1)
    check(K1 in listed_keys(), f"{K1} is still listed by Gatus")
    check((n2, newest2) == (n1, newest1), f"count and newest unchanged ({n1} -> {n2})")
    check(n1 >= n0, "no result was lost by parking")
    check(gatus_push_lines(t_write + 0.5, K1) == [], f"Gatus received no push for {K1}")
    check(ag_push_lines(t_write, K1) == [], f"autogatus logged no push attempt for {K1}")
    beats_t1 = gatus_lines(t_reload + 1, f"Checked heartbeat for group={T1}; endpoint={T1}")
    beats_t0 = gatus_lines(t_reload + 1, f"Checked heartbeat for group={T0}; endpoint={T0}")
    check(beats_t0 != [], "control: Gatus ran heartbeat checks on the enabled t0")
    check(beats_t1 == [], "Gatus ran no heartbeat check on the frozen key")
    check(sink_alerts() == [], "the sink is empty")


def h2(ctx: Run) -> None:
    # Control: t0 is unlabeled. A stopped container that has run is no longer
    # dropped by a restarted autogatus, so the control is a removal: once t0 is
    # gone from Docker, Gatus must log its deletion, which proves the absence
    # check below would catch the parked key being dropped.
    t = time.time()
    tup("rm", "-sf", S0)
    hold(3 * RESYNC, "autogatus sees t0 removed")
    n1, newest1 = count_newest(K1)
    # The restarted process writes once on its first cycle. Wait for that write
    # and Gatus's reload of it, so the checks below read the file and the keys
    # a restarted autogatus produced, not the ones from before the restart.
    restart_autogatus()
    hold(3, "settle after the reload")
    deletions = gatus_lines(t, "Deleting endpoints with keys")
    log(f"  deletion lines: {[x.strip()[:200] for x in deletions]}")
    check(any(K0 in line for line in deletions), "control: Gatus deleted the removed t0")
    check(not any(K1 in line for line in deletions), f"Gatus did not delete {K1}")
    check(K1 in listed_keys(), f"{K1} still listed after the autogatus restart")
    check(count_newest(K1) == (n1, newest1), "count and newest unchanged across the restart")
    check(frozen(ext_decl(T1)), "still declared frozen after the restart")
    ctx.remember()


def h3(ctx: Run) -> None:
    _, newest = count_newest(K1)
    t = time.time()
    tup("up", "-d", S1)
    check(inspect_state(T1)["State"]["Status"] == "running", "up -d started the parked container")
    t_write, _ = wait_decl(lambda: ext_decl(T1), enabled_with_alerts, t, "t1 re-enabled")
    wait_reload(t_write)

    def drift_results():
        new = _new_results(K1, _parse_ts(newest))
        return [r for r in new if not r["success"] and _first_error(r).startswith(DRIFT)]

    got = wait_until(drift_results, 30, "failing results with the drift text")
    log(f"  drift result: {_first_error(got[-1])[:160]}")
    wait_until(lambda: sink_alerts(t, T1, "TRIGGERED"), 45, "a triggered alert")
    hold(4 * RESYNC, "make sure no second alert follows")
    check(len(sink_alerts(t, T1, "TRIGGERED")) == 1, "the sink got exactly one triggered alert")
    ctx.remember()


def h4(ctx: Run) -> None:
    t = time.time()
    tup("up", "--no-start", "--force-recreate", S1)
    st = inspect_state(T1)
    check(st["State"]["Status"] == "created", "force-recreate on a running container: created")
    check(st["State"]["StartedAt"].startswith("0001-01-01"), "and never started (parked)")
    t_write, _ = wait_decl(lambda: ext_decl(T1), frozen, t, "t1 frozen again")
    wait_reload(t_write)
    hold(3, "settle after the reload")
    n1, newest1 = count_newest(K1)
    hold(10 * RESYNC, "ten cycles")
    check(count_newest(K1) == (n1, newest1), "the row froze again after the reload")
    check(sink_alerts(t, T1, "RESOLVED") == [], "no resolved alert (Gatus dropped the record)")
    ctx.remember()


def h5(ctx: Run) -> None:
    t = time.time()
    tup("up", "-d", S1)
    t_write, _ = wait_decl(lambda: ext_decl(T1), enabled_with_alerts, t, "t1 re-enabled")
    wait_reload(t_write)
    wait_until(lambda: sink_alerts(t, T1, "TRIGGERED"), 45, "the drift alert")
    check(len(sink_alerts(t, T1, "TRIGGERED")) == 1, "one triggered alert on drift")
    write_targets(t1_off=False)
    t2 = time.time()
    tup("up", "-d", S1)
    st = inspect_state(T1)
    check(st["State"]["Status"] == "running", "unlabeled and running")
    check("autogatus.offline" not in st["Config"]["Labels"], "the recreate removed the label")
    wait_until(lambda: sink_alerts(t2, T1, "RESOLVED"), 45, "the resolved alert")
    hold(3 * RESYNC, "make sure no second resolved alert follows")
    check(len(sink_alerts(t2, T1, "RESOLVED")) == 1, "the sink got exactly one resolved alert")
    check([r for r in _new_results(K1, t2) if r["success"]] != [], "healthy results arrive")
    ctx.remember()


def h6(ctx: Run) -> None:
    # Unlabeled running and live declare the same thing, so no write and no
    # reload here: the drift verdict lands on an endpoint that has alerts.
    write_targets(t1_off=True)
    t = time.time()
    tup("up", "-d", S1)
    check(inspect_state(T1)["Config"]["Labels"].get("autogatus.offline") == "true", "labeled")
    wait_until(lambda: sink_alerts(t, T1, "TRIGGERED"), 45, "the drift alert")
    check(len(sink_alerts(t, T1, "TRIGGERED")) == 1, "one triggered alert on drift")
    t_stop = time.time()
    tup("stop", S1)
    check(inspect_state(T1)["State"]["Status"] == "exited", "stopped: exited")

    def hinted():
        new = _new_results(K1, t_stop)
        return [r for r in new if not r["success"] and HINT in " ".join(r.get("errors") or [])]

    got = wait_until(hinted, 20, "failing results with the re-park hint")
    log(f"  ran result: {_first_error(got[-1])[:200]}")
    n_a, _ = count_newest(K1)
    for _ in range(5):
        d = ext_decl(T1)
        check(enabled_with_alerts(d), "ran is never frozen")
        time.sleep(2 * RESYNC)
    n_b, _ = count_newest(K1)
    check(n_b > n_a, f"the row keeps receiving results ({n_a} -> {n_b})")
    ctx.remember()


def h7(ctx: Run) -> None:
    t = time.time()
    tup("up", "--no-start", "--force-recreate", S1)
    check(inspect_state(T1)["State"]["Status"] == "created", "force-recreate on exited: created")
    t_write, _ = wait_decl(lambda: ext_decl(T1), frozen, t, "t1 frozen")
    wait_reload(t_write)
    hold(3, "settle after the reload")
    n1, newest1 = count_newest(K1)
    hold(10 * RESYNC, "ten cycles")
    check(count_newest(K1) == (n1, newest1), "the row froze")
    now = {r["timestamp"] for r in results(K1) or []}
    missing = ctx.t1_seen - now
    check(not missing, f"every one of the {len(ctx.t1_seen)} results recorded since H1 is kept")


def h8(ctx: Run) -> None:
    t = time.time()
    tup("up", "--no-start", S2)
    st = inspect_state(T2)
    check(st["State"]["Status"] == "created" and not st["State"]["Error"], "t2 parked")
    t_write, _ = wait_decl(lambda: ext_decl(T2), frozen, t, "t2 frozen")
    wait_reload(t_write)
    hold(2, "settle")
    t_start = time.time()
    r = tup("up", "-d", S2, check_rc=False)
    log(f"  up -d exit {r.returncode} (a failed start is expected)")
    st = inspect_state(T2)["State"]
    log(f"  state {st['Status']} exit {st['ExitCode']} error {st['Error'][:90]!r}")
    check(st["Status"] == "created" and st["Error"], "the start failed and left State.Error set")
    check(st["StartedAt"].startswith("0001-01-01"), "StartedAt is still the zero time")
    t_write, _ = wait_decl(lambda: ext_decl(T2), enabled_with_alerts, t_start, "t2 re-enabled")
    wait_reload(t_write)

    def hinted():
        res = results(K2) or []
        return [r for r in res if not r["success"] and HINT in " ".join(r.get("errors") or [])]

    got = wait_until(hinted, 30, "a failing result with the hint")
    log(f"  t2 result: {_first_error(got[-1])[:200]}")
    got = wait_until(lambda: sink_alerts(t_start, T2, "TRIGGERED"), 45, "a triggered alert for t2")
    check(len(got) == 1, "the sink got a triggered alert for t2")


def _exec_calls(cid: str, since: float) -> list[str]:
    return [
        line
        for line in dind_daemon_log(since)
        if f"/containers/{cid}/exec" in line and "POST" in line
    ]


H9_NAMES = (T3, f"{T3}-alive", "probe")


def h9(ctx: Run) -> None:
    # Control first: t3 unlabeled and running, so its exec check runs and the
    # dind daemon's debug log shows the exec calls. That proves the channel the
    # parked assertion below reads from.
    write_targets(t1_off=True, t3_off=False)
    t = time.time()
    tup("up", "-d", S3)
    cid = inspect_state(T3)["Id"]
    wait_until(lambda: _exec_calls(cid, t), 30, "exec calls on the running t3 (control)")
    check(True, "control: the daemon log shows autogatus's exec into a running t3")
    t_write, _ = wait_decl(lambda: ext_decl(f"{T3}-alive"), enabled_with_alerts, t, "check")
    wait_reload(t_write)
    wait_until(lambda: results(K3_CHECK), 30, "check results for the running t3")

    write_targets(t1_off=True, t3_off=True)
    t_park = time.time()
    tup("up", "--no-start", S3)
    st = inspect_state(T3)
    cid2 = st["Id"]
    check(st["State"]["Status"] == "created", "t3 parked")
    t_write, _ = wait_decl(lambda: ext_decl(f"{T3}-alive"), frozen, t_park, "check frozen")
    probe = tier1_decl(T3, "probe")
    check(probe is not None and "alerts" not in probe, "tier-1 endpoint has no alerts")
    check("enabled" not in probe, "tier-1 endpoint is not disabled")
    wait_reload(t_write)
    hold(3, "settle after the reload")
    t_ref = time.time()
    c1 = count_newest(K3_CHECK)
    p1, _ = count_newest(K3_PROBE)
    hold(10 * RESYNC + 5, "ten cycles")
    check(count_newest(K3_CHECK) == c1, "the check row is frozen (count and newest unchanged)")
    check(gatus_push_lines(t_ref, K3_CHECK) == [], "no push reached Gatus for the check")
    check(ag_push_lines(t_write, K3_CHECK) == [], "autogatus logged no push attempt for it")
    check(_exec_calls(cid2, t_park) == [], "autogatus ran no exec in the parked t3")
    p2, _ = count_newest(K3_PROBE)
    probe_new = _new_results(K3_PROBE, t_ref)
    check(p2 > p1 and all(not r["success"] for r in probe_new), "tier-1 keeps failing probes")
    quiet = [a for n in H9_NAMES for a in sink_alerts(t_ref, n)]
    check(quiet == [], "the sink is empty for t3 while it is parked")


def h10(ctx: Run) -> None:
    check(frozen(ext_decl(T1)), "t1 is frozen")
    n1, _ = count_newest(K1)
    t = time.time()
    url = (
        f"http://127.0.0.1:{GATUS_PORT}/api/v1/endpoints/{K1}/external"
        "?success=false&error=stray-push-from-the-harness"
    )
    # The token is read from autogatus's own token file inside the dind, never
    # passed here.
    r = dx(
        "sh",
        "-c",
        f'TOKEN="$(docker exec {AG} cat {TOKEN_FILE})" && wget -qO- --post-data= '
        f'--header "Authorization: Bearer $TOKEN" "{url}"',
        check_rc=False,
    )
    check(r.returncode == 0, "Gatus answered 200 to a push on the frozen key")
    hold(3, "let any alert fire")
    n2, _ = count_newest(K1)
    check(n2 == n1 + 1, f"the count rose by one ({n1} -> {n2})")
    check(sink_alerts(t, T1) == [], "the sink stays empty")


def h11(ctx: Run) -> None:
    check(frozen(ext_decl(T1)), "t1 is parked")
    t = time.time()
    dd("stop", GATUS)
    tup("up", "-d", S1)
    check(inspect_state(T1)["State"]["Status"] == "running", "t1 live while Gatus is down")

    # Wait for t1's own failed push. t2 is still pushing too, so the first
    # failed cycle after Gatus stops may be t2's alone.
    def t1_failed():
        for ts, x in container_logs(AG, t):
            if f"push failed for {K1}:" in x:
                return ts, x
        return None

    t_fail, fail_line = wait_until(t1_failed, 30, "a failed push for t1")
    check("error=drift" in fail_line, "autogatus logged the failed drift push for t1")

    line = wait_until(lambda: failed_summary(t_fail), 15, "the cycle summary counting it")
    log(f"  {line.strip()[:160]}")
    check(True, "the cycle summary counts the failed drift push")
    hold(3 * RESYNC, "a few failing cycles")
    t_up = time.time()
    dd("start", GATUS)
    wait_until(lambda: http("/health") is not None, 60, "Gatus back")

    def drift_after():
        return [r for r in _new_results(K1, t_up) if _first_error(r).startswith(DRIFT)]

    wait_until(drift_after, 30, "drift results after Gatus returns")
    check(True, "autogatus recovered and pushes the drift verdict again")
    wait_until(lambda: sink_alerts(t_up, T1, "TRIGGERED"), 60, "the drift alert after recovery")
    check(True, "the drift alert arrived after recovery")


# --- H12 to H28 -------------------------------------------------------------
#
# Each new target is autogatus-itest-t4 onward, in its own compose file in the
# targets project, with no network unless Gatus or autogatus must reach it.

SINK_HEALTH = "http://autogatus-itest-sink:8080/health"


def names_key(line: str, key: str) -> bool:
    """Whether a Gatus log line names ``key`` as a whole key, not a prefix."""
    return re.search(rf"(?<![\w-]){re.escape(key)}(?![\w-])", line) is not None


def deleted(since: float, key: str) -> bool:
    return any(names_key(x, key) for x in gatus_lines(since, "Deleting endpoints with keys"))


def inserts(since: float, key: str, success: bool) -> list[str]:
    """Gatus's own line for each push it accepted for ``key`` after ``since``."""
    flag = "true" if success else "false"
    return gatus_lines(since, f"external endpoint with key={key} and success={flag}")


def http_text(path: str, port: int = GATUS_PORT) -> str:
    r = dx("wget", "-qO-", f"http://127.0.0.1:{port}{path}", check_rc=False)
    return r.stdout if r.returncode == 0 else ""


def _exited(name: str):
    st = inspect_state(name)["State"]
    return st if st["Status"] == "exited" else None


def _errors(r) -> str:
    return " ".join(r.get("errors") or [])


def _sleeper(**extra) -> dict:
    return {"command": ["sleep", "infinity"], **extra}


def _switch_to_default_push_rule(ctx: Run) -> None:
    """Recreate autogatus with the shipped default push rule: push on change,
    every failing cycle and on a keepalive. The new container reads the token
    the old one persisted in the shared output volume, so the file's token
    stays the same and Gatus refuses no push."""
    tokens = file_tokens()
    check(len(tokens) == 1 and None not in tokens, "every external endpoint carries one token")
    t = time.time()
    compose_up(ctx.tag, push_interval="", services="autogatus")
    env = inspect_state(AG)["Config"]["Env"]
    check("AUTOGATUS_PUSH_INTERVAL=" in env, "autogatus recreated with the default push interval")
    wait_reload(wait_write(t, timeout=60))
    reused = ag_lines(t, f"reusing persisted push token from {TOKEN_FILE}")
    check(reused != [], "the recreated autogatus reused the persisted token")
    check(file_tokens() == tokens, "the file's push token did not change")


def h12(ctx: Run) -> None:
    _switch_to_default_push_rule(ctx)
    f, name, k = "/work/h12.yml", tname("t4"), live_key("t4")
    write_scenario_targets(f, {"t4": _sleeper()})
    t = time.time()
    tc(f, "up", "-d", "t4")
    declared_and_loaded(name, t, "t4 declared", enabled_with_alerts)
    wait_until(lambda: results_after(k, t, success=True), 30, "success results for the running t4")
    t_stop = time.time()
    tc(f, "stop", "-t", "1", "t4")
    st = inspect_state(name)["State"]
    check(st["Status"] == "exited" and not st["StartedAt"].startswith("0001-01-01"), "stopped")
    wait_until(lambda: results_after(k, t_stop, success=False), 30, "failing results for t4")
    wait_until(lambda: sink_alerts(t_stop, name, "TRIGGERED"), 45, "a triggered alert for t4")

    t_r = restart_autogatus()
    hold(3, "settle after the reload")
    check(not deleted(t_r, k), f"Gatus did not delete {k} across the autogatus restart")
    check(k in listed_keys(), f"{k} is still listed")
    check(enabled_with_alerts(ext_decl(name)), "still declared, with its alerts")
    t_after = time.time()
    wait_until(
        lambda: len(results_after(k, t_after, success=False)) >= 3, 30, "failing results to go on"
    )
    hold(4 * RESYNC, "make sure no second alert follows")
    check(len(sink_alerts(t_stop, name, "TRIGGERED")) == 1, "one triggered alert, not a second")
    check(sink_alerts(t_stop, name, "RESOLVED") == [], "no resolved alert")


def h13(ctx: Run) -> None:
    f = "/work/h13.yml"
    jobs = {"t5": "no", "t6": "on-failure"}
    write_scenario_targets(f, {s: {"command": ["true"], "restart": p} for s, p in jobs.items()})
    t = time.time()
    tc(f, "up", "-d", *jobs)
    for svc, policy in jobs.items():
        name = tname(svc)
        st = wait_until(lambda n=name: _exited(n), 30, f"{name} to finish")
        check(st["ExitCode"] == 0 and not st["Error"], f"{name} exited 0")
        got = inspect_state(name)["HostConfig"]["RestartPolicy"]["Name"]
        check(got == policy, f"{name} has restart policy {policy}")
        declared_and_loaded(name, t, f"{svc} declared", enabled_with_alerts)
    for svc, policy in jobs.items():
        name, k = tname(svc), live_key(svc)
        wait_until(lambda k=k: inserts(t, k, True), 30, f"Gatus to accept a success push for {k}")
        check(inserts(t, k, False) == [], f"no failing push for {k}")
        res = results(k) or []
        check(res and all(r["success"] for r in res), f"the API shows only success for {k}")
        done = f"{name} finished (exited 0, restart policy {policy}), shown as completed"
        check(len(ag_lines(t, done)) == 1, f"one completed line for {name}")

    t_r = restart_autogatus()
    hold(3, "settle after the reload")
    for svc, policy in jobs.items():
        name, k = tname(svc), live_key(svc)
        check(enabled_with_alerts(ext_decl(name)), f"{name} still declared normally")
        check(not deleted(t_r, k), f"Gatus did not delete {k}")
        wait_until(lambda k=k: inserts(t_r, k, True), 30, f"a success push for {k} after it")
        check(inserts(t, k, False) == [], f"still no failing push for {k}")
        done = f"{name} finished (exited 0, restart policy {policy}), shown as completed"
        check(len(ag_lines(t_r, done)) == 1, f"the new process logged {name} completed once")
        check(sink_alerts(t, name) == [], f"the sink is empty for {name}")


def h14(ctx: Run) -> None:
    f, name, k = "/work/h14.yml", tname("t7"), live_key("t7")
    spec = {"t7": {"command": ["false"], "restart": "no"}}
    write_scenario_targets(f, spec)
    t = time.time()
    tc(f, "up", "-d", "t7")
    declared_and_loaded(name, t, "t7 declared", enabled_with_alerts)
    wait_until(lambda: results_after(k, t, success=False), 30, "failing results for t7")
    wait_until(lambda: sink_alerts(t, name, "TRIGGERED"), 45, "a triggered alert for t7")

    old_id = inspect_state(name)["Id"]
    spec["t7"]["command"] = ["true"]
    write_scenario_targets(f, spec)
    t_fix = time.time()
    tc(f, "up", "-d", "t7")
    st = wait_until(lambda: _exited(name), 30, "the recreated t7 to finish")
    check(inspect_state(name)["Id"] != old_id and st["ExitCode"] == 0, "recreated, exited 0")
    wait_until(lambda: results_after(k, t_fix, success=True), 45, "success results for t7")
    wait_until(lambda: sink_alerts(t_fix, name, "RESOLVED"), 45, "the resolved alert")
    hold(3 * RESYNC, "make sure no second alert follows")
    check(len(sink_alerts(t, name, "TRIGGERED")) == 1, "exactly one triggered alert")
    check(len(sink_alerts(t_fix, name, "RESOLVED")) == 1, "exactly one resolved alert")
    check(enabled_with_alerts(ext_decl(name)), "the completed t7 keeps its alerts")


def h15(ctx: Run) -> None:
    f, name, k = "/work/h15.yml", tname("t8"), live_key("t8")
    trap = "trap 'exit 0' TERM; while true; do sleep 1; done"
    write_scenario_targets(f, {"t8": {"command": ["sh", "-c", trap]}})
    t = time.time()
    tc(f, "up", "-d", "t8")
    declared_and_loaded(name, t, "t8 declared", enabled_with_alerts)
    wait_until(lambda: results_after(k, t, success=True), 30, "success results for t8")
    t_stop = time.time()
    tc(f, "stop", "t8")
    full = inspect_state(name)
    st = full["State"]
    check(st["Status"] == "exited" and st["ExitCode"] == 0, "docker inspect shows exited 0")
    check(full["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped", "unless-stopped")

    def exited0():
        return [r for r in results_after(k, t_stop, success=False) if "exited (0)" in _errors(r)]

    got = wait_until(exited0, 30, "failing results with exited (0)")
    log(f"  t8 result: {_first_error(got[-1])[:160]}")
    wait_until(lambda: sink_alerts(t_stop, name, "TRIGGERED"), 45, "a triggered alert for t8")
    hold(3 * RESYNC, "make sure no second alert follows")
    check(len(sink_alerts(t_stop, name, "TRIGGERED")) == 1, "exactly one triggered alert")
    check(ag_lines(t, f"{name} finished (") == [], "t8 is never shown as completed")


def h16(ctx: Run) -> None:
    f, name, k = "/work/h16.yml", tname("t9"), live_key("t9")
    spec = {"t9": _sleeper()}
    write_scenario_targets(f, spec)
    t = time.time()
    tc(f, "up", "-d", "t9")
    declared_and_loaded(name, t, "t9 declared", enabled_with_alerts)
    wait_until(lambda: results_after(k, t, success=True), 30, "success results for t9")

    old_id = inspect_state(name)["Id"]
    spec["t9"]["command"] = ["/nonexistent"]
    write_scenario_targets(f, spec)
    t_bad = time.time()
    r = tc(f, "up", "-d", "t9", check_rc=False)
    log(f"  up -d exit {r.returncode} (a failed start is expected)")
    full = inspect_state(name)
    st = full["State"]
    log(f"  state {st['Status']} exit {st['ExitCode']} error {st['Error'][:90]!r}")
    check(full["Id"] != old_id and full["Name"] == f"/{name}", "recreated under the real name")
    check(st["Status"] == "created" and st["Error"], "created, with State.Error set")
    check(st["StartedAt"].startswith("0001-01-01"), "and a zero StartedAt")

    def created_failing():
        return [r for r in results_after(k, t_bad, success=False) if "created" in _errors(r)]

    got = wait_until(created_failing, 45, "failing results naming created")
    log(f"  t9 result: {_first_error(got[-1])[:160]}")
    check(k in listed_keys(), f"{k} stays listed")
    check(enabled_with_alerts(ext_decl(name)), "still declared normally")
    wait_until(lambda: sink_alerts(t_bad, name, "TRIGGERED"), 45, "a triggered alert for t9")
    hold(3 * RESYNC, "make sure no second alert follows")
    check(len(sink_alerts(t, name, "TRIGGERED")) == 1, "exactly one triggered alert")


def h17(ctx: Run) -> None:
    f, name, k = "/work/h17.yml", tname("t10"), live_key("t10")
    wait_for_go = "while [ ! -f /tmp/go ]; do sleep 1; done"
    write_scenario_targets(f, {"t10": {"command": ["sh", "-c", wait_for_go], "restart": "no"}})
    t = time.time()
    tc(f, "up", "-d", "t10")
    declared_and_loaded(name, t, "t10 declared", enabled_with_alerts)
    wait_until(lambda: inserts(t, k, True), 30, "a success push for the running t10")

    t_down = time.time()
    dd("stop", GATUS)
    dd("exec", name, "touch", "/tmp/go")
    st = wait_until(lambda: _exited(name), 30, "t10 to finish while Gatus is down")
    check(st["ExitCode"] == 0, "the one-shot completed, exit 0")

    def push_failed():
        pats = (f"push failed for {k}:", f"push {k} -> HTTP")
        for ts, line in container_logs(AG, t_down):
            if any(p in line for p in pats):
                return ts, line
        return None

    t_fail, line = wait_until(push_failed, 30, "a failed push for t10")
    log(f"  {line.strip()[:160]}")
    summary = wait_until(lambda: failed_summary(t_fail), 15, "a cycle summary with a failed count")
    log(f"  {summary.strip()[:160]}")
    check(True, "autogatus logged the failed push and counted it failed")

    t_up = time.time()
    dd("start", GATUS)
    wait_until(lambda: http("/health") is not None, 60, "Gatus back")
    wait_until(lambda: inserts(t_up, k, True), 45, "success pushes for t10 to resume")
    wait_until(lambda: results_after(k, t_up, success=True), 30, "success results in the API")


def h18(ctx: Run) -> None:
    f = "/work/h18.yml"
    server, client = tname("t11"), tname("t12")
    url = f"http://{server}:8080/"
    web = {"gatus.enable": "true", "gatus.web.url": url, "gatus.web.interval": "5s"}
    write_scenario_targets(
        f,
        {
            "t11": {
                "image": "python:3.12-slim",
                "command": ["python", "-m", "http.server", "8080"],
                "net": True,
            },
            "t12": _sleeper(labels={**web, "gatus.web.alerts": "none"}),
        },
    )
    t = time.time()
    tc(f, "up", "-d", "t11", "t12")
    t_write, d = wait_decl(lambda: tier1_decl(client, "web"), lambda d: True, t, "t12's endpoint")
    check(d["url"] == url, "the file holds the label's url")
    check(d.get("conditions") == ["[STATUS] == 200"], "with the http default condition")
    wait_reload(t_write)
    k = key_of(client, "web")
    wait_until(lambda: k in listed_keys(), 30, f"Gatus to list {k}")
    got = wait_until(lambda: [r for r in results(k) or [] if r["success"]], 45, "probe results")
    check(got[-1].get("status") == 200, "Gatus probed the sibling's port and got 200")


def h19(ctx: Run) -> None:
    f, name, k = "/work/h19.yml", tname("t13"), live_key("t13")
    write_scenario_targets(f, {"t13": _sleeper()})
    t = time.time()
    tc(f, "up", "-d", "t13")
    declared_and_loaded(name, t, "t13 declared", enabled_with_alerts)
    wait_until(lambda: results(k), 30, f"results for {k}")
    t_rm = time.time()
    tc(f, "rm", "-sf", "t13")
    wait_until(lambda: ext_decl(name) is None, 30, "t13 gone from the file")
    wait_reload(last_write(t_rm))
    hold(3, "settle after the reload")
    check(deleted(t_rm, k), f"Gatus logged the deletion of {k}")
    check(k not in listed_keys(), f"{k} is no longer listed")


def h20(ctx: Run) -> None:
    k = live_key("t11")  # the running http server from H18
    check(inspect_state(tname("t11"))["State"]["Status"] == "running", "t11 is running")
    tokens = file_tokens()
    check(len(tokens) == 1 and None not in tokens, "every external endpoint carries one token")
    t_r = time.time()
    dd("restart", AG)
    t_write = wait_write(t_r, timeout=60)
    check(
        ag_lines(t_r, f"reusing persisted push token from {TOKEN_FILE}") != [],
        "the restarted autogatus reused the persisted token",
    )
    check(ag_lines(t_r, "generated and persisted a new push token") == [], "made no new token")
    check(file_tokens() == tokens, "the file it wrote carries the same token")
    wait_until(lambda: inserts(t_r, k, True), 30, f"Gatus to accept a push for {k}")
    wait_reload(t_write)
    hold(2 * RESYNC, "a few more cycles")
    check(ag_lines(t_r, "-> HTTP 401") == [], "autogatus logged no 401 after the restart")


def h21(ctx: Run) -> None:
    f, name, k = "/work/h21.yml", tname("t14"), live_key("t14")
    write_scenario_targets(f, {"t14": _sleeper(restart="no")})
    t = time.time()
    tc(f, "up", "-d", "t14")
    declared_and_loaded(name, t, "t14 declared", enabled_with_alerts)
    wait_until(lambda: results_after(k, t, success=True), 30, "success results for t14")
    t_kill = time.time()
    dd("kill", name)
    st = wait_until(lambda: _exited(name), 30, "t14 to die")
    check(st["ExitCode"] == 137, "killed: exited (137)")
    wait_until(lambda: results_after(k, t_kill, success=False), 30, "failing results")
    wait_until(lambda: sink_alerts(t_kill, name, "TRIGGERED"), 45, "a triggered alert for t14")
    t_start = time.time()
    dd("start", name)
    wait_until(lambda: results_after(k, t_start, success=True), 30, "success after the start")
    wait_until(lambda: sink_alerts(t_start, name, "RESOLVED"), 45, "a resolved alert for t14")
    hold(3 * RESYNC, "make sure no second alert follows")
    check(len(sink_alerts(t_kill, name, "TRIGGERED")) == 1, "exactly one triggered alert")
    check(len(sink_alerts(t_start, name, "RESOLVED")) == 1, "exactly one resolved alert")


def h22(ctx: Run) -> None:
    # Each run lasts 4 s, two cycles at most, and the latch holds three, so
    # once the first run has exited no success can be pushed and the alert
    # stays triggered. A cycle that sees the same restart count running gets
    # the latch's forced failure.
    f, name, k = "/work/h22.yml", tname("t15"), live_key("t15")
    write_scenario_targets(
        f, {"t15": {"command": ["sh", "-c", "sleep 4; exit 1"], "restart": "always"}}
    )
    t = time.time()
    tc(f, "up", "-d", "t15")
    declared_and_loaded(name, t, "t15 declared", enabled_with_alerts)
    wait_until(lambda: inspect_state(name)["RestartCount"] >= 1, 60, "Docker to restart t15")

    def latched():
        return [r for r in results_after(k, t, success=False) if "(latched)" in _errors(r)]

    got = wait_until(latched, 120, "a failing result forced by the latch")
    log(f"  t15 result: {_first_error(got[-1])[:160]}")
    wait_until(lambda: sink_alerts(t, name, "TRIGGERED"), 45, "a triggered alert for t15")
    hold(6 * RESYNC, "a few more restarts")
    fails = results_after(k, t, success=False)
    first_fail = min(_parse_ts(r["timestamp"]) for r in fails)
    check(results_after(k, first_fail, success=True) == [], "no success once it began failing")
    check(len(sink_alerts(t, name, "TRIGGERED")) == 1, "exactly one triggered alert")
    check(sink_alerts(t, name, "RESOLVED") == [], "and no resolved alert")
    tc(f, "rm", "-sf", "t15")  # stop the restart loop for the scenarios after this one


def h23(ctx: Run) -> None:
    f, name, k = "/work/h23.yml", tname("t16"), live_key("t16")
    labels = {"autogatus.alerts": "custom,ntfy"}
    write_scenario_targets(f, {"t16": {"command": ["false"], "restart": "no", "labels": labels}})
    t = time.time()
    tc(f, "up", "-d", "t16")
    d = declared_and_loaded(name, t, "t16 declared", enabled_with_alerts)
    check([a.get("type") for a in d["alerts"]] == ["custom"], "only the custom alert is declared")
    warn = f"alerts: dropping unconfigured provider(s) ntfy for {k}"
    check(len(ag_lines(t, warn)) == 1, "autogatus warned that ntfy is not configured in Gatus")
    wait_until(lambda: sink_alerts(t, name, "TRIGGERED"), 45, "the custom alert to fire")
    hold(4 * RESYNC, "a few more cycles")
    check(len(ag_lines(t, warn)) == 1, "the ntfy warning came once")


def h24(ctx: Run) -> None:
    f, name, server = "/work/h24.yml", tname("t17"), tname("t11")
    labels = {
        "autogatus.check.up.tcp": f"{server}:8080",
        "autogatus.check.down.tcp": f"{server}:9",
        "autogatus.check.down.timeout": "2s",
    }
    write_scenario_targets(f, {"t17": _sleeper(labels=labels)})
    up, down = f"{name}-up", f"{name}-down"
    k_up, k_down = key_of(name, up), key_of(name, down)
    t = time.time()
    tc(f, "up", "-d", "t17")
    t_write, _ = wait_decl(lambda: ext_decl(down), enabled_with_alerts, t, "both checks declared")
    check(enabled_with_alerts(ext_decl(up)), "the up check is declared with alerts")
    wait_reload(t_write)
    check(inspect_state(server)["State"]["Status"] == "running", "the sibling is listening")
    wait_until(lambda: results_after(k_up, t, success=True), 30, "success results for the up check")

    def refused():
        return [r for r in results_after(k_down, t, success=False) if f"{server}:9" in _errors(r)]

    got = wait_until(refused, 30, "failing results for the closed port")
    log(f"  down result: {_first_error(got[-1])[:160]}")
    wait_until(lambda: sink_alerts(t, down, "TRIGGERED"), 45, "the down check pages")
    check(all(r["success"] for r in results(k_up) or []), "the up check never failed")
    check(sink_alerts(t, up) == [], "the up check paged nobody")


def h25(ctx: Run) -> None:
    started = inspect_state(GATUS)["State"]["StartedAt"]
    f, bad, healthy = "/work/h25.yml", tname("t18"), tname("t19")
    target = "autogatus-itest-sink:8080"
    labels = {
        "gatus.enable": "true",
        # A valid endpoint beside the bad ones, so the labels were read.
        "gatus.ok.url": SINK_HEALTH,
        "gatus.ok.interval": "5s",
        "gatus.ok.alerts": "none",
        "gatus.ok.intervl": "5s",  # a typo, an unconsumed key
        "gatus.bi.url": SINK_HEALTH,  # g_badinterval.sh
        "gatus.bi.interval": "5 minutes",
        "gatus.ns.url": "myapp:3000/health",  # g_noscheme.sh
        "gatus.bc.url": SINK_HEALTH,  # g_badcond.sh
        "gatus.bc.conditions.0": "[STATUS] = 200",
        "gatus.big.url": SINK_HEALTH,  # past what a Go duration holds
        "gatus.big.interval": "30000000000s",
        "gatus.nu.interval": "5s",  # no url at all
        "gatus.ao.url": SINK_HEALTH,  # g_alertopt.sh: the option goes, the endpoint stays
        "gatus.ao.interval": "5s",
        "gatus.ao.alerts.0.type": "custom",
        "gatus.ao.alerts.0.minimum-reminder-interval": "10 minutes",
    }
    # Durations autogatus parses itself (r1_r2.py R1, g_bigheartbeat.sh): each
    # falls back to its default with a warning.
    bad_durations = {"p1": "inf", "p2": "nan", "p3": "1e400", "p4": "1e10"}
    for cid, value in bad_durations.items():
        labels[f"autogatus.check.{cid}.tcp"] = target
        labels[f"autogatus.check.{cid}.interval"] = value
    labels["autogatus.check.p5.exec"] = "true"
    labels["autogatus.check.p5.timeout"] = "inf"
    write_scenario_targets(f, {"t18": _sleeper(labels=labels), "t19": _sleeper()})
    t = time.time()
    tc(f, "up", "-d", "t18", "t19")
    t_write, _ = wait_decl(lambda: tier1_decl(bad, "ok"), lambda d: True, t, "t18's valid endpoint")
    wait_reload(t_write)
    for eid in ("bi", "ns", "bc", "big", "nu"):
        check(tier1_decl(bad, eid) is None, f"the invalid {bad}/{eid} is not in the file")
    ao = tier1_decl(bad, "ao")
    check(ao is not None, "the endpoint with a bad alert option is written")
    check(
        [sorted(a) for a in ao.get("alerts") or []] == [["description", "type"]],
        "without the bad option",
    )
    for cid in (*bad_durations, "p5"):
        d = ext_decl(f"{bad}-{cid}")
        check(d is not None, f"check {cid} is declared")
        # The default run interval is the 2 s resync, so the heartbeat is the 30 s floor.
        check(d["heartbeat"] == {"interval": "30s"}, f"check {cid} runs on the default interval")

    wait_until(lambda: results(live_key("t19")), 30, "results for the healthy t19")
    n0, _ = count_newest(live_key("t19"))
    hold(3 * 30 + 5, "three Gatus config checks")
    no_gatus_panic(t, started)
    check(inspect_state(healthy)["State"]["Status"] == "running", "t19 is still running")
    n1, _ = count_newest(live_key("t19"))
    check(n1 >= n0 + 3, f"the healthy t19 keeps getting results ({n0} -> {n1})")
    for eid in ("ok", "ao"):
        check(results(key_of(bad, eid)), f"Gatus probes {bad}/{eid}")

    once = [
        f"skipped {bad}/bi on {bad}: interval '5 minutes'",
        f"skipped {bad}/ns on {bad}: no condition",
        f"skipped {bad}/bc on {bad}: condition '[STATUS] = 200'",
        f"skipped {bad}/big on {bad}: interval '30000000000s'",
        f"skipped {bad}/nu on {bad}: no gatus.nu.url",
        f"unconsumed label gatus.ok.intervl on {bad} (endpoint {bad}/ok)",
        *(
            f"invalid duration '{v}' for autogatus.check.{c}.interval on {bad}"
            for c, v in bad_durations.items()
        ),
        f"invalid duration 'inf' for autogatus.check.p5.timeout on {bad}",
    ]
    for needle in once:
        n = len(ag_lines(t, needle))
        check(n == 1, f"one warning: {needle} ({n})")
    # The dropped alert option is warned each time the labels are parsed (the
    # alert parser keeps no record), so this asks for one at least.
    option = f"alerts: {bad}/ao: alert 0 minimum-reminder-interval='10 minutes'"
    check(ag_lines(t, option) != [], "a warning names the dropped alert option")


def h26(ctx: Run) -> None:
    env = inspect_state(GATUS)["Config"]["Env"]
    check(f"SECRETX={GATUS_SECRET}" in env, "control: Gatus runs with SECRETX set")
    f, name = "/work/h26.yml", tname("t20")
    leak, cost, price = "leak-${SECRETX}-end", "costs-$5-a-month", "[BODY].price == $5"
    labels = {"gatus.enable": "true"}
    for eid, extra in (
        ("leak", {"name": leak}),
        ("cost", {"name": cost}),
        ("price", {"conditions.0": price}),  # g_dollarcond.sh
    ):
        fields = {"url": SINK_HEALTH, "interval": "5s", "alerts": "none", **extra}
        labels.update({f"gatus.{eid}.{k}": v for k, v in fields.items()})
    write_scenario_targets(f, {"t20": _sleeper(labels=labels)})
    t = time.time()
    tc(f, "up", "-d", "t20")
    got = labels_of(name)
    check(
        (got.get("gatus.leak.name"), got.get("gatus.cost.name")) == (leak, cost)
        and got.get("gatus.price.conditions.0") == price,
        "the container carries the labels as written",
    )
    t_write, _ = wait_decl(lambda: tier1_decl(name, "price"), lambda d: True, t, "t20's endpoints")
    raw = raw_generated()
    check(
        "leak-$${SECRETX}-end" in raw and "costs-$$5-a-month" in raw and "== $$5" in raw,
        "the generated file doubles every $",
    )
    wait_reload(t_write)

    def statuses():
        sts = http("/api/v1/endpoints/statuses?page=1&pageSize=20") or []
        mine = {s.get("name"): s for s in sts if s.get("group") == name}
        return mine if {leak, cost, "price"} <= set(mine) and mine["price"].get("results") else None

    mine = wait_until(statuses, 45, "Gatus to list t20's endpoints with results")
    check(True, f"Gatus lists {leak!r} and {cost!r} verbatim")
    cond = [
        c.get("condition", "")
        for r in mine["price"]["results"]
        for c in r.get("conditionResults") or []
    ]
    check(any("$5" in c for c in cond), f"Gatus evaluates the condition with $5 in it ({cond[:1]})")
    texts = (
        http_text("/api/v1/endpoints/statuses?page=1&pageSize=20"),
        http_text(f"/api/v1/endpoints/{key_of(name, 'price')}/statuses"),
    )
    check(all(texts), "both API answers were read")
    check(not any(GATUS_SECRET in x for x in texts), "Gatus's secret is in no API answer")


def h27(ctx: Run) -> None:
    started = inspect_state(GATUS)["State"]["StartedAt"]
    f = "/work/h27.yml"
    a, b, c, d = (tname(s) for s in ("t21", "t22", "t23", "t24"))

    def ep(eid: str, **extra) -> dict:
        fields = {"url": SINK_HEALTH, "interval": "5s", "alerts": "none", **extra}
        return {f"gatus.{eid}.{k}": v for k, v in fields.items()}

    shared = {"gatus.enable": "true", **ep("api", group="itest-shared")}
    write_scenario_targets(
        f,
        {
            # Across tiers: a tier-1 id equal to the container's own name.
            "t21": _sleeper(labels={"gatus.enable": "true", **ep(a)}),
            # Two containers sharing an id and a group.
            "t22": _sleeper(labels=shared),
            "t23": _sleeper(labels=shared),
            # Case only (g_casecollide.sh).
            "t24": _sleeper(labels={"gatus.enable": "true", **ep("Api"), **ep("api")}),
        },
    )
    t = time.time()
    tc(f, "up", "-d", "t21", "t22", "t23", "t24")
    t_write, _ = wait_decl(lambda: tier1_decl(d, "Api"), lambda x: True, t, "t24's endpoint")
    wait_reload(t_write)
    hold(4 * RESYNC, "a few cycles")

    keys = file_keys()
    dupes = sorted({x for x in keys if keys.count(x) > 1})
    check(dupes == [], f"no key twice in the generated file ({dupes})")
    across, shared_key, case = key_of(a, a), key_of("itest-shared", "api"), key_of(d, "api")
    for k in (across, shared_key, case):
        check(keys.count(k) == 1, f"{k} is in the file once")
    check(tier1_decl(a, a) is not None and ext_decl(a) is None, "the tier-1 endpoint keeps it")
    check(tier1_decl(d, "Api") is not None and tier1_decl(d, "api") is None, "Api keeps it")
    warns = [
        f"skipped {a}/{a} on {a}: Gatus key {across} is already used by {a}/{a} on {a}",
        f"skipped itest-shared/api on {c}: Gatus key {shared_key} is already used by "
        f"itest-shared/api on {b}",
        f"skipped {d}/api on {d}: Gatus key {case} is already used by {d}/Api on {d}",
    ]
    for needle in warns:
        n = len(ag_lines(t, needle))
        check(n == 1, f"one warning: {needle} ({n})")
    check(ag_lines(t, "overwrites") == [], "no line says one overwrites the other")
    for k in (across, shared_key, case):
        wait_until(lambda k=k: results(k), 30, f"probe results for {k}")
    no_gatus_panic(t, started)


def h28(ctx: Run) -> None:
    f, name = "/work/h28.yml", tname("t25")
    window = 20  # below the 30 s heartbeat, so no heartbeat warning
    write_scenario_targets(f, {"t25": _sleeper(labels={"autogatus.snooze": f"{window}s"})})
    t = time.time()
    tc(f, "up", "-d", "t25")
    declared_and_loaded(name, t, "t25 declared", enabled_with_alerts)
    hold(window + 5, "past t25's first snooze window")
    quiesce()
    before = ext_decl(name)
    check(enabled_with_alerts(before), "t25 is declared with its alerts")

    t_ref = time.time()
    started0 = inspect_state(name)["State"]["StartedAt"]
    dd("restart", "-t", "1", name)
    st = inspect_state(name)["State"]
    check(st["Status"] == "running" and st["StartedAt"] != started0, "restarted into a new window")
    hold(3 * RESYNC, "snoozed cycles")
    check(ext_decl(name) == before, "while snoozed the declaration is the same, alerts included")

    rm1 = "autogatus-itest-rm1"
    dd("run", "--rm", "--name", rm1, "--network", "none", "alpine:3.22", "sleep", "8")
    check(dd("inspect", rm1, check_rc=False).returncode != 0, "the --rm target ran and is gone")
    hold(window + 35, "past the snooze window and a Gatus config check")
    check(writes_since(t_ref) == [], "autogatus wrote nothing")
    check(reloads_since(t_ref) == [], "Gatus logged no Configuration file has been modified line")
    skip = f"{rm1} skipped (auto-remove), label autogatus.enable=true to monitor it"
    check(len(ag_lines(t_ref, skip)) == 1, "autogatus saw the --rm target and skipped it, once")

    # Control: the same --rm target opted back in is declared, so the write and
    # the reload this scenario counts do show up when a --rm container changes
    # the file.
    rm2 = "autogatus-itest-rm2"
    t_c = time.time()
    dd(
        "run",
        "-d",
        "--rm",
        "--name",
        rm2,
        "--network",
        "none",
        "--label",
        "autogatus.enable=true",
        "alpine:3.22",
        "sleep",
        "8",
    )
    t_write, _ = wait_decl(lambda: ext_decl(rm2), lambda x: True, t_c, "the opted-in --rm target")
    wait_reload(t_write)
    check(writes_since(t_c) and reloads_since(t_c), "control: its write and the reload show up")
    check(ag_lines(t_c, f"{rm2} skipped") == [], "control: the opted-in one was not skipped")


SCENARIOS = [
    ("H1", "park and freeze", h1),
    ("H2", "autogatus restart while parked", h2),
    ("H3", "parked to live", h3),
    ("H4", "live to parked on a running container", h4),
    ("H5", "drift resolved by unlabeling", h5),
    ("H6", "live to ran", h6),
    ("H7", "ran to parked", h7),
    ("H8", "parked to ran by a failed start", h8),
    ("H9", "checks and tier-1 while parked", h9),
    ("H10", "stray push", h10),
    ("H11", "failure path, Gatus down while parked to live", h11),
    ("H12", "stopped service survives an autogatus restart", h12),
    ("H13", "one-shots done, across an autogatus restart", h13),
    ("H14", "one-shot fails, then completes", h14),
    ("H15", "unless-stopped exit 0 pages", h15),
    ("H16", "recreate whose start fails", h16),
    ("H17", "failure path, Gatus down while a one-shot completes", h17),
    ("H18", "tier-1 endpoint to a sibling's port", h18),
    ("H19", "removal", h19),
    ("H20", "token reused across an autogatus restart", h20),
    ("H21", "crash pages, start resolves", h21),
    ("H22", "failure latch on a restart loop", h22),
    ("H23", "alert allowlist", h23),
    ("H24", "tcp checks up and down", h24),
    ("H25", "bad label values", h25),
    ("H26", "dollar signs in labels", h26),
    ("H27", "key collisions", h27),
    ("H28", "no rewrite for snooze or --rm", h28),
]


def write_last_run(sha: str, results_by_id: dict, versions: dict) -> None:
    lines = [
        "# Live integration harness attestation (tagwright Testing Standard, task #548).",
        "#",
        "# autogatus's harness is operator-run (CI is GitHub-hosted, with no Docker",
        "# socket), so every scenario below is in the operator-run bucket and is only",
        "# valid for the sha it was produced at. Written by test/integration/harness.py",
        "# at the end of a run, against git archive of that sha.",
        "",
        f"sha: {sha}",
        f"date: {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d')}",
        "harness: test/integration/harness.py",
        f"dind: {versions.get('dind', '?')}",
        f"gatus: {GATUS_IMAGE}",
        "",
        "operator_run:",
    ]
    for sid, name, _ in SCENARIOS:
        lines.append(f"  {sid}: {results_by_id.get(sid, 'not run')}  # {name}")
    (HERE / "LAST-RUN").write_text("\n".join(lines) + "\n")
    log(f"wrote {HERE / 'LAST-RUN'}")


def main() -> int:
    global _LOG
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--log", default=None, help="log file (default: a temp file)")
    ap.add_argument("--no-last-run", action="store_true", help="do not write LAST-RUN")
    ap.add_argument("--allow-dirty", action="store_true", help="run with uncommitted changes")
    ap.add_argument("--keep", action="store_true", help="leave the dind up (debugging only)")
    args = ap.parse_args()

    log_path = args.log or f"/tmp/autogatus-itest-{int(time.time())}.log"
    _LOG = open(log_path, "w")
    log(f"log: {log_path}")

    sha = run(["git", "-C", str(REPO), "rev-parse", "HEAD"]).stdout.strip()
    dirty = run(["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"]).stdout
    log(f"sha under test: {sha}")
    if dirty.strip() and not args.allow_dirty:
        log("tracked files have uncommitted changes, refusing (the image builds from HEAD)")
        return 2

    outcome: dict[str, str] = {}
    versions: dict[str, str] = {}
    failed = False
    try:
        setup(sha)
        versions["dind"] = (
            f"{DIND_IMAGE} engine "
            + dd("version", "--format", "{{.Server.Version}}").stdout.strip()
            + " compose "
            + dd("compose", "version", "--short").stdout.strip()
        )
        ctx = Run(tag=sha[:12])
        for sid, name, fn in SCENARIOS:
            log(f"=== {sid} {name}")
            started = time.time()
            try:
                fn(ctx)
                outcome[sid] = "pass"
                log(f"=== {sid} pass ({time.time() - started:.0f}s)")
            except Exception as e:
                outcome[sid] = "FAIL"
                failed = True
                log(f"=== {sid} FAIL: {e}")
                log(traceback.format_exc())
                break
    except Exception as e:
        failed = True
        log(f"setup or harness error: {e}")
        log(traceback.format_exc())
    finally:
        if failed:
            try:
                ps = dd("ps", "-a", "--format", "{{.Names}} {{.Status}}", check_rc=False)
                log(f"--- containers in the dind\n{ps.stdout}")
                gen = dd("exec", AG, "cat", "/output/autogatus.yaml", check_rc=False)
                log(f"--- generated file\n{gen.stdout}")
                for name in (AG, GATUS):
                    tail = dd("logs", "--tail", "80", name, check_rc=False)
                    log(f"--- last lines of {name}\n{tail.stdout}{tail.stderr}")
            except Exception as e:
                log(f"could not collect failure state: {e}")
        log_memory_peak()
        if args.keep:
            log(f"--keep: leaving {DIND} up, remove it with docker rm -f -v {DIND}")
        else:
            cleanup()
        if not args.no_last_run:
            write_last_run(sha, outcome, versions)
        log(f"result: {'FAIL' if failed else 'pass'} {outcome}")
        _LOG.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
