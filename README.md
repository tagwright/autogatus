# autogatus

Docker-label service discovery for [Gatus](https://github.com/TwiN/gatus). Label a container and it shows up on your Gatus dashboard. Autokuma, but for Gatus.

Gatus keeps its endpoints in one config file. autogatus lets you put them on the containers instead, the way Traefik does routes. It watches the Docker daemon, turns `gatus.*` labels into a Gatus config file, and writes that file into the directory Gatus already loads from. Gatus hot-reloads it, so a container joins the dashboard when you label it and drops off when you delete it.

Point Gatus's `GATUS_CONFIG_PATH` at a directory instead of a single file. Your hand-written base config (storage, alerting, UI) lives there, and autogatus writes a generated file next to it. Gatus merges every `*.yaml` it finds.

```
  containers with gatus.* labels
            │
            ▼
      autogatus  ──reads──►  Docker socket (read-only)
            │
            └──writes──►  /config/generated/autogatus.yaml
                                    │
                                    ▼
                       Gatus (GATUS_CONFIG_PATH=/config, merges + hot-reloads)
```

## Quick start

Full example in [`examples/docker-compose.yml`](examples/docker-compose.yml). The core of it:

```yaml
autogatus:
  image: ghcr.io/tagwright/autogatus:latest
  volumes:
    - /var/run/docker.sock:/var/run/docker.sock:ro
    - gatus-generated:/output          # Gatus mounts the same volume at /config/generated
```

Then label anything you want watched:

```yaml
labels:
  gatus.enable: "true"
  gatus.web.url: "http://myapp:3000/health"
  gatus.web.conditions.0: "[STATUS] == 200"
```

## Labels

A container is ignored unless it sets `gatus.enable=true`. Each endpoint gets an id segment (`<id>`), so one container can expose several. The only required field is `gatus.<id>.url`.

| Label | Default | Notes |
|-------|---------|-------|
| `gatus.enable` | - | `true` to opt the container in (required) |
| `gatus.<id>.url` | - | Required. `http(s)://`, `tcp://host:port`, or `icmp://host` |
| `gatus.<id>.name` | `<id>` | Endpoint display name |
| `gatus.<id>.group` | container name | Dashboard group, overridable, with a global default in `AUTOGATUS_DEFAULT_GROUP` |
| `gatus.<id>.interval` | `60s` | Check interval |
| `gatus.<id>.conditions.<n>` | by scheme | Indexed. HTTP defaults to `[STATUS] == 200`, TCP and ICMP to `[CONNECTED] == true` |
| `gatus.<id>.method` | - | HTTP method |
| `gatus.<id>.body` | - | HTTP request body |
| `gatus.<id>.headers.<Name>` | - | HTTP header, repeatable |
| `gatus.<id>.alerts` | `custom` | Gatus providers, shorthand or structured (see Alert routing). `none` silences it |
| `gatus.<id>.alert-description` | `<name> is down` | Alert description |

Conditions pass through to Gatus untouched, so anything Gatus understands (`[BODY].x`, `[CERTIFICATE_EXPIRATION]`, and the rest) works. Provider selection is covered under Alert routing.

**Invalid labels are skipped, not passed on.** A bad value in the generated file can make Gatus refuse the whole config, and Gatus exits on an invalid reload. So autogatus checks each endpoint against the rules Gatus applies, and skips an endpoint that Gatus would refuse. It logs one WARN per container, endpoint and reason for as long as the cause lasts, and the container's other endpoints are written as usual. The checks are:

- the name is not empty, and the name and group hold no `"` or `\`
- a tier-1 URL starts with a scheme Gatus knows (`http`, `https`, `tcp`, `udp`, `sctp`, `icmp`, `tls`, `starttls`, `grpc`, `grpcs`, `ws`, `wss` or `ssh`) and parses as a URL, and the method, if set, is a valid HTTP method
- there is at least one condition (the default counts), and every condition has the `<value> <comparator> <value>` shape Gatus requires
- `interval` is a Go duration above zero and at most 30 days, and at least 5 minutes when a condition uses a domain-expiration placeholder
- an alert's `failure-threshold` and `success-threshold` are integers, `enabled` and `send-on-resolved` are booleans, and a non-zero `minimum-reminder-interval` is a duration from 5m to 720h. A bad or unknown alert subfield is dropped with a WARN and the endpoint is kept
- a liveness or check endpoint has a heartbeat of at least 10 seconds

A missing `gatus.<id>.url` skips that one endpoint and no longer the whole container.

**Durations.** Every duration autogatus reads must be finite, non-negative and at most 30 days. Anything else uses the default and logs one WARN naming where the value came from. A check `timeout` over 60 seconds is capped at 60 seconds with a WARN (see Checks).

**Collisions.** Gatus keys each endpoint by group and name, folded the way Gatus folds them (lowercased, with `/ _ . , space # + &` each replaced by `-`), and refuses a config where two endpoints share a key. autogatus checks the generated file across both tiers. When two endpoints collide, the survivor is the tier-1 endpoint over any auto-monitored one, then the lower container name (in code point order, so uppercase sorts first), then the lower `gatus.<id>` within one container, then the liveness endpoint before checks. The loser is skipped with `skipped <group>/<name> on <container>: Gatus key <key> is already used by <group>/<name> on <container>`. This covers names that differ only in case, a container named like a labeled endpoint (`whoami` beside `gatus.whoami.url`), and names that fold alike (`foo_bar` and `foo-bar`).

**Dollar signs.** Gatus expands `$VAR` and `${VAR}` from its own environment across the whole config. autogatus writes every `$` it gets from a label as `$$`, so a literal `$` in a name, condition, header or body reaches Gatus as a `$`. A `${VAR}` in a label is no longer expanded by Gatus, so it cannot read Gatus's environment. If you relied on that, put the variable in your own base config instead.

**Unread keys.** A `gatus.*` label that autogatus does not read never reaches Gatus, which used to be silent. Now each one logs a WARN once per container and key: `unconsumed label <key> on <container> (endpoint <group>/<name>): autogatus does not read it, so Gatus never sees it`. It is `endpoint none` for a key under no endpoint. A typo shows up in the log, and the written file is not changed. Gatus endpoint fields that have no label (client settings, DNS, UI, maintenance windows) are not supported.

## Monitoring every container

Labels cover the services you can probe. Most containers have nothing to probe, though: workers, cron jobs, sidecars, DNS helpers. The one signal they all share is their Docker state. Set `AUTOGATUS_MONITOR_CONTAINERS=true` and autogatus reads that state for every container and pushes it to Gatus as an [external endpoint](https://github.com/TwiN/gatus#external-endpoints). Nothing to label, no container to recreate.

Each container gets a composite verdict:

- **success**: running, not OOM-killed, healthcheck passing, memory under threshold, no fresh restarts, and CPU under threshold if you set one
- **error**: a line with the actual numbers, for example `mem 96.0%>=95% | state=running cpu=12.0% mem=1.9GB/2.0GB(96%) restarts=3 health=unhealthy`
- **duration**: one number graphed over time, `mem_used_mb` by default, or `cpu_percent` or `mem_percent`

autogatus sets a Gatus heartbeat on each endpoint. If autogatus stops pushing, those endpoints go down, which catches an autogatus outage too.

**Grouping.** A Compose project holds many logical stacks under one project name, so pass a `{service: stack}` map with `AUTOGATUS_STACK_MAP` to group endpoints by stack. Unmapped services fall back to the container name.

**What gets monitored.** autogatus reads Docker's own state each cycle and remembers nothing between cycles, so the answer is the same after an autogatus or host restart. A container is monitored when it is running, when it has run at some point (Docker records a start time that a stop never clears), or when its start failed (status `created` with an error). A container that was created and never started is not monitored. A removed container drops off, and Gatus drops its history with it. A stopped service that has run keeps its endpoint and fails, with the heartbeat as a backstop.

**Finished jobs.** A one-shot that ran and exited cleanly is done, not down. That means status `exited`, exit code 0, no error, not OOM-killed, and a restart policy of `no` or `on-failure`. A done container keeps its endpoint and its alerts, is pushed a success whose text starts `completed: exited (0), restart policy <policy>`, and logs one INFO line `<name> finished (exited 0, restart policy <policy>), shown as completed`. If the job later fails, the alert fires, and when it completes again Gatus can send its resolved message. Any other stopped container that has run is down, including one with restart policy `always` or `unless-stopped` that exited 0. Docker has no field that tells a stop from an exit, so a `restart: no` service you stopped by hand with exit code 0 also reads as completed. A start that failed (for example a compose recreate with a bad command) stays declared and pages, with `created` in its text.

**Auto-removed containers.** A container started with `--rm` (Docker's `AutoRemove`) gets no liveness endpoint, since it is made to disappear and each one would rewrite the config and restart Gatus. autogatus logs one INFO line per container id, `<name> skipped (auto-remove), label autogatus.enable=true to monitor it`. Set `autogatus.enable=true` on such a container to monitor it. Its `gatus.*` endpoints and `autogatus.check.<id>` checks are unaffected.

Skip noise globally with `AUTOGATUS_EXCLUDE` (default `autogatus,claude-code`, matched as a substring of the container name), or opt a single container out with the label `autogatus.enable=false`. A container labeled `autogatus.offline=true` is always declared, even one that never started (see Stopped on purpose below). Watch the polarity: `gatus.enable=true` opts a container *into* tier-1 probed endpoints, `autogatus.enable=false` opts it *out* of tier-2 auto monitoring, and `autogatus.enable=true` opts an auto-removed container in. A container you opt out can still declare `autogatus.check.<id>.*` checks, since those are a separate, deliberate opt-in and keep running.

**Stopped on purpose.** A stop is a failure, so stopping a service on purpose pages like a crash would. To say the stop is intended, label the service in its own compose file and park it:

```yaml
services:
  gameserver:
    labels:
      autogatus.offline: "true"
```

```
docker compose up --no-start gameserver
```

`up --no-start` recreates the container with the label and does not start it. autogatus calls that container parked, meaning it carries the label and has never been started since it was created. While it is parked, its endpoints freeze. The liveness endpoint and any `autogatus.check.<id>` checks stay declared, so Gatus keeps their history, but they are declared disabled and with no alerts, and autogatus pushes nothing to them and does not run the checks. Gatus shows no new results for them, sends no alerts for them, and runs no heartbeat check on them. The container's `gatus.*` endpoints are not disabled. Gatus keeps probing them and records the failures, but their alerts are removed, so nothing pages. The liveness row sits on whatever its last result was, which can be green if you parked a running container, right next to `gatus.*` rows that are red. A parked container keeps its endpoints and their history across an autogatus restart.

To bring the service back, remove the label and run `docker compose up -d gameserver`. The container is recreated and started, and on the next cycle its endpoints are enabled with their alerts again. If the container runs while it still carries the label, autogatus calls that drift and pages, so a forgotten label cannot hide a later crash. That happens after `docker compose up -d gameserver` with the label still set, and after a whole-project `docker compose up -d`, which starts every parked service in the project. The liveness endpoint gets its alerts back and a failing result that starts `drift: declared offline (autogatus.offline=true) but the container is running`, followed by the real status. To re-park after drift, run `docker compose up --no-start --force-recreate gameserver`. Plain `up --no-start` leaves an existing container alone when its config has not changed, so re-parking needs the recreate. A labeled container that has run since it was created, or whose start failed, is not parked. It is monitored normally, and its failure text ends with a hint to re-park it that way. `docker compose down` removes a parked container like any other, and Gatus then drops its endpoints and their history.

Drift shows on the liveness endpoint only. A live container's checks run and alert as usual. `autogatus.snooze` and `autogatus.alerts=none` govern the drift alert the same as any other alert from that container, and snooze is not consulted while a container is parked, since it has no uptime and no alerts to hold back. `autogatus.enable=false` and `AUTOGATUS_EXCLUDE` still mean no liveness endpoint. While such a container is parked, the label still freezes its checks and quiets its `gatus.*` endpoints, and drift on it shows as a WARN line in autogatus's log, since there is no endpoint to show it on. Gatus applies each change at its next config check, so a drift page arrives after that reload plus the provider's failure threshold. Parking removes the alerts block, so Gatus forgets an alert that had already fired on that endpoint. It never sends the resolved message for it, and the alerts come back untriggered when the container is unparked. The label takes `true`, `1`, `yes` or `on`, and `false`, `0`, `no`, `off` or empty mean not offline. Any other value is ignored with a warning, so a typo keeps paging.

**CPU.** CPU percent is measured between this cycle's stats sample and the last cycle's, so it averages over a cycle, and a container's first cycle (or the first after it restarts) has none. A CPU threshold cannot fire on a cycle where CPU is unknown.

**Thresholds.** Memory pressure and restart loops fail by default, since both mean the container is about to fall over. CPU is reported but never fails on its own unless you set `AUTOGATUS_CPU_THRESHOLD`. A container can run hot for a while without being broken.

**Per-container tuning.** The global thresholds are wrong for at least one container in every homelab, a JVM or a transcoder that sits high on purpose. Override them on that one container with `autogatus.mem-threshold` or `autogatus.cpu-threshold` (a percent, or `none` to disable that threshold for the container). During a deploy or a restart, `autogatus.snooze=2m` holds back that container's failing pushes, and its checks' failing pushes, until its uptime passes the window, so a settling service does not page. The declaration is the same snoozed or not, alerts included, so snoozing never rewrites the config or restarts Gatus. A success is pushed as usual, the held failure is pushed once the window ends, and the detail view always shows the real verdict. If the window is at least an endpoint's heartbeat, Gatus can still report `no update received` and page during it, so autogatus logs one WARN per container and endpoint.

**Point-in-time failures.** A restart or an OOM kill shows for one cycle and then recovers, which on its own would never cross Gatus's default failure-threshold of 3. autogatus latches such an event failing for `AUTOGATUS_FAILURE_LATCH` cycles (default 3) so the alert fires. Continuous failures like memory pressure or a stopped container already persist and are not latched.

**Push volume.** autogatus does not push every container every cycle. A liveness verdict is pushed when it is failing, for 10 cycles after the last failure, when its success flag or text changes (the `cpu=` and `mem=` figures do not count), when the last push to that key failed, when it has never been pushed by this process, and otherwise as a keepalive once `AUTOGATUS_PUSH_INTERVAL` has passed since the last accepted push. Check results are pushed once per run. Because Gatus graphs the headline metric only when it receives a push, that graph has a point per pushed cycle and not per cycle. Set `AUTOGATUS_PUSH_INTERVAL=0` to push every cycle.

**Push phase.** Pushes go out from a pool of 8 workers. The phase has a deadline, the larger of `AUTOGATUS_PUSH_TIMEOUT` and a quarter of the heartbeat. Pushes not sent by then are counted as failed, logged in one WARN `push deadline reached after <s>s, <n> pushes not sent`, and tried again next cycle. Liveness verdicts are pushed before any check runs, so a slow check delays none of them.

Gatus holds three things per endpoint: availability history, one graphed number, and a status string. That is the ceiling here, and Gatus stays the status layer. For CPU, memory, and network time series with graphs, run a metrics tool such as Prometheus beside it.

## Detail view

`AUTOGATUS_WEB=true` (the default) serves a read-only view of everything autogatus monitors, styled from Gatus's own stylesheet. Route it on the same host under `/details` so it lands behind the same auth and its URLs line up with Gatus's.

- `/details`: every container, with client-side search, a filter by group or health, and a sort by name, group, memory, CPU, or status. Your choices persist in localStorage.
- `/details/<key>`: one container, the counterpart to Gatus's `/endpoints/<key>`, showing CPU, memory, network, block I/O, restarts, health, uptime, and recent status history.

It loads Gatus's live `/css/app.css`, so color and theme changes ride along on a Gatus upgrade. A structural redesign of Gatus's components would need the markup refreshed. Link to it from the Gatus dashboard with a `ui.buttons` entry pointing at `/details`.

## Alert routing

autogatus writes the `alerts:` block on each endpoint and names Gatus providers in it. Gatus does the sending.

- **Tier 1** (labeled endpoints): `gatus.<id>.alerts=custom,ntfy` sets the providers for that endpoint. Leave it off and you get a single `custom` alert. `none` turns alerts off.
- **Tier 2** (monitored containers): the default comes from `AUTOGATUS_ALERT_TYPES` (or `custom` if you leave it unset), overridable per container with `autogatus.alerts=ntfy,custom` (`none` silences one container). A container's `autogatus.alerts` also cascades to its `autogatus.check.<id>` checks that do not set their own `.alerts`, so setting it once covers the container and its checks.

The comma list is the shorthand. Each type becomes a Gatus alert with its provider defaults. When you need per-alert options, use the structured form at the same site, and it wins over the shorthand:

```yaml
labels:
  gatus.web.alerts.0.type: "ntfy"
  gatus.web.alerts.0.failure-threshold: "5"
  gatus.web.alerts.0.send-on-resolved: "true"
  gatus.web.alerts.1.type: "custom"
```

The per-alert keys are Gatus's own: `type`, `failure-threshold`, `success-threshold`, `send-on-resolved`, `description`. For the shorthand, `gatus.<id>.alert-description` (and the check equivalent) sets the description. For the structured form, each alert's own `.description` wins. autogatus always sets a description from that chain, so Gatus never fills that one, but it does fill the other options you leave unset from its per-provider `default-alert`. These are Gatus's flat scalar alert fields only. A nested option like `provider-override` is a map in Gatus and cannot be expressed through the flat label form, so do not assume every Gatus alert option is reachable this way.

A provider only fires if it is configured in Gatus's own `alerting:` section. autogatus names providers, it does not define them, so a label pointing at a provider Gatus has never heard of would be a dead alert. To catch that, autogatus builds an allowlist of the providers Gatus actually has configured and drops anything outside it:

- Set `AUTOGATUS_GATUS_CONFIG` to Gatus's config file or directory, mounted read-only. autogatus reads the keys under `alerting:` and nothing else (no values, so no secrets), and re-reads them each cycle, so a provider you add to Gatus starts working without a restart.
- With that unset, `AUTOGATUS_ALERT_TYPES` becomes the allowlist. With both unset, the allowlist is just `custom`.

A label naming a provider outside the allowlist is dropped and logged at WARN, with the endpoint and provider named.

A parked container (see Stopped on purpose) has no alerts anywhere. Its liveness and check endpoints are declared without an alerts block, and its `gatus.*` endpoints have theirs removed. Drift on a labeled container pages through the container's normal routing.

## Checks

Gatus probes from where it runs, so it cannot see a headless container with no HTTP endpoint, or one on a network it cannot reach. autogatus is already on the Docker socket, so it can run the check itself and push the result as an external endpoint. This is the ask in Gatus issue [#647](https://github.com/TwiN/gatus/issues/647): monitoring something like `cloudflare-ddns` that serves no port, without Gatus needing shell support. Checks need container monitoring on (`AUTOGATUS_MONITOR_CONTAINERS=true`).

Add checks to a container with `autogatus.check.<id>.*` labels:

| Label | Meaning |
|-------|---------|
| `autogatus.check.<id>.exec` | Command to run inside the container (via `/bin/sh -c`), exit 0 means healthy |
| `autogatus.check.<id>.tcp` | `host:port` (or just `port`, host defaults to the container name) to TCP-connect |
| `autogatus.check.<id>.name` | Endpoint name (default `<container>-<id>`) |
| `autogatus.check.<id>.group` | Dashboard group (default the container's stack) |
| `autogatus.check.<id>.interval` | How often the check runs (default the resync interval). The endpoint heartbeat is derived from it |
| `autogatus.check.<id>.timeout` | Check timeout, a duration (default `5s`, capped at 60s) |
| `autogatus.check.<id>.alert-description` | Alert description (old key `description` is deprecated and removed at 1.0) |
| `autogatus.check.<id>.alerts` | Gatus providers, shorthand or structured, same routing as everything else |

A headless `cloudflare-ddns` container, checked by a command run inside it:

```yaml
services:
  cloudflare-ddns:
    image: someuser/cloudflare-ddns
    labels:
      autogatus.check.alive.exec: "pgrep -f ddns"   # up while the process runs
      autogatus.check.alive.alerts: "custom"
```

A TCP check against a service on a network autogatus shares:

```yaml
    labels:
      autogatus.check.api.tcp: "8080"
```

Exec runs commands inside your containers, and a `:ro` socket mount does not stop it, because the exec API ignores the mount flag. So exec stays off until you turn it on in two places: the per-container label and a global `AUTOGATUS_ENABLE_EXEC=true` (default off). With the global flag off, exec labels are ignored and logged once, while tcp checks keep working. Turn it on only if you trust the labels on your containers.

A check timeout over 60 seconds is capped at 60 seconds, with one WARN per container and check. The cycle waits for its checks no longer than the largest timeout among them plus one second. A check still running then is not waited for, and its result is pushed on a later cycle, so one slow check holds up no liveness push.

A tcp check dials from autogatus's own network position, so autogatus has to share a Docker network with the target. Exec has no such constraint, since it goes over the Docker API rather than the network.

A check on a parked container (see Stopped on purpose) does not run. It stays declared, disabled and with no alerts, and nothing is pushed to it. It runs on the first cycle after the container stops being parked. This holds when the container is excluded or opted out with `autogatus.enable=false` too.

## Configuration

| Env | Default | Meaning |
|-----|---------|---------|
| `AUTOGATUS_OUTPUT` | `/output/autogatus.yaml` | Where the generated file is written |
| `AUTOGATUS_DEFAULT_GROUP` | *(empty)* | Fallback group, empty means group by container name |
| `AUTOGATUS_RESYNC_INTERVAL` | `15s` | How often to reconcile, a duration (`15s`, `1m`) |
| `AUTOGATUS_LOG_LEVEL` | `INFO` | `DEBUG` for per-container detail |
| `AUTOGATUS_LOG_FORMAT` | `text` | `text` (human) or `json` (one object per line, for aggregators) |
| `AUTOGATUS_ACCESS_LOG_LEVEL` | `INFO` | Level for `/details` request logs, `OFF` to suppress |
| `AUTOGATUS_MONITOR_CONTAINERS` | `false` | Enable container monitoring (Tier 2) |
| `AUTOGATUS_GATUS_URL` | `http://gatus:8080` | Gatus base URL for pushes |
| `AUTOGATUS_PUSH_TOKEN` | *(generated)* | Bearer token, auto-generated and persisted if unset |
| `AUTOGATUS_PUSH_TIMEOUT` | `15s` | How long to wait on a single push, a duration. It also sets the push phase deadline, the larger of it and a quarter of the heartbeat |
| `AUTOGATUS_STACK_MAP` | *(none)* | Path to a `{service: stack}` YAML for grouping |
| `AUTOGATUS_HEADLINE_METRIC` | `mem_used_mb` | Graphed metric: `mem_used_mb`, `mem_percent`, or `cpu_percent` |
| `AUTOGATUS_HEARTBEAT_INTERVAL` | `90s` | No push within this and Gatus marks the container down. A Go duration from 10s to 720h. An invalid value falls back to `90s` with a WARN at startup |
| `AUTOGATUS_PUSH_INTERVAL` | a quarter of the heartbeat | How long a liveness push may be held back while nothing changes. A failing container is pushed every cycle and for 10 cycles after, and any change is pushed at once. `0` pushes every cycle. A value at or above the heartbeat is clamped to a quarter of it with a warning. Gatus graphs the headline metric only on cycles that push |
| `AUTOGATUS_MEM_THRESHOLD` | `95` | Fail over this % of memory limit (blank or `none` disables) |
| `AUTOGATUS_CPU_THRESHOLD` | *(disabled)* | Fail over this CPU % if set |
| `AUTOGATUS_FAILURE_LATCH` | `3` | Cycles to hold a restart or OOM event failing so Gatus's threshold fires |
| `AUTOGATUS_EXCLUDE` | `autogatus,claude-code` | Comma-separated name substrings to skip |
| `AUTOGATUS_ENABLE_EXEC` | `false` | Global opt-in for `autogatus.check.<id>.exec` (runs commands in containers). Old name `AUTOGATUS_EXEC_CHECKS` is deprecated and removed at 1.0 |
| `AUTOGATUS_GATUS_CONFIG` | *(none)* | Path to Gatus's config (file or dir), used to build the alert-provider allowlist |
| `AUTOGATUS_ALERT_TYPES` | `custom` | Default alert channels for monitored containers, and the allowlist fallback |
| `AUTOGATUS_WEB` | `true` | Serve the `/details` detail view |
| `AUTOGATUS_WEB_PORT` | `8080` | Port for the detail view |

## Behavior notes

autogatus only lists containers and reads their labels and stats, so mount the socket read-only. The generated file is rewritten only when its meaningful content changes, since the timestamp header is left out of the comparison, so an idle cluster never makes Gatus reload. Writes go to a temp file and are renamed into place, so Gatus never reads a half-written config. A container with a malformed label is logged and skipped, and the rest of the reconcile carries on. An error while building one container's endpoints is caught and logged at WARN with the container's name, and every other container is still written and pushed.

If the generated file cannot be written, autogatus logs an ERROR each cycle it fails, naming the path and the error, keeps the last file, and still pushes that cycle's verdicts so Gatus keeps its loaded endpoints alive. The cycle summary then ends `config write FAILED`.

A push to a key that Gatus answers with 404 more than 60 seconds after the key was written means Gatus did not load the endpoint. autogatus logs that at WARN once per key until a push succeeds. A 404 inside the first 60 seconds is normal, since Gatus reads the file at its next config check, and stays at DEBUG.

The key Gatus files a push under differs from the group and name for some characters, and Gatus answers a push to a mis-keyed URL with 404 forever. autogatus pushes only to keys whose characters a real Gatus v5.36.0 has been shown to accept (`a-z`, `0-9` and ``!$'()*-:;=@_~``, after Gatus's own folding). A liveness or check endpoint whose key holds any other character, such as `%` or a non-ASCII letter, is skipped with a WARN naming the characters, and is never declared or pushed.

## Logging

One `autogatus` logger, two formats set by `AUTOGATUS_LOG_FORMAT`:

- **text** (default): `2026-01-01T00:00:00.000+00:00 autogatus INFO message`
- **json**: one object per line with `timestamp`, `level`, `logger`, `message`, and any extras (access logs add `http_method`, `http_status`, `duration_ms`). Send it to any aggregator.

Both respect `AUTOGATUS_LOG_LEVEL`, and third-party libraries are held at WARNING so they do not bury autogatus's own output. A healthy run at INFO stays quiet: the per-cycle line (`reconcile: N monitored, P pushed, F failed`, with `, U unchanged` after the pushed count when the push rule held back U verdicts) prints only when the config changes or a push or write fails, and the rest of the cycle detail sits at DEBUG.

The `/details` view logs each request (method, path, status, duration) through the same logger, and `AUTOGATUS_ACCESS_LOG_LEVEL=OFF` silences it. The push token is registered as a redacted value, so it shows up as `***REDACTED***` in every log line even if it reaches a message. Under Docker, cap the log size with a `logging:` block on the service (json-file, `max-size`, `max-file`), which the example compose does.

## Prior art

- [Autokuma](https://github.com/BigBoot/AutoKuma), the same idea for Uptime Kuma, through Kuma's socket API.
- [home-operations/gatus-sidecar](https://github.com/home-operations/gatus-sidecar), the same idea for Gatus but driven by Kubernetes resources. autogatus is the plain-Docker and Compose counterpart.

## License

[Apache-2.0](LICENSE), matching Gatus. Permissive, with a patent grant.
