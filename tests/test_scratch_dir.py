"""Scratch dir contract: TMPDIR/TMP/TEMP follow HERMES_HOME/cache/scratch unless the user set them."""

import contextlib
import errno
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

from tests.waiting import wait_until

import psutil
import pytest


def _expected_mode(mode: int, path) -> int:
    """Whether chmod keeps S_ISGID depends on the kernel, group membership and sandboxing, so
    measure it: apply the same mode to a throwaway sibling on the same filesystem and expect the
    setgid bit only if that sibling kept it."""
    import tempfile

    probe = tempfile.mkdtemp(prefix=".setgid-probe-", dir=os.path.dirname(os.fspath(path)))
    try:
        os.chmod(probe, mode)
        keeps_setgid = bool(os.stat(probe).st_mode & stat.S_ISGID)
    finally:
        os.rmdir(probe)
    return mode if keeps_setgid else mode & ~stat.S_ISGID


from hermes_constants import apply_scratch_tmp_env, get_scratch_dir, prune_scratch_dir


def test_boot_hook_and_prompt_hand_the_prune_to_one_child(scratch_prune_spawns, tmp_path, monkeypatch):
    """The boot hook returns with TMPDIR pointing at a scratch dir that already exists and
    starts exactly one prune process, for that dir; the prompt build starts no other. A routed
    caller's process prunes the routed home's dir, never the launch home's."""
    import hermes_constants as constants
    from agent.prompt_builder import _local_host_hints

    monkeypatch.setattr(constants, "_scratch_pruned_roots", set())
    home = tmp_path / "launch"
    monkeypatch.setenv("HERMES_HOME", str(home))
    scratch = home / "cache" / "scratch"
    env = {"HERMES_HOME": str(home)}
    assert apply_scratch_tmp_env(env) is True
    hints = _local_host_hints()
    assert env["TMPDIR"] == str(scratch) and scratch.is_dir()
    assert f"Scratch directory: {scratch} (TMPDIR points here" in hints[0]
    assert scratch_prune_spawns == [scratch]

    monkeypatch.setattr(constants, "_scratch_pruned_roots", set())  # the routed caller's own process
    routed = tmp_path / "routed"
    token = constants.set_hermes_home_override(routed)
    try:
        assert get_scratch_dir() == routed / "cache" / "scratch"
    finally:
        constants.reset_hermes_home_override(token)
    assert scratch_prune_spawns == [scratch, routed / "cache" / "scratch"]


def test_the_process_gate_keeps_its_chance_when_the_hour_is_not_up(scratch_prune_spawns, tmp_path, monkeypatch):
    """A process that first asks inside the hour the last pass stamped keeps its chance.

    Spending the once-per-process gate before the hour check meant a gateway restarted minutes
    after a prune never pruned for the rest of its life (5 days and 18 MB of leftovers in the
    observation that prompted this test). The first call must leave the door open, and the call
    after the hour must walk through it.
    """
    import hermes_constants as constants

    monkeypatch.setattr(constants, "_scratch_pruned_roots", set(), raising=False)
    home = tmp_path / "home"
    scratch = get_scratch_dir(home, prune=False)
    stamp = scratch / ".last_prune"
    stamp.write_text("")
    recent = time.time() - 30 * 60
    os.utime(stamp, (recent, recent))

    get_scratch_dir(home)  # inside the hour: nothing to prune, and nothing spent
    assert scratch_prune_spawns == []

    elapsed = time.time() - 2 * 3600
    os.utime(stamp, (elapsed, elapsed))
    get_scratch_dir(home)  # the hour is up: the chance is still there
    assert scratch_prune_spawns == [scratch]


