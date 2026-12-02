# Testing autogatus

What the tests prove, what they only compile against, and what nothing tests. Every path and test named here in backticks is checked against the tree by `tests/test_testing_doc.py`, so a rename or a deletion that leaves this page wrong fails the suite.

autogatus is held to the tagwright Testing Standard at Tier B: levels 1 to 3 and the guards, level 2 with fault injection as a release gate, and the live harness strongly preferred. A silent failure here is a missed page, which is why the fault paths get the most attention.

## Running it

The gate set matches `.github/workflows/ci.yml`: `ruff check .`, `ruff format --check .`, `mypy autogatus` and `pytest -q`. In a container, from the repo root:

    docker run --rm --memory 4g --memory-swap 4g -v "$PWD":/src:ro python:3.12-slim sh -c \
      "cp -a /src /app && cd /app && pip install -q -r requirements.txt -r requirements-dev.txt \
       && ruff check . && ruff format --check . && mypy autogatus && python -m pytest -q"

Cap the container's memory. A mutated loop that never ends will otherwise eat the host. If autogatus runs on the same Docker host, add `--label autogatus.enable=false` so it does not declare the throwaway container. No test needs the Docker socket, and none should be given it, because autogatus runs commands inside containers.

Coverage: `python -m pytest --cov=autogatus --cov-report=term-missing`, configured in `.coveragerc`.

## Labels

Each path below carries one label per level.

- `proven`: a test drives it and asserts the outcome. Where the Mutation check below names a mutation, that mutation turns a test red.
- `compile-only`: the code is imported and typed (`mypy autogatus`) but no test runs it.
- `untested`: nothing exercises it. On a path a harness scenario can reach, the only allowed form is `operator-run, last run at sha X on date Y`.

## Level 1: pure functions, by invariant

These take plain values and need no Docker, no network and no clock. Where the input space is large the test generates inputs and asserts the invariant instead of listing examples.

| Area | Tests | Status |
|------|-------|--------|
| Gatus key function: matches vectors recorded from a real Gatus v5.36.0, drops no character it should keep, and never pushes an unproven character | `test_gatuskey.py::test_matches_vectors`, `test_gatuskey.py::test_sanitize_invariants`, `test_gatuskey.py::test_unproven_rejected`, `test_gatuskey.py::test_go_lower_and_trim_differ_from_python_where_go_does` | proven |
| Endpoint validation against Gatus's rules: URL scheme, URL and method parse, conditions, Go durations, the 30-day ceiling, alert fields, heartbeat | `test_validate.py::test_tier1_rules`, `test_validate.py::test_tier2_rules`, `test_validate.py::test_url_and_method_match_gatus`, `test_validate.py::test_conditions_match_gatus`, `test_validate.py::test_go_duration_grammar`, `test_validate.py::test_thirty_day_ceiling`, `test_validate.py::test_alert_ints_match_gatus`, `test_validate.py::test_alert_subfields` | proven |
| `$` doubling: every run of `$` in the output is even and the text survives Gatus's expansion round trip | `test_dollar.py::test_even_runs_and_roundtrip`, `test_dollar.py::test_port_matches_recorded_gatus` | proven |
| Duration parsing and bounds: `inf`, `nan`, negative, overlong and 400-digit values fall back to the default | `test_duration.py`, `test_duration_bounds.py::test_finite_bounded`, `test_duration_bounds.py::test_invariant_over_generated_values`, `test_duration_bounds.py::test_bad_value_warns_once_per_source_and_value` | proven |
| Settings: every documented variable is read in one place, with the precedence rules (`AUTOGATUS_ENABLE_EXEC` over the legacy name, a 1 s resync floor, the alert-type fallback) | `test_config_env.py::test_enable_exec_precedence`, `test_config_env.py::test_resync_floor_from_environ`, `test_config_env.py::test_alert_types_fallback_via_tick`, `test_config_env.py::test_settings_hold_every_readme_variable`, `test_config_env.py::test_nothing_reads_environ_outside_load_config`, `test_env_aliases.py` | proven |
| Lifecycle: has run, failed start, restart policy, done, the completed verdict text, over malformed attributes too | `test_lifecycle.py::test_has_run_partition`, `test_lifecycle.py::test_failed_start_partition`, `test_lifecycle.py::test_restart_policy_read`, `test_lifecycle.py::test_done_partition`, `test_lifecycle.py::test_completed_verdict_text`, `test_lifecycle.py::test_offline_parked_uses_has_run` | proven |
| The offline label: value grammar, the parked, live and ran classifier, verdict texts | `test_offline.py::test_parse_offline_partition`, `test_offline.py::test_classify_partition`, `test_offline.py::test_parked_verdict` | proven |
| Unread-label warning: every unread suffix warns, over the Gatus field names and typos | `test_unconsumed.py::test_every_unread_suffix_warns`, `test_unconsumed.py::test_key_under_no_endpoint` | proven |
| Health verdict, thresholds, headline metric, restart and OOM handling | `test_health.py::test_oomkilled_fails`, `test_health.py::test_unhealthy_surfaces_output`, `test_health.py::test_mem_threshold_breach_fails`, `test_health.py::test_restart_increase_fails` | proven |
| Stats: CPU between two samples matches the formula, and is unknown without a usable pair | `test_stats.py::test_cpu_between_samples_matches_formula`, `test_stats.py::test_cpu_between_unknown_without_a_usable_pair`, `test_stats.py::test_cpu_between_invariant` | proven |
| Tier-1 label parsing, render, store, writer, stack map | `test_labels.py`, `test_render.py`, `test_store.py`, `test_writer.py`, `test_stackmap.py` | proven |
| Alert parsing, allowlist and filtering, checks parsing and verdicts, latch and snooze windows | `test_alerts.py`, `test_alerts_checks_fixes.py`, `test_checks.py`, `test_monitor_alerts.py`, `test_features_b2.py` | proven |
| Contracts: exclude is a substring match, icmp gets a default condition, a tcp check against a real listener on 127.0.0.1 reads up | `test_contracts.py::test_exclude_is_substring`, `test_contracts.py::test_icmp_default_condition`, `test_contracts.py::test_tcp_check_connects_up` | proven |
| Uptime and formatting helpers, the detail view's rendering helpers, logging and secret redaction | `test_collector.py`, `test_web.py`, `test_logging.py` | proven |
| The detail view's routes, through Flask's test client | `test_web_routes.py` | proven |
| Push status handling: 200, 401, 404, 500 and a dead connection, with a mocked HTTP session | `test_push.py` | proven |

