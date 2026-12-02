# Live harness

Operator-run. autogatus's CI runs on GitHub-hosted runners, which have no Docker
socket, so this leg is run by hand and attested in `LAST-RUN`.

    python3 test/integration/harness.py

It needs python3 (standard library only), git, and a docker CLI allowed to start
a privileged container. H1 to H11 took about ten minutes on their own, and
H12 to H28 add more, mostly waiting on Gatus's 30 s config checks. It refuses
to run with uncommitted changes to tracked files, because the image it tests is
built from `git archive HEAD`, and at the end it writes `LAST-RUN` with that
sha, the date and a result per scenario. It stops at the first failing
scenario, and the ones after it read `not run`. Commit `LAST-RUN` on its own
afterwards, together with the harness status line in `docs/TESTING.md`. A
release tag must sit on that commit: `.github/workflows/release.yml` refuses a
tag whose parent is not the sha `LAST-RUN` names, or whose commit changes
anything else. It also refuses a tag unless every scenario under `operator_run:`
reads `pass` and there is at least one, since a failed run writes the file too.
`test/integration/check_last_run.py` makes that check and names each scenario
that did not pass.

## What it stands up

One container on the host: `autogatus-itest-dind`, a privileged `docker:dind`
whose daemon listens on its unix socket only and keeps its store on a tmpfs, so
nothing it pulls or builds lands on the host's disks. Its memory is capped at
6g with no swap (`AUTOGATUS_ITEST_DIND_MEMORY` changes it), the store
included, and the run logs the peak it reached. It carries the label
`autogatus.enable=false`, so an autogatus already running on the host does not
monitor it. Everything else runs inside that daemon and never touches the
host's containers:

- Gatus `v5.36.0` with sqlite storage and a `custom` alert provider
  (failure-threshold 2, send-on-resolved) pointed at a request-recording sink.
  Its environment holds `SECRETX=hunter2`, a planted value H26 looks for.
- The autogatus image built from the commit under test with the repo's own
  Dockerfile, started through the shipped `examples/docker-compose.yml` with
  `compose.itest.yml` on top: monitoring on, resync 2s, heartbeat 30s, exec on.
  It generates its own push token and keeps it in its output volume, as the
  shipped example does. H1 to H11 run with `AUTOGATUS_PUSH_INTERVAL=0`, a push
  every cycle, which is what they were written against. H12 recreates
  autogatus without it, so H12 to H28 run the default push rule.
- Target containers `autogatus-itest-t0` to `t25` in their own compose project.
  Each has `network_mode: none`, except the few that Gatus or autogatus must
  reach, which join the example's network. H28 also runs two `--rm` containers.

The dind is removed with its volumes at the end of a run and on any failure.

## Scenarios

Each scenario waits for Gatus's reload after any autogatus write before it
asserts. Evidence comes from Gatus's API, the generated file, autogatus's log,
Gatus's log (which records every accepted push by key), the dind daemon's debug
log (which records every exec call), `docker inspect` of the targets and the
sink.

