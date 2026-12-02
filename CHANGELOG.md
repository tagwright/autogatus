# Changelog

## v00.01.00b5

Hardening, performance and test coverage. Two changes are visible in your Gatus setup: a literal `$` now reaches Gatus as a `$`, and a container started with `--rm` is no longer monitored unless it carries `autogatus.enable=true`.

### Fixed

- One bad label no longer takes Gatus down for the whole fleet. autogatus checks every endpoint against the rules Gatus applies (name and group characters, URL scheme and parse, HTTP method, condition shape, interval, alert fields, heartbeat) and skips an endpoint Gatus would refuse, with one WARN per container, endpoint and reason. A missing `gatus.<id>.url` skips that endpoint and no longer the whole container.
- An `inf`, `nan`, negative or huge duration in a label or environment variable no longer aborts every cycle. Durations must be finite, at most 30 days and not negative, else the default is used with a WARN. A non-zero alert `minimum-reminder-interval` must be 5m to 720h, else the field is dropped with a WARN.
- A duplicate Gatus key no longer panics Gatus. Collisions are resolved across both tiers and the loser is skipped with a WARN naming both endpoints. The old warning that one overwrites the other is gone.
- Endpoints whose names Gatus keys differently from autogatus no longer page as down forever. autogatus now computes Gatus's key exactly, and skips, with a WARN, an auto-monitored endpoint whose key holds a character no real Gatus has been shown to accept. A push that Gatus answers with 404 more than 60 seconds after the key was written is now a WARN, once per key.
- A stopped container that has run is no longer dropped after an autogatus or host restart. Eligibility is read from Docker's state each cycle and nothing is remembered. A one-shot that exited 0 under restart policy `no` or `on-failure` is shown as completed, not down. A start that failed stays declared and pages.
- A failed config write is logged at ERROR every cycle, keeps the last file, still pushes the cycle's verdicts, and marks the cycle summary `config write FAILED`.
- An error while building one container's endpoints is caught and logged with the container's name, and every other container is still written and pushed.
- Snooze no longer rewrites the config and restarts Gatus. A snoozed container keeps its alerts, and its failing pushes are held back until the window ends. A snooze window at or above an endpoint's heartbeat logs a WARN, because Gatus can report no update and page during it.
- An invalid `AUTOGATUS_HEARTBEAT_INTERVAL` falls back to `90s` with a WARN at startup.

### Changed

- **A literal `$` now reaches Gatus as `$`.** autogatus writes every `$` from a label as `$$`, so a price in a name no longer goes through Gatus's environment expansion. A `${VAR}` in a label is no longer expanded from Gatus's environment, which closes a way for a label to read Gatus's secrets.
- **A `--rm` container gets no liveness endpoint.** It is skipped with one INFO line per container id, and `autogatus.enable=true` opts it back in. Its `gatus.*` endpoints and checks are unchanged. This stops churn from short-lived containers rewriting the config and restarting Gatus.
- An unread `gatus.*` label now logs one WARN per container and key, `unconsumed label ...`. The written file is not changed.
- A bad or unknown alert subfield is dropped with a WARN. An alert option Gatus adds later needs an autogatus change before a label can set it.
- Stats are read with Docker's one-shot call, which answers at once instead of waiting for two sampling cycles, so cycles on a host with many containers are much shorter. CPU percent is now measured between this cycle's sample and the last one, so a container's first cycle has none and a CPU threshold cannot fire on it.
- Liveness pushes follow a rule. A verdict is pushed when it fails, for 10 cycles after, on any change, after a failed push, and as a keepalive once `AUTOGATUS_PUSH_INTERVAL` (default a quarter of the heartbeat) has passed. `AUTOGATUS_PUSH_INTERVAL=0` pushes every cycle as before. Gatus graphs the headline metric only on cycles that push.
- Pushes go out from a pool of 8 workers with a phase deadline, the larger of `AUTOGATUS_PUSH_TIMEOUT` and a quarter of the heartbeat. Pushes not sent by then are retried next cycle, with one WARN `push deadline reached after ...`. The cycle summary gains `, U unchanged` when the push rule held verdicts back.
- Liveness verdicts are pushed before checks run. A check `timeout` over 60 seconds is capped at 60 seconds with a WARN, and a check that overruns the phase is pushed on a later cycle.
- Each cycle lists containers once and shares the list between both tiers.
- The configuration is read once into a settings object, with `AUTOGATUS_ENABLE_EXEC` winning over the old `AUTOGATUS_EXEC_CHECKS` in both directions.