The push tests replace the HTTP session with a mock, so they prove the status handling and not the bytes on the wire. The real bytes are the live harness's job (below).

## Level 2: wiring through the production entrypoints

These drive `__main__._tick` and `__main__.run` with a real `ContainerMonitor` and a real `Writer` on a temp path, a scripted Docker client, and a recording pusher. All of it is in `tests/fakes.py`. An autogatus restart is simulated by building a new monitor and writer the way `run` does.

Every fault knob has a test that sets it and asserts the failure surfaces, never a silent success.

| Knob (on `tests/fakes.py`) | What it injects | Surfacing test |
|------|------|------|
| `list_error` on `FakeClient` | the Docker listing raises | `test_seams.py::test_listing_failure_writes_nothing_and_keeps_last_file`, `test_offline_wiring.py::test_list_failure_keeps_frozen_endpoint` |
| `stats_error` on `FakeContainer` | `stats` raises | `test_faults.py::test_stats_error_contained` |
| `exec_error` on `FakeContainer` | `exec_run` raises | `test_faults.py::test_exec_error_surfaces` |
| `exec_hang` on `FakeContainer` | `exec_run` blocks | `test_faults.py::test_exec_hang_bounded` |
| `health` on `FakeContainer` | the container's `State.Health.Status` (`unhealthy`, `healthy`, `starting`, or none) | `test_faults.py::test_unhealthy_container_pages` |
| `write_error` on `FaultWriter` | the file write raises | `test_faults.py::test_write_error_surfaces`, `test_faults.py::test_write_error_is_not_a_loop_error`, `test_faults.py::test_real_write_failure_keeps_last_file` |
| `fail_keys` on `RecordingPusher` | a push to the key fails | `test_offline_wiring.py::test_cycle_summary_skips_frozen_and_counts_drift_failure`, `test_hasrun_wiring.py::test_failed_completed_push_counted` |

The rest of Level 2, by behavior:

