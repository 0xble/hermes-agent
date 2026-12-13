# Camofox accounts and vault login fills

Load this unit when changing named Camofox browser accounts, vault login classification,
the browser vault fill tool, or the 1Password backends.

- Fork patch identity: `vault-origin-aliases`.

## Native Browser Extraction Boundary

Upstream main `69f73ec5f11f5a945cc864f29c4e2ad2307eaec3` extracts the native
browser and Camofox into catalog plugins. Keep the maintained native owner until
an extracted provider preserves named identity resolution, vault authorization,
and authenticated browser-controller ownership together. Do not mix its session
cache or lifecycle with the extracted browser-session owner, and do not install
a second Camofox provider during configuration migration. Preserve
`browser.backend` and `browser.extension_control` while adopting the upstream
launcher-setting migration. The Camofox no-install and v52 migration regressions
exercise that intentional fork contract rather than upstream's removal policy.
Delist `plugin-catalog/camofox.yaml` while this native owner remains: its declared
`browser_*` tools collide with the retained built-ins. This is the catalog's
superseded-entry delisting route, not a blocklist entry or a collision-check
exception. Restore the entry only together with an equivalent native extraction.
Keep plugin admission and install-time collision checks unchanged.

Controller and isolation fixtures must exercise `tools.browser_tool_cdp` and
`tools.browser_tool_lifecycle`, the retained native owners, not the extracted
`browser_session_*` modules. Keep both origin checks and guarded backend
`fill_context` behavior in vault fixtures. The migrated `browser.headed` value
belongs to the active profile, so a legacy process-wide headed environment
variable must not retain a headless profile's browser. Browser Use child
environments pass through the shared credential scrubber before adding their
nonsecret CLI settings. Lazy toolset discovery must load native registrations
without enabling a profile-disabled backend.

Adopt upstream vault `fill_context`, guarded metadata snapshots, and protected
OTP writes around the native origin and account checks. Attribute Browser Use
metrics to the session that served the call, including cloud-to-local fallback,
without changing the native browser or its consent surface.

Fork patch identity: `browser-use-cli`.

The Browser Use harness shares upstream's `browser_session` routing owner:
configured cloud routes, hybrid local sidecars, consented real-profile fallback,
profile-scoped credentials and guarded URL/CDP bindings use the same session.
Do not restore retired `browser_tool_*` routing consumers during a sync.
Contract tests: `tests/tools/test_browser_use_cli.py`
  `tests/tools/test_browser_use_harness.py`
  `tests/tools/test_browser_real_profile.py`.
Retire this integration identity when upstream's harness preserves the same
profile, routing, consent and vault boundaries without the fork bridge.

## Required behavior

- A confirmed stale tab (410 or 404 with a tab-missing payload) invalidates the cached ID.
  Only explicit navigation creates/retries a tab, once; page actions and vault evaluations
  never replay on replacement tabs, and account identity survives invalidation.
