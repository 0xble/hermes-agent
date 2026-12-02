# Gate flake quarantine

## Required behavior

The PR gate must remain deterministic and blocking. A test is listed here only when recent exact-SHA gate runs failed on a host/process race, the unchanged test passed on a later equivalent run, and no quick root-cause repair was available for this delivery. The nightly lane runs every listed path on every scheduled run and retains its failure output as repair evidence.

## Provenance and disposition

Fork patch identity: `ci-gate-flake-quarantine`.

Confirmed evidence from Repository gate runs:

- The former `tests/gateway/test_generation_transfer_runner.py` quarantine followed transfer/drain race failures in runs `36627699252`, `36953199648` and `36955974020`. Commit `e26135fcb0a154741163f9027771453fd6141a28` withdrew that overlap/forward-only implementation and its tests. The stale nightly selector survived until the 2026-11-09 nightly failed with `no such test path`. Remove that selector, not current restart coverage.

Current transfer coverage stays in the ordinary blocking Python shards: `tests/gateway/test_zero_cut_handover.py` covers polling-stop/lease ordering and successor-lock ownership, `tests/plugins/test_received_handover.py` covers buffered text/media and held-input execution across transfer, and `tests/gateway/test_shutdown_unstarted_turn_replay.py` covers replay by the successor under a new admission generation. These exercise the maintained implementations rather than the withdrawn overlap runner. `scripts/ci/tests/test_portable.py` verifies that every nightly selector discovers real tests and that ordinary coverage is partitioned exactly once.

Not quarantined because the failures were real regressions or had a quick repair:

- `tests/hermes_cli/test_doctor.py`, `tests/tools/test_voice_mode.py`, and `tests/hermes_cli/test_immutable_releases.py` failed with deterministic assertion, fixture, or API-shape regressions; they remain blocking coverage.
- `tests/scripts/test_fresh_source_install.py`, `tests/pm/test_cold_runtime_e2e.py`, and `tests/e2e/core/mcp_plugins/test_plugin_activation.py` failed because the hosted environment lacked the expected `uvx`/PM toolchain; they remain blocking until the environment contract is repaired rather than being hidden in nightly.
- `tests/gateway/test_telegram_final_delivery.py` failed on a deterministic floating-point string assertion. That is a correctness regression, not a scheduling flake, so it remains blocking.
- The `rcedit` "Unable to commit changes" lines are deliberate mocked retry cases inside a passing test, not a production failure.

## Known nightly flakes

`.github/known-flakes.json` lists nightly test failures that already have an owner task and a fix in progress. The Repository nightly's `qualification` job (`scripts/ci/qualify_nightly.py`) passes a run whose only failures are listed, unexpired tests, so a known flake does not turn main red or pause the serial lander. It never skips a test: the nightly still runs every listed test, and the job prints each tolerated failure as a warning with its owner task.

The judgment fails closed. Each job uploads its outcomes (`.ci/outcomes/`): one record per test-runner invocation, written by `scripts/run_tests_parallel.py` when `HERMES_CI_OUTCOME_FILE` is set, and a per-step summary from `scripts/ci/portable.py`. A failure counts as a named test failure only when pytest exited 1 and its short summary lists exactly the failed tests. A file timeout, signal, crash, setup error or collection error does not, and neither does any non-pytest step (lint, Node, Rust, docs, installers, provisioning). A run is still red when a job is cancelled, skipped or missing, when its outcomes are missing or the CI profile did not complete, when a step after `./bin/ci` failed, when the Desktop core job fails, or when the registry is unreadable or has a malformed entry.

Each entry names the exact pytest node ID, including any parameter ID, the owner task UUID, the reason with its run evidence, and an exclusive UTC expiry date. Windows `\` separators are normalized to `/` before matching. Remove the entry in the PR that fixes the flake. An expired entry counts as unknown, so the nightly is red again rather than extending it silently.

## Test-spawned children never lazy-install

A child process that a test spawns with a rebuilt environment loses `HERMES_DISABLE_LAZY_INSTALLS`, the harness's bridge var. A gateway or CLI started that way in a scratch HOME acquired dependencies from the network in the background, outlived the test, and failed its orphan and cleanup checks whenever the package index was slow. On 2026-11-28 from about 10:30 UTC that failed Python shards 5 and 8 on every PR. Symptoms included orphan `uv lock`/`uv sync --frozen`/`pm-runtime/generations` processes, and `test_mcp_device_flow` hitting `Directory not empty` on `tools/.staging-*`.

`pm.install.lazy_installs_allowed()` therefore refuses when the bridge var is unset and the process has a pytest ancestor (`hermes_state_guard._has_pytest_ancestor`) but has not imported pytest itself. The test process keeps the env and config policy, since the repo's runner counts as a pytest ancestor there. An explicit bridge value, such as `0`, stays the test's choice. Production processes never have a pytest ancestor.

## Verification and retirement

Run active quarantined files on every nightly with `scripts/run_tests.sh --file-retries 0`. A withdrawn implementation retires its selector with an explicit coverage disposition. A maintained implementation leaves quarantine only after its race has a deterministic fix and exact-SHA evidence passes.

Contract tests: `tests/gateway/test_zero_cut_handover.py` `tests/plugins/test_received_handover.py` `tests/gateway/test_shutdown_unstarted_turn_replay.py` `scripts/ci/tests/test_qualify_nightly.py`