| Behavior | Tests | Status |
|----------|-------|--------|
| One listing per cycle, shared by both tiers | `test_seams.py::test_one_listing_per_cycle`, `test_seams.py::test_one_listing_per_cycle_without_monitoring` | proven |
| The production loop: a persisted token is reused, the monitor survives a reconnect, a stop event ends `run` with 0 | `test_seams.py::test_token_reused_after_restart`, `test_seams.py::test_monitor_kept_across_reconnect`, `test_seams.py::test_stop_event_ends_run`, `test_seams.py::test_explicit_token_wins_and_is_not_persisted` | proven |
| One bad label value skips one endpoint and nothing else, and a missing URL keeps its siblings | `test_hardening_wiring.py::test_bad_label_value_skips_one_endpoint`, `test_hardening_wiring.py::test_missing_url_keeps_siblings`, `test_hardening_wiring.py::test_one_container_error_contained`, `test_hardening_wiring.py::test_bad_alert_option_dropped` | proven |
| `$` doubled in the written file | `test_hardening_wiring.py::test_dollar_in_file` | proven |
| Collisions, across both tiers, with a fixed survivor | `test_hardening_wiring.py::test_collision_routes`, `test_hardening_wiring.py::test_collision_survivor_details` | proven |
| Unconsumed labels warn once | `test_hardening_wiring.py::test_unconsumed_warns_once` | proven |
| Unproven keys are skipped, and a late 404 is a WARN | `test_hardening_wiring.py::test_unproven_key_skipped`, `test_hardening_wiring.py::test_404_warns_after_window` | proven |
| A stopped service that has run keeps its endpoint, including after a restart and a host reboot's restored state | `test_hasrun_wiring.py::test_stopped_service_declared_after_restart`, `test_hasrun_wiring.py::test_reboot_restore_shape_declared`, `test_hasrun_wiring.py::test_no_record_of_seen_containers` | proven |
| A failed start stays declared and pages, a never-started container does not | `test_hasrun_wiring.py::test_failed_start_declared`, `test_hasrun_wiring.py::test_never_started_not_declared_no_memory` | proven |
| A finished one-shot is completed, and anything else that stopped is down | `test_hasrun_wiring.py::test_done_one_shot_green`, `test_hasrun_wiring.py::test_done_on_failure_exit_zero`, `test_hasrun_wiring.py::test_unless_stopped_exit_zero_pages`, `test_hasrun_wiring.py::test_one_shot_transitions`, `test_hasrun_wiring.py::test_failing_one_shot_then_completes` | proven |
| A fleet with none of the new cases writes b4's golden output | `test_hasrun_wiring.py::test_has_run_adds_only_stopped_rows`, `test_perf_wiring.py::test_golden_with_push_every_cycle`, with the golden at `tests/golden/no_label_fleet.json` | proven |
| Liveness is pushed before checks run, a check timeout is capped, the check phase is bounded | `test_perf_wiring.py::test_liveness_before_checks`, `test_perf_wiring.py::test_timeout_capped`, `test_perf_wiring.py::test_check_phase_bound` | proven |
| One-shot stats, and CPU from the previous sample | `test_perf_wiring.py::test_one_shot_stats_and_cpu_from_previous`, `test_perf_wiring.py::test_cpu_unknown_after_a_gap` | proven |
| The push rule, each clause, and `AUTOGATUS_PUSH_INTERVAL=0` | `test_perf_wiring.py::test_push_rule`, `test_perf_wiring.py::test_push_rule_interval_zero_pushes_every_cycle`, `test_perf_wiring.py::test_check_pushes_are_one_per_run` | proven |
| The push pool and its deadline | `test_perf_wiring.py::test_push_pool_deadline`, `test_perf_wiring.py::test_push_pool_deadline_reached`, `test_push.py::test_pool_workers_share_the_404_window` | proven |
| Snooze never rewrites the file and holds failing pushes | `test_perf_wiring.py::test_snooze_never_rewrites`, `test_perf_wiring.py::test_snooze_holds_a_failing_check_push`, `test_perf_wiring.py::test_snooze_window_at_heartbeat_warns_once` | proven |
| Auto-removed containers are skipped unless opted in | `test_perf_wiring.py::test_auto_removed_skipped`, `test_perf_wiring.py::test_auto_removed_keeps_tier1_and_checks`, `test_perf_wiring.py::test_auto_removed_churn_writes_nothing` | proven |
| The offline label end to end: park, freeze, drift, unpark, restart | `test_offline_wiring.py::test_parked_frozen_on_fresh_monitor`, `test_offline_wiring.py::test_unpark_restores_alerts`, `test_offline_wiring.py::test_force_recreate_reparks_and_stops_pushing` | proven |
| Older cross-module behavior: a listing failure keeps the last file, removed containers are pruned, one-shot exits | `test_runtime.py`, `test_negative.py` | proven |

What is not driven at Level 2: the real Docker client. `run` builds it through a factory that the tests replace with a scripted client, so `docker.from_env` itself and docker-py's `containers.list` inspecting each container are covered only by the live harness.

## Level 3: guards with committed negative fixtures

A guard asserts a structural invariant over the tool's surface. Each ships beside a known-bad variant, and a second test proves the guard goes red on it, so the proof reruns in every CI run.

