# Upstream dependency security backports

Fork patch identity: `upstream-dependency-security`.

Contract tests: none, lockfile pins with no Python behavior. The WhatsApp bridge's `node --test`
suites, selected by `scripts/ci/classify_changes.py` for any `scripts/whatsapp-bridge/` change,
exercise the bridge against the pinned tree.

## Current contract

Lockfile entries copied from a released upstream commit that resolves a published advisory, while
the fork has not yet synced to that release. Only entries the advisory names are taken. Each entry
keeps the exact version, `resolved` URL and integrity hash upstream ships, so the next sync merges
an identical line.

- `scripts/whatsapp-bridge/package-lock.json`: `semver` 7.8.5 → 7.8.6 for
  [GHSA-rfgr-cjwv-66j6](https://github.com/advisories/GHSA-rfgr-cjwv-66j6), from upstream
  `7a3334775665b67665b1d11445063f283cf33128` ("fix(deps): update semver across the workspace and npm
  locks"), released in `v1.0.7`. `semver` is a peer dependency of `sharp` here. Only that commit's
  bridge-lock hunk is taken. Its workspace and docs hunks are not part of this entry.

Dependabot's own bump for the same entry cannot satisfy the trailer check, because the bot cannot
write a `Fork-Patch` trailer. This unit is the owned route for that change.

## Retirement

Remove each entry once the fork syncs to an upstream release that contains its source commit. The
sync's merge then supplies the same line, so no fork-only content remains. Retire the unit when no
entry is left.

## Rollback

Revert the commits carrying `Fork-Patch: upstream-dependency-security`.