### Removed

- The README's line promising a Prometheus exporter, and any wording that implied autogatus ships one. Gatus stays the status layer.

### Tests

- A whole-tool `docs/TESTING.md` labels every path `proven`, `compile-only` or `untested` per level, and a test checks that every test name and path it cites exists in the tree.
- New contract and fault tests for the healthcheck, the exec and stats error paths, the icmp default condition, a real tcp connect, the substring `AUTOGATUS_EXCLUDE` match, and the production loop's token reuse and reconnect.

## v00.01.00b4

A way to say a container is stopped on purpose, declared on the service itself.

- New label `autogatus.offline=true`. Put it on a service in its own compose file and park the service with `docker compose up --no-start <svc>`, which recreates the container without starting it. While the container is parked, its liveness and check endpoints stay declared in Gatus but are disabled, carry no alerts and get no pushes, so the rows keep their history, freeze on their last result and page nobody. Its checks do not run. Its `gatus.*` endpoints are still probed, with their alerts removed.
- A parked container survives an autogatus restart with its history. It is declared even when autogatus never saw it running, so the restart no longer drops its endpoint and Gatus no longer deletes the history with it.
- A labeled container that is running, restarting or paused is drift, and it pages. Its liveness endpoint gets its alerts back and a failing result that starts `drift: declared offline (autogatus.offline=true)` and keeps the real status, so a forgotten label cannot hide a later crash. A labeled container that has run since it was created, or whose start failed, is monitored normally, with a hint to re-park it with `docker compose up --no-start --force-recreate`.
- An unrecognized value is ignored with a warning, so a typo keeps paging. With no `autogatus.offline` label anywhere, the generated config and the pushes are the same as before.

## v00.01.00b3

Moved to the tagwright org. The image now lives at `ghcr.io/tagwright/autogatus`, and every commit is authored under the project identity. No functional changes from b2.

## v00.01.00b2

A round of naming and behavior cleanup before the label and env interface freezes at 1.0.

- Removed the `gatus.<id>.alert` bool. Use `gatus.<id>.alerts` instead. With no label you still get a single `custom` alert, and `alerts=none` silences it. This is a hard removal, there is no alias.
- `autogatus.check.<id>.interval` now sets how often a check actually runs, defaulting to the resync interval. Before, it only fed the Gatus heartbeat and checks ran every cycle. The endpoint heartbeat is now derived from the run interval, large enough that one skipped cycle does not false-alarm.
- Renamed the env var `AUTOGATUS_EXEC_CHECKS` to `AUTOGATUS_ENABLE_EXEC`. The old name still works through beta and logs a deprecation warning.
- Renamed the label `autogatus.check.<id>.description` to `autogatus.check.<id>.alert-description`, matching the gatus side. The old key still works through beta.
- A container's `autogatus.alerts` now cascades to its `autogatus.check.<id>` checks that do not set their own `.alerts`. Set it once and it covers the container and its checks.
- Added `autogatus.enable=false` to opt one container out of tier-2 auto monitoring, the per-container version of `AUTOGATUS_EXCLUDE`. Any `autogatus.check.<id>.*` checks on that container still run.
- Alerts now accept the full Gatus alert shape. Alongside the `alerts=custom,ntfy` shorthand there is a structured form, `alerts.<n>.type` with `failure-threshold`, `success-threshold`, `send-on-resolved`, and `description`, at all three alert sites. The structured form wins when its keys are present, and the shorthand still expands to a default alert per type. The cascade carries whole alert objects, not just the provider names.
- Every time value takes a Go duration string now (`15s`, `5m`, `1h30m`), matching Gatus. `AUTOGATUS_RESYNC_INTERVAL` and `AUTOGATUS_PUSH_TIMEOUT` moved off bare seconds. A bare number is still read as seconds.

