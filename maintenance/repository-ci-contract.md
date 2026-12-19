# Repository CI contract

- Fork patch identity: `repository-ci-contract`

Run `./bin/ci preflight` for fast local feedback, including fork patch ownership.
The optional [pre-push hook](../.githooks/pre-push) runs it unless you set
`HERMES_SKIP_PREFLIGHT=1`. The repository leaves an existing global
`core.hooksPath` in control.

Inspect the final diff before marking a PR ready. Get a second opinion on risky
changes while CI runs. Resolve findings in the change itself.

- Opening, reopening or pushing to a PR runs repository guards, static and
  bounded Node checks, and the prompt comparison. The result is `pr-checks`.
- Marking a draft ready reuses the result for that commit. [Mergify](../.mergify.yml)
  queues new same-repository PRs from the owner or CI bot once GitHub Actions
  passes and any `hold` or `do-not-merge` labels clear. Request the queue explicitly
  for PRs that predate this rule. The same checks and holds apply.
- Only the queue's draft batch on `main` runs all 10 Python and E2E shards in
  addition to the PR checks. Branch protection requires `qualification` on
  the exact commit that advances `main`. A failed or missing shard blocks it.

`./bin/ci gate <sha>` runs static and bounded Node checks. Add `--shard I/10`
to select a Python shard instead. The [portable runner](portable-ci.md) uses
the same partition for nightly and documents timeouts and platform coverage.
[The workflow](../.github/workflows/gate.yml) lists the hosted jobs.

Run `./bin/ci nightly <sha>` without a selector for the default lanes. A new
nightly run leaves the running job alone. For local work, `./bin/ci full`
combines `setup` and `check`. Use `list` to see the lanes and `check --lane`
to run a specific one.

All exact-SHA profiles reject a wrong SHA or dirty tracked tree before setup, immediately before checks, and after checks (including failed checks).

The PR and queue jobs run on Linux. [Nightly](../.github/workflows/nightly.yml)
also covers native macOS and Windows. See the [coverage table](portable-ci.md#coverage-allocation-before-workflow-removal)
for the upstream workflows these jobs replace.

Before native macOS qualification, nightly provisions a case-sensitive APFS scratch image under `runner.temp` with `scripts/ci/case-sensitive-tmpdir.sh` and exports its printed path as `TMPDIR` through `GITHUB_ENV`. Portable CI creates its isolated home on that volume before probing case sensitivity and places child `TMPDIR` beneath that home. An always-run macOS step detaches by mount path and removes the image and empty directories, including after qualification fails.

| Previously active workflow at last CI-enabled revision | Disposition |
| --- | --- |
| `ci.yaml` and reusable `tests.yml`, `lint.yml`, `js-tests.yml`, `rust-tests.yml`, `docs-site-checks.yml`, `docker-lint.yml` | PR checks include static analysis and 6 bounded Node checks. The merge batch adds ordinary Python and PR-safe E2E tests across 10 shards. Nightly reuses those shards and adds complete Node, upgrade E2E, SQLite torture, docs, Rust and container lint. See `portable-ci.md` for every subcheck. |
| `history-check.yml`, `contributor-check.yml`, `uv-lockfile-check.yml`, `infographic-check.yml`, `profile-artifact-check.yml`, `case-collision-check.yml`, `fork-patch-check.yml`, `plugin-catalog-ci.yml` | Static gate, via the existing source checks. |
| `tests-os.yml`, `installer-tests.yml`, `windows-venv-e2e.yml` | `nightly.yml` runs `nightly-native` at its exact SHA on hosted `macos-26` (arm64) and `windows-2025-vs2026`, requiring nonempty host-marked tests and the three Windows installer scripts under both PowerShell hosts. Linux cannot qualify these native checks. No Windows/macOS default PR jobs. The six Windows live tests and full installer release integration remain on-demand, not covered by the marked lane. |
| `nix.yml` | Advisory `nix flake check` remains manual; not a source correctness gate. |
| `docker.yml` | Upstream-owner release publish/build stays retired; container-lint nightly is not image execution. `tests/docker` requires separate container-capable qualification for relevant changes. |
| `install-e2e.yml`, `install-e2e-run.yml`, `install-e2e-macos-run.yml`, `install-e2e-windows-run.yml` | Scheduled/release installer integration remains a separate release decision; not replaced by source green. |
| `canary-e2e.yml` | Upstream manual entry point, not adopted on the fork. It calls the absent `ci.yaml`, `install-e2e.yml`, and `windows-venv-e2e.yml`; fork checks and native lanes keep their existing entry points. |
| `catalog-core-imports.yml` | Upstream-only scheduled writer, not adopted on the fork. Keep the imported index and the read-only PR warning in `repo-guards.yml`; sync index changes from upstream without installing its bot credentials. |
| `skills-index.yml`, `skills-index-freshness.yml`, `deploy-site.yml` | Upstream-owner publication and live freshness remain retired; nightly docs build is not deployment. |
| `ci-review-comment.yml`, `publish-e2e-evidence.yml` | Trusted presentation/evidence workflows remain retired, not part of gate. No review-comment polling runner is reintroduced. |
| `lockfile-diff.yml`, `supply-chain-audit.yml`, `review-labels.yml`, `label-rerun.yml`, `osv-scanner.yml`, `js-autofix.yml`, `e2e-desktop.yml` | Dependency bounds and locked setup in static gate; dependency-diff and vulnerability scans remain advisory; custom label/autofix and already-disabled desktop E2E remain retired. |

Use the [Actions timings](https://github.com/0xble/hermes-agent/actions/workflows/gate.yml)
to measure ordinary PRs and merge batches separately. Neither needs a polling
job to post review comments.

A passing source gate does not certify external integrations, Nix, native installers, image publication, or signed desktop releases. GitHub Actions billing limits may prevent all jobs from starting; until an actual hosted run executes, local verification is evidence only and `qualification` cannot be claimed green.

## Bounded channel metadata smoke

The complete-request smoke test keeps its 15-second deadline and real CLI
process-boundary assertions. Its in-process stamp and plist mutation matrix
uses the shared MSIX bridge's synchronous batch scope: validate the admitted
request bytes with the authoritative Python decoder once, then reuse only
those exact bytes in that scope. Changed JSON, duplicate keys, packaging
conflicts and package-version conflicts must still fail; leaving the scope,
including by exception, restores ordinary validation. No unscoped or
persistent admission cache is allowed. The test counts its own direct child
launches and caps them at twelve (ten CLI checks plus one batch validator),
independent of host timing. CLI children continue to run their real validators.

Fork-Patch-Backfill: 739ced4676c82324042e5b0b8d7e3ba1ed7bf432; repository-ci-contract
Fork-Patch-Backfill: b1fd9e549fa185d80060a9116fa6b2201162cd0c; repository-ci-contract


Contract tests: `tests/scripts/test_fork_patch_trailers.py`.