- Named Camofox account aliases are profile-configured, but resolve to the server's
  canonical persistent userId through `GET /browser/identities`. Clients do not
  derive a named identity from their local Hermes home: the same server alias must
  reuse its existing profile from Mac and Linux clients. Each mapping must name exactly
  one `hermes_camofox_<24 lowercase hex>` identity. Missing, invalid, duplicate, or
  unavailable mappings fail closed before navigation or handoff, including for an
  already-bound task. Session keys remain scoped to the client profile state directory.
  Hermes does not create an empty fallback identity, copy profiles, or migrate cookies.
  `browser_handoff(account=...)` opens/focuses that account's shared identity, restarts
  its headless-by-default browser as visible, adopts the returned tabId for subsequent
  browser actions (across turns, see [Camofox tab reuse](camofox-tab-reuse.md)), and never
  returns the userId. The result's `userView` says what the user can see: `frontmost`,
  `behind_other_windows` (placed on the main display, another app kept focus) or
  `unconfirmed` (the server's native-only rescue showed the app without confirming the
  tab's placement); the last two carry a `userAction` the caller relays. The restart restores the last URL but
  can lose page-only state such as half-filled forms; logins persist. Confirm no other
  work is using the account, then call handoff before the step whose page state matters
  (for example, before submitting a password when an OTP is likely). A server-side 404
  explains that the shared visible identity must be configured there; HTTP 409 means
  another operation is using the account and the agent must wait and retry. Hermes does
  not restart the browser outside the handoff, copy cookies, or kill processes.
  Both handoff and release allow at least 90 seconds for the server's browser lifecycle.
  `browser_handoff(account=..., release=true)` asks the server to close the visible or
  hidden browser and return the account to headless-by-default; `released=false` means
  it was already stopped. Successful release invalidates only Hermes's local tab ID,
  retaining the task's account binding. Busy (409) leaves it intact for retry; neither
  action exposes userId.
- Login origin aliases are an agent-writable, exact-origin registry under `vault.origin_aliases`.
  On `origin_mismatch`, the agent may run `hermes config set vault.origin_aliases.<item-id> '["https://origin.example"]'`;
  `set` replaces that item's full alias list, so existing entries must be included. The active config is read on each
  vault list/fill call, so this does not require a restart. Alias-only login fills prompt once per session with the
  full origin and item label; cross-registrable-domain aliases warn with both domains when the advisory fallback recognizes
  those suffixes. The warning is advisory, has partial suffix coverage and never authorizes a fill; the full origin is
  always shown. Declines and unanswered prompts
  remain fail-closed for retries in the same session. An accepted prompt re-reads `vault.origin_aliases` before
  writing and refuses with `origin_alias_revoked` (nothing written, acceptance not cached) when the alias was removed
  while the prompt waited. Never rewrite a 1Password item to add a URL because template
  rewrites can delete passkeys.
- Vault fills support 1Password Connect and secret-safe Camofox login fills: TOTP codes are minted from Connect
  one-time-password fields, automatic 2FA is announced only when a code can really be minted, an unusable OTP field
  never hides a usable one, and upstream multi-origin metadata is preserved for Connect.
- Login forms inside open shadow roots (web-component inputs) are discovered and filled.
- Service-account `op item get` passes `--vault`; the Connect read path stays ahead of the
  CLI selector.
- 1Password Credit Card items are listed as `kind=payment` handles (last-four digits as the
  identifier, no origin; the PAN and CVV never enter metadata) and resolve through
  `resolve_secret` onto the local-vault `PAYMENT_FIELDS` shape. A manager's card binds to the
  current page origin at fill time and the existing payment confirmation names that origin;
  local-vault cards keep their saved-origin binding. A card handle never resolves as a login.
- A payment fill prompts only after the origin check and a stamped inspection find a card-number
  target in the page or an approved processor document. A page without one returns
  `no_payment_fields` and never asks. Cross-origin hosted fields require the narrow
  exact-origin/document-bound companion capabilities in [vault payment controls](vault-payment-controls.md),
  not a page-wide fallback. [Camofox PR54](https://github.com/0xble/camofox-browser/pull/54)
  merged as `58f1d0a9fcde563eaf7902de4afcc75b67005b07`; source merge alone does not
  establish availability in the running companion. That inspection only decides whether to
  ask. After consent the page is inspected again with a fresh nonce, and only those stamps are
  written. Card consent is one-shot: the prompt offers Allow Once and Deny, and a session or
  permanent answer never approves or consumes it (adopted from upstream PR 118429).
- A declined or unanswered card prompt blocks further card-fill prompts on that exact origin
  in the same approval session for 10 minutes, regardless of card handle. The in-memory,
  profile-scoped guard is bounded to 256 entries and expires by monotonic time; a later
  explicit request can retry after expiry. Other origins/sessions, successful fills, and
  `no_payment_fields` do not arm it. Unanswered prompts are distinct from explicit declines.
- Missing, failed or unattended approval transports raise `ApprovalUnavailable` rather than invent
  a user rejection. Payment fills return `approval_unavailable`, resolve/write no card secrets and
  do not arm the refusal guard. The active top-level turn must request fresh approval. Related
  upstream issue: [NousResearch/hermes-agent#144369](https://github.com/NousResearch/hermes-agent/issues/144369).
  Retire this adaptation when upstream distinguishes unavailable consent and the vault preserves
  this fail-closed recovery contract. Verify with `scripts/run_tests.sh tests/tools/test_payment_approval_transport.py`.
  Roll back by reverting the approval-unavailable change, not by disabling payment approval.
- Vault listing accepts optional kind and exact normalized page origin filters, including
  manager multi-origin matches and unbound cards. No filters preserve the full listing;
  locked backend and error reports remain visible.
- Payment PAN and CVC remain profile-global exact-value redactions. Name, expiry month/year
  (including padded/unpadded month and four-/two-digit year), and billing ZIP use whole-token
  redaction only on the filled browser session and origin. Neither terminal/log output nor
  other tabs/known unrelated origins inherit these low-entropy matches. If either
  registration or read-time origin is unavailable, protect the owning tab until
  cleanup, including snapshot redaction before truncation and cache writes.
  Omitted tab scope is not the browser task named `default`: generic output
  redactors must not acquire that task's short card values.
  Birthday components retain their existing tab-wide semantics. Card fills do not trigger the
  protected-birthday pixel quarantine. Browser close (including a failed card-only
  close that releases session resources), force-reap, and timed-out generation discard
  clear the scoped card metadata so a reused task key cannot inherit it. Protected
  birthday fills instead retain quarantine until a confirmed close. Address fills
  remain non-secret.
- Configured 1Password protected fields expose only an opaque handle and semantic token. They
  remain exact-origin bound, resolve server-side, and fill only a matching supported control
  in a verified task-owned local Chromium session. Birth-date fills refuse all Camofox
  browsers, including managed persistence and brianle/lpg/meridian accounts, as well as
  `/browser connect`, CDP overrides, real-profile, shared Bot Desktop, Lightpanda and
  unprovable cloud sessions. These identities can still handle login and payment fills.
  Values are registered at the model-egress redaction boundary before page injection.
  Every browser-derived result in that browser session is then masked for the full date
  and exact year/month/day components, including snapshots, eval, console/CDP and iframe
  output. This intentionally masks unrelated standalone matches such as `4`, `12`,
  or `1990` on every tab until a confirmed session close (focusing another tab cannot
  prove the filled tab is gone); failed close retains masking and pixel refusal.
  Raw CDP refuses all commands while any protected browser is open because
  neither caller-supplied targets nor attached frame supervisors prove page ownership.
- Additional 1Password accounts (`vault.onepassword.accounts`) are separate backend instances
  named `onepassword@<alias>` with `op@<alias>:<item-id>` handles. Each authenticates only
  with its own service-account token env (never the primary's, never Connect, never an
  interactive session); a missing token raises instead of listing empty. Invalid, duplicate,
  or token-sharing entries are skipped. `browser_account` pins fills and one-time codes to a
  task bound to that named Camofox account, checked before any secret is resolved.
- A profile-bound vault read resolves its configured service token from the bound scope first, then
  from that scope owner's `.op.env`. Detached cron and routed turns cannot borrow the launch
  environment, and the fallback must not publish bootstrap tokens to the shared scope or process
  environment or read them in safe workers. Keep the regression in
  `tests/cron/test_external_worker_secret_sources.py` until the shared scoped resolver can supply
  a vault-only bootstrap token with the same boundaries. Upstream #137461 instead concerns
  deployment-injected credentials used by secret-source hydration.
- Login and one-time-code fills tick one visible, enabled "Remember me"-style checkbox
  (remember me, keep/stay signed in, trust this device/browser, don't ask again) in the
  filled field's own form or tight container, with a real click, inside the exact-origin
  assertion, and report `remembered`. Marketing, terms, consent, privacy, cookie and
  public-computer boxes are never ticked. `vault.remember_logins` (default on) maps browser
  account aliases to booleans with a `default` key, so an identity can keep logins
  unremembered. A per-call `remember: false` further opts out; it never overrides an
  identity opt-out or unchecks an already-checked box. Password and automatic-code
  writes, including the checkbox click, stay inside the backend's guarded
  `fill_context` after the exact-origin pre-check and metadata snapshot re-check.
- Fork patch identity: `vault-remember-logins` (local, no upstream submission).
- Contract test: `tests/tools/test_browser_vault_remember.py` (real Chromium).

The shared fill template keeps checkout's final value-blind readback, per-event
authority checks, `retain_stamps`, and non-mutating `verify_only` mode. Remember
selection applies only to password/code tokens, never checkout or address controls.
Its click revalidates the credential's origin, inspection stamp, and liveness
before input/change events.

## Provenance and patches

- Fork patch identity: `vault-native-password-precedence`. Fork
  [PR 742](https://github.com/0xble/hermes-agent/pull/742) keeps CLI and Connect
  password selection native-first, with an unambiguous nonblank custom fallback.
  The CLI reads exact-item JSON transiently and validates item, vault, category and
  active state before selection. This PR includes no upstream contribution.
  Preserve the synthetic subprocess and Connect precedence, ambiguity, malformed
  output and byte-preservation regressions in the existing vault tests below.
  Retire only when released upstream provides equivalent selection and validation.
  Source publication does not imply runtime activation.
- Fork patch identities: `op-batched-secret-loader` (one `op run` over distinct
  refs, private JSON handoff, per-ref fallback except on 429). Upstream
  [PR 116616](https://github.com/NousResearch/hermes-agent/pull/116616) proposes
  `op inject`; this fork uses `op run` to retain multiline values without parsing
  an injected text template and preserves the existing cooldown and partial cache.
  Retire when a released upstream batches refs with equivalent failure isolation,
  last-good behavior, and safe handling of multiline values.
  References containing dotenv expansion, comment, quote, escape, or line-break
  syntax use exact `op read` arguments instead. Simple references keep batching.
  Successful exact reads are reused for duplicate references. An identity-wide
  rate limit stops both routes and preserves the existing cache cooldown.
  Verify `test_batch_dotenv_sensitive_references_use_exact_read` and
  `test_batch_rate_limit_also_stops_exact_sensitive_reads` in
  `tests/agent/test_onepassword_secrets.py`. The parser contract is documented in
  [1Password environment files](https://www.1password.dev/cli/secrets-environment-variables).
- Fork patch identity: `onepass-resolution` (own fork change, no upstream
  submission). Hermes never starts `op` itself: the `secrets.onepassword` loader,
  the vault backend and the `hermes secrets onepassword` probes call the
  [onepass](https://github.com/0xble/onepass) CLI. Env references go through
  `onepass secrets run`, which serves exact manifest references from onepass's
  protected cache and sends only misses live. The configured account may be any
  name onepass's registry knows and is mapped to its canonical key before the call;
  an unknown name fails closed. Vault fills and one-time codes use `onepass run`,
  which never reads a cache. The batching, parser-sensitive exact reads, last-good
  fallback and cooldown above carry over unchanged. Verify the `test_onepass_*`
  regressions in `tests/agent/test_onepassword_secrets.py`. Retire only by reverting
  to direct `op` calls, which forfeits onepass's shared cache and quota accounting.
- Fork patch identities: `slice-8-camofox-accounts` (local, no upstream submission),
  `slice-8-camofox-visible-handoff` (fork-only shared-window handoff; upstream does not
  expose these server endpoints); `slice-9-vault-camofox`, `slice-9-vault-shadow-dom`,
  `slice-9-vault-op-cards`, `slice-9-vault-protected-fields` (own fork feature; no upstream
  issue or PR as of 2026-09-19), and `camofox-stale-tab-recovery`
  (adopted design from [upstream PR 93249](https://github.com/NousResearch/hermes-agent/pull/93249)
  at `b5e999a5b52b70e286f6e55ec8dc8ec6e872ac8a`, related
  [issue 80276](https://github.com/NousResearch/hermes-agent/issues/80276)), and
  `vault-op-multi-account` (own fork feature; upstream
  [PR 71596](https://github.com/NousResearch/hermes-agent/pull/71596) covers only the
  `secrets.onepassword` loader, not vault logins. Own proposal
  [#124565](https://github.com/NousResearch/hermes-agent/issues/124565) covers
  multi-account vault logins as of 2026-09-26), and
  `op-quota-resilience` (own fork fix: last-good 1Password secrets on rate limit or
  outage, a display-only listing cache, https for bare-host websites, and a stop at the
  first 429 with a 15-minute per-identity cooldown shared across processes). Since
  2026-10-08 the vault listing is reused for 15 minutes for display, fetched single-flight
  per backend/account/credential fingerprint, and a fill reuses only a listing fetched
  fresh within the last 5 seconds, so one fill spends one `op item list` plus its
  `op item get`. `invalidate_listing_cache()` clears both; Hermes has no path that writes
  1Password items, and `browser_vault_save_login` writes only the uncached local vault.
  Upstream (`908e4a4b444`) has no vault listing cache to adopt.
  `vault-card-retry-guard` (separate fork-only safety fix: session/origin-scoped
  ten-minute in-memory refusal after a declined/unanswered prompt; retire when released
  upstream enforces equivalent no-reprompt behavior), and
  `vault-list-filter` (separate fork-only listing filter to avoid large unfiltered
  model responses; retire when released upstream supports equivalent optional kind/origin
  filtering while preserving unbound cards), and
  `vault-payment-consent-order` (own fork fix, 2026-09-28: prompt only once card targets are
  found, then re-inspect after consent). `vault-card-redaction-scope` (own fork fix,
  2026-09-28: keep low-entropy card values in a separately bounded tab/origin
  registry, independent of protected-birthday markers and components; PAN/CVC
  remain global). At inspected `upstream/main`
  (`226eeeb4c21ca6d9fb3880bf6aa3b9093f69530a`), upstream's vault fill registers every
  card secret through `register_vault_redaction_value`, and its `agent/redact.py` replaces
  each registered value as an unbounded substring across model-facing output; it has no
  scoped card equivalent. No matching issue or PR in the upstream `vault card redaction`
  tracker search. Plus `mcp-elicitation-one-shot`, adopted from upstream
  [PR 118429](https://github.com/NousResearch/hermes-agent/pull/118429) at
  `7617f8ef5a95d3f653b1f9c8788bb6798f00cd55` (open, CI awaiting maintainer approval).
  Upstream batching [PR #116616](https://github.com/NousResearch/hermes-agent/pull/116616)
  now has [cooldown composition evidence](https://github.com/NousResearch/hermes-agent/pull/116616#issuecomment-5851006887).
  Batching alone is not equivalent to last-good reads and shared cooldown.
  The fork adaptation adds vault evaluation, preserves a no-session branch, and classifies
  404 by its tab-missing payload; revisit when upstream ships equivalent behavior.
- Adopted upstream sources, all open on 2026-09-19:
  [PR 114414](https://github.com/NousResearch/hermes-agent/pull/114414) at
  `d8a374630aef825ad3d86c1e41defa57a4874247` (Connect and secret-safe fills);
  [PR 109425](https://github.com/NousResearch/hermes-agent/pull/109425) at
  `988a691a1d122561dc3809840357090b27612287` (shadow DOM);
  [PR 109456](https://github.com/NousResearch/hermes-agent/pull/109456) at
  `90a17768fd85cc40153a2dbcc2d8f21f2f6dc748` (`--vault` selector).
- Surfaces: `tools/browser_camofox*.py`, `tools/browser_tool.py`, `toolsets.py`,
  `agent/vault_login_classifier.py`, `agent/vault_backends/`, `tools/browser_vault_tool.py`.

## Vault OTP and checkout hardening

- `vault-origin-aliases` also governs authenticator codes: resolve a handle's login
  metadata and exact allowed origins before minting an OTP; alias-only origins use the
  password-fill consent/refusal cache and revalidate config after consent. Re-read the
  live page origin after inspection; never authorize the requested or stale focus origin.
  Keep the checked origin in the atomic write script, including after a user-code wait.
- `vault-card-redaction-scope` keeps PAN/CVC global and low-entropy card metadata scoped.
  Register canonical PAN digits even when the manager stores spaces/dashes, then redact
  known PANs with whitespace/dash formatting without broadening short CVC matching.
- `slice-9-vault-op-cards` ignores issue/start/valid-from date heuristics despite MM/YY
  placeholders and permits masked password-type CVV only when classified as `cc-csc`.
- Narrow fixes adapted from open upstream PRs
  [128194](https://github.com/NousResearch/hermes-agent/pull/128194) at
  `d0761c1092601b685c77259c7e4c966a7852cbe6` (OTP origin and stale navigation),
  [136639](https://github.com/NousResearch/hermes-agent/pull/136639) at
  `227a3f196dbeac096d419cd8dc901f1ecd182995` (PAN variants and issue dates), and
  [134723](https://github.com/NousResearch/hermes-agent/pull/134723) at
  `0811fe95947d932d01470f1b6b614485470f079f` (masked CVV). Inspection pinned released
  upstream/main to `1fd18277267152893a8a24792b79213e7ca3f899`; these fixes were not
  present there. Retire the adaptations only when released upstream satisfies both the
  exact-origin alias-consent contract and this fork's scoped card redaction contract.
- Regression: `tests/tools/test_browser_vault_otp_origin.py` (registered handler, synthetic
  manager, isolated home) and `tests/tools/test_browser_vault_manager_card.py` (fill boundary,
  PAN formatting, issue dates and masked CVV). Roll back the bundle's small commits bearing
  the existing identities; do not retire the surrounding fork features.

## Direct typed-card privacy

Fork patch identity: `browser-typed-card-privacy` (fork-only). Direct
`browser_type` registers PANs before either transport injects them. CVC and
expiry require the existing checkout field classifier and stay scoped to the
filled session/origin; standalone matching values on other pages remain usable.
This does not authorize a payment, change secret-source policy, or remove the
accepted model-context/session-record exposure of direct entry.

The existing browser egress boundary scrubs registered strings and numeric
leaves even without scoped components, preserving element refs and unrelated
ordinals. Agent-browser fills send literal input through batch stdin, never
argv or a staging file. CLI output is bounded in memory; inherited daemon
handles are drained without waiting for daemon exit or retaining late output.
Raw stdout/stderr and malformed/timeout diagnostics are not logged.

- Candidates accepted by this owner include compact `MMYY` or `MMYYYY` (four or
  six ASCII digits with a valid month) and slash-separated `MM/YY` or `MM/YYYY`.
  Entries register their raw spelling plus month/year components before injection.
  The shared `agent/redact.py` owner derives equivalent matches from each validated
  `expiry` composite at egress, rather than registering generated strings that would
  consume the bounded registry and evict unrelated entries. Accepted composites use
  ASCII digits, a month from 1 through 12, and a 2- or 4-digit year, separated
  by a slash with optional whitespace or compact with a padded month. Matching
  covers padded/unpadded months, slash spacing and compact forms, retaining the
  original year or its 2-digit suffix without inferring a century. Numeric leaves
  use the existing integer/float normalization, including lost leading zeros.
  Whole-token composite matches precede component masks so a month/year cannot
  partially consume the expiry first. Invalid composites retain literal masking
  without inferred equivalents. Profile, task, origin and cleanup filtering remain
  unchanged, as does literal backend input. Labels such as `Expiration date`,
  `Expiration (MM/YY)`, and `MM/YY` already share the checkout classifier; issue
  dates, search fields and order numbers still do not register card metadata.

Verify with `scripts/run_tests.sh tests/tools/test_browser_typed_card_privacy.py
 tests/tools/test_browser_typed_expiry_privacy.py
 tests/tools/test_browser_typed_card_expiry.py tests/tools/test_browser_open_timeout.py
 tests/agent/test_browser_output_egress.py` and the browser transport, cleanup,
redaction and PM fixture regressions. Windows pipe behavior needs the native
Windows-marked test; macOS does not qualify that branch. No live account or
card is required. Retire when released upstream preserves this transport and
egress contract; roll back this patch as a unit, not the existing vault policy
or protected-field guards.

## Verification

Keyed MCP trust consent accepts explicit Once, Session or Always and persists
only its offered approval key. Unkeyed elicitation remains Once/Deny only.
Unsupported broader answers leave gateway requests pending and decline in the
CLI, never recording or granting a broader authorization. The keyed acceptance
path must not reuse the unkeyed one-shot response filter.

Contract tests: `tests/tools/test_mcp_trust_approval_scope.py`,
  `tests/gateway/test_mcp_consent_scope.py`, `tests/tools/test_mcp_trust_gating.py`.

`scripts/run_tests.sh` on `tests/tools/test_browser_camofox_accounts.py`,
`tests/agent/test_vault_connect.py`, `tests/agent/test_vault_backends.py`,
`tests/agent/test_vault_onepassword_selector.py`, `tests/agent/test_vault_onepassword_cards.py`,
`tests/agent/test_vault_onepassword_subprocess.py` (real subprocess, fake `op`),
`tests/agent/test_vault_protected_fields.py`,
`tests/agent/test_vault_onepassword_accounts.py` (multi-account, real config + fake `op`),
`tests/agent/test_vault_onepassword_listing_quota.py` (counts `op` calls per list and fill),
`tests/agent/test_onepassword_secrets.py` (last-good fallback, error classification,
first-429 stop and cross-process cooldown),
`tests/tools/test_browser_vault.py`, `tests/tools/test_browser_vault_manager_card.py`,
`tests/tools/test_browser_vault_remember.py`, and
`tests/tools/test_vault_shadow_dom_live.py` (real headless Chrome), and for card consent
`tests/gateway/test_mcp_consent_scope.py` and `tests/tools/test_mcp_trust_gating.py`. Check for synthetic
`198.18.0.0/15` DNS answers before attributing a browser fixture failure to a regression.

Direct typing classifies textbox, spinbutton, combobox and select roles through
the shared checkout classifier. A standalone `CID` label is card-code evidence;
an ambiguous `cid` DOM id/name alone is not, and `autocomplete=cc-csc` remains
authoritative. Keep `test_checkout_cvc_targeting.py`, `test_browser_typed_card_origin.py`,
and the typed-card privacy/expiry suites in the focused regression matrix.

## Retirement and rollback

Retire each adopted patch when its PR or an equivalent merges upstream and the candidate
tag includes it. Retire named accounts and `slice-8-camofox-visible-handoff` when released upstream
supports equivalent named visible shared-window selection and tab adoption. At cutover,
move the server's old profiles onto Hermes's derived userIds before invoking handoff;
Hermes never maps or migrates them. The
shadow-DOM commit touches only `agent/vault_login_classifier.py`,
`tools/browser_vault_tool.py`, and vault tests; revert it alone to roll back. Retire the
card listing when a released upstream lists manager cards with equivalent per-fill
confirmation; the card commit touches only `agent/vault_backends/onepassword.py`, the
no-origin branch of `browser_vault_fill`, and vault tests. Retire `vault-op-multi-account`
when a released upstream lists logins from several 1Password accounts with per-account
token isolation; its commit touches only `agent/vault_backends/`, the vault tool's
browser-account check, `get_session_account`, the config default, docs, and its test file.
Retire `op-quota-resilience` when a released upstream serves last-good 1Password secrets
on transient failures with a finite explicit maximum age. The default maximum total age
is 24 hours, configurable with `cache_max_stale_seconds`; zero disables stale fallback.
Tests cover expiry, disabled fallback and non-finite input through the registered source.
The existing identity fingerprint and first-rate-limit cooldown remain unchanged.
Its commit touches only `agent/secret_sources/`,
`agent/vault_backends/onepassword.py`, and 1Password tests.
Retire `mcp-elicitation-one-shot` when PR 118429 or an equivalent ships in a released tag.
Retire `vault-card-redaction-scope` only after a released upstream tag scopes low-entropy
card metadata to the filled tab and origin with whole-token matching while keeping PAN/CVC
redacted globally. The fork does not register formatted PAN variants (spaced/dashed): those
would add global values without evidence the current fill writes them; revisit if a checkout
normalizes the number. Retire `vault-payment-consent-order` when a released upstream prompts for a card only after
finding fillable card targets and writes only targets stamped after consent. Its commit
touches only the payment branch of `browser_vault_fill`, the manager-card tests and this unit.
