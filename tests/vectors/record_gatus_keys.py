#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Record the key a real Gatus v5.36.0 gives each (group, name) pair, and what
it answers when autogatus's own pusher pushes to that pair (C9, B5-P10).

Run by hand from the repo root, never from pytest (it needs Docker):

    python3 tests/vectors/record_gatus_keys.py [--pusher-image autogatus:latest]

It writes ``gatus_keys_v5.36.0.json`` beside itself, which
``tests/test_gatuskey.py`` reads without needing Gatus. Each vector holds:

- ``group`` and ``name``, the pair declared as one external endpoint;
- ``gatus_key``, the key Gatus lists for it in ``/api/v1/endpoints/statuses``;
- ``request_target``, the exact request target autogatus's pusher put on the
  wire for that pair (``GatusPusher.push`` to ``gatuskey.gatus_key``, captured at
  ``http.client``'s ``putrequest``), and ``push_url``, the base plus that target;
- ``status``, the HTTP status Gatus answered to that push.

How it runs. One throwaway Gatus holds every pair as an external endpoint with
a 10 s heartbeat, so even a pair no push reaches is listed once the heartbeat
fires. Each pair gets its own group (or, for the group vectors, its own name),
so no two keys collide. The config is rendered by autogatus's own
``render_stable``. A second throwaway runs this same script with ``--push`` from
the pusher image (the shipped autogatus image by default, whose requests and
urllib3 are the ones autogatus pushes with), with this tree mounted read-only
first on ``PYTHONPATH`` so the pusher and key function are the tree's.

Safety, as the b5 build document's notes require: both containers carry
``--label autogatus.enable=false``, run on an ``--internal`` network created for
this run and removed after it, publish no port and mount no Docker socket. The
Gatus config goes in through ``docker cp`` from a tar stream on stdin. The only
bind mount is this repo, read-only. Nothing touches a running Gatus.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO))

IMAGE = "ghcr.io/twin/gatus:v5.36.0"
DEFAULT_PUSHER_IMAGE = "autogatus:latest"
GATUS_ALIAS = "gatus"
GATUS_BASE = f"http://{GATUS_ALIAS}:8080"
TOKEN = "tok"
LISTEN_TIMEOUT = 30.0
LIST_TIMEOUT = 90.0
OUT = HERE / "gatus_keys_v5.36.0.json"

BASE = """storage:
  type: memory
"""

# --- the corpus ---------------------------------------------------------------

# The names C9 requires, then one name per printable ASCII character that can
# reach a key (every one but '"' and '\\', which Gatus refuses in a name and
# autogatus skips under C7), then case, whitespace and Unicode cases.
REQUIRED_NAMES = [
    "web",
    "MyApp",
    "a..b",
    "a._b",
    "redis:6379",
    "db (primary)",
    "café",
    "İstanbul",
    "x/y",
    "a&b",
    "a+b",
    "a#b",
    "a,b",
    " lead",
    "trail ",
    "a\tb",
    "100%",
    "a?b",
    "a;b",
    "a=b",
]

PUNCT = [chr(c) for c in range(0x21, 0x7F) if not chr(c).isalnum() and chr(c) not in '"\\']

EXTRA_NAMES = [
    "abcdefghijklmnopqrstuvwxyz",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "0123456789",
    "a-b",
    "a--b",
    "-lead-",
    "a  b",
    "a__b",
    "  both  ",
    "\tlead tab",
    "a\nb",
    "a%41b",
    "a%2Fb",
    "costs-$5",
    "leak-${SECRETX}",
    "ΟΔΟΣ",
    "Σ",
    "straße",
    "ǅungla",
    "\xa0nbsp\xa0",
    "\u0085nel\u0085",
    "\u3000ideo\u3000",
    "\u2003em\u2003",
    "\x1csep\x1f",
    "zero\u200bwidth",
    "\ufeffbom",
    "日本",
    "emoji-\U0001f600",
]

# Group-side cases, each with its own name, so the same sanitize is proven on
# the group half of the key.
GROUPS = [
    "My Stack",
    "a.b",
    "x/y",
    " pad ",
    "İ",
    "a:b",
    "a_b",
]


def corpus() -> list[dict]:
    pairs = []
    names = REQUIRED_NAMES + [f"a{c}b" for c in PUNCT] + EXTRA_NAMES
    seen = set()
    for i, name in enumerate(names):
        if name in seen:
            continue
        seen.add(name)
        pairs.append({"group": f"k{i:03d}", "name": name})
    for i, group in enumerate(GROUPS):
        pairs.append({"group": group, "name": f"g{i:03d}"})
    return pairs


def config(pairs: list[dict]) -> str:
    from autogatus.render import render_stable

    base = {
        "name": "base",
        "group": "base",
        "url": "http://127.0.0.1:1/",
        "interval": "5m",
        "conditions": ["[STATUS] == 200"],
    }
    external = [
        {"name": p["name"], "group": p["group"], "token": TOKEN, "heartbeat": {"interval": "10s"}}
        for p in pairs
    ]
    return BASE + render_stable([base], external)


# --- the --push leg, run inside the pusher container -------------------------