| Guard | Invariant | Tests (shipped, and the negative fixture) |
|-------|-----------|-------|
| `guard_file_always_valid` | Over generated fleets with bad label values of every class, each endpoint in the written file is valid and no Gatus key repeats | `test_b5_guards.py::test_guard_file_always_valid`, `test_b5_guards.py::test_guard_file_always_valid_negative` |
| `guard_one_label_cannot_stop_the_fleet` | Every healthy container is still declared and pushed beside a bad one | `test_b5_guards.py::test_guard_one_label_cannot_stop_the_fleet`, `test_b5_guards.py::test_guard_one_label_cannot_stop_the_fleet_negative` |
| `guard_no_single_dollar` | Every run of `$` in the written file has even length | `test_b5_guards.py::test_guard_no_single_dollar`, `test_b5_guards.py::test_guard_no_single_dollar_negative` |
| `guard_every_suffix_consulted_or_warned` | Every `gatus.<id>.<field>` is read into the endpoint or warned about | `test_b5_guards.py::test_guard_every_suffix_consulted_or_warned`, `test_b5_guards.py::test_guard_every_suffix_consulted_or_warned_negative` |
| `guard_write_failure_surfaces` | A write fault gives an ERROR record and a failed cycle summary, never a silent success | `test_b5_guards.py::test_guard_write_failure_surfaces`, `test_b5_guards.py::test_guard_write_failure_surfaces_negative` |
| `guard_environ_only_in_load_config` | Nothing in `autogatus/` reads `os.environ` outside `load_config` | `test_config_env.py::test_nothing_reads_environ_outside_load_config`, `test_config_env.py::test_environ_guard_goes_red_on_a_stray_read` |
| `guard_has_run_always_declared` | A container that has run is declared on a fresh monitor's first cycle | `test_hasrun_guards.py::test_guard_has_run_always_declared_shipped`, `test_hasrun_guards.py::test_guard_has_run_always_declared_catches_seen_running_gate` |
| `guard_done_only_when_finished_clean` | Done means exited 0 with no error, no OOM kill and a done policy | `test_hasrun_guards.py::test_guard_done_only_when_finished_clean_shipped`, `test_hasrun_guards.py::test_guard_done_only_when_finished_clean_catches_exit_zero_is_done` |
| `guard_done_declared_normally` | A done container keeps its alerts and is never frozen | `test_hasrun_guards.py::test_guard_done_declared_normally_shipped`, `test_hasrun_guards.py::test_guard_done_declared_normally_catches_frozen_done` |
| `guard_unreadable_never_done` | An unreadable state is never read as done | `test_hasrun_guards.py::test_guard_unreadable_never_done_shipped`, `test_hasrun_guards.py::test_guard_unreadable_never_done_catches_defaulting_predicate` |
| `guard_invalid_never_silences` | A non-truthy `autogatus.offline` value never silences a container | `test_offline_guards.py::test_guard_invalid_never_silences_shipped`, `test_offline_guards.py::test_guard_invalid_never_silences_catches_any_nonempty_parser` |
| `guard_ran_is_never_parked` | A container that has run, or tried to, is never parked | `test_offline_guards.py::test_guard_ran_is_never_parked_shipped`, `test_offline_guards.py::test_guard_ran_is_never_parked_catches_quiet_when_not_live` |
| `guard_declared_always_declared` | A declared container is declared on a fresh monitor's first cycle, in every class | `test_offline_guards.py::test_guard_declared_always_declared_shipped`, `test_offline_guards.py::test_guard_declared_always_declared_catches_todays_gate` |
| `guard_disabled_only_when_parked` | `enabled: false` appears only on a parked container's liveness and check endpoints | `test_offline_guards.py::test_guard_disabled_only_when_parked_shipped`, `test_offline_guards.py::test_guard_disabled_only_when_parked_catches_disable_all_declared` |
| `guard_frozen_never_pushed` | No key pushed in a cycle is declared `enabled: false` in that cycle's file | `test_offline_guards.py::test_guard_frozen_never_pushed_shipped`, `test_offline_guards.py::test_guard_frozen_never_pushed_catches_pushes_parked` |

The fixtures are known-bad variants of the shipped code, kept in `tests/b5_negative.py`, `tests/hasrun_negative.py` and `tests/offline_negative.py`.

Every Gatus-facing rule is also pinned to vectors recorded from a real Gatus v5.36.0 (`tests/vectors/gatus_keys_v5.36.0.json`, `tests/vectors/gatus_endpoints_v5.36.0.json`, `tests/vectors/gatus_conditions_v5.36.0.json`, `tests/vectors/gatus_durations_v5.36.0.json`). `tests/vectors/record_gatus_keys.py` and `tests/vectors/record_gatus_validation.py` record them against a throwaway Gatus. The tests read only the JSON and never need Gatus.