def _idle_entry(scratch: Path, name: str) -> Path:
    entry = scratch / name
    (entry / "sub").mkdir(parents=True)
    (entry / "sub" / "out.log").write_text("old output", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    for path in (entry / "sub" / "out.log", entry / "sub", entry):
        os.utime(path, (ancient, ancient))
    return entry


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("running_service", [False, True], ids=["booting", "running-service"])
def test_prune_leaves_no_zombie_with_a_launcher_that_never_spawns_again(tmp_path, running_service):
    """A long-lived launcher must not need another Popen to reap its completed prune, whether the
    pass was handed to init (a booting process) or kept and waited for (a running service)."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    doomed = _idle_entry(scratch, "idle")
    launcher = """
import sys
from pathlib import Path
import psutil
from hermes_constants_scratch_detach import spawn_prune
from tests.waiting import wait_until

scratch, doomed = map(Path, sys.argv[1:3])
log_file = scratch.parent.parent / "logs" / "scratch-prune.log"
spawn_prune(scratch, running_service=sys.argv[3] == "True")
wait_until(lambda: log_file.exists() and f"removed {str(doomed)!r} (" in
           log_file.read_text(encoding="utf-8-sig"), timeout=60, what="the idle entry removal")

def child_states():
    states = []
    for child in psutil.Process().children():
        try:
            states.append(child.status())
        except psutil.NoSuchProcess:  # collected between the listing and this read
            pass
    return states

wait_until(lambda: all(state == psutil.STATUS_ZOMBIE for state in child_states()),
           timeout=60, what="the prune child exiting")
# A finished child is a zombie for an instant before it is collected: bounded, never forever.
wait_until(lambda: not child_states(), timeout=15, what="the completed prune child being collected, it is still a zombie")
"""
    result = subprocess.run(
        [sys.executable, "-c", launcher, str(scratch), str(doomed), str(running_service)],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "HERMES_HOME": str(tmp_path)},
        capture_output=True, text=True, timeout=150, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not doomed.exists()


@pytest.mark.platforms("posix")
def test_a_launcher_that_replaces_itself_right_after_a_boot_pass_keeps_no_zombie(tmp_path):
    """The container case: `hermes gateway run` starts the boot-time pass and at once replaces
    itself with `sleep infinity`. A thread cannot wait across that replacement and `sleep` never
    collects a child, so the pass must not be this process's child when it ends."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    doomed = _idle_entry(scratch, "idle")
    log_file = tmp_path / "logs" / "scratch-prune.log"
    launcher = ("import os, sys; from pathlib import Path; "
                "from hermes_constants_scratch_detach import spawn_prune; "
                "spawn_prune(Path(sys.argv[1])); os.execvp('sleep', ['sleep', '600'])")
    with open(tmp_path / "launcher.err", "wb") as err:
        proc = subprocess.Popen([sys.executable, "-c", launcher, str(scratch)],
                                cwd=Path(__file__).resolve().parents[1],
                                env={**os.environ, "HERMES_HOME": str(tmp_path)},
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
    try:
        replaced = psutil.Process(proc.pid)
        wait_until(lambda: proc.poll() is not None or replaced.name() == "sleep", timeout=60,
                   what="the launcher replacing itself with sleep")
        assert proc.poll() is None, (tmp_path / "launcher.err").read_text(encoding="utf-8", errors="replace")
        wait_until(lambda: log_file.exists() and f"removed {str(doomed)!r} (" in
                   log_file.read_text(encoding="utf-8-sig"), timeout=60, what="the idle entry removal")
        # The pass ends a moment after its removal line. Left as a child of `sleep` it stays there for good.
        wait_until(lambda: not replaced.children(), timeout=15,
                   what="the finished pass leaving the replaced launcher's children, it is a zombie there")
        assert proc.poll() is None and not doomed.exists()
    finally:
        proc.kill()
        proc.wait()


def test_a_short_lived_process_still_completes_its_due_prune(tmp_path):
    """A `hermes` command that exits right after boot still gets its pass: the detached child
    removes the idle entry of the (routed) home the command resolved, after the command is gone,
    and leaves the launch home alone. Red on a daemon-thread prune, which dies with the command.
    The user's shell stays the pass's own even when everything between it and the pass exited
    first: a shell working inside an idle entry is neither signalled nor has its entry removed."""
    launch, routed = tmp_path / "launch", tmp_path / "routed"
    kept = _idle_entry(get_scratch_dir(launch, prune=False), "launch-lane")
    doomed = _idle_entry(get_scratch_dir(routed, prune=False), "routed-lane")
    shell_entry = _idle_entry(get_scratch_dir(routed, prune=False), "shell-lane")
    repo = Path(__file__).resolve().parents[1]
    launcher = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; import hermes_constants as h; "
                "h.set_hermes_home_override(Path(sys.argv[2])); h.get_scratch_dir()")
    # shell (cwd in an idle entry, stays) -> wrapper (exits once the launcher does) -> launcher
    run = "import subprocess, sys; subprocess.run(sys.argv[1:], cwd={!r}, stdin=subprocess.DEVNULL, check=True)"
    wrapper = [sys.executable, "-c", run.format(str(tmp_path)), sys.executable, "-c", launcher, str(repo), str(routed)]
    shell = [sys.executable, "-c", run.format(str(tmp_path)) + "; import time; time.sleep(120)", *wrapper]
    env = {**os.environ, "HERMES_HOME": str(launch)}
    user_shell = subprocess.Popen(shell, env=env, cwd=shell_entry / "sub", stdin=subprocess.DEVNULL)
    log_file = routed / "logs" / "scratch-prune.log"

    def removal_logged():  # the record follows the rmtree, so wait for it, not for the path
        return log_file.exists() and f"removed {str(doomed)!r} (" in log_file.read_text(encoding="utf-8-sig")

    try:
        wait_until(removal_logged, timeout=60, what="the detached prune removing the idle entry")
        assert not doomed.exists() and kept.exists() and shell_entry.exists()
        assert user_shell.poll() is None, "the user's shell was signalled"
        log = log_file.read_text(encoding="utf-8-sig")
        assert f"kept {str(shell_entry)!r} — live Hermes process pid={user_shell.pid}" in log, log
    finally:
        user_shell.kill()
        user_shell.wait(timeout=30)


@pytest.mark.platforms("linux")  # /proc starttime and prctl(PR_SET_NAME)
def test_launcher_ancestry_stamp_is_boot_relative_even_for_a_non_utf8_name(tmp_path):
    """The ancestry stamp the detached pass compares is the kernel's start tick, never a
    wall-clock birth that a clock step moves: a process whose name was cut mid-UTF-8 (comm is
    15 bytes) still gets its tick, and is recognised as itself. A wall-clock fallback there
    disowned the user's shell after a clock step and the pass killed it."""
    import hermes_constants_scratch as rules

    ready = tmp_path / "ready"
    child = subprocess.Popen([sys.executable, "-c", (
        "import ctypes, sys, time; ctypes.CDLL(None).prctl(15, ctypes.c_char_p(bytes.fromhex(sys.argv[1])), 0, 0, 0); "
        "open(sys.argv[2], 'w').close(); time.sleep(60)"), "c3a9" * 7 + "c3", str(ready)], stdin=subprocess.DEVNULL)
    try:
        wait_until(ready.exists, timeout=30, what="the child renaming itself")
        stat = Path(f"/proc/{child.pid}/stat").read_bytes()
        assert b"\xc3)" in stat  # the name really is invalid UTF-8
        stamp = rules._birth_stamp(psutil.Process(child.pid))
        assert stamp == float(int(stat.rsplit(b")", 1)[1].split()[19]))
        assert rules._same_birth(psutil.Process(child.pid), stamp)
    finally:
        child.kill()
        child.wait(timeout=30)


def test_scratch_env_follows_home_and_respects_user_tmpdir(tmp_path):
    """Unset temp vars → scratch of env HERMES_HOME; a Hermes-exported value re-derives for a routed
    home; a user/OS-set value (macOS ``/var/folders``, ``%TEMP%``) is never touched."""
    home_a, home_b = tmp_path / "a", tmp_path / "b"
    env = {"HERMES_HOME": str(home_a)}
    assert apply_scratch_tmp_env(env) is True
    scratch_a = str(home_a / "cache" / "scratch")
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == env["HERMES_SCRATCH_DIR"] == scratch_a
    assert os.path.isdir(scratch_a)

    env["HERMES_HOME"] = str(home_b)  # child served under another profile's home
    assert apply_scratch_tmp_env(env) is True
    assert env["TMPDIR"] == str(home_b / "cache" / "scratch")

    user_env = {"HERMES_HOME": str(home_a), "TMPDIR": "/var/folders/zz"}
    assert apply_scratch_tmp_env(user_env) is False
    assert user_env["TMPDIR"] == "/var/folders/zz" and "HERMES_SCRATCH_DIR" not in user_env
    assert "TMP" not in user_env  # a partially user-set triple is left exactly as found


@pytest.mark.platforms("posix")
def test_boot_hook_still_prunes_when_a_user_tmpdir_wins(scratch_prune_spawns, tmp_path, monkeypatch):
    """A boot env that already carries a temp value still gets its scratch root pruned.

    macOS exports ``TMPDIR=/var/folders/...`` to every process, so the boot hook leaves the
    temp vars alone. Stopping there left the 24h cleanup without a trigger on such a host:
    nothing else on the boot path asks for the scratch dir.
    """
    import hermes_constants as hc

    monkeypatch.setattr(hc, "_scratch_pruned_roots", set(), raising=False)
    home, user_tmp = tmp_path / "home", str(tmp_path / "user-tmp")
    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in ("TMPDIR", "TMP", "TEMP"):
        monkeypatch.setenv(key, user_tmp)
    monkeypatch.delenv("HERMES_SCRATCH_DIR", raising=False)

    assert hc.export_scratch_tmp_env() is False
    assert scratch_prune_spawns == [] and not home.exists()  # no scratch dir yet: nothing is created

    scratch = get_scratch_dir(home, prune=False)
    assert hc.export_scratch_tmp_env() is False
    assert os.environ["TMPDIR"] == user_tmp  # the user's value still wins for the temp vars
    assert scratch_prune_spawns == [scratch]


@pytest.mark.platforms("windows")
def test_boot_hook_starts_no_pass_on_windows(scratch_prune_spawns, tmp_path, monkeypatch):
    """Windows refuses to rename or delete a folder while a process holds a file in it, and a
    prune pass holds one in the home for as long as it runs. A helper booted for a profile (a
    plugin host, a profile hook) is often followed at once by a rename or delete of that profile,
    so a boot starts no pass there, however stale the stamp; sessions and the gateway still do.
    """
    import hermes_constants as hc

    monkeypatch.setattr(hc, "_scratch_pruned_roots", set(), raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in ("TMPDIR", "TMP", "TEMP"):  # the OS sets TEMP and TMP for every Windows process
        monkeypatch.setenv(key, str(tmp_path / "os-temp"))
    monkeypatch.delenv("HERMES_SCRATCH_DIR", raising=False)
    scratch = get_scratch_dir(home, prune=False)

    assert hc.export_scratch_tmp_env() is False
    assert scratch_prune_spawns == [] and not (scratch / ".last_prune").exists()


def test_bootstrap_import_exports_scratch_to_process_and_children(tmp_path):
    """``import hermes_bootstrap`` alone makes ``tempfile`` (this process AND a child) land in scratch."""
    env = {k: v for k, v in os.environ.items() if k not in ("TMPDIR", "TMP", "TEMP", "HERMES_SCRATCH_DIR")}
    env["HERMES_HOME"] = str(tmp_path)
    code = ("import tempfile, os, subprocess, sys; import hermes_bootstrap; "
            "print(tempfile.gettempdir()); "
            "print(subprocess.run([sys.executable, '-c', 'import tempfile;print(tempfile.gettempdir())'],"
            " capture_output=True, text=True).stdout.strip())")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, encoding="utf-8",
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), check=True)
    expected = str(tmp_path / "cache" / "scratch")
    assert out.stdout.split() == [expected, expected]

