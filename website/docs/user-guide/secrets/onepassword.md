# 1Password

Resolve provider API keys from [1Password](https://1password.com/) at process startup instead of storing them in plaintext inside `~/.hermes/.env`. You keep your keys as 1Password items and reference them by `op://vault/item/field`; rotating a credential becomes a single change in 1Password.

## How it works

1. You install [`onepass`](https://github.com/0xble/onepass), which drives the official [1Password CLI](https://developer.1password.com/docs/cli/get-started/) (`op`), and register your accounts with it. Each account authenticates with its **service-account token**, stored by `onepass auth` or supplied in the environment.
2. You map environment-variable names to `op://` references in `~/.hermes/config.yaml`.
3. Every time `hermes` (or the gateway, or a cron job) starts, after `~/.hermes/.env` has loaded, Hermes resolves the references in one `onepass secrets run` call and sets the values into `os.environ`. References already in your onepass manifest are served from its local cache with no 1Password call; the rest are read live in one batch.
4. By default Hermes **overrides** values already in your environment, so 1Password is the source of truth — rotate a credential once and every Hermes process picks it up on next start. Flip `override_existing: false` if you want `.env` to win instead.

Hermes never authenticates on your behalf and never downloads `onepass` or `op`, and its own code never starts `op`: every 1Password read, at startup and in the browser vault, goes through `onepass`. If `onepass` is missing, an account cannot authenticate, or a reference is wrong, Hermes prints a one-line warning and continues with whatever credentials `.env` already had — it never blocks startup.

## Authentication

Create a service account in 1Password, grant it read access to the relevant vaults, and give its token to onepass with `onepass auth`. onepass checks each account's live identity against its registry entry before it reads anything. When onepass has no stored token for the account, Hermes passes the token from `OP_SERVICE_ACCOUNT_TOKEN` (or the configured `service_account_token_env`) instead. The token is the credential — treat it like any other bearer token.

## Bootstrap token

When you authenticate with a **service-account token**, that token is itself the bootstrap credential Hermes needs *before* it can resolve any `op://` reference. It must be present in `os.environ` of every process that resolves secrets — including cron jobs (`kanban.dispatch_in_gateway: false`), subprocess invocations, CLI runs, macOS launchd agents, and Docker containers — not just the interactive gateway. There are three ways to make it available, in order of precedence:

1. **In `~/.hermes/.env` (recommended).** `hermes secrets onepassword setup --token <token>` writes the token to `~/.hermes/.env`, exactly like Bitwarden's `BWS_ACCESS_TOKEN`. Because `load_hermes_dotenv()` always loads `.env`, the token is available everywhere with zero extra setup. This is the simplest reliable option.

2. **In `~/.hermes/.op.env` (gitignored).** If you'd rather keep the service-account token out of `.env` — for example so `.env` can be checked into a private dotfiles repo while the token stays out of version control — place it in `~/.hermes/.op.env`:

   ```bash
   echo 'OP_SERVICE_ACCOUNT_TOKEN=ops_...' > ~/.hermes/.op.env
   chmod 600 ~/.hermes/.op.env
   ```

   Hermes auto-loads `.op.env` at startup, **after** `.env`, and **never** overrides a token already present in the environment. `.op.env` is gitignored so the token never enters a committed file.

3. **Via systemd `EnvironmentFile` (Linux gateway).** If you run the gateway under systemd, you can inject the token directly into the service environment:

   ```ini
   [Service]
   EnvironmentFile=-/home/youruser/.hermes/.op.env
   ```

   A token injected this way takes precedence — Hermes detects that `OP_SERVICE_ACCOUNT_TOKEN` is already set and skips loading `.op.env` entirely.

If the token is reachable only through an interactive shell (exports in `.bashrc`, etc.), it will **not** be inherited by cron jobs or freshly spawned subprocesses, and those contexts will log a warning and fall back to whatever credentials `.env` already held. Use one of the three options above, or a token stored with `onepass auth`, for any non-interactive workload.

## Setup

### 1. Install onepass and register your account

Install the [1Password CLI](https://developer.1password.com/docs/cli/get-started/) and [`onepass`](https://github.com/0xble/onepass), then confirm onepass can authenticate the account:

```bash
onepass registry list
onepass --account personal account show
```

### 2. Enable the integration

```bash
hermes secrets onepassword setup
```

This verifies `onepass` is on `PATH` (or use `--binary-path`), records your account/token settings, checks that onepass can authenticate, and flips `secrets.onepassword.enabled: true`. Non-interactive flags:

```bash
hermes secrets onepassword setup \
  --account my.1password.com \
  --token-env OP_SERVICE_ACCOUNT_TOKEN \
  --token "$OP_SERVICE_ACCOUNT_TOKEN"
```

### 3. Map your credentials

The reference format is `op://<vault>/<item>/<field>`:

```bash
hermes secrets onepassword set OPENAI_API_KEY    "op://Private/OpenAI/api key"
hermes secrets onepassword set ANTHROPIC_API_KEY "op://Private/Anthropic/credential"
```

### 4. Preview and confirm

```bash
hermes secrets onepassword sync     # dry-run: resolve now, show what would apply
hermes secrets onepassword status   # config + binary + references + auth
```

From now on, every `hermes` invocation resolves the references at startup. You'll see a one-line summary in stderr the first time secrets are applied in a process.

## CLI

| Command | What it does |
|---|---|
| `hermes secrets onepassword setup` | Verify `onepass`, set account / token env var, enable |
| `hermes secrets onepassword status` | Show config, binary, auth, and configured references |
| `hermes secrets onepassword token` | Rotate the service-account token: validate it through `onepass account show` (with no stored binding standing in for it), then store it in `.env` |
| `hermes secrets onepassword set ENV_VAR "op://…"` | Map an env var to a reference (stored stripped + validated) |
| `hermes secrets onepassword remove ENV_VAR` | Drop a mapping |
| `hermes secrets onepassword sync` | Dry-run: resolve references now and show what would apply |
| `hermes secrets onepassword sync --apply` | Resolve and export into the current shell's environment |
| `hermes secrets onepassword disable` | Flip `enabled: false`; leaves mappings in place |

`op` and `1password` are accepted as aliases for `onepassword`.

## Configuration

Defaults in `~/.hermes/config.yaml`:

```yaml
secrets:
  onepassword:
    enabled: false
    env:
      OPENAI_API_KEY: "op://Private/OpenAI/api key"
      ANTHROPIC_API_KEY: "op://Private/Anthropic/credential"
    account: ""
    service_account_token_env: OP_SERVICE_ACCOUNT_TOKEN
    binary_path: ""
    cache_ttl_seconds: 300
    override_existing: true
```

| Key | Default | What it does |
|---|---|---|
| `enabled` | `false` | Master switch. When false, `onepass` is never invoked. |
| `env` | `{}` | Mapping of env-var name → `op://vault/item/field` reference. Entries whose name isn't a valid env-var name, or whose value isn't an `op://` reference, are skipped with a warning. |
| `account` | `""` | Any name onepass's registry knows for the account: its key (`personal`), sign-in address (`my.1password.com`), selector, UUID or email. Hermes maps it to the canonical key with `onepass registry list` (a local read, no 1Password call). A name the registry does not know fails closed instead of falling back to another account. Empty uses onepass's default account. |
| `service_account_token_env` | `OP_SERVICE_ACCOUNT_TOKEN` | Env var Hermes reads the service-account token from when onepass has no stored token for the account. Its value is passed to the `onepass` child as `OP_SERVICE_ACCOUNT_TOKEN`. |
| `binary_path` | `""` | Absolute path to `onepass`. When set, it is used verbatim and `PATH` is **not** consulted — pin this to avoid trusting whatever `onepass` appears first on `PATH`. |
| `cache_ttl_seconds` | `300` | How long resolved values are reused (in-process and on disk). Set to `0` to disable **both** cache layers — no values are written to disk at all. |
| `cache_max_stale_seconds` | `86400` | Maximum total age of last-good values served during a network failure, timeout or rate limit. Set to `0` to disable stale fallback. Non-finite or invalid values use the finite default. This does not extend the ordinary cache TTL or refresh a cached timestamp. |
| `override_existing` | `true` | When true, resolved values overwrite anything already in env (so rotation takes effect). Flip to `false` to let `.env` / shell exports win; those references are then skipped *before* `onepass` is invoked. |

## Failure modes

1Password never blocks Hermes startup. If anything goes wrong you'll see a one-line warning in stderr and Hermes continues:

| Symptom | Cause | Fix |
|---|---|---|
| `onepass was not found on PATH` | `onepass` not installed / not on PATH | Install it, or set `secrets.onepassword.binary_path` |
| `… is not registered with onepass` | `account` names no registry entry | Use a name `onepass registry list` shows |
| `onepass secrets run failed for 'op://…': …` | Expired token or no vault access | Run `hermes secrets onepassword token` to replace the service-account token, or grant the service account access |
| `… returned an empty value for 'op://…'` | The referenced field exists but is empty | Fix the item/field in 1Password (an empty value is never applied — your existing env var is left intact) |
| `… is not an op:// secret reference` | A mapping value isn't an `op://` reference | Re-set it with the correct `op://vault/item/field` form |
| `onepass … timed out` | Network blocked or 1Password slow | Check connectivity |

Startup warnings now include a `→` remediation line telling you exactly which command fixes the failure.

## Caching

Successful, complete pulls are cached in-process and on disk at `<hermes_home>/op_cache.json` (written atomically, mode `0600`), so back-to-back short-lived `hermes` invocations don't call onepass again for every reference. Behind it, onepass's own manifest cache serves exact matches without a 1Password call. The cache:

- stores only resolved secret **values** — never the service-account token or any raw auth material (auth is fingerprinted into the cache key);
- is invalidated when the token, account, or the set of references change;
- is **not** written when a pull had any per-reference error, so a transient auth failure isn't frozen in for the TTL;
- is fully disabled — reads *and* writes — when `cache_ttl_seconds: 0`.

## Security notes

- A 1Password service-account token can read every secret the account has access to. Store it in `~/.hermes/.env` (not `config.yaml`), and revoke + regenerate from 1Password if it leaks.
- Hermes refuses to let a resolved value overwrite the token env var itself, even with `override_existing: true`.
- `OP_SERVICE_ACCOUNT_TOKEN` is stripped from the processes the agent and its tools spawn (terminal, `execute_code`, background processes, cron scripts, CLI helpers). `terminal.env_passthrough` and skill `required_environment_variables` cannot re-allow it, so `op` run by the agent never sees the token. Hermes's own processes for the same profile still get it: its `onepass` child, a gateway it starts or restarts, and `key_cmd` helpers. To run `op` with the service account yourself, use your own shell.
- The `onepass` child gets a minimal allowlisted environment (the token, `PATH`/`HOME`, onepass's `ONEPASSWORD_*` locations and the `op` config-location vars `OP_CONFIG_DIR`/`XDG_CONFIG_HOME`), not a copy of the full `os.environ`, so post-dotenv provider credentials aren't inherited by the child. Set `OP_CONFIG_DIR` when `~/.config` is not writable by the Hermes user (common in containers).
- References are validated to start with `op://` and passed to onepass in an env file, never on its command line.
- The browser vault reads a login's field shape live (never values) to pick the password, the first one-time-password field under any label, or a card's fields, then reads only those fields live by exact `op://<vault>/<item>/<field>` reference. One-time codes are minted on each request and never cached.

## When NOT to use this

- **Single-machine personal setups** where `~/.hermes/.env` is fine.
- **Air-gapped environments** that can't reach 1Password.
- **CI/CD** where an existing secrets-injection mechanism is already wired up — pick one path, not two.

The good case for this is multi-machine fleets, shared dev boxes, gateway VPSes, or anywhere you want centralized rotation and revocation across multiple Hermes installations.