Runtime robustness:

- A Docker listing failure no longer wipes the config. Before, a daemon restart or hiccup made autogatus write an empty file, so Gatus dropped every endpoint and its heartbeat alerts. Now a failed listing skips the cycle and keeps the last-good config. Container listings also pass `ignore_removed`, so a container removed mid-cycle no longer raises.
- Monitor state now survives a Docker reconnect. The store, monitor, and their history are built once, and a reconnect swaps only the client, so a currently-stopped container is not reclassified as never-seen and dropped from the dashboard. The old client is closed on reconnect.
- Clean shutdown works. The loop waits on an event instead of sleeping, so SIGTERM stops it at once rather than waiting out the resync interval and being killed.
- Tier-1 labeled endpoints are kept while the container exists but is stopped, so Gatus fails the probe and alerts, instead of the endpoint quietly vanishing. It drops only when the container is removed.
- The generated file and the push token are written with `fsync`, so a hard power cut cannot leave them truncated or empty.
- A sub-second resync interval is floored at one second instead of busy-looping.

Alerts and checks correctness:

- `minimum-reminder-interval` on a structured alert is now a Gatus duration string, not an int. Before, `10m` was dropped and `600` decoded as 600 nanoseconds.
- A check that inherits its container's `autogatus.alerts` now keeps its own `alert-description`, so the alert names the failing check rather than the container. The inherited providers and thresholds are unchanged, and the container's own declaration is no longer aliased.
- An unconfigured-provider warning fires once per endpoint and provider instead of every cycle, and clears if the provider is later configured.
- A transient failure reading Gatus's config no longer strips every alert. The last good allowlist is cached and reused (with a single warning) rather than falling back and rewriting the config into a reload loop.
- A wedged exec check is not relaunched while its previous run is still going, so a hung command no longer stacks orphan processes in the target container.
- Two group/name inputs that sanitize to the same Gatus key now log a warning instead of silently overwriting each other.

Features and per-container tuning:

- Added `autogatus.mem-threshold` and `autogatus.cpu-threshold` labels to override the global thresholds for one container. A percent, or `none` to disable that threshold for the container.
- Added `autogatus.snooze=<duration>` as a startup grace. While a container's uptime is under the window, its alerts and its checks' alerts are suppressed, so a deploy or restart does not page. Status is still pushed.
- Added `AUTOGATUS_FAILURE_LATCH` (default 3). A restart bump or an OOM kill is a point-in-time event that recovers after one cycle, so on its own it never crossed Gatus's default failure-threshold. autogatus now holds it failing for that many cycles so the alert fires.
- `pyproject.toml` now lists `flask`, `waitress`, and `requests`, which the code imports. A `pip install .` with monitoring on no longer crashes at startup.
- Marked the deprecated aliases as removed at 1.0 in the docs, and the `autogatus.check.<id>.description` label alias now logs a one-time deprecation warning like the env alias already did.

## v00.01.00b1 (beta)

First tagged release of autogatus. It has been running against a homelab of around ninety containers for a while, but this is an early build and the label and env names are not frozen yet.

What it does:

- Reads `gatus.*` labels off your containers and writes a Gatus config file, so a labeled container shows up on the dashboard and a deleted one drops off.
- Monitors every container by reading Docker state and stats, then pushes the result to Gatus as external endpoints grouped by stack. That picks up the workers, crons, and sidecars that have nothing to probe.
- Serves a read-only detail view at `/details`, styled from Gatus's own stylesheet, with search and filtering and sorting by name, group, memory, CPU, or health.
- Routes each endpoint's alerts to the Gatus providers you already have configured, chosen by label, with an allowlist built from Gatus's own config so a typo cannot fire into the void.
- Runs exec and tcp checks against headless or network-isolated containers and pushes the verdict, for the things Gatus cannot reach itself.
- Logs in plain text or json, with a redacted push token and per-request access logs for the detail view.

Licensed under Apache-2.0.

Beta note: this is a `b1` release. The feature set is complete and covered by tests, but label names and environment variables may still change before 1.0, so pin the image tag if you build on it.