def test_user_tmpdir_does_not_disable_scratch_pruning(tmp_path, monkeypatch, scratch_prune_spawns):
    """macOS exports TMPDIR, so maintenance must still run without overriding it."""
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "_scratch_pruned_once", False)
    home = tmp_path / "home"
    scratch = get_scratch_dir(home, prune=False)
    idle = scratch / "idle"
    idle.mkdir()
    (idle / "payload").write_text("x", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    os.utime(idle / "payload", (ancient, ancient))
    os.utime(idle, (ancient, ancient))
    env = {"HERMES_HOME": str(home), "TMPDIR": "/var/folders/system-temp"}

    assert apply_scratch_tmp_env(env) is False
    assert env["TMPDIR"] == "/var/folders/system-temp"
    assert scratch_prune_spawns == [scratch]
    # The autouse fixture captures child launches. Exercise the same pass synchronously here.
    assert hermes_constants.prune_scratch_dir(scratch) == 1
    assert not idle.exists()


def test_prune_removes_idle_entries_and_keeps_trees_written_deep_inside(tmp_path):
    """Idle retention: an entry goes when nothing in its subtree was written within the window;
    a tree whose only recent write is three levels down is still in use and stays, even though
    its top-level mtime is ancient (a directory's mtime ignores writes below its children)."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    idle, live, fresh = scratch / "idle", scratch / "live", scratch / "fresh.txt"
    deep = live / "lane" / "wt"
    deep.mkdir(parents=True)
    idle.mkdir()
    (idle / "f").write_text("x", encoding="utf-8")
    (deep / "log").write_text("x", encoding="utf-8")
    fresh.write_text("y", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    for path in (idle, idle / "f", live, live / "lane", deep):
        os.utime(path, (ancient, ancient))
    assert prune_scratch_dir(scratch) == 1
    assert not idle.exists() and live.exists() and fresh.exists()


@pytest.mark.platforms("posix")  # DirEntry.stat() reports st_nlink only on POSIX
def test_prune_ignores_freshened_hardlinks_shared_with_a_live_repo(tmp_path):
    """``git clone --local`` hardlinks packs into a scratch clone; when git freshens the source
    repo's copy the shared inode's mtime moves, which must not keep the idle clone alive."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    live_pack = tmp_path / "live-repo" / "pack-1.pack"
    live_pack.parent.mkdir()
    live_pack.write_bytes(b"P" * 64)
    clone = scratch / "clone" / ".git" / "objects" / "pack"
    clone.mkdir(parents=True)
    os.link(live_pack, clone / "pack-1.pack")
    ancient = time.time() - 30 * 3600
    for path in (clone, clone.parent, clone.parent.parent, scratch / "clone"):
        os.utime(path, (ancient, ancient))
    os.utime(live_pack)  # the live repo freshens its pack: the shared inode is "recent"
    assert prune_scratch_dir(scratch) == 1
    assert not (scratch / "clone").exists() and live_pack.read_bytes() == b"P" * 64


@pytest.mark.platforms("posix")  # POSIX directory modes
class TestScratchDirPermissionPolicy:
    """get_scratch_dir must honor the home permission policy instead of a blanket 0700:
    an explicit HERMES_HOME_MODE and a managed/shared home win (#117347)."""

    @staticmethod
    def _native_mode_after_chmod(path, requested=0o2770):
        """Return what this host/filesystem preserves from a real chmod request.

        macOS may clear setgid when the directory group is not one of the caller's groups.
        The portable contract is to request the operator's mode and preserve every bit the
        host accepts, not to pretend all POSIX filesystems retain identical special bits.
        """
        os.chmod(path, requested)
        return stat.S_IMODE(os.stat(path).st_mode)

    def _isolate_env(self, monkeypatch, tmp_path):
        # A known, marker-free effective home: each case below plants `.managed` in the home whose
        # scratch dir it exercises (`get_scratch_dir(home)` reads the marker there), and the real
        # home's own marker must not leak into callers that still resolve the effective home.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        monkeypatch.setattr("hermes_constants._detect_container", lambda: False)
        for var in ("HERMES_HOME_MODE", "HERMES_MANAGED", "HERMES_CONTAINER",
                    "HERMES_SKIP_CHMOD", "HERMES_UID", "HERMES_GID"):
            monkeypatch.delenv(var, raising=False)

    def test_default_is_owner_only(self, tmp_path, monkeypatch):
        self._isolate_env(monkeypatch, tmp_path)
        scratch = get_scratch_dir(tmp_path, prune=False)
        assert stat.S_IMODE(os.stat(scratch).st_mode) == 0o700

    def test_explicit_home_mode_uses_native_chmod_semantics(self, tmp_path, monkeypatch):
        self._isolate_env(monkeypatch, tmp_path)
        probe = tmp_path / "mode-probe"
        probe.mkdir()
        expected = self._native_mode_after_chmod(probe)
        monkeypatch.setenv("HERMES_HOME_MODE", "2770")
        scratch = get_scratch_dir(tmp_path, prune=False)
        assert stat.S_IMODE(os.stat(scratch).st_mode) == expected

    def test_managed_env_leaves_preexisting_mode_untouched(self, tmp_path, monkeypatch):
        self._isolate_env(monkeypatch, tmp_path)
        monkeypatch.setenv("HERMES_MANAGED", "nixos")
        pre = tmp_path / "cache" / "scratch"
        pre.mkdir(parents=True)
        expected = self._native_mode_after_chmod(pre)
        scratch = get_scratch_dir(tmp_path, prune=False)
        assert stat.S_IMODE(os.stat(scratch).st_mode) == expected

    def test_managed_marker_file_leaves_preexisting_mode_untouched(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        self._isolate_env(monkeypatch, tmp_path)
        (home / ".managed").write_text("nixos", encoding="utf-8")
        pre = home / "cache" / "scratch"
        pre.mkdir(parents=True)
        expected = self._native_mode_after_chmod(pre)
        scratch = get_scratch_dir(home, prune=False)
        assert stat.S_IMODE(os.stat(scratch).st_mode) == expected

    def test_empty_managed_marker_counts_as_managed(self, tmp_path, monkeypatch):
        # Legacy NixOS module wrote an empty marker; config.get_managed_system treats it as
        # managed, so the parity twin must too (not re-enable chmod on managed installs).
        home = tmp_path / "home"
        home.mkdir()
        self._isolate_env(monkeypatch, tmp_path)
        (home / ".managed").write_text("", encoding="utf-8")
        pre = home / "cache" / "scratch"
        pre.mkdir(parents=True)
        expected = self._native_mode_after_chmod(pre)
        scratch = get_scratch_dir(home, prune=False)
        assert stat.S_IMODE(os.stat(scratch).st_mode) == expected

    def test_unreadable_managed_marker_counts_as_managed(self, tmp_path, monkeypatch):
        # A marker that exists but cannot be read (OSError -> "") still counts as managed.
        home = tmp_path / "home"
        home.mkdir()
        self._isolate_env(monkeypatch, tmp_path)
        (home / ".managed").mkdir()
        pre = home / "cache" / "scratch"
        pre.mkdir(parents=True)
        expected = self._native_mode_after_chmod(pre)
        scratch = get_scratch_dir(home, prune=False)
        assert stat.S_IMODE(os.stat(scratch).st_mode) == expected

    def test_effective_home_marker_does_not_govern_another_homes_scratch(self, tmp_path, monkeypatch):
        # The caller's home decides the policy. A boot caller (``export_scratch_tmp_env``) and
        # ``hermes doctor`` have already resolved theirs, so the marker lookup must not fall back
        # to ``get_hermes_home()``: for a sticky profile with HERMES_HOME unset that lookup warns
        # about the default profile on every command, and it is the wrong home to judge by anyway.
        selected = tmp_path / "home"
        selected.mkdir()
        self._isolate_env(monkeypatch, tmp_path)
        (selected / ".managed").write_text("nixos", encoding="utf-8")
        other = tmp_path / "other"
        pre = other / "cache" / "scratch"
        pre.mkdir(parents=True)
        os.chmod(pre, 0o750)
        assert stat.S_IMODE(os.stat(get_scratch_dir(other, prune=False)).st_mode) == 0o700

    def test_canonical_container_signal_without_env_override_keeps_operator_mode(self, tmp_path, monkeypatch):
        # Podman/containerd/K8s runtimes often don't export HERMES_CONTAINER; the canonical
        # _detect_container breadth (not the narrower legacy signal set) must skip the chmod.
        self._isolate_env(monkeypatch, tmp_path)
        monkeypatch.setattr("hermes_constants._detect_container", lambda: True)
        pre = tmp_path / "cache" / "scratch"
        pre.mkdir(parents=True)
        os.chmod(pre, 0o750)
        scratch = get_scratch_dir(tmp_path, prune=False)
        assert stat.S_IMODE(os.stat(scratch).st_mode) == 0o750

    def test_repeated_calls_do_not_strip_filesystem_supported_mode_bits(self, tmp_path, monkeypatch):
        self._isolate_env(monkeypatch, tmp_path)
        probe = tmp_path / "mode-probe"
        probe.mkdir()
        expected = self._native_mode_after_chmod(probe)
        monkeypatch.setenv("HERMES_HOME_MODE", "2770")
        first = get_scratch_dir(tmp_path, prune=False)
        second = get_scratch_dir(tmp_path, prune=False)
        assert first == second
        assert stat.S_IMODE(os.stat(second).st_mode) == expected

    def test_container_keeps_operator_mode_but_honors_explicit(self, tmp_path, monkeypatch):
        self._isolate_env(monkeypatch, tmp_path)
        monkeypatch.setenv("HERMES_CONTAINER", "1")
        pre = tmp_path / "cache" / "scratch"
        pre.mkdir(parents=True)
        os.chmod(pre, 0o750)
        assert stat.S_IMODE(os.stat(get_scratch_dir(tmp_path, prune=False)).st_mode) == 0o750
        probe = tmp_path / "mode-probe"
        probe.mkdir()
        expected = self._native_mode_after_chmod(probe)
        monkeypatch.setenv("HERMES_HOME_MODE", "2770")
        scratch = get_scratch_dir(tmp_path, prune=False)
        assert stat.S_IMODE(os.stat(scratch).st_mode) == expected

    def test_hermes_uid_gid_applied_to_scratch(self, tmp_path, monkeypatch):
        self._isolate_env(monkeypatch, tmp_path)
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        with patch.object(os, "chown") as mock_chown:
            get_scratch_dir(tmp_path, prune=False)
        mock_chown.assert_called_once_with(tmp_path / "cache" / "scratch", 1000, 911)


@pytest.mark.platforms("posix")  # POSIX file modes
def test_secure_file_skips_chmod_on_canonical_container_signal(tmp_path, monkeypatch):
    """_secure_file skips on the same canonical container signal that apply_secure_dir_policy /
    get_scratch_dir already honor (one policy implementation in hermes_constants)."""
    from hermes_cli import config

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for var in ("HERMES_MANAGED", "HERMES_CONTAINER", "HERMES_SKIP_CHMOD"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("hermes_constants._detect_container", lambda: True)
    f = tmp_path / "config.yaml"
    f.write_text("", encoding="utf-8")
    os.chmod(f, 0o640)
    config._secure_file(f)
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o640


def test_prune_reaps_process_living_in_idle_entry_and_spares_live_tree(tmp_path):
    """A process whose cwd is inside an idle entry is gone by the time the entry is
    (a lane's headless browsers survived for days with a deleted cwd); one living in a
    tree that is still being written is not touched."""
    import subprocess

    scratch = get_scratch_dir(tmp_path, prune=False)
    idle, live = scratch / "idle-lane" / "wt", scratch / "live-lane" / "wt"
    idle.mkdir(parents=True)
    live.mkdir(parents=True)
    ancient = time.time() - 30 * 3600
    for path in (idle.parent, idle, live.parent, live):
        os.utime(path, (ancient, ancient))
    (live / "log").write_text("still writing", encoding="utf-8")
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    doomed = subprocess.Popen(sleeper, cwd=str(idle), stdin=subprocess.DEVNULL)
    spared = subprocess.Popen(sleeper, cwd=str(live), stdin=subprocess.DEVNULL)
    try:
        assert prune_scratch_dir(scratch) == 1
        assert doomed.wait(timeout=10) is not None
        assert spared.poll() is None
        assert not idle.parent.exists() and live.exists()
    finally:
        for proc in (doomed, spared):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


@pytest.mark.platforms("posix")  # Windows cannot delete a directory a process works in
def test_prune_spares_a_deleted_cwd_inside_a_live_entry_and_reaps_one_whose_entry_is_gone(tmp_path):
    """A deleted cwd is an orphan only when its whole entry is gone. A live entry's job may
    delete its own working dir (a concurrent pytest run's tmp_path under the shared runner
    root); TERMing it from another run's prune made that job's tracked exit a false -1."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    live_sub, gone_sub = scratch / "live-lane" / "wt", scratch / "gone-lane" / "wt"
    for path in (live_sub, gone_sub):
        path.mkdir(parents=True)
    (scratch / "live-lane" / "log").write_text("still writing", encoding="utf-8")
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    spared = subprocess.Popen(sleeper, cwd=str(live_sub), stdin=subprocess.DEVNULL)
    orphan = subprocess.Popen(sleeper, cwd=str(gone_sub), stdin=subprocess.DEVNULL)
    shutil.rmtree(live_sub)
    shutil.rmtree(gone_sub.parent)
    try:
        assert prune_scratch_dir(scratch) == 0
        assert orphan.wait(timeout=10) is not None
        assert spared.poll() is None
    finally:
        for proc in (spared, orphan):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


def test_prune_records_removals_and_kills_in_scratch_prune_log(tmp_path: Path) -> None:
    """Every removed entry and every signalled process leaves a line in
    ``<home>/logs/scratch-prune.log``: the prune's own handler writes it, so the boot-time
    prune (before ``setup_logging()``) is not silent. An entry rmtree could not delete is
    neither counted nor recorded as removed (#132401)."""
    import subprocess

    scratch = get_scratch_dir(tmp_path, prune=False)
    gone, stuck_entry = scratch / "idle-lane", scratch / "stuck-lane"
    ancient = time.time() - 30 * 3600
    for entry in (gone, stuck_entry):
        entry.mkdir()
        (entry / "out.md").write_text("deliverable", encoding="utf-8")
        for path in (entry / "out.md", entry):
            os.utime(path, (ancient, ancient))
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=str(gone),
                              stdin=subprocess.DEVNULL)
    real_rename = os.rename

    def rename(src, dst, *args, **kwargs):
        if os.path.basename(os.fspath(src)) == stuck_entry.name:
            return None
        return real_rename(src, dst, *args, **kwargs)

    try:
        with patch("hermes_constants_scratch.os.rename", rename):
            assert prune_scratch_dir(scratch) == 1
        assert worker.wait(timeout=10) is not None
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=10)
    log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig")
    assert f"removed {str(gone)!r} (" in log
    assert f"sent TERM pid={worker.pid} " in log
    assert f"could not fully remove {str(stuck_entry)!r}" in log and f"removed {str(stuck_entry)!r}" not in log


@pytest.mark.platforms("linux")  # macOS and Windows filesystems reject non-UTF-8 names
def test_prune_log_keeps_record_of_non_utf8_name(tmp_path: Path) -> None:
    """A legal POSIX name that is not UTF-8 is written escaped, not dropped with its record."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    raw = os.fsencode(scratch) + b"/old-\xff"
    with open(raw, "wb") as out:
        out.write(b"x")
    ancient = time.time() - 30 * 3600
    os.utime(raw, (ancient, ancient))
    assert prune_scratch_dir(scratch) == 1
    log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig")
    assert "removed " in log and "old-\\udcff" in log


@pytest.mark.platforms("linux")  # Windows rejects newlines in names
def test_prune_log_escapes_newline_in_name(tmp_path: Path) -> None:
    """A newline in a legal POSIX name is written escaped, so the record stays one line and
    the rest of the name cannot pass for a record of its own."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "old\nscratch prune: removed fake-entry"
    entry.write_text("x", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    os.utime(entry, (ancient, ancient))
    assert prune_scratch_dir(scratch) == 1
    lines = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig").splitlines()
    assert len(lines) == 1
    assert "old\\nscratch prune: removed fake-entry" in lines[0]


@pytest.mark.platforms("posix")  # POSIX rename semantics
def test_prune_log_keeps_record_when_another_prune_rotated_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two prunes of one home can both reach rollover: the other one renames
    ``scratch-prune.log`` between this one's existence check and its rename. The rotation is
    already done, so the record goes to the new file instead of being dropped."""
    import hermes_constants_scratch

    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "idle-lane"
    entry.write_text("x", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    os.utime(entry, (ancient, ancient))
    log = tmp_path / "logs" / "scratch-prune.log"
    log.parent.mkdir()
    log.write_bytes(b"x" * 200)
    monkeypatch.setattr(hermes_constants_scratch, "_PRUNE_LOG_MAX_BYTES", 100)
    real_rename = os.rename
    raced: list[str] = []

    def rename(src: str, dst: str, *args: object, **kwargs: object) -> None:
        if os.fspath(src) == str(log) and not raced:
            raced.append(dst)
            real_rename(src, dst)  # the other prune's rename lands first
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", rename)
    assert prune_scratch_dir(scratch) == 1
    assert raced
    records = "".join(p.read_text(encoding="utf-8-sig", errors="replace")
                      for p in log.parent.glob("scratch-prune.log*"))
    assert f"removed {str(entry)!r} (" in records


def test_prune_releases_git_worktree_registration_of_idle_entry(tmp_path):
    """Deleting a scratch entry that held a linked worktree leaves the repo with no
    dangling registration (10 sat in one repo's ``git worktree list`` after cleanup)."""
    import subprocess

    def git(*args, cwd):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                       stdin=subprocess.DEVNULL, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull,
                                                     "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
                                                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"})

    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    (repo / "f").write_text("x", encoding="utf-8")
    git("add", "f", cwd=repo)
    git("commit", "-q", "-m", "init", cwd=repo)
    scratch = get_scratch_dir(tmp_path, prune=False)
    tree = scratch / "lane" / "abwt"
    tree.parent.mkdir()
    git("worktree", "add", "-q", "--detach", str(tree), cwd=repo)
    ancient = time.time() - 30 * 3600
    for dirpath, dirnames, filenames in os.walk(tree.parent):
        for name in dirnames + filenames:
            try:
                os.utime(os.path.join(dirpath, name), (ancient, ancient), follow_symlinks=False)
            except NotImplementedError:
                # Windows: os.utime has no follow_symlinks parameter.
                os.utime(os.path.join(dirpath, name), (ancient, ancient))
    os.utime(tree.parent, (ancient, ancient))
    assert prune_scratch_dir(scratch) == 1
    listing = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=repo, capture_output=True,
                             text=True, stdin=subprocess.DEVNULL, check=True).stdout
    # The tree is held, not deleted: its registration is kept so a restore stays valid.
    assert not tree.exists() and str(tree) in listing
    held = next((tmp_path / "cache" / ".scratch-trash").glob("*/entries/lane"))
    assert held.exists()
    import hermes_constants_scratch as retention
    assert retention.purge_expired_holds(scratch, time.time() + 3 * 24 * 3600, retention.logger) == 1
    listing = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=repo, capture_output=True,
                             text=True, stdin=subprocess.DEVNULL, check=True).stdout
    assert str(tree) not in listing and not held.exists()



def test_write_during_size_walk_is_rescued(tmp_path: Path) -> None:
    """F6 on #139850: no full-tree walk may sit between the final re-check and rmtree.
    A writer overwrites an old file while the prune is sizing the doomed entry; the
    re-check must still see it. Red when the size walk runs after the re-check: the
    entry is destroyed with the fresh write inside."""
    import hermes_constants_scratch as scratch_mod

    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "sized-lane"
    entry.mkdir()
    payload = entry / "payload"
    payload.write_text("OLD", encoding="utf-8")
    ancient = time.time() - 48 * 3600
    for path in (payload, entry):
        os.utime(path, (ancient, ancient))
    real_tree_bytes = scratch_mod._tree_bytes

    def write_during_size_walk(path):
        payload.write_text("FRESH", encoding="utf-8")
        return real_tree_bytes(path)

    with patch("hermes_constants_scratch._tree_bytes", write_during_size_walk):
        assert prune_scratch_dir(scratch) == 0
    assert payload.read_text(encoding="utf-8-sig") == "FRESH", "write during size walk was destroyed"
    log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig")
    assert f"rescued {str(entry)!r} " in log, log

def test_midprune_resumed_write_is_rescued(tmp_path: Path) -> None:
    """F1 on #132401, ported from 3f72fd9c8e (#132455): a writer whose cwd is outside
    scratch — invisible to the reap — resumes during the prune's own reap window and
    lands a fresh file in a doomed entry. The doomed list is a candidate list, never a
    verdict: the entry is re-validated with the same idleness walk immediately before
    deletion, rescued, recorded in ``scratch-prune.log``, and never counted as removed.
    Red on pre-fix code: the entry is destroyed with the fresh write inside."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "resumed-lane"
    entry.mkdir()
    (entry / "old-output.md").write_text("stale content\n", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    for path in (entry / "old-output.md", entry):
        os.utime(path, (ancient, ancient))
    fresh = entry / "resumed-work.md"

    def write_during_reap(root, doomed, *args, **kwargs):
        # The resumed writer lands its fresh write mid-prune: selection is done,
        # the deletion loop has not started. This is the F1 window.
        fresh.write_text("FRESH RESUMED WORK\n", encoding="utf-8")
        return 0

    with patch("hermes_constants_scratch.reap_processes_rooted_in", write_during_reap):
        assert prune_scratch_dir(scratch) == 0  # rescued — not counted as removed
    assert fresh.exists(), "fresh mid-prune write was destroyed"
    assert entry.exists()
    log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig")
    assert f"rescued {str(entry)!r} " in log, log
    assert f"removed {str(entry)!r} (" not in log, log


def test_midprune_nested_overwrite_is_rescued_by_descending_recheck(tmp_path: Path) -> None:
    """Greptile P2 on #134173: the mid-prune re-validation must descend the whole
    subtree, and the original rescue test could not pin that — a fresh file created
    directly in ``entry`` also bumps the entry directory's own mtime, so a shallow
    re-check that never looked below the top level would rescue it too. This case
    holds every directory mtime ancient and touches only an existing file deep in
    an old nested tree (an overwrite bumps the file's mtime alone), so a top-level
    re-check sees idle and deletes real work while the descending walk rescues it.
    Red against a shallow (lstat-only) re-validation; green against the subtree walk."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "nested-resume-lane"
    deep = entry / "lane" / "wt"  # three levels, every directory aged below
    deep.mkdir(parents=True)
    payload = deep / "old-output.md"
    payload.write_text("stale content\n", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    for path in (payload, deep, deep.parent, entry):
        os.utime(path, (ancient, ancient))

    def overwrite_during_reap(root, doomed, *args, **kwargs):
        # The resumed writer overwrites an existing file inside the old nested
        # tree: no directory mtime changes — only the file's own timestamp moves.
        payload.write_text("FRESH OVERWRITE, DEEP\n", encoding="utf-8")
        return 0

    with patch("hermes_constants_scratch.reap_processes_rooted_in", overwrite_during_reap):
        assert prune_scratch_dir(scratch) == 0  # rescued — not counted as removed
    assert payload.read_text(encoding="utf-8-sig") == "FRESH OVERWRITE, DEEP\n", (
        "deep mid-prune overwrite was destroyed"
    )
    assert entry.exists()
    log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig")
    assert f"rescued {str(entry)!r} " in log, log
    assert f"removed {str(entry)!r} (" not in log, log


def test_midprune_vanished_entry_is_recorded_not_counted(tmp_path: Path) -> None:
    """The third state beside rescued and kept: an entry deleted by an outside actor
    during the reap window is recorded as vanished — not a rescue (no touch happened),
    not a scan failure (nothing is unreadable), and never counted as removed (we did
    not remove it). Pins the tri-state audit born in the P3 review of #134173."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "doomed-lane"
    entry.mkdir()
    (entry / "old-output.md").write_text("stale content\n", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    for path in (entry / "old-output.md", entry):
        os.utime(path, (ancient, ancient))

    def remove_during_reap(root, doomed, *args, **kwargs):
        # An outside actor (a lane's own cleanup) deletes the entry mid-prune.
        shutil.rmtree(entry)
        return 0

    with patch("hermes_constants_scratch.reap_processes_rooted_in", remove_during_reap):
        assert prune_scratch_dir(scratch) == 0  # gone, but not by our hand
    assert not entry.exists()
    log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig")
    assert f"entry {str(entry)!r} vanished" in log, log
    assert f"rescued {str(entry)!r} " not in log, log
    assert "re-scan failed" not in log, log


def test_postremoval_residue_is_not_counted_as_removed(tmp_path: Path) -> None:
    """A rename that leaves the source behind must not count or log a removal."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "residue-lane"
    entry.mkdir()
    payload = entry / "result.txt"
    payload.write_text("still here", encoding="utf-8")
    ancient = time.time() - 30 * 3600
    for path in (payload, entry):
        os.utime(path, (ancient, ancient))
    log_file = tmp_path / "logs" / "scratch-prune.log"

    def rename(src, dst, *args, **kwargs):
        return None

    with patch("hermes_constants_scratch.reap_processes_rooted_in", lambda *a, **k: 0), \
         patch("hermes_constants_scratch.os.rename", rename):
        assert prune_scratch_dir(scratch) == 0  # rename did not move it
    assert entry.exists() and payload.read_text(encoding="utf-8-sig") == "still here"
    log = log_file.read_text(encoding="utf-8-sig")
    assert f"removed {str(entry)!r} (" not in log, log
    assert "could not fully remove" in log, log
    assert "could not confirm removal" not in log, log


@pytest.mark.parametrize("move", [False, True], ids=["residue", "moved"])
@pytest.mark.parametrize("error", [errno.EACCES, errno.EIO])
def test_postremoval_unreadable_entry_is_not_counted_as_removed(tmp_path, move, error):
    """Only ENOENT confirms removal; another lstat error leaves the result unknown."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = _idle_entry(scratch, "unknown-removal")
    real_rename, real_lstat = os.rename, os.lstat
    attempted = False
    post_move_checks = 0

    def rename(src, dst, *args, **kwargs):
        nonlocal attempted
        if move:
            real_rename(src, dst, *args, **kwargs)
        attempted = True

    def lstat(path, *args, **kwargs):
        nonlocal post_move_checks
        if attempted and os.fspath(path) == os.fspath(entry):
            post_move_checks += 1
            # Let hold_expired_entry observe its result, then fail the caller's
            # independent removal-confirmation check (never lexists()).
            if post_move_checks > 1:
                raise OSError(error, "post-move stat failed")
        return real_lstat(path, *args, **kwargs)

    with patch("hermes_constants_scratch.os.rename", rename), \
         patch("hermes_constants_scratch.os.lstat", lstat):
        assert prune_scratch_dir(scratch) == 0
    log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert f"could not confirm removal of {str(entry)!r}" in log
    assert f"removed {str(entry)!r} (" not in log
    assert entry.exists() is not move
    if move:
        held = next((tmp_path / "cache" / ".scratch-trash").glob("*/entries/unknown-removal"))
        assert (held / "sub" / "out.log").read_text(encoding="utf-8") == "old output"


@pytest.mark.platforms("posix")
@pytest.mark.live_system_guard_bypass  # a red run must kill the orphan this test made (reparented to init)
def test_prune_keeps_entry_a_registered_hermes_process_works_in_but_reaps_orphans(tmp_path, monkeypatch):
    """#132401 live-worker guard: a background process Hermes itself started (tracked in the
    process registry's ``processes.json``) is never reaped, and the idle entry it works in is
    kept with an audit line. The orphaned grandchild of a registered shell that already exited
    is no longer Hermes' — it is still reaped and its entry removed. Red on the cwd-only reap."""
    from terminal_backends.process_registry import ProcessRegistry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scratch = get_scratch_dir(tmp_path, prune=False)
    owned_dir, orphan_dir = scratch / "live-worker", scratch / "dead-lane"
    owned_dir.mkdir()
    orphan_dir.mkdir()
    sleeper = f"{shlex.quote(sys.executable)} -c 'import time; time.sleep(60)'"
    pidfile = tmp_path / "orphan.pid"
    registry = ProcessRegistry()
    worker = registry.spawn_local(sleeper, cwd=str(owned_dir))
    lane = registry.spawn_local(f"{sleeper} >/dev/null 2>&1 </dev/null & echo $! > {shlex.quote(str(pidfile))}",
                                cwd=str(orphan_dir))
    def _lane_done():
        registry.poll(lane.id)
        return lane.exited and pidfile.exists() and pidfile.read_text(encoding="utf-8-sig").strip()
    orphan = int(wait_until(_lane_done, timeout=15, what="lane shell exits after forking its orphan"))
    ancient = time.time() - 30 * 3600
    for path in (owned_dir, orphan_dir):
        os.utime(path, (ancient, ancient))
    try:
        assert prune_scratch_dir(scratch) == 1
        assert owned_dir.exists() and not orphan_dir.exists()
        assert worker.process.poll() is None, "registered Hermes worker was reaped"
        def _orphan_gone():
            try:
                return psutil.Process(orphan).status() == psutil.STATUS_ZOMBIE
            except psutil.NoSuchProcess:
                return True
        wait_until(_orphan_gone, timeout=10, what="orphan reaped")
        log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig")
        assert f"kept {str(owned_dir)!r} — live Hermes process pid=" in log, log
    finally:
        registry.kill_process(worker.id)
        with contextlib.suppress(psutil.Error):
            psutil.Process(orphan).kill()


@pytest.mark.platforms("posix")
def test_prune_keeps_entry_the_pruning_sessions_own_lineage_works_in(tmp_path, monkeypatch):
    """#132401 review: a live session inside an idle entry that launches another Hermes
    command is the pruner's ancestor — never signalled, and its entry must not be deleted
    from under it either."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    session_dir = scratch / "session-cwd"
    session_dir.mkdir()
    ancient = time.time() - 30 * 3600
    os.utime(session_dir, (ancient, ancient))
    monkeypatch.chdir(session_dir)
    assert prune_scratch_dir(scratch) == 0
    assert session_dir.exists()


@pytest.mark.platforms("posix")
@pytest.mark.live_system_guard_bypass  # the helper outlives the spawner the test killed
def test_prune_owner_lookup_survives_symlinked_scratch_and_drops_orphaned_mcp_helpers(tmp_path, monkeypatch):
    """#132401 review: the owning home comes from the configured scratch path even when it is a
    symlink onto another disk, and an MCP helper whose recorded spawner died is an orphan again
    (reaped, entry removed) while a live background worker keeps its entry."""
    from hermes_cli import process_identity
    from terminal_backends.process_registry import ProcessRegistry

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    elsewhere = tmp_path / "other-disk" / "scratch"
    elsewhere.mkdir(parents=True)
    (home / "cache").mkdir()
    (home / "cache" / "scratch").symlink_to(elsewhere, target_is_directory=True)
    scratch = home / "cache" / "scratch"
    owned_dir, helper_dir = scratch / "live-worker", scratch / "orphan-helper"
    owned_dir.mkdir()
    helper_dir.mkdir()
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    registry = ProcessRegistry()
    worker = registry.spawn_local(" ".join(shlex.quote(a) for a in sleeper), cwd=str(owned_dir))
    helper = subprocess.Popen(sleeper, cwd=str(helper_dir), stdin=subprocess.DEVNULL)
    # A real spawner registers the helper the way the MCP client does, then dies.
    repo = str(Path(__file__).resolve().parents[1])
    spawner = subprocess.Popen(
        [sys.executable, "-c",
         f"import sys; sys.path.insert(0, {repo!r}); from hermes_cli.process_identity import register_child; "
         f"assert register_child({helper.pid}, 'mcp-helper'); import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL, env={**os.environ, "HERMES_HOME": str(home)})
    wait_until(lambda: helper.pid in {e.get("pid") for e in process_identity.ledger_entries(all_installs=True)},
               timeout=20, what="spawner registered the mcp-helper")
    spawner.kill()
    spawner.wait(timeout=10)
    assert process_identity.spawner_is_dead(next(
        e for e in process_identity.ledger_entries(all_installs=True) if e.get("pid") == helper.pid)) is True
    ancient = time.time() - 30 * 3600
    for path in (owned_dir, helper_dir):
        os.utime(path, (ancient, ancient))
    try:
        assert prune_scratch_dir(scratch) == 1
        assert owned_dir.exists() and not helper_dir.exists()
        assert worker.process.poll() is None, "registered worker under a symlinked scratch was reaped"
        assert helper.wait(timeout=10) is not None, "orphaned mcp-helper was kept"
    finally:
        registry.kill_process(worker.id)
        if helper.poll() is None:
            helper.kill()
            helper.wait(timeout=10)


def _age_tree(path: Path, hours: float = 30) -> None:
    """Make *path* and everything beneath it look idle for *hours* (symlinks not followed)."""
    ancient = time.time() - hours * 3600
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            os.utime(os.path.join(dirpath, name), (ancient, ancient), follow_symlinks=False)
    os.utime(path, (ancient, ancient), follow_symlinks=False)


def _pin(declaring: Path, *inputs: Path) -> None:
    import json

    (declaring / "input-pins.json").write_text(
        json.dumps({"files": {str(p): {"sha256": "0" * 64} for p in inputs}}), encoding="utf-8")


def test_prune_keeps_idle_input_pinned_by_another_entry_and_removes_unpinned_control(tmp_path):
    """An old, closed input pinned by a different retained payload is in use even though nothing
    touched it: deleting it would break the payload's frozen-input admission. An equally idle
    entry nothing declares is still pruned."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    payload, pinned, control = scratch / "payload", scratch / "pinned-input", scratch / "control"
    for d in (payload, pinned / "sub", control):
        d.mkdir(parents=True)
    (pinned / "sub" / "findings.md").write_text("x", encoding="utf-8")
    (control / "f").write_text("x", encoding="utf-8")
    _pin(payload, pinned / "sub" / "findings.md")
    for d in (payload, pinned, control):
        _age_tree(d)
    assert prune_scratch_dir(scratch) == 1
    assert payload.exists() and pinned.exists() and not control.exists()


def test_prune_follows_pins_transitively_and_through_directory_and_alias_paths(tmp_path):
    """A pinned entry that declares its own inputs holds them too. A directory pin and a symlinked
    alias of a pinned path both resolve to the entry that holds them."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    a, b, c, d = (scratch / n for n in ("a", "b", "c", "d"))
    for x in (a, b, c / "build", d):
        x.mkdir(parents=True)
    (b / "dep").write_text("x", encoding="utf-8")
    (c / "build" / "out").write_text("x", encoding="utf-8")
    alias = tmp_path / "alias-to-c"
    alias.symlink_to(c)
    _pin(a, b / "dep")
    _pin(b, alias / "build")
    for x in (a, b, c, d):
        _age_tree(x)
    assert prune_scratch_dir(scratch) == 1
    assert a.exists() and b.exists() and c.exists() and not d.exists()


def test_prune_keeps_every_idle_entry_when_a_declaration_is_unreadable(tmp_path):
    """A malformed declaration hides its dependencies, so no idle entry can be shown free of
    them: the pass removes nothing rather than guess."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    broken, other = scratch / "broken", scratch / "other"
    broken.mkdir()
    other.mkdir()
    (broken / "input-pins.json").write_text("{not json", encoding="utf-8")
    (other / "f").write_text("x", encoding="utf-8")
    for x in (broken, other):
        _age_tree(x)
    assert prune_scratch_dir(scratch) == 0
    assert broken.exists() and other.exists()


def test_prune_honors_keep_marker_but_not_package_fixture_markers(tmp_path):
    """A ``.keep`` anywhere in an entry holds it. One inside ``node_modules`` is a package
    fixture, not a retention declaration."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    kept, fixture = scratch / "kept", scratch / "fixture"
    (kept / "deep").mkdir(parents=True)
    (kept / "deep" / ".keep").write_text("", encoding="utf-8")
    (fixture / "node_modules" / "pkg").mkdir(parents=True)
    (fixture / "node_modules" / "pkg" / ".keep").write_text("", encoding="utf-8")
    for x in (kept, fixture):
        _age_tree(x)
    assert prune_scratch_dir(scratch) == 1
    assert kept.exists() and not fixture.exists()


def test_prune_rereads_declarations_before_removal(tmp_path, monkeypatch):
    """A declaration written after idle selection (during the process reap) still holds its
    input: retention is read again immediately before the destructive step."""
    import hermes_constants_scratch as scratch_mod

    scratch = get_scratch_dir(tmp_path, prune=False)
    payload, pinned = scratch / "payload", scratch / "pinned"
    payload.mkdir()
    pinned.mkdir()
    (pinned / "f").write_text("x", encoding="utf-8")
    for x in (payload, pinned):
        _age_tree(x)

    def reap_then_declare(root, doomed, audit=None):
        _pin(payload, pinned / "f")
        return 0

    monkeypatch.setattr(scratch_mod, "reap_processes_rooted_in", reap_then_declare)
    assert prune_scratch_dir(scratch) == 0
    assert payload.exists() and pinned.exists()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="root reads through a mode-0 directory")
def test_prune_keeps_every_idle_entry_when_a_declaration_cannot_be_inspected(tmp_path):
    """A declaration behind an unreadable directory is not an absent one: its owner's inputs
    stay, and so does every other idle entry, since the hidden pins could name any of them."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    owner, pinned, other = scratch / "owner", scratch / "pinned", scratch / "other"
    for d in (owner, pinned, other):
        d.mkdir()
    (pinned / "f").write_text("x", encoding="utf-8")
    (other / "f").write_text("x", encoding="utf-8")
    _pin(owner, pinned / "f")
    for d in (owner, pinned, other):
        _age_tree(d)
    os.chmod(owner, 0)
    try:
        assert prune_scratch_dir(scratch) == 0
    finally:
        os.chmod(owner, 0o700)
    assert owner.exists() and pinned.exists() and other.exists()


def test_prune_keeps_scratch_local_aliases_on_a_declared_path(tmp_path):
    """A declared path that runs through a symlinked scratch entry, or through a link inside an
    otherwise undeclared entry, keeps both the link's entry and the data, so the declared path
    still resolves after pruning."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    owner, alias, target, hop, data, control = (
        scratch / n for n in ("owner", "alias", "target", "hop", "data", "control"))
    for d in (owner, target, hop, data, control):
        d.mkdir()
    (target / "f").write_text("x", encoding="utf-8")
    (data / "g").write_text("x", encoding="utf-8")
    alias.symlink_to(target)
    (hop / "link").symlink_to(data)
    _pin(owner, alias / "f", hop / "link" / "g")
    for d in (owner, alias, target, hop, data, control):
        _age_tree(d)
    assert prune_scratch_dir(scratch) == 1
    assert (alias / "f").exists() and (hop / "link" / "g").exists()
    assert owner.exists() and target.exists() and data.exists() and not control.exists()


def test_prune_keeps_an_alias_a_declared_path_climbs_out_of(tmp_path):
    """``alias/../f`` resolves through the link first, so ``alias`` must survive with the data
    even though the lexical form of the path never mentions where it lands."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    owner, data, alias, control = (scratch / n for n in ("owner", "data", "alias", "control"))
    for d in (owner, data / "sub", control):
        d.mkdir(parents=True)
    (data / "f").write_text("x", encoding="utf-8")
    alias.symlink_to(data / "sub")
    declared = Path(f"{alias}/../f")
    _pin(owner, declared)
    for d in (owner, data, alias, control):
        _age_tree(d)
    assert prune_scratch_dir(scratch) == 1
    assert declared.exists() and owner.exists() and not control.exists()


def test_prune_treats_a_dangling_declaration_link_as_unreadable(tmp_path):
    """An ``input-pins.json`` link whose target is gone still declares something unknown, so
    nothing idle is removed that pass."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    owner, other = scratch / "owner", scratch / "other"
    owner.mkdir()
    other.mkdir()
    (other / "f").write_text("x", encoding="utf-8")
    (owner / "input-pins.json").symlink_to(tmp_path / "gone.json")
    for d in (owner, other):
        _age_tree(d)
    assert prune_scratch_dir(scratch) == 0
    assert owner.exists() and other.exists()


def test_prune_log_escapes_control_characters_in_unreadable_declarations(tmp_path):
    """A newline in an entry name cannot split or forge a prune-log record when its malformed
    declaration is reported."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    owner = scratch / "own\nscratch prune: removed 'forged'"
    owner.mkdir()
    (owner / "input-pins.json").write_text("{not json", encoding="utf-8")
    _age_tree(owner)
    assert prune_scratch_dir(scratch) == 0
    log = (tmp_path / "logs" / "scratch-prune.log").read_text(encoding="utf-8-sig")
    assert not any(line.startswith("scratch prune: removed") for line in log.splitlines())
    assert "kept all 1 idle entries, unreadable retention declaration" in log


def test_prune_matches_declared_paths_to_entries_by_filesystem_identity(tmp_path):
    """On a case-insensitive volume a declaration may spell an entry, or the scratch root, with
    different case. The declared path still names the pinned data, so the entry must survive."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    owner, data, control = (scratch / n for n in ("owner", "CaseSensitiveInput", "control"))
    for d in (owner, data, control):
        d.mkdir()
    (data / "f").write_text("x", encoding="utf-8")
    declared = Path(str(scratch).swapcase()) / "casesensitiveinput" / "f"
    if not declared.exists():
        pytest.skip("case-sensitive filesystem: differently cased paths name nothing")
    _pin(owner, declared)
    for d in (owner, data, control):
        _age_tree(d)
    assert prune_scratch_dir(scratch) == 1
    assert declared.exists() and owner.exists() and not control.exists()


def test_prune_keeps_the_entry_a_linked_declaration_file_points_into(tmp_path):
    """A symlinked ``input-pins.json`` keeps the entry holding its target, so the retained
    declaration does not dangle and freeze every later pass."""
    scratch = get_scratch_dir(tmp_path, prune=False)
    owner, manifests, data, control = (
        scratch / n for n in ("owner", "manifests", "data", "control"))
    for d in (owner, manifests, data, control):
        d.mkdir()
    (data / "f").write_text("x", encoding="utf-8")
    _pin(manifests, data / "f")
    (manifests / "input-pins.json").rename(manifests / "pins.json")
    (owner / "input-pins.json").symlink_to(manifests / "pins.json")
    for d in (owner, manifests, data, control):
        _age_tree(d)
    assert prune_scratch_dir(scratch) == 1
    assert (owner / "input-pins.json").exists() and (data / "f").exists()
    assert not control.exists()


def test_prune_moves_expired_entry_to_restorable_holding_dir(tmp_path):
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "restore-me"
    entry.mkdir()
    payload = entry / "result.txt"
    payload.write_text("restore this", encoding="utf-8")
    _age_tree(entry)
    size = payload.stat().st_size + entry.stat().st_size

    assert prune_scratch_dir(scratch) == 1
    assert not entry.exists()
    held = next((tmp_path / "cache" / ".scratch-trash").glob("*/entries/restore-me"))
    assert held.is_dir() and (held / "result.txt").read_text(encoding="utf-8") == "restore this"
    manifest = held.parent.parent / "manifest.jsonl"
    record = json.loads(manifest.read_text(encoding="utf-8").splitlines()[0])
    assert record["original"] == str(entry)
    assert record["size"] == size
    assert record["mtime"] is not None and record["pruned_at"].endswith("Z")
    held.rename(entry)
    assert (entry / "result.txt").read_text(encoding="utf-8") == "restore this"


@pytest.mark.platforms("posix")
def test_holding_dir_resolves_beside_symlink_target_outside_scratch(tmp_path, monkeypatch):
    import hermes_constants_scratch as retention

    scratch = tmp_path / "home" / "cache" / "scratch"
    target = tmp_path / "other-volume" / "scratch"
    scratch.parent.mkdir(parents=True)
    target.mkdir(parents=True)
    scratch.symlink_to(target, target_is_directory=True)
    trash = retention.holding_dir(scratch)
    assert trash == target.resolve().parent / ".scratch-trash"
    assert trash.parent.stat().st_dev == scratch.stat().st_dev
    assert not trash.is_relative_to(scratch.resolve())
    entry = _idle_entry(scratch, "held-on-target")
    now = time.time()
    held = retention.hold_expired_entry(entry, scratch, 0, now)
    _age_tree(trash, hours=25)
    # An old holding root is never selected by the ordinary 24-hour entry scan, and a root
    # still inside the two-day hold is not purged by its directory mtime.
    monkeypatch.setattr(retention.time, "time", lambda: now + 36 * 3600)
    assert prune_scratch_dir(scratch) == 0
    assert (held / "sub" / "out.log").read_text(encoding="utf-8") == "old output"


@pytest.mark.platforms("posix")
def test_prune_symlinked_scratch_avoids_cross_device_rename(tmp_path, monkeypatch):
    """Emulate a separate volume: rename across the target-volume boundary raises EXDEV."""
    import hermes_constants_scratch as retention

    scratch = tmp_path / "home" / "cache" / "scratch"
    target_volume = tmp_path / "other-volume"
    target = target_volume / "scratch"
    scratch.parent.mkdir(parents=True)
    target.mkdir(parents=True)
    scratch.symlink_to(target, target_is_directory=True)
    entry = _idle_entry(scratch, "restorable")
    real_rename = os.rename
    renamed = []

    def rename(src, dst, *args, **kwargs):
        if Path(src).resolve().is_relative_to(target_volume.resolve()) != Path(dst).resolve().is_relative_to(target_volume.resolve()):
            raise OSError(errno.EXDEV, "cross-volume rename")
        renamed.append((Path(src), Path(dst)))
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(retention.os, "rename", rename)
    assert prune_scratch_dir(scratch) == 1
    assert len(renamed) == 1 and not entry.exists()
    held = renamed[0][1]
    record = json.loads((held.parent.parent / "manifest.jsonl").read_text(encoding="utf-8"))
    assert record["original"] == str(entry) and record["held"] == str(held)
    held.rename(entry)
    assert (entry / "sub" / "out.log").read_text(encoding="utf-8") == "old output"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("mode", [None, "2770"])
def test_holding_directories_are_always_private_regardless_of_home_mode(tmp_path, monkeypatch, mode):
    """The hold is a safety boundary: a shared HERMES_HOME_MODE never widens it."""
    import hermes_constants_scratch as retention

    TestScratchDirPermissionPolicy()._isolate_env(monkeypatch, tmp_path)
    if mode is not None:
        monkeypatch.setenv("HERMES_HOME_MODE", mode)
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = _idle_entry(scratch, "private")
    trash = retention.holding_dir(scratch)
    assert prune_scratch_dir(scratch) == 1
    assert not entry.exists()
    held = next(trash.glob("*/entries/private"))
    for directory in (trash, held.parent.parent, held.parent):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert directory.stat().st_uid == os.getuid()


@pytest.mark.platforms("posix")
def test_hold_refuses_bad_mode_dir_and_keeps_entry(tmp_path):
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = _idle_entry(scratch, "keep-me")
    trash = tmp_path / "cache" / ".scratch-trash"
    trash.mkdir(mode=0o755)
    os.chmod(trash, 0o755)
    assert prune_scratch_dir(scratch) == 0
    assert (entry / "sub" / "out.log").read_text(encoding="utf-8") == "old output"
    assert stat.S_IMODE(trash.stat().st_mode) == 0o755  # refused, not repaired


@pytest.mark.platforms("posix")
def test_hold_refuses_dir_owned_by_another_uid_and_keeps_entry(tmp_path, monkeypatch):
    import hermes_constants_scratch as retention

    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = _idle_entry(scratch, "keep-me")
    trash = retention.holding_dir(scratch)
    trash.mkdir(mode=0o700)
    monkeypatch.setattr(retention.os, "getuid", lambda: os.stat(trash).st_uid + 1)
    assert prune_scratch_dir(scratch) == 0
    assert (entry / "sub" / "out.log").exists()
    assert not list(trash.iterdir())


def test_test_temp_sweeps_delete_directly_without_a_hold(tmp_path):
    """prune_idle_entries without restorable_hold (conftest, run_tests_parallel) deletes."""
    import hermes_constants_scratch as retention

    root = tmp_path / "var-tmp" / "hermes-pytest"
    root.mkdir(parents=True)
    entry = _idle_entry(root, "old-fixture")
    assert retention.prune_idle_entries(root, 24, frozenset()) == 1
    assert not entry.exists()
    assert not (root.parent / ".scratch-trash").exists()
    assert not list(root.parent.rglob("old-fixture"))


def test_hermes_scratch_prune_opts_into_the_hold(tmp_path, monkeypatch):
    import hermes_constants_scratch as retention

    seen = {}
    real = retention.prune_idle_entries

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(retention, "prune_idle_entries", spy)
    scratch = get_scratch_dir(tmp_path, prune=False)
    prune_scratch_dir(scratch)
    assert seen.get("restorable_hold") is True


def test_lstat_failure_after_rename_still_records_manifest_and_mtime(tmp_path, monkeypatch):
    import hermes_constants_scratch as retention

    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = _idle_entry(scratch, "lstat-fails")
    real_lstat = os.lstat
    renamed = []
    real_rename = os.rename

    def rename(src, dst, *a, **k):
        real_rename(src, dst, *a, **k)
        renamed.append(dst)

    def lstat(path, *a, **k):
        if renamed and os.fspath(path) == os.fspath(entry):
            raise PermissionError(errno.EACCES, "denied")
        return real_lstat(path, *a, **k)

    monkeypatch.setattr(retention.os, "rename", rename)
    monkeypatch.setattr(retention.os, "lstat", lstat)
    now = time.time()
    held = retention.hold_expired_entry(entry, scratch, 7, now)
    monkeypatch.undo()
    assert held is not None and held.exists()
    manifest = held.parent.parent / "manifest.jsonl"
    record = json.loads(manifest.read_text(encoding="utf-8").splitlines()[0])
    assert record["held"] == str(held) and record["original"] == str(entry)
    assert abs(os.lstat(held).st_mtime - now) < 5


def test_purge_uses_hold_time_not_original_mtime(tmp_path):
    import hermes_constants_scratch as retention

    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = _idle_entry(scratch, "ancient")  # source mtime is far older than two days
    os.utime(entry, (1, 1))
    now = time.time()
    held = retention.hold_expired_entry(entry, scratch, 0, now)
    assert held is not None
    os.utime(held, (1, 1))  # even a stale mtime on the held entry must not trigger a purge
    assert retention.purge_expired_holds(scratch, now + 3600, retention.logger) == 0
    assert held.exists()


def test_stuck_entries_include_held_day_dirs(tmp_path, monkeypatch):
    import hermes_constants_scratch as retention
    import hermes_constants_scratch_stuck as stuck

    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = _idle_entry(scratch, "locked-hold")
    held = retention.hold_expired_entry(entry, scratch, 0, time.time())
    assert held is not None
    day = held.parent.parent
    monkeypatch.setattr(stuck, "_accessible", lambda _path: False)
    stuck.record(held.parent, held, [os.fspath(held)], retention.logger, state_dir=day)
    assert held in stuck.stuck_entries(scratch)


def test_day_dir_without_manifest_is_purged_by_its_date(tmp_path):
    import hermes_constants_scratch as retention

    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = _idle_entry(scratch, "no-manifest")
    now = time.time()
    held = retention.hold_expired_entry(entry, scratch, 0, now)
    assert held is not None
    (held.parent.parent / "manifest.jsonl").unlink()
    assert retention.purge_expired_holds(scratch, now + 3600, retention.logger) == 0
    assert held.exists()
    assert retention.purge_expired_holds(scratch, now + 3 * 24 * 3600, retention.logger) == 1
    assert not held.exists()
    assert not (held.parent.parent / "manifest.jsonl").exists()


def test_prune_purges_holding_entries_after_two_days(tmp_path, monkeypatch):
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "old-hold"
    entry.mkdir()
    (entry / "x").write_text("x", encoding="utf-8")
    _age_tree(entry)
    now = int(time.time())
    monkeypatch.setattr("hermes_constants_scratch.time.time", lambda: now)
    assert prune_scratch_dir(scratch) == 1
    held = next((tmp_path / "cache" / ".scratch-trash").glob("*/entries/old-hold"))
    manifest = held.parent.parent / "manifest.jsonl"
    original_manifest = manifest.read_text(encoding="utf-8")
    now += 2 * 24 * 3600
    assert prune_scratch_dir(scratch) == 0
    assert (held / "x").read_text(encoding="utf-8") == "x"
    assert manifest.read_text(encoding="utf-8") == original_manifest
    now += 1
    assert prune_scratch_dir(scratch) == 0
    assert not held.exists()
    manifest_lines = manifest.read_text(encoding="utf-8").splitlines()
    assert manifest_lines[0] == original_manifest.rstrip("\n")
    assert json.loads(manifest_lines[-1])["purged"]


def test_prune_keeps_enabled_job_references_but_not_disabled_jobs(tmp_path):
    import json

    scratch = get_scratch_dir(tmp_path, prune=False)
    referenced, disabled, free = (scratch / name for name in ("referenced", "disabled", "free"))
    for entry in (referenced, disabled, free):
        entry.mkdir()
        (entry / "x").write_text("x", encoding="utf-8")
        _age_tree(entry)
    jobs = tmp_path / "cron" / "jobs.json"
    jobs.parent.mkdir()
    jobs.write_text(json.dumps({"jobs": [
        {"id": "on", "enabled": True, "prompt": f"read {referenced / 'x'}"},
        {"id": "off", "enabled": False, "prompt": f"read {disabled / 'x'}"},
    ]}), encoding="utf-8")

    assert prune_scratch_dir(scratch) == 2
    assert referenced.exists()
    assert not disabled.exists() and not free.exists()


@pytest.mark.parametrize("field", ["prompt", "script", "script_args", "args", "command"])
@pytest.mark.parametrize("container", [str, list, dict], ids=["string", "argv", "mapping"])
def test_job_references_match_raw_windows_paths(tmp_path, monkeypatch, field, container):
    """Windows path text is data, even on POSIX; JSON escaping must not change the matcher input."""
    import hermes_constants_scratch as retention

    scratch = get_scratch_dir(tmp_path, prune=False)
    referenced = _idle_entry(scratch, "referenced")
    free = _idle_entry(scratch, "free")
    prefix = r"C:\Users\tester\.hermes\cache\scratch"
    text = prefix + r"\referenced\sub\out.log"
    value = {str: text, list: ["--input", text], dict: {"input": text}}[container]
    jobs = tmp_path / "cron" / "jobs.json"
    jobs.parent.mkdir()
    jobs.write_text(json.dumps({"jobs": [{"enabled": True, field: value}]}), encoding="utf-8")
    monkeypatch.setattr(retention, "_job_spellings", lambda root: [prefix])
    assert prune_scratch_dir(scratch) == 1
    assert referenced.exists() and not free.exists()


def test_prune_moves_symlink_without_following_target(tmp_path):
    scratch = get_scratch_dir(tmp_path, prune=False)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "keep.txt"
    target.write_text("do not touch", encoding="utf-8")
    link = scratch / "link"
    link.symlink_to(target)
    os.utime(link, (time.time() - 30 * 3600, time.time() - 30 * 3600), follow_symlinks=False)

    assert prune_scratch_dir(scratch) == 1
    assert target.read_text(encoding="utf-8") == "do not touch"
    assert not link.exists() and list((tmp_path / "cache" / ".scratch-trash").glob("*/entries/link"))


def test_entry_named_manifest_is_held_intact_and_restorable(tmp_path):
    import hermes_constants_scratch as retention

    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "manifest.jsonl"
    entry.write_text("original entry\n", encoding="utf-8")
    os.utime(entry, (time.time() - 30 * 3600, time.time() - 30 * 3600))

    assert prune_scratch_dir(scratch) == 1
    held = next((tmp_path / "cache" / ".scratch-trash").glob("*/entries/manifest.jsonl"))
    manifest = held.parent.parent / "manifest.jsonl"
    assert held.read_text(encoding="utf-8") == "original entry\n"
    assert manifest.is_file() and manifest != held
    record = json.loads(manifest.read_text(encoding="utf-8").splitlines()[0])
    assert record["original"] == str(entry) and record["held"] == str(held)
    held.rename(entry)
    assert entry.read_text(encoding="utf-8") == "original entry\n"
    now = time.time()
    held = retention.hold_expired_entry(entry, scratch, entry.stat().st_size, now)
    assert held is not None
    assert retention.purge_expired_holds(scratch, now + 3 * 24 * 3600, retention.logger) == 1
    assert not held.exists()
    assert manifest.is_file()


@pytest.mark.platforms("posix")
def test_purge_held_tree_does_not_follow_directory_links(tmp_path):
    import hermes_constants_scratch as retention

    scratch = get_scratch_dir(tmp_path, prune=False)
    target = tmp_path / "outside"
    target.mkdir()
    (target / "keep").write_text("not held", encoding="utf-8")
    entry = scratch / "links"
    entry.mkdir()
    (entry / "outside").symlink_to(target, target_is_directory=True)
    (entry / "broken").symlink_to(tmp_path / "absent", target_is_directory=True)
    now = time.time()
    held = retention.hold_expired_entry(entry, scratch, 0, now)
    assert held is not None

    assert retention.purge_expired_holds(scratch, now + 3 * 24 * 3600, retention.logger) == 1
    assert not held.exists()
    assert (target / "keep").read_text(encoding="utf-8") == "not held"


def test_failed_manifest_read_does_not_delete_manifest(tmp_path, monkeypatch):
    scratch = get_scratch_dir(tmp_path, prune=False)
    entry = scratch / "kept-record"
    entry.write_text("x", encoding="utf-8")
    os.utime(entry, (time.time() - 30 * 3600, time.time() - 30 * 3600))
    now = time.time()
    assert prune_scratch_dir(scratch) == 1
    manifest = next((tmp_path / "cache" / ".scratch-trash").glob("*/manifest.jsonl"))
    held = manifest.parent / "entries" / "kept-record"
    original = manifest.read_text(encoding="utf-8")
    real_read_text = Path.read_text

    def fail_manifest(self, *args, **kwargs):
        if self == manifest:
            raise OSError("manifest unreadable")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_manifest)
    monkeypatch.setattr("hermes_constants_scratch.time.time", lambda: now + 3 * 24 * 3600)
    assert prune_scratch_dir(scratch) == 0
    monkeypatch.undo()
    assert manifest.read_text(encoding="utf-8") == original
    assert held.read_text(encoding="utf-8") == "x"


def test_purge_preserves_a_hold_appended_after_manifest_read(tmp_path, monkeypatch):
    import hermes_constants_scratch as retention

    scratch = get_scratch_dir(tmp_path, prune=False)
    old = scratch / "old"
    old.write_text("old", encoding="utf-8")
    now = 20_000 * 24 * 3600 + 12 * 3600  # fixed UTC noon, so the second hold stays in this day
    held = retention.hold_expired_entry(old, scratch, 3, now)
    manifest = held.parent.parent / "manifest.jsonl"
    original = manifest.read_bytes()
    real_remove = retention._remove_nofollow
    fresh_held = []

    def append_during_purge(path):
        fresh = scratch / "fresh"
        fresh.write_text("fresh", encoding="utf-8")
        # Same day namespace, but this hold is less than two days old at the purge timestamp.
        fresh_held.append(retention.hold_expired_entry(fresh, scratch, 5, now + 3600))
        return real_remove(path)

    monkeypatch.setattr(retention, "_remove_nofollow", append_during_purge)
    assert retention.purge_expired_holds(scratch, now + 2 * 24 * 3600 + 1, retention.logger) == 1
    assert fresh_held[0].read_text(encoding="utf-8") == "fresh"
    assert manifest.read_bytes().startswith(original)
    records = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
    assert any(record.get("held") == str(fresh_held[0]) for record in records)
    assert records[-1]["held"] == str(held) and records[-1]["purged"]