def push_leg(base: str) -> int:
    """Push every pair from stdin with the tree's own GatusPusher, recording the
    request target it put on the wire and Gatus's status, then list Gatus's
    keys. Prints one JSON document to stdout."""
    import http.client
    import urllib.request

    import requests
    import urllib3

    from autogatus.gatuskey import gatus_key
    from autogatus.push import GatusPusher

    pairs = json.load(sys.stdin)
    targets: list[str] = []
    real_putrequest = http.client.HTTPConnection.putrequest

    def recording_putrequest(self, method, url, *args, **kwargs):
        targets.append(url)
        return real_putrequest(self, method, url, *args, **kwargs)

    http.client.HTTPConnection.putrequest = recording_putrequest
    results = []
    for pair in pairs:
        key = gatus_key(pair["group"], pair["name"])
        pusher = GatusPusher(base, TOKEN, timeout=10)
        statuses: list[int] = []
        real_post = pusher._session.post

        def post(*args, _real=real_post, _seen=statuses, **kwargs):
            resp = _real(*args, **kwargs)
            _seen.append(resp.status_code)
            return resp

        pusher._session.post = post
        del targets[:]
        pusher.push(key, True)
        if len(targets) != 1 or len(statuses) != 1:
            raise SystemExit(f"{pair!r}: expected one request, saw {targets} {statuses}")
        results.append({**pair, "request_target": targets[0], "status": statuses[0]})
    http.client.HTTPConnection.putrequest = real_putrequest

    wanted = {(p["group"], p["name"]) for p in pairs}
    listed: dict = {}
    deadline = time.monotonic() + LIST_TIMEOUT
    while time.monotonic() < deadline:
        with urllib.request.urlopen(f"{base}/api/v1/endpoints/statuses", timeout=10) as resp:
            for status in json.load(resp):
                listed[(status.get("group", ""), status["name"])] = status["key"]
        if wanted <= set(listed):
            break
        time.sleep(2)
    for row in results:
        row["gatus_key"] = listed.get((row["group"], row["name"]))
    json.dump(
        {
            "results": results,
            "python": sys.version.split()[0],
            "requests": requests.__version__,
            "urllib3": urllib3.__version__,
        },
        sys.stdout,
        ensure_ascii=False,
    )
    return 0


# --- the host side ------------------------------------------------------------


def _docker(
    *args, stdin: bytes | None = None, check: bool = True, timeout: float = 120, both=False
) -> str:
    proc = subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, check=False, timeout=timeout
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {proc.stderr.decode(errors='replace')}")
    out = proc.stdout.decode(errors="replace")
    if both:
        out += proc.stderr.decode(errors="replace")
    return out


def _tar(text: str) -> bytes:
    data = text.encode()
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


def _wait_listening(name: str) -> None:
    deadline = time.monotonic() + LISTEN_TIMEOUT
    while time.monotonic() < deadline:
        if "Listening on" in _docker("logs", name, both=True):
            return
        state = _docker("inspect", "-f", "{{.State.Status}}", name).strip()
        if state == "exited":
            raise RuntimeError(
                "Gatus exited before listening:\n" + _docker("logs", name, both=True)
            )
        time.sleep(0.3)
    raise RuntimeError("Gatus did not start listening")


def record(pusher_image: str) -> int:
    pairs = corpus()
    prefix = f"autogatus-keyvec-{os.getpid()}"
    network = f"{prefix}-net"
    gatus = f"{prefix}-gatus"
    image_id = _docker("image", "inspect", "-f", "{{.Id}}", IMAGE).strip()
    digests = json.loads(_docker("image", "inspect", "-f", "{{json .RepoDigests}}", IMAGE))
    pusher_id = _docker("image", "inspect", "-f", "{{.Id}}", pusher_image).strip()
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _docker("network", "create", "--internal", network)
    try:
        _docker(
            "create",
            "--label",
            "autogatus.enable=false",
            "--network",
            network,
            "--network-alias",
            GATUS_ALIAS,
            "--name",
            gatus,
            "-e",
            "GATUS_CONFIG_PATH=/cfg/config.yaml",
            IMAGE,
        )
        _docker("cp", "-", f"{gatus}:/", stdin=_tar(config(pairs)))
        _docker("start", gatus)
        _wait_listening(gatus)
        out = _docker(
            "run",
            "--rm",
            "-i",
            "--label",
            "autogatus.enable=false",
            "--network",
            network,
            "-v",
            f"{REPO}:/src:ro",
            "-e",
            "PYTHONPATH=/src",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "--entrypoint",
            "python",
            pusher_image,
            "/src/tests/vectors/record_gatus_keys.py",
            "--push",
            GATUS_BASE,
            stdin=json.dumps(pairs).encode(),
            timeout=LIST_TIMEOUT + 120,
        )
    finally:
        _docker("rm", "-f", gatus, check=False)
        _docker("network", "rm", network, check=False)
    leg = json.loads(out)
    vectors = []
    for row in leg["results"]:
        vectors.append(
            {
                "group": row["group"],
                "name": row["name"],
                "gatus_key": row["gatus_key"],
                "push_url": GATUS_BASE + row["request_target"],
                "request_target": row["request_target"],
                "status": row["status"],
            }
        )
    doc = {
        "gatus_image": IMAGE,
        "image_id": image_id,
        "repo_digests": digests,
        "pusher_image": pusher_image,
        "pusher_image_id": pusher_id,
        "pusher_python": leg["python"],
        "pusher_requests": leg["requests"],
        "pusher_urllib3": leg["urllib3"],
        "push_base": GATUS_BASE,
        "recorded_at": started,
        "recorder": "tests/vectors/record_gatus_keys.py",
        "vectors": vectors,
    }
    OUT.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    missing = [v for v in vectors if v["gatus_key"] is None]
    counts: dict[int, int] = {}
    for v in vectors:
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    print(f"{OUT.name}: {len(vectors)} vectors, status {counts}, unlisted {len(missing)}")
    return 1 if missing else 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--push":
        return push_leg(argv[1])
    pusher_image = DEFAULT_PUSHER_IMAGE
    if len(argv) == 2 and argv[0] == "--pusher-image":
        pusher_image = argv[1]
    elif argv:
        print(__doc__, file=sys.stderr)
        return 2
    return record(pusher_image)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
