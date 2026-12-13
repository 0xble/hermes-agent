"""CLI handlers for ``hermes secrets onepassword ...``.

Hermes resolves 1Password through ``onepass``, which drives the official ``op`` CLI and holds
each account's token binding. Neither is auto-installed: Hermes expects an installed,
authenticated ``onepass`` and never downloads one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.panel import Panel

from agent.secret_sources import onepassword as op_src
from hermes_cli._secrets_common import (
    arg,
    cfg_str,
    cli_version,
    console_safe,
    disable_secret_source,
    flag,
    print_status_panel,
    print_table,
    register_subcommands,
    require_enabled,
    rotate_token,
    section_cfg,
    yn,
)
from hermes_cli.config import get_env_path, load_config, save_config, save_env_value

_DEFAULT_TOKEN_ENV = "OP_SERVICE_ACCOUNT_TOKEN"
_DOCS_URL = "https://github.com/0xble/onepass"

# Old name kept bound: tests call ``onepassword_secrets_cli._op_version`` directly.
_op_version = cli_version


def _op_cfg() -> dict:
    return section_cfg(load_config(), "onepassword")


def _op_cfg_for_write(cfg: dict) -> dict:
    return cfg.setdefault("secrets", {}).setdefault("onepassword", {})


def _references(op_cfg: dict) -> dict:
    env = op_cfg.get("env")
    return env if isinstance(env, dict) else {}



def register_cli(parent_parser: argparse.ArgumentParser) -> None:
    """Attach the ``onepassword`` subcommand tree to a parent parser."""
    register_subcommands(parent_parser, "secrets_op_command", (
        ("setup", "Verify the op CLI, set account / token env var, and enable", cmd_setup, (
            arg("--account", "1Password account shorthand or sign-in address (op --account)"),
            arg("--token-env", f"Env var holding a service-account token (default {_DEFAULT_TOKEN_ENV})"),
            arg("--token", "Service-account token to store in .env non-interactively"),
            arg("--binary-path", "Absolute path to the op binary (skips PATH lookup)"),
        )),
        ("status", "Show config + op binary + references", cmd_status, ()),
        ("token", "Rotate the service-account token: validate and store it in .env", cmd_token, (
            arg("--token", "Provide the new token non-interactively (default: masked prompt)"),
            flag("--no-verify", "Store without probing 1Password first (not recommended)"),
        )),
        ("set", "Map an env var to an op:// reference", cmd_set, (
            arg("env_var", "Environment variable name, e.g. OPENAI_API_KEY"),
            arg("reference", "1Password reference, e.g. op://Private/OpenAI/api key"),
        )),
        ("remove", "Remove an env-var → reference mapping", cmd_remove, (
            arg("env_var", "Environment variable name to unmap"),
        )),
        ("sync", "Resolve references now and report what changed", cmd_sync, (
            flag("--apply", "Actually export resolved values into the current shell (default: dry-run)"),
        )),
        ("disable", "Turn off the 1Password integration", cmd_disable, ()),
    ))


def cmd_setup(args: argparse.Namespace) -> int:
    console = Console()
    console.print(
        Panel.fit(
            "[bold]1Password secret source setup[/bold]\n\n"
            "Hermes resolves [cyan]op://vault/item/field[/cyan] references through your\n"
            "already-installed, already-authenticated `onepass` CLI.\n\n"
            f"Don't have it yet? Install + sign in: [cyan]{_DOCS_URL}[/cyan]",
            border_style="cyan",
        )
    )

    cfg = load_config()
    op_cfg = _op_cfg_for_write(cfg)

    console.print()
    console.print("[bold]Step 1[/bold]  Locate onepass")
    binary_path = (args.binary_path or op_cfg.get("binary_path", "") or "").strip()
    binary = op_src.find_onepass(binary_path)
    if binary is None:
        console.print(
            f"  [red]✗ {binary_path} is not an executable onepass binary.[/red]"
            if binary_path
            else "  [red]✗ onepass not found on PATH.[/red]"
        )
        console.print(f"  Install onepass: {_DOCS_URL}")
        return 1
    console.print(f"  [green]✓[/green] {binary}  ({_op_version(binary)})")
    if binary_path:
        op_cfg["binary_path"] = binary_path

    if args.account and args.account.strip():
        op_cfg["account"] = args.account.strip()
        console.print(f"  Account: [cyan]{op_cfg['account']}[/cyan]")

    console.print()
    console.print("[bold]Step 2[/bold]  Authentication")
    token_env = (args.token_env or op_cfg.get("service_account_token_env") or _DEFAULT_TOKEN_ENV).strip()
    op_cfg["service_account_token_env"] = token_env

    token = (args.token or "").strip()
    if token:
        save_env_value(token_env, token)
        os.environ[token_env] = token
        console.print(f"  [green]✓[/green] service-account token stored in {get_env_path()} as {token_env}")
    elif os.environ.get(token_env):
        console.print(f"  [green]✓[/green] using service-account token from {token_env}")
    else:
        who = _op_whoami(binary, op_cfg.get("account", ""))
        if who:
            console.print(f"  [green]✓[/green] using onepass's stored binding ({console_safe(who)})")
        else:
            console.print(
                "  [yellow]onepass could not authenticate this account.[/yellow]\n"
                "  Store its token with [cyan]onepass auth set <account>[/cyan] or set a "
                f"service-account token in {token_env}, then re-run status."
            )

    op_cfg["enabled"] = True
    op_cfg.setdefault("env", {})
    op_cfg.setdefault("cache_ttl_seconds", 300)
    op_cfg.setdefault("override_existing", True)
    save_config(cfg)

    console.print()
    console.print("[green]✓ 1Password secret source is enabled.[/green]")
    console.print(
        "  Map credentials:  [cyan]hermes secrets onepassword set OPENAI_API_KEY "
        "\"op://Private/OpenAI/api key\"[/cyan]\n"
        "  Preview:          [cyan]hermes secrets onepassword sync[/cyan]\n"
        "  Status:           [cyan]hermes secrets onepassword status[/cyan]"
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    console = Console()
    op_cfg = _op_cfg()

    enabled = bool(op_cfg.get("enabled"))
    account = cfg_str(op_cfg, "account")
    token_env = op_cfg.get("service_account_token_env", _DEFAULT_TOKEN_ENV)
    binary_path = cfg_str(op_cfg, "binary_path")
    references = _references(op_cfg)
    token_set = bool(os.environ.get(token_env))

    binary = op_src.find_onepass(binary_path)

    print_status_panel(console, "1Password secret source", (
        ("Enabled", yn(enabled)),
        ("Account", account or "[dim]default[/dim]"),
        ("Token env var", token_env),
        ("Token in env", yn(token_set)),
        ("Override existing", yn(bool(op_cfg.get("override_existing", True)))),
        ("Cache TTL (s)", str(op_cfg.get("cache_ttl_seconds", 300))),
        ("onepass binary", f"{binary} ({_op_version(binary)})" if binary else "[yellow]not found[/yellow]"),
        ("References", str(len(references))),
    ))

    if references:
        print_table(console, (("Env var", {"style": "cyan"}), "Reference"),
                    ((name, str(references[name])) for name in sorted(references)))

    if not enabled:
        console.print("\n  Run [cyan]hermes secrets onepassword setup[/cyan] to enable.")
        return 0
    if binary and not token_set:
        who = _op_whoami(binary, account)
        if who:
            console.print(f"\n  [green]onepass identity:[/green] {console_safe(who)}")
        else:
            console.print(
                f"\n  [yellow]onepass could not authenticate and {token_env} is unset — "
                "Hermes will warn and skip 1Password on next startup.[/yellow]"
            )
    if not references:
        console.print(
            "\n  [yellow]No references mapped yet.[/yellow]  Add one: "
            "[cyan]hermes secrets onepassword set ENV_VAR \"op://…\"[/cyan]"
        )
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    console = Console()
    # Backend validator keeps CLI and startup in agreement; store the validated/stripped value.
    valid, warnings = op_src._validate_references({args.env_var: args.reference})
    if args.env_var not in valid:
        for w in warnings:
            console.print(f"[red]{console_safe(w)}[/red]")
        return 1

    cfg = load_config()
    op_cfg = _op_cfg_for_write(cfg)
    if not isinstance(op_cfg.get("env"), dict):
        op_cfg["env"] = {}
    op_cfg["env"][args.env_var] = valid[args.env_var]
    save_config(cfg)
    console.print(f"[green]✓[/green] mapped [cyan]{args.env_var}[/cyan] → {valid[args.env_var]}")
    if not op_cfg.get("enabled"):
        console.print(
            "  [yellow]Note: the integration is disabled — run "
            "[cyan]hermes secrets onepassword setup[/cyan] to turn it on.[/yellow]"
        )
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    console = Console()
    cfg = load_config()
    op_cfg = _op_cfg_for_write(cfg)
    env_map = op_cfg.get("env")
    if not isinstance(env_map, dict) or args.env_var not in env_map:
        console.print(f"[yellow]{args.env_var} is not mapped.[/yellow]")
        return 1
    del env_map[args.env_var]
    save_config(cfg)
    console.print(f"[green]✓[/green] removed mapping for [cyan]{args.env_var}[/cyan]")
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    """Rotate the service-account token: verify through onepass (unless ``--no-verify``) and
    only then persist to .env, so a bad paste never bricks the working token."""
    console = Console()
    op_cfg = _op_cfg()
    token_env = op_cfg.get("service_account_token_env", _DEFAULT_TOKEN_ENV)
    account = cfg_str(op_cfg, "account")
    binary_path = cfg_str(op_cfg, "binary_path")

    def verify(token: str) -> bool:
        binary = op_src.find_onepass(binary_path)
        if binary is None:
            console.print(
                f"[red]onepass not found — install it ({_DOCS_URL}) or "
                "re-run with --no-verify to store anyway.[/red]"
            )
            return False
        console.print("Verifying with `onepass account show`…")
        who = _op_whoami(binary, account, token_value=token)
        if who is None:
            console.print("[red]✗ New token was rejected by onepass — nothing was changed.[/red]")
            return False
        console.print(f"[green]✓ Token accepted[/green] ({console_safe(who)}).")
        return True

    return rotate_token(
        console, args.token, token_env,
        flag="--token",
        intro=(
            "Create a new service-account token at "
            "https://my.1password.com → Developer → Service Accounts.\n"
        ),
        prompt=f"Paste new token ({token_env}): ",
        verify=None if args.no_verify else verify,
        save=save_env_value, env_path=get_env_path, clear_caches=op_src.clear_caches,
        disabled_note=None if op_cfg.get("enabled") else (
            "[yellow]Note: the 1Password integration is currently disabled — "
            "run `hermes secrets onepassword setup` to turn it on.[/yellow]"
        ),
    )


def cmd_sync(args: argparse.Namespace) -> int:
    console = Console()
    op_cfg = _op_cfg()
    if not require_enabled(console, op_cfg, "1Password", "onepassword"):
        return 1

    references = _references(op_cfg)
    if not references:
        console.print(
            "[yellow]No op:// references configured.  Add one with "
            "`hermes secrets onepassword set ENV_VAR \"op://…\"`.[/yellow]"
        )
        return 0

    account = cfg_str(op_cfg, "account")
    token_env = op_cfg.get("service_account_token_env", _DEFAULT_TOKEN_ENV)
    binary_path = cfg_str(op_cfg, "binary_path")

    # --apply uses the startup code path so the skip/override/token-guard policy lives in one place.
    if args.apply:
        result = op_src.apply_onepassword_secrets(
            enabled=True,
            env=references,
            account=account,
            service_account_token_env=token_env,
            binary_path=binary_path,
            override_existing=bool(op_cfg.get("override_existing", True)),
            cache_ttl_seconds=0,  # an explicit sync always resolves fresh
        )
        if result.error:
            console.print(f"[red]{console_safe(result.error)}[/red]")
            return 1
        print_table(
            console, (("Env var", {"style": "cyan"}), "Action"),
            [(name, "[green]exported[/green]") for name in sorted(result.applied)]
            + [(name, "[dim]skipped (already set / token var)[/dim]") for name in sorted(result.skipped)],
            result.warnings,
        )
        console.print(f"\n  [green]Exported {len(result.applied)} secret(s) into current process.[/green]")
        return 0

    # Dry-run: resolve fresh (no cache) and preview, mutating nothing.
    try:
        secrets, warnings = op_src.fetch_onepassword_secrets(
            references=references,
            account=account,
            token_env=token_env,
            binary_path=binary_path,
            use_cache=False,
        )
    except RuntimeError as exc:
        console.print(f"[red]{console_safe(str(exc))}[/red]")
        return 1

    override = bool(op_cfg.get("override_existing", True))

    def action(name: str) -> str:
        if name == token_env:
            return "[dim]skip (token var)[/dim]"
        if name not in secrets:
            return "[red]unresolved (see warnings)[/red]"
        already = bool(os.environ.get(name))
        if already and not override:
            return "[dim]skip (already set)[/dim]"
        return "[green]would export[/green]" + (" (overrides)" if already else "")

    print_table(console, (("Env var", {"style": "cyan"}), "Action"),
                ((name, action(name)) for name in sorted(references)), warnings)
    console.print(
        "\n  This was a dry-run — references resolve automatically on the next "
        "[cyan]hermes[/cyan] invocation.  Re-run with [cyan]--apply[/cyan] to export "
        "into the current shell instead."
    )
    return 0


def cmd_disable(args: argparse.Namespace) -> int:
    return disable_secret_source(
        "onepassword",
        "[green]Disabled.[/green]  1Password references will NOT be resolved on the "
        "next Hermes invocation.\n"
        "  Your reference mappings are left in config.yaml — remove them with "
        "[cyan]hermes secrets onepassword remove ENV_VAR[/cyan] if you no longer "
        "need them.",
    )


_UUID_RE = re.compile(r"^[A-Za-z0-9]{6,64}$")


def _identity_label(stdout: str) -> Optional[str]:
    """The probe's proof of authentication: a JSON object naming a live account (an account UUID
    plus an email or account URL). Anything else proves nothing and is never echoed."""
    try:
        row = json.loads(stdout or "")
    except ValueError:
        return None
    if not isinstance(row, dict):
        return None
    account_uuid, email, url = (row.get(k) for k in ("account_uuid", "email", "url"))
    if not (isinstance(account_uuid, str) and _UUID_RE.fullmatch(account_uuid)):
        return None
    # Never echo a provider diagnostic disguised as an identity, even if the
    # other field is valid. Account URLs are sign-in origins, not arbitrary URLs.
    if email not in (None, "") and not (
        isinstance(email, str) and len(email) <= 254 and
        re.fullmatch(r"[A-Za-z0-9._%+~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", email)
    ):
        return None
    if url not in (None, "") and not (
        isinstance(url, str) and len(url) <= 254 and
        re.fullmatch(r"(?:https://)?[a-zA-Z0-9-]+\.1password\.(?:com|ca|eu)/?", url)
    ):
        return None
    return email or url or None


def _op_whoami(binary: Path, account: str, *, token_value: str = "") -> Optional[str]:
    """Short identity string if onepass can authenticate ``account``, else None.

    ``onepass account show`` proves the live identity against the account's registry entry.
    Normally onepass uses its stored binding for the account. ``token_value`` probes a candidate
    token instead: onepass then runs with an empty private home, so no stored binding can stand
    in for the candidate, and the caller's environment is untouched. A response that does not
    name a live account is a failure, and its contents are never returned."""
    try:
        account_key = op_src.canonical_account(binary, account, default=os.environ.get("ONEPASSWORD_ACCOUNT", ""))
    except RuntimeError:
        return None
    cmd = [str(binary), "--account", account_key, "account", "show", "--json"]
    env = op_src._onepass_child_env(token_value or os.environ.get(op_src._DEFAULT_TOKEN_ENV, ""))
    with tempfile.TemporaryDirectory(prefix="hermes-onepass-probe-") as private_home:
        if token_value:
            env.pop("ONEPASSWORD_CACHE", None)
            env["ONEPASSWORD_HOME"] = private_home
        try:
            res = subprocess.run(
                cmd, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
                check=False, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
    if res.returncode != 0:
        return None
    return _identity_label(res.stdout)
