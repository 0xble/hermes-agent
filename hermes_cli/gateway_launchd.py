"""Gateway launchd (macOS LaunchAgent) backend: plist generation/refresh, bootstrap, start/stop/restart/status.

Extracted from ``hermes_cli/gateway.py``. Bodies read facade helpers through ``_gw()`` (late
binding on ``hermes_cli.gateway``) so the seams tests and callers patch on the facade keep
intercepting the moved code.
"""
from __future__ import annotations

from pathlib import Path
import contextlib
import json
import os
import shlex
import subprocess
import sys
import time
from xml.sax.saxutils import escape

from gateway.restart import LAUNCHD_GUI_EXIT_TIMEOUT_CLAMP_S

# Minimum seconds launchd waits between KeepAlive relaunches; written into the generated plist.
LAUNCHD_THROTTLE_INTERVAL_S = 30

from datetime import UTC

from hermes_cli import gateway_service_owner
from hermes_cli.gateway_launchd_lifetime import (
    configured_launchd_domain, migrate_launchd_domain, uninstall_launchd_lifetime,
)
from hermes_cli.gateway_launcher_viability import definition_launcher_failure

from agent.deadline import poll_until


def _gw():
    from hermes_cli import gateway  # late: the facade imports this module
    return gateway


def get_launchd_label() -> str:
    """Return the launchd service label, scoped per profile."""
    suffix = _gw()._profile_suffix()
    return f"ai.hermes.gateway-{suffix}" if suffix else "ai.hermes.gateway"


def get_launchd_slot_labels() -> tuple[str, str]:
    """Return the fixed active/standby launchd labels for the resolved Hermes home.

    The first label reuses the existing per-home/per-profile convention; the
    standby slot is its stable ``.b`` sibling. No generation is encoded in either
    label, so launchd supervision remains stable across releases.
    """
    active = get_launchd_label()
    return active, f"{active}.b"


def _probe_launchd_domain_for_label(label: str, *, budget=None) -> str:
    """Launchd domain managing ``label`` (uncached): ``gui/<uid>`` (Aqua), then ``user/<uid>``
    (Background/SSH), else the ``launchctl managername`` heuristic. Sibling profiles may live in
    different domains, so never reuse the cached ``_launchd_domain()`` for another label.
    ``budget(cap)`` returns each probe's timeout; a bounded caller passes its remaining deadline."""
    budget = budget or (lambda cap: cap)
    uid = os.getuid()  # windows-footgun: ok — POSIX launchd (macOS) helper, never invoked on Windows
    gui_domain, user_domain = f"gui/{uid}", f"user/{uid}"
    configured = configured_launchd_domain(label)
    if configured is not None:
        from hermes_cli.gateway_launchd_lifetime import _state
        for observed in (gui_domain, user_domain):
            loaded, _ = _state(subprocess.run, observed, label, timeout=budget(5))
            if loaded and observed != configured:
                from hermes_cli.gateway_command_errors import LaunchdServiceError
                raise LaunchdServiceError(f"{label} is loaded in {observed}, configured for {configured}; stop conflicting copy")
        return configured

    launchctl_errors = (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError)
    for domain in (gui_domain, user_domain):
        try:
            subprocess.run(["launchctl", "print", f"{domain}/{label}"], check=True, timeout=budget(5), capture_output=True)
            return domain
        except launchctl_errors:
            pass

    # Not loaded anywhere: Aqua → gui/<uid>; anything else (Background, loginwindow) → user/<uid>,
    # the pre-probing default and the recommended domain on macOS 26+.
    try:
        result = subprocess.run(["launchctl", "managername"], timeout=budget(5), **_gw()._CAPTURE_TEXT, check=False)
        if "Aqua" in (result.stdout or ""):
            return gui_domain
    except launchctl_errors:
        pass
    return user_domain


def _launchd_domain() -> str:
    """Domain managing the current profile's gateway; cached per process so start/stop/restart agree.

    See #40831, #23387.
    """
    # The cache lives on the facade: tests and callers reset ``hermes_cli.gateway._resolved_launchd_domain``.
    gw = _gw()
    if gw._resolved_launchd_domain is None:
        gw._resolved_launchd_domain = _probe_launchd_domain_for_label(gw.get_launchd_label())
    return gw._resolved_launchd_domain


# 125 ("Domain does not support specified action") and 3/113 ("Could not find service") all mean
# the job isn't loaded in the target domain: re-bootstrap the plist and retry.
_LAUNCHD_JOB_UNLOADED_EXIT_CODES = frozenset({3, 113, 125})


# 5 (EIO) / persistent 125 mean either a stale still-registered label (recoverable: bootout +
# bootstrap, which `_launchctl_bootstrap()` tries first) or a domain that genuinely can't manage
# services (macOS 26+). Only when the retry ALSO fails do callers degrade to a detached process.
# launchctl returns 5 ("Input/output error") or a persistent 125 in two very different situations, so exit 5
# is NOT on its own proof the domain is broken: 1. See #42914. 2. Here launchd cannot supervise the gateway
# at all and we degrade to a detached background process (the `nohup hermes gateway run` workaround). See
# #23387.
_LAUNCHCTL_DOMAIN_UNSUPPORTED_CODES = frozenset({5, 125})


def _launchd_error_indicates_unloaded(exc: subprocess.CalledProcessError) -> bool:
    """True when launchctl failed because the job isn't loaded (retry bootstrap)."""
    return exc.returncode in _LAUNCHD_JOB_UNLOADED_EXIT_CODES


def _launchctl_domain_unsupported(returncode: int) -> bool:
    """True when launchctl can't manage the domain even after a fresh bootstrap (macOS 26+) — degrade to detached."""
    return returncode in _LAUNCHCTL_DOMAIN_UNSUPPORTED_CODES


# EIO from `launchctl bootstrap` = label *already* registered (stale load); recoverable, not an unmanageable domain.
_LAUNCHCTL_BOOTSTRAP_EIO = 5


def _launchctl_bootstrap(domain: str, plist_path, label: str, *, timeout: float = 30) -> None:
    """Bootstrap a launchd job, recovering from a stale still-registered label (EIO 5). Without the
    bootout + retry that case is misread as an unmanageable domain and degrades to detached, silently
    losing auto-start and crash-restart.

    ``timeout`` is one wall-clock budget shared by the bootstrap, bootout and retry, so a caller with
    a bounded deadline (the guardian's rollback) is never overrun by the stale-label recovery."""
    deadline = time.monotonic() + max(float(timeout), 0.0)
    bootstrap = ["launchctl", "bootstrap", domain, str(plist_path)]

    def remaining() -> float:
        value = deadline - time.monotonic()
        if value <= 0:
            raise subprocess.TimeoutExpired(bootstrap, timeout)
        return value

    try:
        subprocess.run(bootstrap, check=True, timeout=remaining())
    except subprocess.CalledProcessError as exc:
        if exc.returncode != _LAUNCHCTL_BOOTSTRAP_EIO:
            raise
        # Stale registration — bootout the leftover label and bootstrap once more.
        # The leftover can still supervise the live gateway (`install --force` over a running service):
        # that SIGTERM is a reload, so mark the pid. Other labels (the guardian's) never get the marker.
        left = deadline - time.monotonic()
        if left > 0 and label == _gw().get_launchd_label():
            _mark_planned_gateway_restart(_gw()._launchctl_supervised_pid(label, timeout=min(left, 5.0)))
        # Captured: the bootout is best-effort (a drained job may already be
        # unloaded), so its expected 3/113/125 stderr must not leak to the terminal.
        subprocess.run(
            ["launchctl", "bootout", f"{domain}/{label}"],
            check=False, timeout=remaining(), **_gw()._CAPTURE_TEXT)
        subprocess.run(bootstrap, check=True, timeout=remaining())


def _launchd_reload_log_path() -> Path:
    """Path the launchd reload watchdog tails for persistent-orphan detection."""
    return _gw().get_hermes_home() / "logs" / "launchd-reload.log"


def _append_launchd_reload_log(message: str) -> None:
    """Append a timestamped line to the launchd reload log (best-effort)."""
    path = _launchd_reload_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        from datetime import datetime as _dt
        stamp = _dt.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


def _launchd_reload_budget() -> float:
    """Bootstrap retry window for a plist reload: the failure happens while the old gateway is still
    draining (default 180s), so size it to the drain timeout with a 30s floor."""
    return max(30.0, _gw()._get_restart_drain_timeout())


def _launchd_old_gateway_exit_budget() -> float:
    """How long a reload waits for the booted-out gateway to exit before bootstrapping.

    ``bootout`` SIGTERMs the old gateway and launchd SIGKILLs it at ``ExitTimeOut``, which the gui
    domain clamps to 60s, so it is always gone by then. Bootstrapping earlier starts a replacement
    that finds the host still owned, exits, and costs a full ``ThrottleInterval`` before launchd
    relaunches it. A zero drain budget does not shorten teardown, which still interrupts agents,
    kills tools and disconnects adapters."""
    return max(_launchd_reload_budget(), LAUNCHD_GUI_EXIT_TIMEOUT_CLAMP_S + 5.0)


