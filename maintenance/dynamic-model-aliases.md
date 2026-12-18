# Dynamic model aliases

Fork patch identity: `dynamic-model-aliases`.

Persist upstream model_aliases names in topic `model_role`, cron `model`, and
Advanced Delegation model_map options. Resolve each name from the request's
current profile config through upstream model_switch. Editing an alias changes
later requests without rewriting every stored consumer. Role options store role alias names. Their model_aliases entries contain the
exact decided provider/model IDs. Keeping alias labels separate from wire IDs
avoids redirecting main-chat models that happen to share the same wire ID.

The fork retains only this persisted-name behavior. Core and the official plugin
own lifecycle, routing schema, effort, tier and actual-route result reporting.
The general parent map and uncensored-parent exception are fully retired.

Migration: `python -m hermes_cli.config_migrations_model_aliases --home HOME --dry-run`,
then without `--dry-run`. Automatic config migration v54 shares the transformation.
It rewrites cron/jobs.json, the legacy sessions JSON mirror and authoritative
gateway_routing topic rows in the selected home's state.db. Dry run opens an
existing selected database read-only without initializing it. Apply uses the native
SessionDB writer guard and one transaction, comparing original routing rows so a
concurrent edit aborts rather than being overwritten. Transcripts are untouched.
No live state.db was opened during preparation. Isolated database proof uses
newly created topic rows.

The migration installs the decided worker, explorer and coder options, enables
advanced-delegation, and leaves 5 Claude options commented until the proxy protects
Brian's 25% reserve. The existing update/startup plugin migration installs the
official Advanced Delegation plugin when legacy routing or the migrated backend
requires it. A later explicit plugin removal remains respected. The supplied
custom proxy IDs and fallback IDs are preserved. The shared proxy's API-key pool
and the user's stated free-credit and auto-top-up policy remain an external
billing-state limitation, not something this migration changes or can prove.

Retire this seam when upstream persists and resolves alias names at all these
boundaries. Contract tests: tests/hermes_cli/test_model_alias_migration.py and
tests/tools/test_dynamic_model_aliases.py.

Known effort gap: the retained explicit-session-reasoning inheritance patch gives
an explicit parent pick precedence over a model_map route's effort. There is no
configuration switch to reverse it. Route defaults work when the parent has no
explicit pick. A parent pick of max can therefore override these non-max routes.
No core precedence change is included in this migration.

Gateway model confirmation and reasoning status use the same `AliasRoute` value for an empty default route. The retired preset DTO is not retained as a compatibility shim. Existing model-confirmation and reasoning-command tests exercise these consumers.

Preset-local cron fallback metadata and its unused route field are retired. Cron retains its existing explicit `cron.fallback_providers` and pinned-job fallback policy. Named delegation options use the official plugin fallback schema.

## Gateway model picks

A concrete pick takes precedence over a saved alias. A saved alias takes
precedence over the channel and profile defaults. A running turn retains its
selection across topic edits. Each new request resolves the held alias against
the current profile before building the request. An active fallback keeps its
route. If an alias disappears, the request fails explicitly so the user can
choose another model.

A positive finite `model.pick_ttl_hours` gives a plain model pick a wall-clock
deadline. The next turn at or after that deadline clears the pick under the
routing lock and announces the resolved model once. A timed or one-turn pick
preserves a held alias. A durable concrete selection replaces it. Explicit
reasoning overrides take precedence over the alias effort and model defaults.

Automatic activity-based switching is retired. Legacy activity, route and pin
fields round-trip in stored sessions without affecting model selection.
Previously saved picks with no deadline remain until changed or reset.
An existing alias named `attended` remains a manual choice.

Without slash-admin gating, the restricted env path for `/model reset --all`
accepts a human DM principal listed in the platform or gateway env allowlist.
It reuses canonical principal matching and platform-only adapter-resolved IDs.
Role, relay, upstream adapter, bot and pairing-store admission alone do not
satisfy this path. Pairing approvals mirrored into a configured env allowlist
count as listed principals after reload, indistinguishable from manually added
IDs. A wildcard in either env list, or the platform's allow-all flag, disables
this env path even for an explicitly listed owner.

Explicit slash-admin gating remains authoritative. The pre-existing adapter
`allow_from` fallback remains unchanged for compatibility. Its wildcard admits
any DM sender, including bots and non-owners, independently of the env path.

The gateway administrator command `/model reset --all` clears model, role and
reasoning overrides. An in-flight turn keeps its assignment until it finishes.

Fork patch identities: `model-pick-expiry`, `live-model-preset-roles`.
Retired fork patch identities: `attended-model-switching`, `quota-routing`.

Background sessions use their configured mapping and ordinary fallback rules.
The optional pacing experiment no longer assigns a model by quota or records
provider admissions. Explicit pins and the proxy request class still apply.

Fork-Patch-Backfill: cd3d18e27b6e7bf54a5f3bb22d81c571e3e2e95d; live-model-preset-roles

Contract tests: `tests/gateway/test_model_pick_expiry.py`, `tests/gateway/test_model_role_hold.py`, `tests/gateway/test_model_role_lifecycle.py`, `tests/gateway/test_topic_model_readback.py`, `tests/gateway/test_session_store_lock_io.py`, `tests/tui_gateway/test_tui_gateway_server.py`.

## Required behavior

- A Kanban card's `--model` (`model_override`) without `--provider` may name a configured alias
  (a `model_aliases` / `model.aliases` name, case-insensitive, or `@name`). The card stores
  `@<key>`, and the owner resolves it at dispatch (`card_launch_route`) to the alias's live model,
  provider, endpoint and default reasoning effort. The card's own `reasoning_effort` wins. An
  unconfigured `@name` is refused at create and `set-model` with the configured alias names. An
  `@` pin the owner's config no longer defines blocks the card (`needs_input`) with that reason. A
  value stored without `@` is a raw model id and is never read as an alias added later. A raw id
  with `--provider` is stored and run exactly as given.
- An alias with its own endpoint or key owns the run's credential: the profile's key, key
  pointers and endpoint pins are dropped, the alias's literal `api_key` rides the private config
  secrets at its own path (`api_key_from`), and its `key_env` is re-read each turn.
- Every Kanban card names a mapping, a `delegation.backends.model_map.options` role, when the
  profile configures any (`kanban_create` `mapping`, `hermes kanban create --mapping`, swarm,
  decompose children inherit the root's, dashboard). A missing or unknown name is refused with the
  valid names; `model_map.redirects` maps a renamed role's old name. The owner resolves the
  mapping at every dispatch to its model (an alias expands as above), provider, reasoning effort
  and fallback chain, which the worker owns as a cross-model chain. A mapping the config no longer
  defines blocks the card (`needs_input`). A card with no mapping and no model pin runs on
  `kanban.default_mapping` and records a `mapping_defaulted` event. A raw `model_override` replaces
  the mapping's model as an escape hatch.
  Brian asked for this on 2026-12-06 (issue #6917). A profile with no roles runs an unpinned card
  on the subagent route instead: `delegation.model` with its provider, effort and
  `fallback_providers`, or the profile's route when `delegation.model` is unset. Brian moved card
  workers off the main chain this way on 2026-12-09, when he dropped roles for 2 chains.

Contract tests: `tests/hermes_cli/test_kanban_mapping.py`.
Contract tests: `tests/hermes_cli/test_model_alias_migration.py`, `tests/tools/test_dynamic_model_aliases.py`.
Contract tests: `tests/plugins/test_kanban_model_override.py`, `tests/gateway/test_session_kanban.py`.