## Mutation check

The suite was once green with twelve one-line mutations of shipped code applied. Each now turns at least one test red. They were applied by hand to a copy of the source, one at a time, and are not run in CI.

| Mutation | Killing test |
|----------|--------------|
| the legacy `AUTOGATUS_EXEC_CHECKS` wins over `AUTOGATUS_ENABLE_EXEC` | `test_config_env.py::test_enable_exec_precedence` |
| the 1 s resync floor removed | `test_config_env.py::test_resync_floor_from_environ` |
| the `AUTOGATUS_ALERT_TYPES` fallback ignored | `test_config_env.py::test_alert_types_fallback_via_tick` |
| a tcp check that connects reads down | `test_contracts.py::test_tcp_check_connects_up` |
| an exec error reads up | `test_faults.py::test_exec_error_surfaces` |
| the healthcheck is never read | `test_faults.py::test_unhealthy_container_pages` |
| exclude matches exactly, not by substring | `test_contracts.py::test_exclude_is_substring` |
| the persisted token is never reused | `test_seams.py::test_token_reused_after_restart` |
| the monitor is rebuilt on reconnect | `test_seams.py::test_monitor_kept_across_reconnect` |
| a stats error escapes the cycle | `test_faults.py::test_stats_error_contained` |
| icmp gets no default condition | `test_contracts.py::test_icmp_default_condition` |
| the exec timeout is not enforced | `test_faults.py::test_exec_hang_bounded` |

Two mutations of the push rule cannot be killed because they are equivalent to the shipped code: dropping the failing clause, since the tail and change clauses already cover a failing verdict, and ignoring an interval of 0, since the keepalive test is then always true. Both clauses stay in the code because the rule names them.

## Live harness

Scripts are under `test/integration/`: `test/integration/harness.py`, `test/integration/sink.py`, `test/integration/compose.itest.yml` and `test/integration/gatus-config.yaml`, described in `test/integration/README.md`. It drives the shipped image through the shipped `examples/docker-compose.yml` against a real Gatus v5.36.0 in a privileged Docker-in-Docker container, never the host's socket. CI runs on hosted runners with no Docker socket, so the harness is run by hand, and `test/integration/LAST-RUN` attests the result for one sha.

The attested sha is the parent of the commit that adds `LAST-RUN`, since a commit cannot hold its own sha. That commit changes only `test/integration/LAST-RUN` and the sha line below. The release workflow, `.github/workflows/release.yml`, checks both at the tag and refuses to publish when either fails, so a release tag goes on that commit. It also reads the results with `test/integration/check_last_run.py` and refuses unless every scenario under `operator_run:` reads `pass` and there is at least one, because a failed run writes `LAST-RUN` too. `tests/test_release_check.py` proves it on a full pass, a `FAIL` followed by `not run` lines, a lone `not run`, an empty section and a file with no section.

Harness status: operator-run, last run at sha 2b0ee2e346468d0dcef1c18162771fcfb323f241 on date 2026-10-07, scenarios H1 to H11, which cover the offline label only.

The harness does not yet cover container lifecycle after a restart, tier-1 endpoints, token reuse, bad labels, `$`, collisions, snooze rewrites or auto-removed containers. Until it does and is run, those paths are proven at Level 2 and `untested` live.

## Untested

- A host reboot with the real Docker daemon. The restored state shape is tested at Level 2 (`test_hasrun_wiring.py::test_reboot_restore_shape_declared`), and a real reboot has never been exercised.
- How the Gatus UI draws a frozen or completed row. The tests read Gatus's API and the generated file, not the rendering.
- The detail view served by a real HTTP server (`waitress`). The routes are tested through Flask's test client only.
- A tcp check's DNS lookup is not covered by its timeout, and the timeout applies per resolved address. Known and left as is.
- docker-py's default socket read of 60 s ends a silent exec. Known and left as is.
- A stop is not told apart from an exit, so a `restart: no` service stopped by hand with exit code 0 reads as completed. Docker has no field that tells them apart.

## The citation check

`tests/test_testing_doc.py` reads this page and `tests/README.md`. A citation is a backtick span outside a fenced block. A path is a span with no whitespace that ends in `.py`, `.sh` or `.yml`, or in `.md` when it has a slash, and it has to exist as an exact or suffix match of a file in the tree. A test is `test_<name>` and has to be a function defined under `tests/` or `test/`, where a leading `*` makes it a prefix-glob. The form `<path>::<test>` needs the test to be defined in that file. The test also fails if this page leaves out any test file under `tests/`. Each rule has a test that feeds it a known-bad citation and expects it to go red.