def _launchctl_supervised_pid(label: str, *, timeout: float = 10, strict: bool = False) -> int | None:
    """PID launchd currently runs for ``label``, or None when it runs none. ``launchctl list`` exits 0 for
    a mere registered definition (``state = not running`` on macOS 26+), so a PID — not the exit code — is
    the answer. Domain-agnostic on purpose: ``launchctl print`` domain probes fail on macOS-26 per-user
    domains, which is why the invoking profile verifies through this and not ``_launchd_print_service_pid``.
    ``timeout`` lets a bounded caller (the guardian) pass the time left in its own deadline.
    ``strict`` preserves probe failures for callers that must diagnose unknown ownership."""
    try:
        domain = configured_launchd_domain(label)
        if domain is not None:
            from hermes_cli.gateway_launchd_lifetime import _state
            return _state(subprocess.run, domain, label, timeout=timeout)[1]
        result = subprocess.run(["launchctl", "list", label], check=False, timeout=timeout, **_gw()._CAPTURE_TEXT)
    except (subprocess.TimeoutExpired, OSError, RuntimeError) as exc:
        if strict:
            raise RuntimeError(f'cannot probe launchd supervised PID for {label}: {exc}') from exc
        return None
    if result.returncode != 0:
        return None
    return _gw()._parse_launchd_pid_from_list_output(result.stdout)


def _launchctl_label_supervising_process(label: str) -> bool:
    """True when launchd knows ``label`` AND runs a process for it."""
    return _gw()._launchctl_supervised_pid(label) is not None


def _retry_launchctl_bootstrap_until_registered(
    domain: str, plist_path, label: str, *, deadline: float
) -> bool:
    """Retry ``_launchctl_bootstrap`` until the label supervises a process or ``deadline`` passes. Under
    load bootstrap can fail even after bootout, during a drain (default 180s) — ~10s is too short."""
    attempt = 0
    while True:
        attempt += 1
        try:
            _gw()._launchctl_bootstrap(domain, plist_path, label, timeout=30)
            if _gw()._launchctl_label_supervising_process(label):
                return True
            outcome = f"exited 0 but {domain}/{label} has no supervised process (launchctl list)"
        except subprocess.CalledProcessError as exc:
            outcome = f"failed (rc={exc.returncode}) for {domain}/{label}"
        except subprocess.TimeoutExpired:
            outcome = f"timed out for {domain}/{label}"
        _gw()._append_launchd_reload_log(f"bootstrap attempt {attempt} {outcome} — retrying")
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


# launchd-unsupported marker: written when the domain can't be managed (exit 5/125, macOS 26+) so
# `launchd_status()` can explain missing supervision; cleared on successful bootstrap/kickstart.
def _launchd_unsupported_marker_path() -> Path:
    return _gw().get_hermes_home() / ".gateway-launchd-unsupported"


def _write_launchd_unsupported_marker() -> None:
    """Persist that launchd cannot supervise the gateway on this host."""
    from datetime import datetime, timezone
    payload = {
        "written_at": datetime.now(UTC).isoformat(),
        "reason": "launchd domain unsupported (exit 5/125)",
    }
    with contextlib.suppress(OSError):
        _launchd_unsupported_marker_path().write_text(json.dumps(payload), encoding="utf-8")


def _clear_launchd_unsupported_marker() -> None:
    """Clear the unsupported marker when launchd bootstrap succeeds."""
    with contextlib.suppress(OSError):
        _launchd_unsupported_marker_path().unlink(missing_ok=True)


def _launchd_unsupported_marker_exists() -> bool:
    return _launchd_unsupported_marker_path().exists()


def _gateway_run_command(*, interpreter: str | None = None) -> list[str]:
    from hermes_cli._launchers import runtime_command
    from hermes_constants import get_default_hermes_root
    # Every caller spawns an UNSUPERVISED child, which follows the sticky active_profile unless a
    # selector pins it (main._apply_profile_override): the root's replacement booted that profile.
    selector = shlex.split(_gw()._profile_arg())
    if not selector and _gw().get_hermes_home().resolve() == get_default_hermes_root().resolve():
        selector = ["--profile", "default"]
    return runtime_command(_gw().PROJECT_ROOT, [*selector, "gateway", "run", "--replace"],
                           python=interpreter or _gw().get_python_path())


def _timestamped_stderr_gateway_command(error_log: Path, *, external_supervisor: bool = False,
                                        interpreter: str | None = None,
                                        release_root: Path | None = None) -> list[str]:
    """Wrap gateway run so raw stderr lines are timestamped before file write. ``external_supervisor``
    (launchd ProgramArguments only) adds ``--external-supervisor`` so ``hermes update`` hands back to
    launchd, and drops ``--replace``: KeepAlive respawns would re-arm takeover, so two profiles sharing
    a token would kill each other forever.

    ``external_supervisor=True`` is for launchd ProgramArguments only: the inner ``gateway run`` must carry
    ``--external-supervisor`` so ``hermes update`` sees the flag on the live grandchild argv and hands the
    process back to launchd instead of starting a detached watcher (#86893 / #87005). The detached nohup
    fallback stays unmarked.
    Supervised starts also drop ``--replace`` (issue #79048): a launchd service is respawned by KeepAlive,
    so takeover authority would be re-armed on every respawn — two profiles legitimately sharing one
    platform token would each terminate the sibling, and launchd would revive the victim forever. Bounded
    replacement is the lifecycle commands' job (``launchctl kickstart -k``, drain in ``launchd_restart()``,
    bootout+bootstrap in install/refresh), which run before supervision resumes. Mirrors
    ``generate_systemd_unit``, whose ExecStart also runs ``gateway run`` without ``--replace``.
    """
    from hermes_cli._launchers import installation_command, runtime_command
    root = release_root if release_root is not None else _gw().PROJECT_ROOT
    # A source launcher follows PM's current interpreter. An immutable release
    # must instead bind both entry points to its selected tree and interpreter.
    command = installation_command if external_supervisor and release_root is None else runtime_command
    if external_supervisor:
        inner = command(root, [*shlex.split(_gw()._profile_arg()), "gateway", "run"],
                        python=interpreter or _gw().get_python_path())
        inner = [part for part in inner if part != "--replace"]
        if "--external-supervisor" not in inner:
            inner.append("--external-supervisor")
    else:
        inner = (_gw()._gateway_run_command() if interpreter is None else
                 _gateway_run_command(interpreter=interpreter))
    return command(root, ["--error-log", str(error_log), "--", *inner],
                   module="hermes_cli.stderr_timestamp", python=interpreter or _gw().get_python_path())


def _spawn_detached_gateway() -> bool:
    """Launch the gateway detached (launchd fallback for macOS 26+). CLI-managed nohup equivalent:
    stdout → gateway.log, timestamped stderr → gateway.error.log, PID via gateway.pid so stop/status work.

    Used when launchctl can no longer bootstrap/kickstart the gateway on macOS 26+ (issue #23387). Mirrors
    the `nohup hermes gateway run --replace` workaround but keeps it CLI-managed: stdout goes to
    gateway.log, stderr is timestamped into gateway.error.log, and the PID is tracked via the gateway.pid
    file that `run_gateway` writes, so stop/status/restart keep working.
    """
    from hermes_cli._subprocess_compat import popen_detached
    from hermes_constants import get_hermes_home
    from terminal_backends.local import gateway_child_env
    log_dir = _gw().get_hermes_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    child_env = gateway_child_env(get_hermes_home())
    child_env.pop("_HERMES_GATEWAY", None)
    try:
        with open(log_dir / "gateway.log", "ab") as out:
            # detached-spawn: ok — foreground-less gateway launch, a service meant to outlive the CLI
            popen_detached(
                _timestamped_stderr_gateway_command(log_dir / "gateway.error.log"),
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL,
                env=child_env,
            )
    except OSError:
        return False
    return True


def _launchd_fallback_to_detached(reason: str, *, exit_on_failure: bool = True) -> bool:
    """Start the gateway detached when launchd can't manage it; on failure print the manual workaround
    and (by default) exit 1."""
    from hermes_constants import display_hermes_home as _dhh
    _gw()._write_launchd_unsupported_marker()
    print(f"⚠ launchd cannot manage the gateway on this macOS version ({reason}).")
    if _gw()._spawn_detached_gateway():
        print("✓ Started gateway as a background process instead")
        print("  It will NOT auto-start at login or auto-restart on crash.")
        print(f"  Logs: {_dhh()}/logs/gateway.log")
        print("  Stop it with: hermes gateway stop")
        return True
    _gw().print_error("Failed to start the gateway as a background process.")
    print(f"  Try manually: nohup hermes gateway run --replace > {_dhh()}/logs/gateway.log 2>&1 &")
    if exit_on_failure:
        sys.exit(1)
    return False


def _launchd_degrade_or_raise(exc: subprocess.CalledProcessError, what: str) -> None:
    """Shared launchctl failure policy: domain unmanageable (5/125) → detached fallback; else re-raise.

    A 5/125 exit is evidence about the *domain* only when launchd is not already supervising this job.
    EIO (5) is ``launchctl bootstrap``'s answer for a label that is already loaded, so the ordinary
    "reinstall/restart over the live gateway" case lands here with the service up and supervised.
    Degrading there is not a graceful fallback: it writes the permanent launchd-unsupported marker and
    starts a detached gateway *beside* the supervised one, and the marker makes
    :func:`wait_for_launchd_gateway_supervision` answer True unconditionally — so no later
    install/update can tell that nothing ties the gateway to launchd any more. A live supervised PID is
    direct evidence this macOS does manage the job, so surface the failure instead of branding the host.
    """
    if configured_launchd_domain() is not None or not _launchctl_domain_unsupported(exc.returncode):
        raise exc
    label = _gw().get_launchd_label()
    if _gw()._launchctl_label_supervising_process(label):
        print(f"⚠ {what} failed (exit {exc.returncode}), but launchd still supervises {label}")
        print("  Not switching to the detached fallback — this host manages the job.")
        print("  Apply the definition with: hermes gateway stop && hermes gateway install --force")
        raise exc
    _launchd_fallback_to_detached(f"{what} exit {exc.returncode}")


