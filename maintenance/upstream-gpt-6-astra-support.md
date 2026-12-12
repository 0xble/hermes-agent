# Upstream GPT-6.2 and GPT-6.3 Astra support (backport)

Fork patch identity: `upstream-gpt-6-astra-support`.
Contract tests: `tests/agent/test_gpt62_support.py`.

## Current contract

Exact upstream NousResearch/hermes-agent commits, cherry-picked with `-x` so each message names its
source SHA: GPT-6.2 Astra and Sol model metadata, effort vocabulary, pricing, Codex discovery and
developer-prompt wire handling, the OpenRouter and Nous Portal pickers, and the `gpt-6.3-astra`
context window and picker entry. The fork stays a plain upstream copy of these surfaces.

## Provenance

Upstream `main` carries these commits and Hermes v1.0.0 carries the 6.2 set. The 6.3 commit
(6ce54ebe205) is not in a release yet.

## Retirement

Remove when the fork syncs to an upstream release containing 6ce54ebe205. The sync's own merge then
supplies the same content, so no fork-only code remains.

## Rollback

Revert the commits carrying `Fork-Patch: upstream-gpt-6-astra-support`.