| | Scenario | What it shows |
|---|---|---|
| H1 | park and freeze | `up --no-start` leaves the container created and never started. The key is declared `enabled: false` with no alerts, still listed, and gets no result for ten cycles plus a heartbeat interval: no push, no heartbeat check, no alert |
| H2 | autogatus restart while parked | Gatus deletes nothing for the parked key after the restarted autogatus's own write, and its count and newest result are unchanged. A removed unlabeled control container is deleted, proving the check can fail |
| H3 | parked to live | `up -d` with the label re-enables the key with alerts, drift results arrive, and exactly one triggered alert reaches the sink |
| H4 | live to parked on a running container | `up --no-start --force-recreate` parks a running container, the row freezes, and no resolved alert is sent |
| H5 | drift resolved by unlabeling | One triggered alert on drift, then removing the label and `up -d` sends exactly one resolved alert |
| H6 | live to ran | A stopped labeled container keeps receiving failing results with the re-park hint and is never frozen |
| H7 | ran to parked | `--force-recreate` on the exited container freezes the row, and every result recorded since H1 is still there |
| H8 | parked to ran by a failed start | A start that fails leaves `State.Error` set, the key is re-enabled, a failing result with the hint arrives, and the sink gets a triggered alert |
| H9 | checks and tier-1 while parked | A parked container's exec check is frozen and never executed, while its `gatus.*` endpoint keeps gaining failing probe results and pages nobody. A running control shows the exec calls first |
| H10 | stray push | A push straight to the frozen key is accepted and stored and pages nobody |
| H11 | failure path | With Gatus stopped while a target goes from parked to live, autogatus logs failed drift pushes in its cycle summary, recovers when Gatus returns, and the drift alert follows |
| H12 | stopped service survives an autogatus restart | First autogatus is recreated with the default push rule and its token is unchanged. An unless-stopped target is stopped and pages once. After an autogatus restart its key is not deleted, failing results go on, and no second triggered or any resolved alert follows |
| H13 | one-shots done | `restart: "no"` and `on-failure` targets running `true` are declared with alerts, Gatus accepts only success pushes for them, autogatus logs each as completed once, and the sink stays empty, before and after an autogatus restart |
| H14 | one-shot fails, then completes | A `restart: "no"` target running `false` pages once. Recreated to run `true`, it gets success results and exactly one resolved alert, and keeps its alerts |
| H15 | unless-stopped exit 0 pages | A target that exits 0 on `stop` reads exited 0 in `docker inspect`, gets failing results naming `exited (0)` and one triggered alert, and is never shown as completed |
| H16 | recreate whose start fails | A recreate to a missing binary leaves the new container `created` with `State.Error` and a zero StartedAt under the real name. The key stays listed, failing results name `created`, and one triggered alert arrives |
| H17 | failure path, Gatus down while a one-shot completes | autogatus logs the failed push and a cycle summary with a failed count, and Gatus accepts success pushes again once it is back |
| H18 | tier-1 endpoint | A `gatus.<id>.url` to a sibling's port is written with the http default condition, listed by Gatus, and probed with a 200 |
| H19 | removal | A removed target leaves the file, Gatus logs the deletion of its key, and the key is no longer listed |
| H20 | token | After an autogatus restart it reuses its persisted token, the file's token is unchanged, Gatus accepts its pushes, and autogatus logs no 401 |
| H21 | crash pages | A killed `restart: "no"` target pages once, and `docker start` brings exactly one resolved alert |
| H22 | failure latch | A `restart: always` target exiting 1 gets failing results forced by the latch, one triggered alert, and no success or resolved alert once it starts failing |
| H23 | alert allowlist | A target asking for `custom,ntfy` with only `custom` configured is declared with `custom` alone, autogatus warns once about `ntfy`, and the `custom` alert fires |
| H24 | tcp checks | A check to a listening sibling reads up and pages nobody, and one to a closed port reads down, names the port, and pages |
| H25 | bad label values | Each label value that once took Gatus down or stopped a cycle, on one target beside a healthy one: the invalid endpoints are left out with one warning each, a bad alert option is dropped, check durations fall back to their defaults with one warning each, and an unread key is warned once. Gatus logs no panic and stays up through three config checks, and the healthy target and the valid endpoints keep getting results |
| H26 | `$` in labels | The generated file doubles every `$`, Gatus lists `leak-${SECRETX}-end` and `costs-$5-a-month` verbatim, evaluates a condition holding `$5`, and the planted secret appears in no API answer |
| H27 | key collisions | A tier-1 id equal to its container's name, two containers sharing an id and group, and `Api` beside `api`: the file holds each key once, the survivor rule picks the winner, one warning per loser, and Gatus logs no panic |
| H28 | no rewrites | Restarting a snoozed target and running a `--rm` target to completion add no write and no `Configuration file has been modified` line, and the snoozed declaration keeps its alerts. A `--rm` target labeled `autogatus.enable=true` is declared, which shows the same lines do appear when the file changes |

Out of its reach: how the Gatus UI draws a frozen or completed row, since it
checks results and keys through the API, not the rendering, and a host reboot,
since the dind's store lives on a tmpfs.