def _installed_service_path_entries(home: Path) -> list[str]:
    """User PATH entries of the installed service definition, minus release-owned dirs.

    A release render runs from ``hermes update`` in a login shell and from the
    guardian under launchd's bare PATH. Deriving the user tail from the caller made
    a guardian rollback drop ``~/.local/bin`` (the 1Password ``op`` CLI), so the
    rolled-back gateway started without its secrets and exited (2026-10-29).
    """
    import plistlib
    from xml.parsers.expat import ExpatError
    try:
        installed = plistlib.loads(_gw().get_launchd_plist_path().read_bytes())
        entries = str(installed["EnvironmentVariables"]["PATH"]).split(":")
    except (OSError, ValueError, KeyError, TypeError, plistlib.InvalidFileException, ExpatError):
        # An unreadable installed definition (e.g. truncated XML) is rewritten, not fatal.
        return []
    owned = (home / "releases", home / "current")
    return [entry for entry in entries
            if entry and not any(Path(entry).is_relative_to(root) for root in owned)]


def service_path_prefix_entries() -> list[str]:
    """The Hermes-owned PATH entries a generated definition puts BEFORE the invoking shell's PATH.

    Both sources are deterministic — the venv/node bin dirs that exist on disk, and the pm-managed Node
    the target home's ``facts.json`` records — so the staleness check may compare them; only the shell
    tail is environment-derived (#144735).
    """
    entries = _gw()._build_service_path_dirs()
    _gw()._append_node_dir_for_service(entries)
    return list(dict.fromkeys(entries))


def generate_launchd_plist(release_target: Path | None = None, *, slot: str = "a",
                           domain: str | None = None) -> str:
    """Render a candidate definition without moving ``current`` first.

    The release updater must persist these exact bytes in its write-ahead record
    before changing pointers. Normal callers retain the existing service output.
    ``slot="b"`` renders the zero-cut standby job: the ``.b`` label plus ``HERMES_GATEWAY_SLOT=b``;
    the default active slot is byte-identical to the historical output.
    """
    if domain not in {None, "gui", "user"}:
        raise ValueError("launchd domain must be gui or user")
    selected = domain or (configured_launchd_domain() or "").split("/")[0]
    session_xml = {
        "user": "<string>Background</string>",
        "gui": "<string>Aqua</string>",
    }.get(selected, "<array>\n        <string>Aqua</string>\n        <string>Background</string>\n    </array>")
    # Stable cwd anchor — never the volatile source checkout (same rot risk as systemd's WorkingDirectory).
    working_dir = str(_gw().get_hermes_home() / "current") if release_target else _gw()._stable_service_working_dir()
    hermes_home = str(_gw().get_hermes_home().resolve())
    log_dir = _gw().get_hermes_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    label = get_launchd_slot_labels()[1] if slot == "b" else _gw().get_launchd_label()
    slot_env = "\n        <key>HERMES_GATEWAY_SLOT</key>\n        <string>b</string>" if slot == "b" else ""
    # launchd's default PATH misses Homebrew, nvm, cargo…; prepend venv/bin + node dirs (as in the
    # systemd unit) so node stays resolvable even if the shell PATH changes, then the shell PATH.
    priority_dirs = service_path_prefix_entries()
    # Only the prefix may carry a store Node: a refresh run inside the gateway inherits the old plist PATH.
    store_node = str(_gw().get_hermes_home() / "tools" / "node-")
    user_dirs = [p for p in os.environ.get("PATH", "").split(":") if p and not p.startswith(store_node)]
    if release_target:
        root = Path(release_target)
        if not (root / ".venv" / "bin" / "python").is_file():
            raise RuntimeError(f"candidate launchd interpreter unavailable: {root}")
        # Release-owned dirs follow the target, not the release this code was imported from.
        priority_dirs = [str(_gw().get_hermes_home() / "current" / ".venv" / "bin"),
                         *[entry for entry in _gw()._build_service_path_dirs(project_root=root)
                           if entry != str(root / ".venv" / "bin")]]
        _gw()._append_node_dir_for_service(priority_dirs)
        # The installed service's user PATH leads, so every renderer of the same target
        # (shell update, launchd guardian rollback) emits it; the caller only adds new dirs.
        user_dirs = _installed_service_path_entries(_gw().get_hermes_home()) + user_dirs
    sane_path = ":".join(dict.fromkeys(priority_dirs + user_dirs))

    # ProgramArguments (incl. --profile); the stderr wrapper keeps launchd restart semantics while timestamping
    # stderr; the osascript wrapper gives the job a Local Network identity (see launchd_program_arguments).
    stdout_log, stderr_log = log_dir / "gateway.log", log_dir / "gateway.error.log"
    interpreter = (str(_gw().get_hermes_home() / "current" / ".venv" / "bin" / "python")
                   if release_target else None)
    command = _timestamped_stderr_gateway_command(
        stderr_log, external_supervisor=True, interpreter=interpreter,
        release_root=release_target)
    from hermes_cli.gateway_launchd_runtime import launchd_program_arguments
    prog_args_xml = "\n        ".join(
        f"<string>{escape(part)}</string>" for part in launchd_program_arguments(command, stdout_log, stderr_log)
    )

    from hermes_cli.gateway_bundled_env import launchd_bundled_env_xml
    bundled_env_xml = launchd_bundled_env_xml(_gw().get_launchd_plist_path())  # #85357

    # Persist the configured RLIMIT_NOFILE floor: launchd defaults to soft 256, and every plist
    # rewrite would otherwise strip a manual limit and reintroduce EMFILE crashes.
    nofile_block = ""
    try:
        from hermes_cli.resource_limits import configured_nofile_soft_limit
        nofile_target = configured_nofile_soft_limit()
    except Exception:
        nofile_target = None
    if nofile_target:
        nofile_block = f"""
    <key>SoftResourceLimits</key>
    <dict>
        <key>NumberOfFiles</key>
        <integer>{nofile_target}</integer>
    </dict>
    """

    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
    <plist version="1.0">
    <dict>
    <key>Label</key>
    <string>{label}</string>

    <key>ProgramArguments</key>
    <array>
        {prog_args_xml}
    </array>

    <key>WorkingDirectory</key>
    <string>{working_dir}</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>{sane_path}</string>

        <key>HERMES_HOME</key>
        <string>{hermes_home}</string>
        <key>HERMES_SUPERVISED_CHILD</key>
        <string>1</string>{slot_env}{bundled_env_xml}
    </dict>

    <key>LimitLoadToSessionType</key>
    {session_xml}

    <!-- Without a ProcessType, launchd starts the agent at UTILITY QoS, which
         every child inherits: the gateway then loses CPU and I/O to any
         terminal-launched test run (USER_INTERACTIVE) and its replies stall
         under load. Interactive starts it at DEFAULT QoS, as apps run. -->
    <key>ProcessType</key>
    <string>Interactive</string>

    <key>RunAtLoad</key>
    <true/>

    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>

    <!-- SuccessfulExit=false parks a clean stop (exit 0), including gateway
         EX_CONFIG 78 after stderr_timestamp maps it to 0 — launchd cannot
         honor RestartPreventExitStatus, and KeepAlive=true respawned token
         collisions forever (#89477). Exit 75 and crashes still relaunch.
         ThrottleInterval raises launchd's default 10s minimum respawn interval
         to 30s so a crash-looping gateway can't hammer launchd into a rapid
         respawn storm; ExitTimeOut is the graceful-drain headroom before
         launchd escalates from SIGTERM to SIGKILL on stop. The per-user
         (gui) launchd domain clamps it to 60s regardless of what is written
         here, so 60 is the most a LaunchAgent can get; the gateway reads
         the live value at boot and fits its signal-driven drain inside it
         (gateway.restart.read_launchd_exit_timeout_s). -->
    <key>ThrottleInterval</key>
    <integer>{LAUNCHD_THROTTLE_INTERVAL_S}</integer>

    <key>ExitTimeOut</key>
    <integer>60</integer>
    {nofile_block}
    <key>StandardOutPath</key>
    <string>{stdout_log}</string>

    <key>StandardErrorPath</key>
    <string>{stderr_log}</string>
    </dict>
    </plist>
    """


# The generated PATH is ``<Hermes-owned prefix> + $PATH``; only the tail is environment-derived.
_PLIST_PATH_PATTERN = r"(<key>PATH</key>\s*<string>)(.*?)(</string>)"
_PLIST_PATH_TAIL = "__HERMES_SHELL_PATH__"


def normalize_plist_path_for_comparison(text: str) -> str:
    """Mask only the shell-derived PATH tail so the Hermes-owned prefix stays comparable.

    Blanking the whole payload (the previous rule) also hid the pm-managed Node dir, so a Node update
    left the installed plist "current" forever (#144735).
    """
    import re
    from html import unescape

    keep = len(service_path_prefix_entries())
    managed_node_prefix = str(_gw().get_hermes_home() / "tools" / "node-")

    def _mask(match: re.Match[str]) -> str:
        entries = [part for part in match.group(2).split(":") if part]
        # When facts.json loses its Node entry, the current prefix gets shorter.
        # Do not relabel a previously managed Node path as disposable shell PATH.
        protected = keep
        while protected < len(entries) and unescape(entries[protected]).startswith(managed_node_prefix):
            protected += 1
        tail = f":{_PLIST_PATH_TAIL}" if len(entries) > protected else ""
        return f"{match.group(1)}{':'.join(entries[:protected])}{tail}{match.group(3)}"

    normalized = _gw()._normalize_service_definition(text)
    return re.sub(_PLIST_PATH_PATTERN, _mask, normalized, flags=re.DOTALL)


def launchd_plist_is_current(release_target: Path | None = None) -> bool:
    """Check installed definition against the active rendering."""
    plist_path = _gw().get_launchd_plist_path()
    if not plist_path.exists():
        return False
    if release_target is None:
        from hermes_cli.immutable_releases import resolved_release
        release_target = resolved_release(_gw().get_hermes_home())
    installed = plist_path.read_text(encoding="utf-8-sig")
    norm = _gw()._normalize_launchd_plist_for_comparison
    expected = (_gw().generate_launchd_plist(release_target=release_target) if release_target
                else _gw().generate_launchd_plist())
    return norm(installed) == norm(expected)


def _mark_planned_gateway_restart(gateway_pid: int | None) -> None:
    """Before a gateway-label bootout: its SIGTERM then takes the gateway's bounded restart path
    instead of the unplanned-signal shutdown. An unknown pid keeps the plain bootout."""
    if gateway_pid is None:
        return
    from gateway.status import write_planned_restart_marker
    write_planned_restart_marker(gateway_pid)


def _reload_drain_timeout_action(submit_label: str, *, fail_closed: bool) -> str:
    """Render the timeout branch directly; explicit mode must never bootstrap beside a writer."""
    return (f"launchctl remove {shlex.quote(submit_label)} 2>/dev/null; exit 1;"
            if fail_closed else "break;")


def _spawn_deferred_launchd_reload(
    *, domain: str, label: str, target: str, plist_path: Path, gateway_pid: int
) -> bool:
    """Hand the bootout/bootstrap cycle to a transient ``launchctl submit`` job; True if spawned. The
    helper waits for the OLD gateway to exit (bootstrap during drain fails EIO), then probes label
    unload and retries every bootstrap failure with growing backoff until the separate reload
    deadline. A successful bootstrap waits for a positive PID while the label remains registered."""
    reload_log_path = _launchd_reload_log_path()
    with contextlib.suppress(OSError):
        reload_log_path.parent.mkdir(parents=True, exist_ok=True)

    # Durable pre-bootout marker: distinguishes "helper never started" from "helper ran but failed".
    _gw()._append_launchd_reload_log(f"Launchd reload helper started for {target}")

    _reload_budget = int(_launchd_reload_budget())
    _exit_budget = int(_launchd_old_gateway_exit_budget())
    q_target, q_label, q_log = shlex.quote(target), shlex.quote(label), shlex.quote(str(reload_log_path))
    stamp = "$(date '+%Y-%m-%d %H:%M:%S %z')"
    # Require a POSITIVE PID: `launchctl list` also exits 0 for a registered-but-not-running
    # definition, and a crashed job reports `"PID" = -1` (mirrors _parse_launchd_pid_from_list_output).
    listed = f"launchctl list {q_label} 2>/dev/null | grep -qE '\\\"PID\\\" = [1-9][0-9]*;'"
    explicit = configured_launchd_domain() is not None
    registered = f"launchctl list {q_label}"
    if explicit:
        registered = f"launchctl print {q_target}"
        listed = f"{registered} 2>/dev/null | grep -qE '^[[:space:]]*pid = [1-9][0-9]*[[:space:]]*$'"
    # Unique per reload so concurrent/repeated reloads never collide.
    submit_label = f"{label}.reload.{os.getpid()}.{int(time.time())}"
    drain_timeout_action = _reload_drain_timeout_action(submit_label, fail_closed=explicit)
    drain_outcome = "refusing bootstrap" if explicit else "bootstrapping anyway"
    reload_script = (
        f"sleep 2; "
        f"launchctl bootout {q_target} 2>/dev/null; "
        # Wait for the OLD gateway to exit: bootout only SIGTERMs and every bootstrap during the drain fails EIO.
        f"_wait_deadline=$(($(date +%s) + {_exit_budget})); "
        f"while kill -0 {gateway_pid} 2>/dev/null; do   if [ $(date +%s) -ge $_wait_deadline ]; then "
        f"    echo \"[{stamp}] old gateway pid {gateway_pid} still alive after {_exit_budget}s drain wait — {drain_outcome}\" >> {q_log}; "
        f"    {drain_timeout_action}   fi;   sleep 1; done; "
        # Probe unregister completion, rather than delaying every already-unloaded job.
        # The probe is best-effort: it fails on macOS-26 per-user domains and degrades to this retry path.
        # The shared reload deadline bounds every bootstrap failure. Backoff is in tenths so Bash needs no float math.
        f"_deadline=$(($(date +%s) + {_reload_budget})); _unloaded=1; _supervised=0; "
        f"_rc=not-attempted; _reason='label never unloaded'; "
        f"while launchctl print {q_target} >/dev/null 2>&1; do "
        f"  if [ $(date +%s) -ge $_deadline ]; then _unloaded=0; break; fi; sleep 0.2; done; "
        f"if [ $_unloaded -eq 1 ]; then _backoff=2; "
        f"  _reason='bootstrap failures exhausted reload budget'; "
        f"  while :; do "
        f"    launchctl bootstrap {shlex.quote(domain)} {shlex.quote(str(plist_path))} 2>/dev/null; _rc=$?; "
        f"    if [ $_rc -eq 0 ]; then _supervised=1; _reason='bootstrapped with no positive PID'; "
        # Successful registration may not yet have a PID. Wait for supervision only while the label remains registered;
        # macOS can report a successful bootstrap without registering the label at all.
        f"      while :; do if {listed}; then break; fi; "
        f"        if ! {registered} >/dev/null 2>&1; then "
        f"          _supervised=0; _rc=not-registered; _reason='bootstrap returned 0 but label was not registered'; break; fi; "
        f"        if [ $(date +%s) -ge $_deadline ]; then _supervised=0; break; fi; sleep 0.2; done; "
        f"      if [ $_supervised -eq 1 ]; then break; fi; "
        f"    fi; "
        f"    _remaining=$((_deadline - $(date +%s))); if [ $_remaining -le 0 ]; then break; fi; "
        f"    echo \"[{stamp}] bootstrap failure ($_rc) for {q_target} — retrying\" >> {q_log}; "
        # Clip the growing delay to the remaining budget, then make one final attempt after that sleep.
        f"    _delay=$_backoff; if [ $_delay -gt $((_remaining * 10)) ]; then _delay=$((_remaining * 10)); fi; "
        f"    sleep $(printf '%d.%d' $((_delay / 10)) $((_delay % 10))); "
        f"    _backoff=$((_backoff * 2)); if [ $_backoff -gt 20 ]; then _backoff=20; fi; done; fi; "
        f"if [ $_supervised -eq 0 ]; then "
        f"  echo \"[{stamp}] FAILED launchd reload for {q_target} — $_reason (bootstrap rc=$_rc; reload budget {_reload_budget}s)\" >> {q_log}; "
        f"fi; "
        # Submitted jobs stay registered after the script exits; removing our own label ends the one-shot job.
        f"launchctl remove {shlex.quote(submit_label)} 2>/dev/null"
    )
    if explicit:
        # Serialise the whole state-changing phase with migration/stop/guardian. A
        # helper queued before operator stop must never bootstrap after stop completes.
        home = _gw().get_hermes_home()
        wrapper = (
            "import fcntl, pathlib, subprocess, sys; "
            f"h=pathlib.Path({str(home)!r}); "
            "lock=(h / 'logs/launchd-lifetime.lock').open('a+'); "
            "fcntl.flock(lock, fcntl.LOCK_EX); "
            "stopped=(h / 'gateway-guardian-stopped').exists(); "
            f"sys.exit(subprocess.call(['launchctl', 'remove', {submit_label!r}]) if stopped "
            f"else subprocess.call(['/bin/bash', '-c', {reload_script!r}]))"
        )
        reload_script = shlex.join([_gw().get_python_path(), "-I", "-c", wrapper])
    _mark_planned_gateway_restart(gateway_pid)
    try:
        # `launchctl submit` rather than setsid: setsid does NOT leave the launchd coalition that bootout kills.
        # Spawn the reload helper via `launchctl submit` (a transient launchd one-shot job) instead of
        # `start_new_session=True`. `start_new_session=True` only calls setsid(2), which creates a new POSIX
        # session but does NOT move the child outside the launchd job's process coalition. When `launchctl
        # bootout` fires on the gateway label, launchd terminates ALL processes in that coalition —
        # including a setsid-detached child (#69098). `launchctl submit` creates a wholly independent
        # transient launchd job that launchd manages separately from the gateway, so bootout of the gateway
        # job cannot reach the helper.
        subprocess.run(
            [
                "launchctl", "submit", "-l", submit_label, "-o", str(reload_log_path), "-e", str(reload_log_path),
                "--", "/bin/bash", "-c", reload_script,
            ],
            check=True, timeout=15, capture_output=True,
        )
    except Exception as e:
        # Fall through to in-process bootout/bootstrap: risky in the coalition, but better than a never-reloaded plist.
        _gw().logger.warning("Deferred launchd reload could not be spawned: %s", e)
        _gw()._append_launchd_reload_log(
            f"FAILED to spawn launchd reload helper for {target}: {e} — falling back to in-process bootout/bootstrap"
        )
        return False
    return True


def refresh_launchd_plist_if_needed(*, use_planned_handover: bool = True) -> bool | str:
    """Rewrite the installed plist when the generated one differs, then bootout/bootstrap so launchd
    re-reads it immediately.

    A stopped gateway has no owner to hand over.  In that state, a planned
    handover refusal must not be allowed to turn a freshly written plist into
    a kickstart of launchd's stale in-memory definition.  Callers can pass
    ``False`` to force the direct single-label reload path.
    """
    plist_path = _gw().get_launchd_plist_path()
    if not plist_path.exists() or _gw().launchd_plist_is_current():
        return False
    # Runs on every gateway start/restart: a plist pinning another home is another install's gateway.
    from hermes_cli.gateway_service_owner import definition_belongs_to_home
    if not definition_belongs_to_home(plist_path, _gw().get_hermes_home(), "rewrite"):
        return False

    new_plist = _gw().generate_launchd_plist()
    if gateway_service_owner.refuse_temp_home_service_write(new_plist, "launchd plist"):
        return False

    _gw()._prepare_service_launcher()
    plist_path.write_text(new_plist, encoding="utf-8")
    return _reload_installed_launchd_plist(
        plist_path, use_planned_handover=use_planned_handover
    )


def _bootout_drain_and_rebootstrap(domain, plist_path, label, old_pid, budget: float) -> bool:
    """Boot the job out, wait out the old gateway's drain, then bootstrap until launchd registers it.

    Bootstrap can fail silently under load during a drain, and KeepAlive can't revive an
    unregistered job, so the retry runs to a deadline. Waiting for *old_pid* first keeps the
    budget from burning on guaranteed EIO ("already loaded"). The bootout is best effort (the job
    may already be unloaded) and captured to keep expected noise off the terminal.
    """
    target = f"{domain}/{label}"
    _mark_planned_gateway_restart(old_pid)
    exit_budget = _launchd_old_gateway_exit_budget()
    subprocess.run(["launchctl", "bootout", target], check=False, timeout=90, **_gw()._CAPTURE_TEXT)
    if old_pid is not None and not _gw()._wait_for_pid_exit(old_pid, exit_budget):
        _gw()._append_launchd_reload_log(
            f"old gateway pid {old_pid} still alive after "
            f"{int(exit_budget)}s drain wait — bootstrapping {target} anyway"
        )
    return _gw()._retry_launchctl_bootstrap_until_registered(
        domain, plist_path, label, deadline=time.monotonic() + budget)


def _reload_installed_launchd_plist(
    plist_path: Path, *, use_planned_handover: bool = True
) -> bool | str:
    """Re-register the installed bytes (including a saved source-checkout plist).

    Immutable-release transactions must reload the exact plist recorded in their
    write-ahead transaction.  A slot handover would instead promote the sibling
    slot, so those callers explicitly use the single-label reload path.
    """
    if use_planned_handover:
        from hermes_cli.gateway_handover import planned_handover
        handed_over = planned_handover()
        if handed_over is not None:
            return handed_over
    label = _gw().get_launchd_label()
    domain = _gw()._launchd_domain()
    target = f"{domain}/{label}"

    # Inside the gateway's launchd process tree (agent self-update) a direct bootout kills THIS CLI
    # before bootstrap runs, leaving the job unloaded with no KeepAlive.
    try:
        from gateway.status import get_running_pid
        gateway_pid = get_running_pid()
    except Exception:
        gateway_pid = None

    # POSIX ancestry is NOT a reliable "bootout will kill us" test (coalition membership survives
    # reparenting), so always prefer the detached helper; in-process is only the spawn-failure fallback.
    if (
        gateway_pid is not None
        and hasattr(os, "setsid")  # POSIX-only; launchd is macOS so always true here
    ) and _spawn_deferred_launchd_reload(
        domain=domain, label=label, target=target, plist_path=plist_path, gateway_pid=gateway_pid
    ):
        print(
            "↻ Updated gateway launchd service definition; reload deferred to "
            "a transient launchd job (survives the bootout of this process)"
        )
        return "deferred"

    # Bootout/bootstrap so launchd reads the new definition.
    _reload_budget = _launchd_reload_budget()
    if not _bootout_drain_and_rebootstrap(domain, plist_path, label, gateway_pid, _reload_budget):
        _gw()._append_launchd_reload_log(
            f"FAILED launchd reload of {target} — service NOT registered after "
            f"retrying for {int(_reload_budget)}s (in-process fallback path)"
        )
        _gw().logger.error(
            "launchd reload of %s failed — service not registered after %ds of retries; see %s",
            target, int(_reload_budget), _launchd_reload_log_path(),
        )
        return False
    print("↻ Updated gateway launchd service definition to match the current Hermes install")
    return True


def launchd_install(force: bool = False, *, start_now: bool = True, force_unit_path: bool = False,
                    domain: str | None = None, enable_on_startup: bool = False):
    configured = configured_launchd_domain()
    selected = domain if domain is not None else (configured.split("/", 1)[0] if configured else None)
    if selected is not None:
        from hermes_cli.gateway_command_errors import GatewayInstallError
        try:
            from hermes_cli.gateway_launchd_lifetime import _uid
            # Reuse migration's owned-definition rendering and stopped transaction.
            refresh = force and configured == f"{selected}/{_uid()}"
            if refresh:
                migrate_launchd_domain(selected, start_now=start_now, force_refresh=True)
            else:
                migrate_launchd_domain(selected, start_now=start_now)
        except BlockingIOError as exc:
            raise GatewayInstallError("Launchd lifetime operation is busy; retry shortly.") from exc
        except subprocess.CalledProcessError as exc:
            raise GatewayInstallError(
                f"Could not install gateway launchd service: {exc}. {exc.stderr or ''} "
                "Inspect macOS launchd with `hermes gateway status --deep` before retrying."
            ) from exc
        except RuntimeError as exc:
            raise GatewayInstallError(f"Could not install gateway launchd service: {exc}") from exc
        return
    return _install_launchd_definition(force, start_now=start_now, force_unit_path=force_unit_path,
                                       enable_on_startup=enable_on_startup)


def _install_launchd_definition(force: bool, *, start_now: bool, force_unit_path: bool,
                                enable_on_startup: bool = False):
    if start_now:
        from hermes_cli.gateway_guardian import set_intent
        set_intent(_gw().get_hermes_home(), stopped=False)
    plist_path = _gw().get_launchd_plist_path()
    label = _gw().get_launchd_label()
    # A plist pinning another home is another install's gateway, --force included; --force-unit-path repoints.
    from hermes_cli.gateway_service_owner import definition_belongs_to_home
    if not force_unit_path and not definition_belongs_to_home(plist_path, _gw().get_hermes_home(), "overwrite"):
        sys.exit(1)
    # Loading the plist starts the gateway (RunAtLoad), so a no-start install writes it without
    # loading it. If launchd already runs the gateway, a plain no-start install without --force or
    # --force-unit-path leaves that job running without reloading it (and avoids bootout below).
    load = start_now or _gw()._launchctl_label_supervising_process(label)
    # A forced reinstall over a live job must remember the incumbent before bootstrap starts.
    # _launchctl_bootstrap() handles EIO by booting the stale label out and retrying once, but
    # that immediate retry races the old gateway's drain (#120629). The install path can wait
    # because it runs outside the supervised gateway process.
    force_old_pid = _gw()._launchctl_supervised_pid(label) if force and load else None
    if enable_on_startup:
        # Only the explicit login-start opt-in (`install --start-on-login`) clears a `launchctl
        # disable`; a plain reinstall or repair keeps a label disabled outside Hermes disabled.
        # Runs after the ownership guard above; same domain as the `print-disabled` probe.
        enable = f"gui/{os.getuid()}/{label}"  # windows-footgun: ok — launchd only, never reached on Windows
        try:
            subprocess.run(["launchctl", "enable", enable], check=False, timeout=30, **_gw()._CAPTURE_TEXT)
        except (OSError, subprocess.TimeoutExpired):
            pass

    if plist_path.exists() and not (force or force_unit_path):
        if _gw().launchd_plist_is_current():
            print(f"Service already installed at: {plist_path}")
            print("Use --force to reinstall")
            return
        if load:
            print(f"↻ Repairing outdated launchd service at: {plist_path}")
            if _gw().refresh_launchd_plist_if_needed():
                print("✓ Service definition updated")
            else:
                # The plist was rewritten but launchd never registered it (or the write was refused):
                # a success line here would hide an unloaded service with no KeepAlive.
                from hermes_constants import display_hermes_home
                print(
                    "⚠ Service definition could not be reloaded with launchd. "
                    "Run 'hermes gateway install --force' or check "
                    f"{display_hermes_home()}/logs/launchd-reload.log for details."
                )
            return

    plist_path.parent.mkdir(parents=True, exist_ok=True)
    new_plist = _gw().generate_launchd_plist()
    if gateway_service_owner.refuse_service_write(new_plist, "launchd plist"):
        sys.exit(1)
    print(f"Installing launchd service to: {plist_path}")
    _gw()._prepare_service_launcher()
    plist_path.write_text(new_plist, encoding="utf-8")

    if not load:
        # A job left loaded but idle (a parked clean exit) keeps its old definition, and that is
        # what `hermes gateway start` would kickstart instead of loading this plist.
        subprocess.run(
            ["launchctl", "bootout", f"{_gw()._launchd_domain()}/{label}"],
            check=False, timeout=90, **_gw()._CAPTURE_TEXT)
        print()
        print("✓ Service installed, not started (launchd starts it at your next login)")
        print()
        print("Next steps:")
        print("  hermes gateway start              # Start it now")
        print("  hermes gateway status             # Check status")
        return
    if not start_now and not (force or force_unit_path):
        # A no-start install over a job launchd still runs (start at login was turned off by
        # dropping the plist) leaves it running: bootstrapping a loaded label fails EIO and its
        # recovery would boot the live gateway out. The new plist loads at the next login.
        print()
        print("✓ Service installed; the running gateway keeps running (launchd starts it at your next login)")
        return

    if force_old_pid is not None:
        domain = _gw()._launchd_domain()
        target = f"{domain}/{label}"
        budget = _gw()._launchd_reload_budget()
        if not _bootout_drain_and_rebootstrap(domain, plist_path, label, force_old_pid, budget):
            _gw()._append_launchd_reload_log(
                f"FAILED forced launchd install of {target} — service NOT registered after "
                f"retrying for {int(budget)}s"
            )
            _gw().print_error(
                f"launchctl bootstrap did not register {target} within {int(budget)}s; "
                "the gateway service is NOT loaded."
            )
            sys.exit(1)
    else:
        try:
            _gw()._launchctl_bootstrap(_gw()._launchd_domain(), plist_path, label, timeout=30)
        except subprocess.CalledProcessError as e:
            _gw()._launchd_degrade_or_raise(e, "launchctl bootstrap")
            return

    print()
    print("✓ Service installed and loaded!")
    _gw()._clear_launchd_unsupported_marker()
    print()
    print("Next steps:")
    print("  hermes gateway status             # Check status")
    from hermes_constants import display_hermes_home as _dhh
    print(f"  tail -f {_dhh()}/logs/gateway.log  # View logs")


def launchd_uninstall():
    from hermes_cli.gateway_launchd_login import _login_trigger_label
    trigger = _login_trigger_label(_gw().get_launchd_label())
    if (configured_launchd_domain() is not None or
            _gw().get_launchd_plist_path().with_name(f"{trigger}.plist").exists()):
        uninstall_launchd_lifetime()
        return
    gateway_service_owner.refuse_foreign_launchd_plist("uninstall")
    from hermes_cli.gateway_guardian import set_intent
    set_intent(_gw().get_hermes_home(), stopped=True)
    plist_path = _gw().get_launchd_plist_path()
    # Captured: uninstalling an already-unloaded job is fine — don't print Boot-out failed: 3.
    subprocess.run(
        ["launchctl", "bootout", f"{_launchd_domain()}/{get_launchd_label()}"],
        check=False, timeout=90, **_gw()._CAPTURE_TEXT)
    if plist_path.exists():
        plist_path.unlink()
        print(f"✓ Removed {plist_path}")
    print("✓ Service uninstalled")


def launchd_start():
    from hermes_cli.gateway_launchd_lifetime import lifetime_lock
    with lifetime_lock(_gw().get_hermes_home(), announce_wait=True):
        return _launchd_start_locked()


def _launchd_start_locked():
    gateway_service_owner.refuse_foreign_launchd_plist("start")
    from hermes_cli.gateway_guardian import set_intent
    set_intent(_gw().get_hermes_home(), stopped=False)
    plist_path = _gw().get_launchd_plist_path()
    label = _gw().get_launchd_label()

    # Self-heal if the plist is missing entirely (e.g., manual cleanup, failed upgrade)
    if not plist_path.exists():
        new_plist = _gw().generate_launchd_plist()
        if gateway_service_owner.refuse_service_write(new_plist, "launchd plist"):
            sys.exit(1)
        print("↻ launchd plist missing; regenerating service definition")
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        _gw()._prepare_service_launcher()
        plist_path.write_text(new_plist, encoding="utf-8")
        if _launchd_bootstrap_and_kickstart(plist_path, label):
            _launchd_ok("✓ Service started")
        return

    from gateway.status import get_running_pid
    _gw().refresh_launchd_plist_if_needed(use_planned_handover=get_running_pid() is not None)
    try:
        _launchctl_kickstart_current(label)
    except subprocess.CalledProcessError as e:
        if not _launchd_error_indicates_unloaded(e):
            raise
        # Job not loaded in this domain — re-bootstrap the plist and retry.
        print("↻ launchd job was unloaded; reloading service definition")
        if not _launchd_bootstrap_and_kickstart(plist_path, label):
            return
    _launchd_ok("✓ Service started")


def _launchctl_kickstart_current(label: str) -> None:
    subprocess.run(["launchctl", "kickstart", f"{_launchd_domain()}/{label}"], check=True, timeout=30)


def _launchd_bootstrap_and_kickstart(plist_path: Path, label: str) -> bool:
    """Bootstrap then kickstart; False after degrading to detached (domain unsupported). Other errors propagate."""
    try:
        _gw()._launchctl_bootstrap(_gw()._launchd_domain(), plist_path, label, timeout=30)
        _launchctl_kickstart_current(label)
    except subprocess.CalledProcessError as e:
        _gw()._launchd_degrade_or_raise(e, "launchctl")
        return False
    return True


def _launchd_ok(message: str) -> None:
    """Print a launchd success line and clear the unsupported marker (an OS fix recovers automatically)."""
    print(message)
    _gw()._clear_launchd_unsupported_marker()


def launchd_stop():
    from hermes_cli.gateway_launchd_lifetime import lifetime_lock
    with lifetime_lock(_gw().get_hermes_home(), announce_wait=True):
        return _launchd_stop_locked()


def _launchd_stop_locked():
    gateway_service_owner.refuse_foreign_launchd_plist("stop")
    from hermes_cli.gateway_guardian import set_intent
    set_intent(_gw().get_hermes_home(), stopped=True)
    target = f"{_launchd_domain()}/{get_launchd_label()}"
    _gw()._mark_planned_stop()
    # Decide before bootout whether launchd runs this home's gateway (directly or under a wrapper):
    # only then does bootout SIGTERM it. A loaded-but-parked job beside a detached owner does not.
    supervised = _launchctl_supervised_pid(get_launchd_label())
    launchd_owned = {supervised} | _gw()._gateway_descendants_of(supervised) if supervised else set()
    # bootout unloads the definition so KeepAlive doesn't respawn; `hermes gateway start` re-bootstraps.
    booted_out = False
    try:
        # Captured: an already-unloaded job (3/113/125) is handled below, so launchctl's own
        # "Boot-out failed: 3" must not print around the ✓ line; e.stderr stays on the raised error.
        subprocess.run(["launchctl", "bootout", target], check=True, timeout=90, **_gw()._CAPTURE_TEXT)
        booted_out = True
    except subprocess.CalledProcessError as e:
        # Job already unloaded (3/113/125), or the domain can't be managed at all (5/125, macOS 26+
        # detached-fallback process, issue #23387) — in both cases just fall through to the PID-based kill
        # below.
        if not (_launchd_error_indicates_unloaded(e) or _launchctl_domain_unsupported(e.returncode)):
            raise
    if booted_out:
        # A SIGTERMed gateway drains (notify, then cron and delegation waits) and launchd SIGKILLs a
        # job it owns at ExitTimeOut anyway. A 5s CLI SIGKILL cut that drain short, so interrupted
        # turns were never marked for resume and the next boot paid unclean recovery.
        from gateway.status import _get_pid_path, get_running_pid_identity_strict, terminate_pid
        try:
            # The start time comes from the PID and lock records validated against the live
            # process, so a recycled PID is refused. Ambiguous runtime state skips the signal; the
            # wait below still ends a stuck owner with its own guarded backstop.
            identity = get_running_pid_identity_strict(_get_pid_path())  # the serving slot's files
        except (RuntimeError, OSError):
            identity = None
        if identity is not None and identity[0] not in launchd_owned:
            # bootout signalled nothing this home runs: give the detached owner the same SIGTERM.
            # If psutil missed launchd's subtree this is a second graceful SIGTERM, which joins the
            # stop already running (GatewayRunner.stop awaits its _stop_task).
            pid, started = identity
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                terminate_pid(pid, force=False, expected_start_time=started)
        # A launchd job dies at ExitTimeOut regardless; a detached owner has no such clock, so the
        # backstop must also cover the full stop envelope (cron drain plus cleanup), as systemd's
        # TimeoutStopSec does. An unbounded configured drain stays unbounded, as it is there.
        from gateway.restart import resolve_systemd_timeout_stop_sec
        budget = max(_launchd_old_gateway_exit_budget(), resolve_systemd_timeout_stop_sec(
            _gw()._get_restart_drain_timeout(), _gw()._get_cron_drain_timeout()))
        _gw()._wait_for_gateway_exit(timeout=budget + 5.0, force_after=budget)
    else:
        _gw()._wait_for_gateway_exit(timeout=10.0, force_after=5.0)
    print("✓ Service stopped")


def _launchd_kickstart(label: str, domain: str) -> None:
    """``launchctl kickstart -k domain/label``; raises so callers own per-label failure accounting."""
    subprocess.run(["launchctl", "kickstart", "-k", f"{domain}/{label}"], check=True, timeout=90, **_gw()._CAPTURE_TEXT)


def _wait_for_launchd_service_pid(
    label: str, old_pid: int | None, timeout: float = 10.0, *, domain: str
) -> bool:
    """Poll ``domain/label`` (0.5s) until it runs on a fresh PID or ``timeout`` passes — KeepAlive respawn
    isn't instantaneous. launchctl ``TimeoutExpired`` propagates; callers own failure accounting."""
    def _fresh_pid() -> bool:
        pid = _gw()._launchd_print_service_pid(domain, label)[1]
        return pid is not None and pid > 0 and pid != old_pid

    return poll_until(_fresh_pid, max(timeout, 0.5), 0.5)


def launchd_restart():
    from hermes_cli.gateway_handover import planned_handover
    handed_over = planned_handover()
    use_planned_handover = None

    def restart_locked():
        if use_planned_handover is None:
            return _launchd_restart_locked()
        return _launchd_restart_locked(use_planned_handover=use_planned_handover)

    if handed_over:
        return
    if handed_over is not None:
        # A stopped gateway has no owner to hand over.  Use the ordinary
        # start/reload path in that case, but never hide a refusal from a
        # live gateway by falling back to a drain.
        from gateway.status import get_running_pid
        if get_running_pid() is not None:
            raise RuntimeError("planned handover refused, existing work left intact")
        # Continue through the ordinary restart route below so a configured
        # lifetime domain still serializes the start with stop/migrate work.
        use_planned_handover = False
    if configured_launchd_domain() is None:
        return restart_locked()
    from hermes_cli.gateway_launchd_lifetime import lifetime_lock
    with lifetime_lock(_gw().get_hermes_home(), announce_wait=True):
        # An explicit restart authorizes a start, but a later stop waits for this
        # transaction and remains authoritative after it returns.
        return restart_locked()


def _launchd_restart_locked(*, use_planned_handover: bool | None = None) -> int | None:
    """Restart the invoking profile's launchd gateway. Returns the PID left running with its restart
    pending (live work outlived the drain wait; KeepAlive relaunches it once idle), else None."""
    gateway_service_owner.refuse_foreign_launchd_plist("restart")
    from hermes_cli.gateway_guardian import set_intent
    set_intent(_gw().get_hermes_home(), stopped=False)
    label = _gw().get_launchd_label()
    domain = _gw()._launchd_domain()
    target = f"{domain}/{label}"
    plist_path = _gw().get_launchd_plist_path()
    # A kickstart re-runs whatever definition launchd already holds. After an
    # update that definition was generated by the OLD checkout, so restarting
    # without refreshing first faithfully revives a stale service (and a wedged
    # stale job is what hangs kickstart into its 90s timeout). Refresh rewrites
    # the plist and bootout/bootstraps when it changed; no-op when current.
    # When the refresh could not re-register the job (launchd wedged), the
    # kickstart below would hang on the same wall — go straight to the
    # bootout/bootstrap-retry path, which is bounded and reports its own
    # failure instead of stalling the update for 90s.
    if use_planned_handover is None:
        refresh_ok = _gw().refresh_launchd_plist_if_needed()
    else:
        refresh_ok = _gw().refresh_launchd_plist_if_needed(
            use_planned_handover=use_planned_handover
        )
    if refresh_ok == "deferred":
        # The helper's bootout restarts the gateway under the planned-restart marker it wrote for the
        # current pid. A SIGUSR1/kickstart here would retire that pid first, so the helper would boot
        # out the replacement instead: a second, unplanned (slow SIGTERM) restart.
        print("↻ Service reload handed to launchd; it restarts the gateway")
        return
    from gateway.status import get_process_start_time, get_running_pid
    try:
        pid = get_running_pid()
        born = get_process_start_time(pid) if pid is not None else None  # the identity signalled
        if pid is not None and _gw()._request_gateway_self_restart(pid):
            _launchd_ok("✓ Service restart requested")
            return
        if pid is not None and _gw().probe_gateway_loop_liveness(pid) == _gw().GATEWAY_LOOP_WEDGED:
            # Event loop provably dead: it can't process a graceful shutdown, so a full drain wait
            # only stalls the restart (and `hermes update`). Bounded SIGTERM → SIGKILL, ~10s.
            print(f"⚠ Gateway PID {pid} event loop is unresponsive — " "skipping drain and forcing a bounded stop...")
            _gw()._escalate_wedged_gateway(pid)
            pid = None
        from hermes_cli.update_cmd_drain_report import leave_restart_pending
        from hermes_cli.update_cmd_posix_pause import is_left_pending
        if pid is not None and is_left_pending(pid) and leave_restart_pending(pid, f"Gateway PID {pid}", start_time=born):
            return pid  # the update's pause already waited it out
        if pid is not None:
            # Graceful in-band restart via SIGUSR1 (mirrors systemd); the budget covers both the idle wait
            # and the drain. A bare SIGTERM would lose the resume_pending handoff. Announce BEFORE waiting:
            # surfaces with no other feedback (desktop updater) read silence as "update stuck".
            wait_budget = _gw()._get_restart_exit_wait_budget()
            print(f"→ Stopping gateway (PID {pid}) — draining in-flight runs (up to {wait_budget:.0f}s)...")
            from hermes_cli.update_cmd_drain_report import drain_progress_reporter
            if _gw()._graceful_restart_via_sigusr1(pid, wait_budget, on_progress=drain_progress_reporter(budget_s=wait_budget)):
                # KeepAlive revives a planned exit, so do NOT kickstart (-k would kill the replacement) —
                # but a clean exit doesn't prove supervision, so verify a replacement PID appears first.
                if _gw()._wait_for_launchd_service_pid(label, pid, timeout=15.0, domain=domain):
                    _launchd_ok("✓ Service restart requested")
                    return
                print("⚠ launchd did not revive the gateway after its graceful exit — forcing restart")
            else:
                if leave_restart_pending(pid, f"Gateway PID {pid}", start_time=born):
                    return pid  # the budget bounds the wait, never the work: KeepAlive relaunches it once idle
                print(f"⚠ Gateway drain timed out after {wait_budget:.0f}s — forcing launchd restart")
        # A refresh that refused an unbootable definition kept a registered job: the kickstart below runs it.
        if (not refresh_ok and _gw().get_launchd_plist_path().exists() and not _gw().launchd_plist_is_current()
                and definition_launcher_failure(_gw().generate_launchd_plist()) is None):
            # The refresh attempted a reload and launchd never re-registered
            # the (rewritten) job: kickstart would hang on the same wall. The
            # bootout already happened inside the refresh — bootstrap is the
            # bounded revival path. (False alone is ambiguous: a missing or
            # already-current plist also returns False, and both must keep
            # the ordinary kickstart flow.)
            print("↻ launchd job was not re-registered by the plist refresh; reloading")
            plist_path = str(_gw().get_launchd_plist_path())
            subprocess.run(["launchctl", "bootstrap", _gw()._launchd_domain(), plist_path], check=True, timeout=30)
            subprocess.run(["launchctl", "kickstart", target], check=True, timeout=30)
            _launchd_ok("✓ Service restarted")
            return
        # Captured: an unloaded job (3/113/125) is the expected case below, which
        # prints its own ↻ line — and e.stderr feeds the update_cmd failure diagnostic.
        _gw()._wait_for_api_server_port_free()
        subprocess.run(["launchctl", "kickstart", "-k", target], check=True, timeout=90, **_gw()._CAPTURE_TEXT)
        _launchd_ok("✓ Service restarted")
    except subprocess.CalledProcessError as e:
        if not _launchd_error_indicates_unloaded(e):
            _gw()._launchd_degrade_or_raise(e, "launchctl kickstart")
            return
        # Job not loaded — bootstrap and start fresh
        print("↻ launchd job was unloaded; reloading")
        try:
            # After a drain the job is usually still registered (bootstrap would hit EIO): boot it out first.
            # Captured: best-effort (the job may already be unloaded after the drain),
            # so an expected Boot-out failed: 3 must not leak past the ↻ line below.
            _mark_planned_gateway_restart(pid)
            subprocess.run(["launchctl", "bootout", target], check=False, timeout=90, **_gw()._CAPTURE_TEXT)
            plist_path = str(_gw().get_launchd_plist_path())
            subprocess.run(["launchctl", "bootstrap", _gw()._launchd_domain(), plist_path], check=True, timeout=30)
            subprocess.run(["launchctl", "kickstart", target], check=True, timeout=30)
        except subprocess.CalledProcessError as e2:
            _gw()._launchd_degrade_or_raise(e2, "launchctl")
            return
        _launchd_ok("✓ Service restarted")


# KeepAlive relaunches at most once per ThrottleInterval, so a replacement that exits early leaves the
# label pid-less that long. The window must outlast it or a healthy respawn reads as a failure.
LAUNCHD_SUPERVISION_VERIFY_TIMEOUT = LAUNCHD_THROTTLE_INTERVAL_S + 10.0


def wait_for_launchd_gateway_supervision(
    *,
    timeout: float = LAUNCHD_SUPERVISION_VERIFY_TIMEOUT,
    label: str | None = None,
    poll_interval: float = 0.5,
    old_pid: int | None = None,
    shutdown_timeout: float | None = None,
) -> bool:
    """Poll launchd until it supervises a live gateway; True at once if the detached fallback is active.
    ``launchd_restart`` returns once the restart is *requested* (asynchronous), so it can't see a helper
    dying before bootstrap or a ``launchctl bootstrap`` that exits 0 without registering.

    The ``_request_gateway_self_restart`` branch hands the work to the running gateway and returns
    immediately, and a plist reload is handed to a detached helper. Both are asynchronous, so a caller that
    reads "returned without raising" as "the service is up" cannot see a helper that dies before its first
    bootstrap (#88848) — nor a ``launchctl bootstrap`` that exits 0 without registering, which the reporter
    measured on macOS 26.6.1.
    Judge the outcome the way #80491 taught the helper to judge it: by a live supervised pid, never by an
    exit code.  :func:`_launchctl_supervised_pid` is already that probe, so this only adds the wait.

    ``old_pid`` is the pid launchd ran for the label *before* the restart: a restart that leaves the same
    process running is not a restart, so passing it holds the invoking profile to the same fresh-pid
    contract :func:`_wait_for_launchd_service_pid` enforces for sibling labels. With ``old_pid=None``
    (no pre-restart pid was observable) any supervised pid counts, as before.

    With ``old_pid``, ``timeout`` starts only once launchd stops reporting that pid: the graceful drain
    before it exits is bounded by ``shutdown_timeout`` (default: the gateway's own restart exit budget
    plus launchd's ``ExitTimeOut`` clamp).
    """
    if _gw()._launchd_unsupported_marker_exists():
        return True

    label = label or _gw().get_launchd_label()
    # ``timeout`` measures launchd's respawn, so it starts once the old process is gone. Until then
    # the old gateway is still draining, which is bounded by its own restart budget, not by ours:
    # a busy gateway's graceful shutdown alone can outlast ``timeout`` (a 33s drain failed a 20s
    # window although launchd respawned it at once).
    now = time.monotonic()
    shutdown_deadline = None
    if old_pid is not None:
        if shutdown_timeout is None:
            shutdown_timeout = _gw()._get_restart_exit_wait_budget() + LAUNCHD_GUI_EXIT_TIMEOUT_CLAMP_S
        shutdown_deadline = now + max(shutdown_timeout, 0.0)
    deadline = now + max(timeout, 0.0)
    while True:
        pid = _gw()._launchctl_supervised_pid(label)
        if pid is not None and pid != old_pid:
            return True
        now = time.monotonic()
        if shutdown_deadline is not None:
            if pid == old_pid and now < shutdown_deadline:
                deadline = now + max(timeout, 0.0)  # old gateway still exiting: respawn clock not started
            else:
                shutdown_deadline = None  # old pid gone (or out of budget): the respawn clock runs
        if now >= deadline:
            return False
        time.sleep(max(poll_interval, 0.01))


def launchd_status(deep: bool = False):
    plist_path = _gw().get_launchd_plist_path()
    label = _gw().get_launchd_label()
    try:
        result = subprocess.run(["launchctl", "list", label], timeout=10, **_gw()._CAPTURE_TEXT, check=False)
        service_listed = result.returncode == 0
        list_output = result.stdout
    except subprocess.TimeoutExpired:
        service_listed = False
        list_output = ""

    # Explicit mode must not infer the service namespace from the calling shell.
    domain = configured_launchd_domain()
    observed_domains = []
    if domain is not None:
        from hermes_cli.gateway_launchd_lifetime import _state
        # Inspection failures propagate as LaunchdServiceError: the CLI exits 1,
        # rather than letting scripts mistake an unknown service state for success.
        service_listed, launchd_pid = _state(subprocess.run, domain, label)
        uid = os.getuid()  # windows-footgun: ok — launchd status is a macOS-only path.
        for candidate in (f"gui/{uid}", f"user/{uid}"):
            if candidate == domain and service_listed or candidate != domain and _state(subprocess.run, candidate, label)[0]:
                observed_domains.append(candidate)
    else:
        launchd_pid = _gw()._parse_launchd_pid_from_list_output(list_output) if service_listed else None

    # Hermes PID may be a detached fallback process; when launchd IS supervising both PIDs match — don't double-count.
    from gateway.status import get_running_pid
    fallback_pid = get_running_pid(cleanup_stale=False)
    if launchd_pid is not None and fallback_pid == launchd_pid:
        fallback_pid = None

    # Marker from a 5/125 bootstrap/kickstart failure explains *why* launchd can't supervise.
    launchd_unsupported = _gw()._launchd_unsupported_marker_exists()

    print(f"Launchd plist: {plist_path}")
    print(f"Launchd domain: {domain or _gw()._launchd_domain()}")
    if domain is not None:
        print(f"Launchd registrations: {', '.join(observed_domains) or 'none'}")
        if observed_domains and observed_domains != [domain]:
            print("⚠ Unexpected/duplicate launchd domain; stop conflicting copies before repair")
    if _gw().launchd_plist_is_current():
        print("✓ Service definition matches the current Hermes install")
    else:
        print("⚠ Service definition is stale relative to the current Hermes install")
        print("  Run: hermes gateway start")

    if not service_listed:
        print("✗ Gateway service is not loaded")
        print("  Service definition exists locally but launchd has not loaded it.")
        print("  Run: hermes gateway start")
        if fallback_pid:
            print(f"  Note: a detached gateway process is running (PID {fallback_pid})")
    elif launchd_pid is not None:
        print(f"✓ Gateway is supervised by launchd (PID {launchd_pid})")
        print("  Auto-start at login and auto-restart on crash are available.")
        if launchd_unsupported:
            print("  (launchd domain was previously unavailable but is now working)")
    elif launchd_unsupported:
        print("⚠ Gateway service is registered but launchd is not supervising it")
        print("  launchd cannot manage the gateway on this macOS version.")
        if fallback_pid:
            print(f"✓ Detached fallback process is running (PID {fallback_pid})")
            print("  Cron jobs will fire. Stop with: hermes gateway stop")
        else:
            print("✗ No fallback process is running")
            print("  Run: hermes gateway start")
        print("  ⚠ Auto-start at login and auto-restart on crash are NOT available.")
    else:
        print("✓ Gateway service is registered with launchd")
        print(list_output)
        if fallback_pid:
            print(f"  Detached gateway process is running (PID {fallback_pid})")

    if deep:
        log_file = _gw().get_hermes_home() / "logs" / "gateway.log"
        if log_file.exists():
            print()
            print("Recent logs:")
            subprocess.run(["tail", "-20", str(log_file)], timeout=10, check=False)


# Explicit-label primitives used by zero-cut handover. The command runner is
# injectable so tests never execute launchctl.
def _default_launchd_gui_domain() -> str:
    uid = getattr(os, "getuid", None)
    if uid is None:
        raise RuntimeError("launchd is unavailable on this platform")
    return f"gui/{uid()}"


def bootstrap_launchd_label(label: str, plist_path: Path, *, domain: str | None = None, runner=None) -> None:
    """Bootstrap exactly ``label`` from ``plist_path`` into one launchd domain."""
    runner = runner or (lambda argv: subprocess.run(["launchctl", *argv], check=True, timeout=30))
    runner(["bootstrap", domain or _default_launchd_gui_domain(), str(plist_path)])


def bootout_launchd_label(label: str, *, domain: str | None = None, runner=None) -> None:
    """Boot out exactly ``label`` from one launchd domain."""
    runner = runner or (lambda argv: subprocess.run(["launchctl", *argv], check=True, timeout=30))
    runner(["bootout", f"{domain or _default_launchd_gui_domain()}/{label}"])


def _rewrite_stale_launchd_plist() -> bool:
    """Write the generated plist over a stale installed one this home owns; True when written."""
    plist_path = _gw().get_launchd_plist_path()
    if not plist_path.exists() or _gw().launchd_plist_is_current():
        return False
    # Runs on every gateway start/restart: a plist pinning another home is another install's gateway.
    from hermes_cli.gateway_service_owner import definition_belongs_to_home
    if not definition_belongs_to_home(plist_path, _gw().get_hermes_home(), "rewrite"):
        return False

    new_plist = _gw().generate_launchd_plist()
    if gateway_service_owner.refuse_service_write(new_plist, "launchd plist"):
        return False

    _gw()._prepare_service_launcher()
    plist_path.write_text(new_plist, encoding="utf-8")
    return True



def refresh_unloaded_launchd_plist() -> bool:
    """Rewrite a stale plist of a job launchd does not hold; the next bootstrap reads it.

    A loaded job is left to ``refresh_launchd_plist_if_needed`` (its restart path), which must
    still see the file stale to reload the job."""
    if _gw()._locate_launchd_gateway_service(_gw().get_launchd_label())[0] is not None:
        return False
    if not _rewrite_stale_launchd_plist():
        return False
    print(f"  ↻ Updated {_gw().get_launchd_plist_path().name} to match the current Hermes install")
    return True
