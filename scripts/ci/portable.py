#!/usr/bin/env python3
"""Portable source CI. No publisher credentials, runtime plugins, or personal setup."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.ci.temporary import temporary_parent

STATE = ROOT / '.ci'
# Nightly runs record each test-runner invocation here (see aggregate and
# scripts/ci/qualify_nightly.py). None outside nightly and nightly-native.
OUTCOMES = STATE / 'outcomes'
OUTCOME_ENV = 'HERMES_CI_OUTCOME_FILE'
OUTCOME_FILE: Path | None = None
# Checkout-owned npm and ripgrep at the exact pins; host tools only bootstrap them.
TOOLCHAIN = STATE / 'toolchain'
PINS = json.loads((ROOT / 'scripts/ci/toolchain.json').read_text(encoding='utf-8-sig'))
PM_PINS = {name: item['version'].partition('+')[0] for name, item in
           json.loads((ROOT / 'pm/lock.json').read_text(encoding='utf-8-sig'))['packages'].items()}
EXTRAS = ('all', 'messaging', 'anthropic', 'bedrock', 'mistral', 'fal', 'modal', 'daytona', 'parallel-web', 'hindsight')
LANES = {
    'static': 'Blocking lint, source policies, attribution, history and lock consistency',
    'python': 'Canonical full tests (excludes integration/e2e/docker)',
    'e2e': 'Canonical isolated tests/e2e, without external integration opt-ins',
    'node': 'All nine nonrelease workspace checks plus runner regression tests',
    'docs': 'Snapshot generation parity, links, diagrams and docs app build',
    'rust': 'Bootstrap installer cargo test --lib on the actual host',
    'container-lint': 'Dockerfile hadolint and docker/ shellcheck (no container execution)',
}
OPTIONAL_LANES = {
    'native-os': 'Partial: actual macOS/Windows marked tests, plus both Windows installer shells',
}

# Keep the existing full/check interface for maintainers. Hosted CI selects these
# explicit profiles rather than treating partial --lane runs as qualification.
GATE_LANES = ('static', 'node-gate')
# Upgrade requires upstream release tags and a 900s per-file bound. The SQLite
# torture chamber remains nightly-only while its environment race is resolved.
NIGHTLY_ONLY_E2E = ('tests/e2e/core/upgrade', 'tests/e2e/core/sqlite/test_torture_chamber.py')
NIGHTLY_ONLY_TESTS = NIGHTLY_ONLY_E2E


def is_nightly_only(path: Path, root: Path = ROOT) -> bool:
    return any(path == root / relative or path.is_relative_to(root / relative)
               for relative in NIGHTLY_ONLY_TESTS)


def shard_files(root: Path, count: int) -> list[list[str]]:
    """Partition Python and PR-safe e2e by measured wall time, deterministically.

    Files taking >=5s in the first hosted run are pinned in the timing table.
    Short and newly added files use a size-based estimate, calibrated against
    the measured short files. Path breaks equal-weight ties; no runner-local
    duration cache can shift ownership between jobs.
    """
    if count < 1:
        raise ValueError('Shard count must be positive')
    files = [path for path in (root / 'tests').rglob('test_*.py')
             if not {'integration', 'docker'} & set(path.relative_to(root).parts)
             and not is_nightly_only(path, root)]
    # Most files live in tests/; candidate-extensions is an additional ordinary root.
    files.extend((root / 'candidate-extensions').rglob('test_*.py') if (root / 'candidate-extensions').is_dir() else ())
    timings = json.loads((ROOT / 'scripts/ci/python_shard_timings.json').read_text(encoding='utf-8-sig'))
    def weight(path: Path) -> float:
        relative = path.relative_to(root).as_posix()
        # The 3 KB/s estimate matches the aggregate of measured sub-5s files;
        # cap it below the recorded-file threshold so new giant files cannot
        # overwhelm a shard before their first hosted timing is available.
        return timings.get(relative, min(4.9, max(0.7, path.stat().st_size / 3000)))

    buckets: list[list[str]] = [[] for _ in range(count)]
    totals = [0.0] * count
    for path in sorted(files, key=lambda p: (-weight(p), p.relative_to(root).as_posix())):
        index = min(range(count), key=lambda i: (totals[i], i))
        buckets[index].append(path.relative_to(root).as_posix())
        totals[index] += weight(path)
    return buckets


def python_shard(env: dict[str, str], workers: int, index: int, count: int) -> None:
    buckets = shard_files(ROOT, count)
    files = buckets[index - 1]
    if not files:
        raise RuntimeError(f'Empty Python shard {index}/{count}')
    print(f'Python shard {index}/{count}: {len(files)} files', flush=True)
    python_files(env, files, workers)


# Committed per-file bounds for known-slow files, keyed by repository-relative path.
# The runner's duration-scaled bound reads the untracked test_durations.json, which a
# fresh hosted checkout never has, so hosted CI otherwise applies the flat 300 s default.
# Every other file keeps that default; add an entry only with hosted timing evidence.
FILE_TIMEOUTS = {
    # Hosted shard runs took 179-295 s against 300 s (gate runs 37707869254, 37705343675).
    'tests/e2e/core/delivery/test_cron_virtual_clock_soak.py': 600,
    # Clean hosted runs took 286-300 s (40533318818, 40506266645 attempt 2).
    'tests/e2e/core/cli_tmux/test_classic_cli_live_session.py': 900,
    # Hosted macOS native runs were killed at 300 s with 385 of 394 tests passed and none
    # failed (nightlies 46097871114 and 46112075628, 2026-11-27).
    'tests/tools/test_search_filename_globs.py': 600,
    # Upgrade files whose real N-1 installs and updates outgrew the suite's 900 s bound on the
    # hosted Linux nightly: worst runs 907-981 s, and 2 files SIGKILLed at 900 s
    # (nightlies 46952176795, 46998779908, 47043525652, 2026-12-02/03).
    'tests/e2e/core/upgrade/git/test_hostile_pause.py': 1800,
    'tests/e2e/core/upgrade/git/test_local_modifications.py': 1800,
    'tests/e2e/core/upgrade/git/test_partial_clone.py': 1800,
    'tests/e2e/core/upgrade/git/test_shallow_install.py': 1800,
    'tests/e2e/core/upgrade/git/test_truthful_outcome.py': 1800,
    'tests/e2e/core/upgrade/pm/test_configured_features.py': 1800,
}


def python_files(env: dict[str, str], files: list[str], workers: int,
                 pytest_args: list[str] | None = None) -> None:
    """Run files under the default bound, then each FILE_TIMEOUTS group under its own."""
    groups: dict[int | None, list[str]] = {}
    for path in files:
        groups.setdefault(FILE_TIMEOUTS.get(path), []).append(path)
    run_all([lambda roots=roots, timeout=timeout: python_tests(
                env, roots, workers, pytest_args=pytest_args, file_timeout=timeout)
             for timeout, roots in sorted(groups.items(), key=lambda item: item[0] or 0)])


# A failing part must not stop the parts after it: environment and tool errors raise OSError or
# RuntimeError, not just CalledProcessError, and the first failure is re-raised once all have run.
_PART_ERRORS = (OSError, RuntimeError, subprocess.CalledProcessError)


def run_all(parts) -> None:
    failures = []
    for part in parts:
        try:
            part()
        except _PART_ERRORS as error:
            failures.append(error)
    if failures:
        raise failures[0]


def nightly_only_e2e(env: dict[str, str], workers: int) -> None:
    failures = []
    for path in NIGHTLY_ONLY_TESTS:
        try:
            if path == E2E_UPGRADE_ROOT:
                upgrade_tests(env, workers)
            else:
                python_tests(env, [path], workers)
        except subprocess.CalledProcessError as error:
            failures.append(error)
    if failures:
        raise failures[0]


_CURRENT_ROOT = object()


def git_environment(*, root: Path | None | object = _CURRENT_ROOT, base: dict[str, str] | None = None,
                    config_path: Path | None = None) -> dict[str, str]:
    """Isolate repository selection while trusting only the requested checkout.

    An omitted root uses the current module ROOT. Passing root=None trusts no checkout.
    """
    checkout: Path | None
    if root is _CURRENT_ROOT:
        checkout = ROOT
    elif isinstance(root, Path):
        checkout = root
    elif root is None:
        checkout = None
    else:
        raise TypeError(f'git root must be a path or None, not {type(root).__name__}')
    source = os.environ if base is None else base
    env = {key: value for key, value in source.items() if not key.startswith('GIT_')}
    if checkout is None:
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        return env
    config = (config_path or STATE / 'gitconfig').resolve()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'[safe]\n\tdirectory = {checkout.resolve().as_posix()}\n', encoding='utf-8')
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=config.as_posix())
    return env


def assert_exact_checkout(expected: str) -> None:
    if not re.fullmatch(r'[0-9a-f]{40}', expected):
        raise RuntimeError('Expected a full lowercase 40-character commit SHA')
    actual = git('rev-parse', 'HEAD').strip()
    if actual != expected:
        raise RuntimeError(f'Checkout SHA mismatch: expected {expected}, got {actual}')
    if subprocess.run(['git', 'diff', '--quiet', '--exit-code'], cwd=ROOT, env=git_environment(root=ROOT), check=False, timeout=120).returncode != 0 or \
       subprocess.run(['git', 'diff', '--cached', '--quiet', '--exit-code'], cwd=ROOT, env=git_environment(root=ROOT), check=False, timeout=120).returncode != 0:
        raise RuntimeError('Tracked checkout differs from the committed SHA')


def preflight() -> None:
    # No installs or credential-bearing runtime: fast developer feedback.
    run([sys.executable, '-m', 'unittest',
         'scripts.ci.tests.test_portable.PortableGateTests.test_exact_checkout_rejects_malformed_wrong_and_mutated_sha'])
    run([sys.executable, '-m', 'py_compile', 'scripts/ci/portable.py'])
    # The gate's static lane rejects any Fork-Patch identity without a maintenance owner.
    # It reads only git history and maintenance/, needs no install, and takes seconds, so
    # running it here catches the most common gate failure before the push.
    run([sys.executable, 'scripts/check_fork_patches.py', '--repo', '.', '--source-only'])



def windows_command(name: str, env: Mapping[str, str]) -> str:
    pinned = env.get(f'HERMES_CI_PINNED_{name.upper()}')
    if pinned:
        return pinned
    # CreateProcess resolves bare executables against the *parent* PATH, not the
    # isolated child's PATH. Resolve checkout-owned tools explicitly on Windows.
    if os.name == 'nt':
        candidate = 'npm.cmd' if name == 'npm' else name
        return (shutil.which(candidate, path=env.get('PATH'))
                or shutil.which(candidate + '.exe', path=env.get('PATH'))
                or candidate)
    return name


def run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    cwd = ROOT if cwd is None else cwd
    argv = [windows_command(argv[0], env or os.environ), *argv[1:]]
    print('+ ' + ' '.join(map(str, argv)), flush=True)
    subprocess.run(argv, cwd=cwd, env=env, check=True)


def git(*args: str, cwd: Path | None = None) -> str:
    cwd = ROOT if cwd is None else cwd
    return subprocess.check_output(['git', *args], cwd=cwd, env=git_environment(root=cwd)).decode('utf-8', errors='surrogateescape')


def source_files(root: Path | None = None) -> list[str]:
    root = ROOT if root is None else root
    # Include unstaged/new source for contributor checks, but never dependency/build state.
    return sorted(set(git('ls-files', '-z', '--cached', '--others', '--exclude-standard', cwd=root).split('\0')) - {''})


def fingerprints(root: Path, paths: list[str]) -> dict[str, str]:
    result = {}
    for relative in paths:
        path = root / relative
        if path.is_symlink():
            result[relative] = 'link:' + os.readlink(path)
        elif path.is_file():
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


@contextmanager
def source_unchanged() -> Iterator[None]:
    before = fingerprints(ROOT, source_files(ROOT))
    try:
        yield
    finally:
        # Re-enumerate: source created during CI is a mutation too, not only edits to known files.
        after = fingerprints(ROOT, source_files(ROOT))
        changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
        if changed:
            raise RuntimeError('CI modified source files: ' + ', '.join(changed))


@contextmanager
def external_temporary_directory(prefix: str, parent: Path | None = None) -> Iterator[Path]:
    """Own one temporary directory without repository/dependency ancestry."""
    parent = temporary_parent(parent)
    for ancestor in (parent, *parent.parents):
        if (ancestor / '.git').exists() or (ancestor / 'node_modules').exists():
            raise RuntimeError(f'Temporary directory parent has Git or Node dependency ancestry: {parent}')
    if prefix == 'hermes-ci-home-':
        with owned_ci_home(parent) as home:
            yield home
        return
    with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as temporary:
        yield Path(temporary)


@contextmanager
def temporary_home_lock(path: Path, *, wait: bool) -> Iterator[bool]:
    """Do not follow a substituted lock file, or mistake lock contention for death."""
    if path.is_symlink():
        raise OSError(f'Symlink HOME lock: {path}')
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, 'r+b') as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode) or path.is_symlink():
            raise OSError(f'Not a regular HOME lock: {path}')
        if os.name == 'nt':
            import msvcrt
            if os.fstat(lock.fileno()).st_size == 0:
                lock.write(b'0')
                lock.flush()
            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not wait:
                        yield False
                        return
                    time.sleep(0.05)
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
        yield True


def ci_owner_identity() -> dict[str, str | int]:
    """Record OS process creation time, rather than trusting a reusable PID."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(kernel.GetCurrentProcess(), ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(system), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        started = str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    elif sys.platform.startswith('linux'):
        # Slim CI containers need no procps package just to record ownership.
        fields = Path('/proc/self/stat').read_text(encoding='utf-8-sig').rsplit(')', 1)[1].split()
        boot = Path('/proc/sys/kernel/random/boot_id').read_text(encoding='utf-8-sig').strip()
        started = f'{boot}:{fields[19]}'
    else:
        started = subprocess.check_output(
            ['ps', '-p', str(os.getpid()), '-o', 'lstart='], text=True, encoding='utf-8',
            env=dict(os.environ, LC_ALL='C'), timeout=10,
        ).strip()
    return {'pid': os.getpid(), 'process_start': started, 'host_id': socket.gethostname()}


def ci_home_bytes(home: Path) -> int:
    """Allocated bytes, without traversing directory links or junctions."""
    total = 0
    with os.scandir(home) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            total += getattr(info, 'st_blocks', (info.st_size + 511) // 512) * 512
            if entry.is_dir(follow_symlinks=False) and not _home_reparse_point(info):
                total += ci_home_bytes(Path(entry.path))
    return total


def _home_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0))


def _rmtree_readonly(path: Path, *, repeated: bool = False) -> None:
    # utils imports application dependencies unavailable during CI bootstrap.
    # Match TemporaryDirectory's permission recovery, including unreadable dirs.
    def retry(_function, failed, error):
        if not isinstance(error, PermissionError) or (repeated and Path(failed) == path):
            raise error
        target = Path(failed)
        for candidate in (target.parent, target):
            if not candidate.is_symlink() and not _home_reparse_point(candidate.lstat()):
                candidate.chmod(candidate.stat().st_mode | 0o700)
        try:
            os.unlink(target)
        except IsADirectoryError:
            _rmtree_readonly(target)
        except PermissionError:
            if not target.is_dir() or target.is_symlink() or _home_reparse_point(target.lstat()):
                raise
            _rmtree_readonly(target, repeated=(target == path))

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=lambda function, failed, info: retry(function, failed, info[1]))


def remove_ci_home(home: Path) -> None:
    """Keep abandoned ownership discoverable until every payload entry is gone."""
    home.chmod(home.stat().st_mode | 0o700)
    for child in home.iterdir():
        if child.name in ('.owner.json', '.owner.lock'):
            continue
        if child.is_dir() and not child.is_symlink():
            _rmtree_readonly(child)
        else:
            try:
                child.unlink()
            except PermissionError:
                if child.is_symlink() or _home_reparse_point(child.lstat()):
                    raise
                child.chmod(child.stat().st_mode | 0o700)
                child.unlink()
    _rmtree_readonly(home)


def sweep_ci_homes(parent: Path) -> None:
    """Called under the parent lock, including publication of the next owner."""
    count = reclaimed = 0
    for home in parent.iterdir():
        if not home.name.startswith('hermes-ci-home-'):
            continue
        try:
            info = home.lstat()
            if not stat.S_ISDIR(info.st_mode) or _home_reparse_point(info):
                continue
            # Inspect legacy age before opening our lock, which changes directory mtime.
            newest = max([info.st_mtime, *(entry.lstat().st_mtime for entry in home.iterdir())])
            marker = home / '.owner.json'
            marked = stat.S_ISREG(marker.lstat().st_mode) if not marker.is_symlink() and marker.exists() else False
            if not marked and time.time() - newest < 24 * 60 * 60:
                continue
            with temporary_home_lock(home / '.owner.lock', wait=False) as held:
                if not held:
                    continue
                size = ci_home_bytes(home)
            # Windows cannot remove an open lock file. The parent lock
            # still fences all creators and sweepers after this close.
            remove_ci_home(home)
            count += 1
            reclaimed += size
        except FileNotFoundError:
            continue  # A normally exiting owner can remove its home during enumeration.
        except OSError as error:
            print(f'portable CI: skipped {home.name}: {error}', file=sys.stderr)
    print(f'portable CI: reclaimed {count} home(s), {reclaimed} allocated bytes', flush=True)


@contextmanager
def owned_ci_home(parent: Path) -> Iterator[Path]:
    # Serialize mkdir/marker/lock publication with sweep, never the CI workload.
    with ExitStack() as owner:
        with temporary_home_lock(parent / '.hermes-ci-homes.lock', wait=True) as held:
            if not held:
                raise RuntimeError('Could not acquire temporary HOME registry lock')
            sweep_ci_homes(parent)
            home = Path(tempfile.mkdtemp(prefix='hermes-ci-home-', dir=parent))
            try:
                if not owner.enter_context(temporary_home_lock(home / '.owner.lock', wait=True)):
                    raise RuntimeError('Could not acquire new temporary HOME lock')
                (home / '.owner.json').write_text(json.dumps(ci_owner_identity()), encoding='utf-8')
            except BaseException:
                owner.close()
                remove_ci_home(home)
                raise
        try:
            yield home
        finally:
            # Keep sweepers excluded until the owner lock and tree are both gone.
            with temporary_home_lock(parent / '.hermes-ci-homes.lock', wait=True) as held:
                if not held:
                    raise RuntimeError('Could not acquire temporary HOME cleanup lock')
                owner.close()
                remove_ci_home(home)


def windows_appdata_environment(home: Path) -> dict[str, str]:
    local = home / 'AppData' / 'Local'
    roaming = home / 'AppData' / 'Roaming'
    local.mkdir(parents=True, exist_ok=True)
    roaming.mkdir(parents=True, exist_ok=True)
    cache = local / 'Microsoft' / 'Windows' / 'PowerShell' / 'ModuleAnalysisCache'
    prebuilt = os.environ.get('PSModuleAnalysisCachePath')
    if prebuilt:
        source = Path(prebuilt)
        if source.is_file() and source != cache and not cache.exists():
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, cache)
            except OSError as error:
                print(f'portable CI: could not seed PowerShell module-analysis cache: {error}; using cold cache', file=sys.stderr)
    return {
        'LOCALAPPDATA': str(local), 'APPDATA': str(roaming),
        # Windows PowerShell can derive its cache from a missing per-user
        # special folder despite LOCALAPPDATA being set in the process env.
        # Point both powershell.exe and pwsh explicitly outside the checkout.
        'PSModuleAnalysisCachePath': str(cache),
    }


def require_checkout_venv_isolation() -> None:
    venv = ROOT / '.venv'
    target = venv.resolve()
    if venv.is_symlink() or not target.is_relative_to(ROOT.resolve()):
        raise RuntimeError(
            f'Checkout .venv is a symlink or resolves outside the checkout: {venv} -> {target}; '
            "the gate could resync another checkout's environment. "
            'Remove the symlink and run bin/ci setup.'
        )


# One 3-slot wave is about 6 GiB of per-checkout installs after download caches
# are shared. 2 GiB of headroom keeps that wave off a full volume.
DEFAULT_FREE_SPACE_FLOOR_BYTES = (6 + 2) * 1024 ** 3
SETUP_GENERATED_RELATIVE = ('.venv', 'node_modules', 'apps/docs/node_modules', '.ci', '.ci/cargo-target')


def host_ci_download_cache(root: Path = ROOT) -> Path:
    """Share downloads only when the host cache supports same-volume APFS clones.

    Other hosts retain the checkout-local cache rather than making the shared
    cache optimization a prerequisite for portable CI.
    """
    override = os.environ.get('HERMES_CI_CACHE_DIR')
    cache = Path(override).expanduser() if override else Path.home() / '.local' / 'state' / 'hermes-ci-downloads'
    cache = cache.resolve()
    root_resolved = root.resolve()
    if cache == root_resolved or root_resolved in cache.parents:
        raise RuntimeError(f'CI download cache must live outside the checkout: {cache}')
    cache.mkdir(parents=True, exist_ok=True)
    if cache.stat().st_dev != root_resolved.stat().st_dev:
        reason = f'host cache {cache} is not on the same volume as {root_resolved}'
    elif not _clonefile_supported(cache):
        reason = f'host cache {cache} does not support APFS clones'
    else:
        return cache
    fallback = root_resolved / '.ci' / 'cache'
    print(f'portable CI: {reason}; using checkout-local cache {fallback}', file=sys.stderr)
    return fallback


def uv_link_mode(cache: Path) -> str:
    """Pin clone, or copy where clonefile is unavailable. Never hardlink or symlink."""
    forced = os.environ.get('HERMES_CI_UV_LINK_MODE')
    if forced:
        if forced not in ('clone', 'copy'):
            raise RuntimeError(f'HERMES_CI_UV_LINK_MODE must be clone or copy, not {forced}')
        return forced
    return 'clone' if _clonefile_supported(cache) else 'copy'


def _clonefile_supported(directory: Path) -> bool:
    if sys.platform != 'darwin':
        return False
    source = dest = None
    try:
        # Concurrent setups share this directory, but must never share probe files.
        with tempfile.NamedTemporaryFile(prefix=f'.clone-probe-{os.getpid()}-', dir=directory, delete=False) as probe:
            source = Path(probe.name)
            dest = source.with_name(f'{source.name}-copy')
            probe.write(b'x')
        command = ['cp', '-c', str(source), str(dest)]
        return subprocess.run(command, capture_output=True, check=False, timeout=30).returncode == 0 and dest.is_file()
    except OSError:
        return False
    finally:
        for path in (source, dest):
            if path is None:
                continue
            try:
                path.unlink()
            except OSError:
                pass


def free_space_floor_bytes() -> int:
    raw = os.environ.get('HERMES_CI_FREE_SPACE_FLOOR_BYTES')
    if raw is None or raw == '':
        return DEFAULT_FREE_SPACE_FLOOR_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(
            f'HERMES_CI_FREE_SPACE_FLOOR_BYTES must be an integer byte count, not {raw!r}'
        ) from exc
    if value < 0:
        raise RuntimeError('HERMES_CI_FREE_SPACE_FLOOR_BYTES must be >= 0')
    return value


def volume_free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def setup_space_paths(root: Path = ROOT) -> list[Path]:
    return [root / relative for relative in SETUP_GENERATED_RELATIVE]


def common_repo_root(start: Path = ROOT) -> Path:
    common = subprocess.check_output(
        ['git', '-C', str(start), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
        text=True,
    ).strip()
    return Path(common).resolve().parent


def worktree_safety_script() -> Path | None:
    """Locate the existing worktree-safety helper. An explicit path does not fall through."""
    override = os.environ.get('HERMES_WORKTREE_SAFETY')
    if override is not None:
        path = Path(override).expanduser()
        return path if path.is_file() else None
    home = Path.home()
    for candidate in (
        home / '.local/share/agentkit/skills/hermes/worktrees/scripts/worktrees/worktree-safety',
        home / 'Repos/agents/sources/skills/worktrees/scripts/worktrees/worktree-safety',
    ):
        if candidate.is_file():
            return candidate
    return None


def reclaim_finished_generated_dirs() -> list[str]:
    """Call worktree_gc to drop generated dirs from finished worktrees only."""
    script = worktree_safety_script()
    if script is None:
        return []
    # bin/ci is a runpy entry point, so its sys.path starts at bin/, not ROOT.
    original_path = sys.path[:]
    sys.path.insert(0, str(ROOT))
    try:
        module_path = ROOT / 'hermes_cli' / 'worktree_gc.py'
        name = 'hermes_ci_worktree_gc'
        cached = sys.modules.get(name)
        if cached is not None and getattr(cached, '__file__', None) == str(module_path):
            module = cached
        else:
            spec = importlib.util.spec_from_file_location(name, module_path)
            if spec is None or spec.loader is None:
                return []
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        return module.reclaim_finished_generated(
            str(common_repo_root(ROOT)),
            safety_script=str(script),
            exclude=[str(ROOT.resolve())],
        )
    finally:
        sys.path[:] = original_path


def ensure_setup_free_space() -> None:
    """Refuse setup only when one wave will not fit after reclaiming finished trees.

    No host-wide install lock: a lock would serialize setups and slow concurrent
    work. The check is a backstop, not an admission queue. Hosted runners are
    ephemeral and do not accumulate worktrees, so the local wave floor does not
    apply there unless HERMES_CI_FREE_SPACE_FLOOR_BYTES is set.
    """
    if os.environ.get('GITHUB_ACTIONS') == 'true' and 'HERMES_CI_FREE_SPACE_FLOOR_BYTES' not in os.environ:
        return
    floor = free_space_floor_bytes()
    free = volume_free_bytes(ROOT)
    if free >= floor:
        return
    reclaimed = reclaim_finished_generated_dirs()
    free = volume_free_bytes(ROOT)
    if free >= floor:
        return
    short = floor - free
    paths = '\n'.join(f'  {path}' for path in setup_space_paths())
    reclaimed_note = '\n'.join(f'  {path}' for path in reclaimed) or '  (none)'
    raise RuntimeError(
        f'Refusing CI setup: {free} bytes free, floor is {floor}, '
        f'{short} more bytes required.\n'
        f'Paths that still need space:\n{paths}\n'
        f'Reclaimed:\n{reclaimed_note}'
    )


def environment(home: Path) -> dict[str, str]:
    require_checkout_venv_isolation()
    # Allowlist location variables only. No API keys, NODE_OPTIONS, pytest selectors,
    # npm user config, git credentials, or personal Hermes plugin directories.
    # SystemDrive must survive: Common AppData's default is %SystemDrive%\ProgramData.
    # An isolated env that omits it makes shell components create that literal
    # relative directory in the checkout. Keep the host system locations; do not
    # relocate ProgramData into the disposable home.
    locations = {'PATH', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'PATHEXT', 'PROGRAMDATA', 'ALLUSERSPROFILE'}
    env = {key.upper(): value for key, value in os.environ.items() if key.upper() in locations}
    if os.name == 'nt':
        # Unset and explicitly empty differ: Windows PowerShell reconstructs
        # the hosted machine's module search path only when this is absent.
        # That discovery can cost ~18 s per child. An empty value still loads
        # PowerShell's built-in modules; preserve a caller's explicit value.
        env['PSModulePath'] = os.environ.get('PSModulePath', '')
    downloads = host_ci_download_cache(ROOT)
    for name in ('uv', 'npm', 'mise', 'mise-downloads'):
        (downloads / name).mkdir(parents=True, exist_ok=True)
    env.update({
        'HOME': str(home), 'USERPROFILE': str(home),
        'PATH': os.pathsep.join((str(ROOT / '.venv' / ('Scripts' if os.name == 'nt' else 'bin')),
                                 str(TOOLCHAIN / 'bin'), str(TOOLCHAIN / 'node_modules' / '.bin'),
                                 env.get('PATH', ''))),
        'TMPDIR': str(home / 'tmp'), 'TEMP': str(home / 'tmp'), 'TMP': str(home / 'tmp'),
        'XDG_CACHE_HOME': str(STATE / 'cache'), 'XDG_CONFIG_HOME': str(home / 'config'),
        'UV_CACHE_DIR': str(downloads / 'uv'), 'UV_LINK_MODE': uv_link_mode(downloads),
        'UV_PYTHON_INSTALL_DIR': str(STATE / 'python'),
        'UV_PROJECT_ENVIRONMENT': str(ROOT / '.venv'),
        'npm_config_cache': str(downloads / 'npm'), 'npm_config_userconfig': str(home / 'npmrc'),
        'MISE_CACHE_DIR': str(downloads / 'mise'),
        'MISE_DOWNLOADS_DIR': str(downloads / 'mise-downloads'),
        'CARGO_HOME': str(STATE / 'cargo'), 'CARGO_TARGET_DIR': str(STATE / 'cargo-target'),
        'CARGO_BUILD_JOBS': '2',
        'TZ': 'UTC', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'PYTHONHASHSEED': '0',
        'PYTHONUTF8': '1', 'CI': 'true',
    })
    for directory in ('tmp', 'config'):
        (home / directory).mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        # Windows PowerShell writes Microsoft/Windows/PowerShell/ModuleAnalysisCache
        # relative to the checkout when LOCALAPPDATA is absent. Keep its cache
        # and per-user application state inside the disposable isolated HOME.
        env.update(windows_appdata_environment(home))
    # Hosted native jobs install rustup into checkout-owned state before the
    # isolated HOME is created. Retain that exact toolchain, not runner config.
    if (STATE / 'rustup').is_dir():
        env['RUSTUP_HOME'] = str(STATE / 'rustup')
    sandbox_runtime = STATE / 'electron-sandbox'
    if sys.platform.startswith('linux') and sandbox_runtime.is_dir():
        pinned = json.loads((ROOT / 'apps/desktop/package.json').read_text(encoding='utf-8-sig'))['devDependencies']['electron']
        if (sandbox_runtime / 'version').read_text(encoding='utf-8-sig').strip().removeprefix('v') != pinned:
            raise RuntimeError('Prepared sandbox runtime does not match the locked Electron version')
        env['ELECTRON_OVERRIDE_DIST_PATH'] = str(sandbox_runtime)
    if os.name == 'nt' and os.environ.get('VCToolsInstallDir'):
        env.update(msvc_linker_environment(Path(os.environ['VCToolsInstallDir']), os.environ))
    env.update(git_environment(root=ROOT, base=env, config_path=home / 'gitconfig'))
    return env


def mise_data_root() -> Path:
    """Return the host mise data directory before CI isolates ``HOME``."""
    configured = os.environ.get('MISE_DATA_DIR')
    if configured:
        return Path(configured).expanduser()
    source_home = os.environ.get('HOME') or str(Path.home())
    return Path(source_home).expanduser() / '.local' / 'share' / 'mise'


def resolve_pinned_mise_tool(name: str) -> Path:
    """Resolve one exact tool pin without consulting the caller's ``PATH``."""
    version = PINS[name]
    install_root = mise_data_root() / 'installs' / name / version
    executable = name + ('.exe' if os.name == 'nt' else '')
    candidates = [
        install_root / 'bin' / executable,
        install_root / executable,
        *sorted(install_root.glob(f'*/{executable}')),
    ]
    for candidate in candidates:
        if candidate.is_file() and (os.name == 'nt' or os.access(candidate, os.X_OK)):
            return candidate.resolve()
    raise RuntimeError(
        f'Missing pinned {name} {version} under {install_root}. '
        f'Install it with `mise install {name}@{version}` and rerun bin/ci.'
    )


def exact_path_tool(name: str, env: Mapping[str, str]) -> Path | None:
    """Return a PATH tool only when it reports the repository's exact pin."""
    command = windows_command(name, env)
    try:
        output = subprocess.check_output(
            [command, '--version'], env=env, text=True, encoding='utf-8', errors='replace'
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    match = re.search(r'(?<!\d)(\d+\.\d+\.\d+)\b', output)
    if not match or match.group(1) != PINS[name]:
        return None
    resolved = command if os.path.isabs(command) else shutil.which(name, path=env.get('PATH'))
    # Preserve argv[0] dispatch for PATH shims (for example, mise and volta).
    return Path(os.path.abspath(resolved)) if resolved else None


def resolve_local_toolchain(env: dict[str, str]) -> dict[str, str]:
    """Use exact PATH tools or replace mismatches with exact local mise pins."""
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        return env
    resolved = {}
    mise_paths = []
    for name in ('uv', 'node'):
        executable = exact_path_tool(name, env)
        if executable is None:
            executable = resolve_pinned_mise_tool(name)
            mise_paths.append(str(executable.parent))
        resolved[name] = executable
        env[f'HERMES_CI_PINNED_{name.upper()}'] = str(executable)
    npm = TOOLCHAIN / 'node_modules' / '.bin' / ('npm.cmd' if os.name == 'nt' else 'npm')
    if npm.is_file():
        env['HERMES_CI_PINNED_NPM'] = str(npm.resolve())
    existing = [part for part in env.get('PATH', '').split(os.pathsep) if part]
    # Keep checkout-owned npm and ripgrep ahead of mise's Node directory: the
    # latter may carry a different bundled npm than the repository pin.
    checkout_paths = [
        str(ROOT / '.venv' / ('Scripts' if os.name == 'nt' else 'bin')),
        str(TOOLCHAIN / 'bin'),
        str(TOOLCHAIN / 'node_modules' / '.bin'),
    ]
    host_paths = [part for part in existing if part not in checkout_paths and part not in mise_paths]
    env['PATH'] = os.pathsep.join(dict.fromkeys([*checkout_paths, *mise_paths, *host_paths]))
    return env


def msvc_linker_environment(tools: Path, source: Mapping[str, str]) -> dict[str, str]:
    """Select MSVC rather than Git-for-Windows' unrelated link.exe."""
    linker = tools / 'bin/Hostx64/x64/link.exe'
    if not linker.is_file():
        raise RuntimeError(f'MSVC linker missing: {linker}')
    result = {'CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER': str(linker)}
    result.update({key: source[key] for key in ('LIB', 'INCLUDE', 'LIBPATH') if key in source})
    return result


def require_tools(names: tuple[str, ...], env: dict[str, str]) -> None:
    pins = {**PINS, **PM_PINS} if env.get('HERMES_RUNTIME_DIR') else PINS
    for name in names:
        output = subprocess.check_output([windows_command(name, env), '--version'], env=env, text=True, encoding='utf-8', errors='replace')
        match = re.search(r'(?<!\d)(\d+\.\d+\.\d+)\b', output)
        if not match or match.group(1) != pins[name]:
            raise RuntimeError(f'{name}: require {pins[name]}, found {output.strip()} (see CI and PM toolchain locks)')


def python(env: dict[str, str]) -> str:
    require_checkout_venv_isolation()
    executable = Path(env['HERMES_PYTHON']) if env.get('HERMES_PYTHON') else ROOT / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if not executable.is_file():
        raise RuntimeError('Checkout Python environment missing. Run bin/ci setup first.')
    output = subprocess.check_output([str(executable), '--version'], env=env, text=True, encoding='utf-8', errors='replace').strip()
    pin = PM_PINS['python'] if env.get('HERMES_RUNTIME_DIR') else PINS['python']
    if output != f'Python {pin}':
        raise RuntimeError(f'Require checkout Python {pin}, found {output}. Run bin/ci setup.')
    return str(executable)


def outcome_records() -> list[dict | None]:
    """Every runner record so far; an unparseable line is kept as None so it can never read clean."""
    if OUTCOME_FILE is None or not OUTCOME_FILE.is_file():
        return []
    records: list[dict | None] = []
    for line in OUTCOME_FILE.read_text(encoding='utf-8-sig').splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        records.append(record if isinstance(record, dict) else None)
    return records


def taint_outcomes(reason: str) -> None:
    """Record a failure the test runner did not attribute, so no enclosing step reads clean."""
    if OUTCOME_FILE is None:
        return
    OUTCOME_FILE.parent.mkdir(parents=True, exist_ok=True)
    with OUTCOME_FILE.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps({'rc': 1, 'failed_ids': [], 'unattributed': [reason], 'no_tests': False},
                                sort_keys=True) + '\n')


def well_formed_outcome(record: dict | None) -> bool:
    """A record carries every field the test runner writes, with its type."""
    if not isinstance(record, dict) or set(record) != {'rc', 'failed_ids', 'unattributed', 'no_tests'}:
        return False
    return (type(record['rc']) is int and type(record['no_tests']) is bool
            and all(isinstance(record[key], list) and all(isinstance(item, str) for item in record[key])
                    for key in ('failed_ids', 'unattributed')))


def clean_test_failure(records: list[dict | None]) -> bool:
    """True when a failed step's records explain it entirely as named pytest failures."""
    if not records or not all(well_formed_outcome(record) for record in records):
        return False
    failing = [record for record in records if record.get('rc') != 0]
    return (any(record.get('rc') == 1 for record in failing)
            and all(record.get('rc') == 1 and record.get('failed_ids') and not record.get('unattributed')
                    and not record.get('no_tests') for record in failing))


def aggregate(actions: list[tuple[str, Callable[[], None]]], summary: Path | None = None) -> bool:
    failed = []
    steps = []
    for name, action in actions:
        print(f'\n=== {name} ===', flush=True)
        before = len(outcome_records())
        try:
            action()
        except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
            print(f'FAIL {name}: {error}', file=sys.stderr, flush=True)
            failed.append(name)
            records = outcome_records()[before:]
            clean = clean_test_failure(records)
            if not clean:
                taint_outcomes(f'step {name}: {error}')
            ids = sorted({test for record in records if record for test in record.get('failed_ids') or ()})
            steps.append({'name': name, 'clean': clean, 'failed_ids': ids})
    if failed:
        print('Failed: ' + ', '.join(failed), file=sys.stderr)
    if summary is not None:
        summary.parent.mkdir(parents=True, exist_ok=True)
        summary.write_text(json.dumps({'passed': not failed, 'failed_steps': steps}, indent=2, sort_keys=True) + '\n',
                           encoding='utf-8')
    return not failed


def provision_npm(env: dict[str, str]) -> None:
    npm = TOOLCHAIN / 'node_modules' / 'npm' / 'package.json'
    if npm.is_file() and json.loads(npm.read_text(encoding='utf-8-sig')).get('version') == PINS['npm']:
        return
    TOOLCHAIN.mkdir(parents=True, exist_ok=True)
    run(['npm', 'install', '--prefix', str(TOOLCHAIN), '--no-save', '--no-audit', '--no-fund',
         '--ignore-scripts', f"npm@{PINS['npm']}"], env=env)


def provision_rg(env: dict[str, str]) -> None:
    try:
        require_tools(('rg',), env)
        return
    except (OSError, RuntimeError):
        pass
    run(['cargo', 'install', '--locked', '--root', str(TOOLCHAIN), f"ripgrep@{PINS['rg']}"],
        env=rust_environment(env))


def pm_setup_phase(phase: str, env: dict[str, str], *args: str) -> None:
    """Use the same PM provisioning and dependency owner as upstream hosted CI."""
    exports = {}
    for destination in ('GITHUB_ENV', 'GITHUB_OUTPUT', 'GITHUB_PATH'):
        path = STATE / f'pm-{phase}-{destination.lower()}'
        path.write_text('', encoding='utf-8')
        exports[destination] = str(path)
    run([sys.executable, 'scripts/ci/setup_toolchain.py', phase, '--toolchain', 'all',
         '--home', str(STATE / 'pm-home'), *args], env={**env, **exports})
    for line in Path(exports['GITHUB_ENV']).read_text(encoding='utf-8-sig').splitlines():
        name, value = line.split('=', 1)
        env[name] = value
    # setup_toolchain writes these in reverse because Actions prepends each line.
    paths = Path(exports['GITHUB_PATH']).read_text(encoding='utf-8-sig').splitlines()
    env['PATH'] = os.pathsep.join([*reversed(paths), env['PATH']])
    for name in ('uv', 'node', 'npm', 'pnpm'):
        executable = shutil.which(name + ('.exe' if os.name == 'nt' and name == 'pnpm' else ''), path=env['PATH'])
        if executable:
            env[f'HERMES_CI_PINNED_{name.upper()}'] = executable


def collect_ci_dependency_generations(env: dict[str, str]) -> None:
    """Best-effort GC for the PM home selected by this portable CI run.

    A local gate reruns in bursts: every setup stages a fresh dependency
    generation (~0.7 GiB), and the collector's default one-day grace retains
    each one the burst creates — one worktree's pm-home crossed 120 GiB that
    way. The collectors' lease, selection and install-lock fences already
    protect any live reader, so CI collects immediately instead.
    """
    try:
        run([
            python(env), '-c',
            'import sys; from pathlib import Path; from hermes_cli.venv_sync import '
            'collect_superseded_generations; collect_superseded_generations('
            'Path(sys.argv[1]), include_test_environment=True, '
            'min_generation_age_seconds=0)',
            str(ROOT),
        ], env=env)
    except (OSError, subprocess.SubprocessError) as error:
        # Reclaiming disk must never turn a successful dependency publish into a
        # failed CI setup. The collector itself also respects install locks.
        print(f'portable CI: dependency generation cleanup skipped: {error}',
              file=sys.stderr, flush=True)


def setup(env: dict[str, str]) -> None:
    ensure_setup_free_space()
    require_checkout_venv_isolation()
    require_tools(('uv', 'node'), env)
    provision_npm(env)
    # npm is created after the initial resolver pass on a fresh checkout; refresh
    # its absolute command and PATH ordering before any npm-dependent check.
    resolve_local_toolchain(env)
    provision_rg(env)
    require_tools(('npm', 'rg'), env)
    pm_setup_phase('install', env)
    env.update(HERMES_HOME=str(STATE / 'pm-home'), HERMES_RUNTIME_DIR=str(STATE / 'pm-home/tools'))
    pm_setup_phase('dependencies', env, '--extras', json.dumps(EXTRAS), '--test-environment')
    collect_ci_dependency_generations(env)
    require_tools(('uv', 'node', 'npm', 'pnpm'), env)
    run(['node', 'scripts/build/node-deps.mjs', '--source', str(ROOT), '--reuse',
         *[arg for workspace in ('apps/desktop', 'apps/bootstrap-installer', 'ui-tui', 'ui-tui/packages/hermes-ink', 'web', 'tests-js')
           for arg in ('--workspace', workspace)]], env=env)
    run(['npm', 'ci', '--no-audit', '--no-fund'], cwd=ROOT / 'apps/docs', env=env)
    run([python(env), '-c',
         'import json, sys; from pathlib import Path; from pm import ensure_environment; '
         'p = ensure_environment("ci-docs", ["ascii-guard==2.3.0", "ruamel.yaml==0.18.17"], '
         'root=Path(sys.argv[1]), explicit=True); Path(sys.argv[2]).write_text(json.dumps(str(p)))',
         str(STATE / 'environments' / 'docs'), str(STATE / 'docs-python.json')], env=env)


def docs_python() -> Path:
    if (STATE / 'docs-python.json').is_file():
        return Path(json.loads((STATE / 'docs-python.json').read_text(encoding='utf-8-sig')))
    return STATE / 'docs-venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def fork_commit_emails(base: str, release: str | None) -> list[str]:
    """Return author emails from the fork's first-parent history after the baseline."""
    args = ['log', '--first-parent', f'{base}..HEAD']
    if release:
        args.append(f'^{release}')
    args += ['--format=%ae', '--no-merges']
    return git(*args).splitlines()


def history_policy() -> None:
    spec = importlib.util.spec_from_file_location('dependency_bounds', ROOT / 'scripts/ci/check_dependency_bounds.py')
    bounds = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bounds)
    try:
        bounds.selected_history(ROOT, 'origin/main', 'HEAD')
    except ValueError as error:
        raise RuntimeError(str(error)) from error
    base = git('merge-base', 'origin/main', 'HEAD').strip()
    if not base:
        raise RuntimeError('No common ancestor with origin/main')
    # Upstream release ancestry is attributed upstream; only fork commits need mappings here.
    sys.path.insert(0, str(ROOT / 'scripts/ci'))
    from release_baseline import accepted_release_baseline
    release = accepted_release_baseline(ROOT)
    emails = fork_commit_emails(base, release)
    legacy = (ROOT / 'scripts/release.py').read_text(encoding='utf-8-sig')
    missing = []
    for email in sorted(set(emails)):
        if any(token in email for token in ('teknium', 'noreply@github.com', 'dependabot', 'github-actions', 'anthropic.com', 'cursor.com')):
            continue
        if re.search(r'\+.*@users\.noreply\.github\.com', email):
            continue
        if not (ROOT / 'contributors/emails' / email).is_file() and f'"{email}"' not in legacy:
            missing.append(email)
    if missing:
        raise RuntimeError('Missing contributor mappings: ' + ', '.join(missing))
    offenders = [p for p in git('ls-files', '-z').split('\0')
                 if re.search(r'(^|/)(infograph|infograf)[^/]*/', p, re.IGNORECASE)
                 and re.search(r'\.(png|jpe?g|webp|gif)$', p, re.IGNORECASE)]
    if offenders:
        raise RuntimeError('Tracked PR infographics: ' + ', '.join(offenders))


def static(env: dict[str, str]) -> None:
    require_tools(('uv',), env)
    py = python(env)
    base = git('merge-base', 'origin/main', 'HEAD').strip()
    commands = [
        [py, '-m', 'unittest', 'discover', '-s', 'scripts/ci/tests', '-p', 'test_*.py'],
        # ``ruff.toml`` is the contributor/pre-commit ratchet and intentionally retains a
        # large legacy backlog. The blocking gate must judge the release's CI scope instead:
        # pyproject.toml carries the maintained rules, while evals/ is research code outside
        # the shipped package and has its own probes.
        [py, '-m', 'ruff', '--config', 'pyproject.toml', 'check', '.', '--exclude', 'evals'],
        [py, '-m', 'scripts.code_health', '--base', base,
         '--head', 'HEAD'],
        [py, 'scripts/check-windows-footguns.py', '--all'],
        [py, 'scripts/check_no_tmp_literals.py'],
        [py, 'scripts/ci/check_os_marker_fakes.py'],
        [py, 'scripts/check-case-collisions.py'],
        [py, 'scripts/ci/check_profile_archive_boundary.py'],
        [py, 'scripts/ci/check_lazy_deps_imports.py'],
        [py, 'scripts/ci/check_blob_size.py', '--base', base, '--head', 'HEAD'],
        [py, 'scripts/ci/check_dependency_bounds.py', '--repo', '.'],
        [py, 'scripts/check_fork_patches.py', '--repo', '.', '--source-only'],
        [py, 'scripts/validate_plugin_catalog.py', 'plugin-catalog/'],
        [py, 'scripts/ci/check_plugin_admission.py'],
        ['uv', 'lock', '--check'],
    ]
    actions = [('history/attribution/infographics', history_policy)]
    actions += [(' '.join(command[1:]), lambda command=command: run(command, env=env)) for command in commands]
    if not aggregate(actions):
        raise RuntimeError('Blocking static checks failed')


# Hermes picks DELETE journal mode on a SQLite with the WAL-reset bug, and the WAL test arms skip
# there, so a vulnerable interpreter would pass every lane without exercising WAL. Fail closed.
SQLITE_WAL_PROBE = ("import sqlite3, sys, sqlite_support as w; v = w.is_sqlite_wal_reset_vulnerable(); "
                    "print(f'SQLite {sqlite3.sqlite_version}, WAL-reset vulnerable: {v}'); sys.exit(1 if v else 0)")


def require_wal_capable_sqlite(py: str, env: dict[str, str]) -> None:
    probe = subprocess.run([py, '-c', SQLITE_WAL_PROBE], cwd=ROOT, env=env, capture_output=True,
                           text=True, encoding='utf-8', errors='replace', check=False, timeout=30)
    if probe.returncode != 0:
        detail = (probe.stdout + probe.stderr).strip()
        raise RuntimeError(f'Checkout Python must link a WAL-capable SQLite, or WAL tests silently skip: {detail}')


def python_tests(env: dict[str, str], roots: list[str], workers: int,
                 pytest_args: list[str] | None = None, file_timeout: int | None = None) -> None:
    before = len(outcome_records())
    try:
        _python_tests(env, roots, workers, pytest_args, file_timeout)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        # The runner records its own failures. Anything that failed without a
        # failing record (setup, Playwright provisioning, a runner that died early)
        # is not a named test failure.
        if not any(record is None or record.get('rc') != 0 for record in outcome_records()[before:]):
            taint_outcomes(f'python_tests {" ".join(roots)}: {error}')
        raise


def _python_tests(env: dict[str, str], roots: list[str], workers: int,
                  pytest_args: list[str] | None, file_timeout: int | None) -> None:
    py = python(env)
    require_wal_capable_sqlite(py, env)
    require_tools(('rg',), env)
    env = dict(env)
    env['HERMES_PYTHON'] = py
    browser_tests = [ROOT / path for path in ('tests/tools/test_vault_shadow_dom_live.py',
                                              'tests/tools/test_browser_vault_checkout_live.py')]
    if any(test == ROOT / path or test.is_relative_to(ROOT / path) for path in roots for test in browser_tests):
        # Every lane that owns the real-browser tests must supply Chromium,
        # including the complete contributor suite as well as a shard.
        env['PLAYWRIGHT_BROWSERS_PATH'] = '0'
        run([py, '-m', 'playwright', 'install', 'chromium'], env=env)
        run([py, '-c', 'from pathlib import Path; from playwright.sync_api import sync_playwright; '
             'p = sync_playwright().start(); assert Path(p.chromium.executable_path).is_file(); p.stop()'], env=env)
    if file_timeout is not None:
        env['HERMES_TEST_FILE_TIMEOUT'] = str(file_timeout)
    if OUTCOME_FILE is not None:
        env[OUTCOME_ENV] = str(OUTCOME_FILE)
    command = ['bash', 'scripts/run_tests.sh', '-j', str(workers), '--file-retries', '0',
               *roots, *(pytest_args or [])]
    # The runner provides a disk-backed original HOME outside the checkout.
    # Keep large Python fixtures there, separate from isolated child HOME and
    # standard TMPDIR, which may be a small tmpfs in the read-only sandbox.
    if sys.platform.startswith('linux') and not os.access('/var/tmp', os.W_OK):  # no-tmp: ok - probe canonical scratch mount
        with external_temporary_directory('pt-', parent=Path.home()) as scratch:
            env['HERMES_TEST_SCRATCH_ROOT'] = str(scratch)
            run(command, env=env)
    else:
        run(command, env=env)


# Each upgrade file drives several real N-1 -> HEAD installs and updates. The
# path suite takes about 415 s on an idle Linux container, past the runner's
# 300 s per-file default, so upstream runs this directory in its own job.
# Only this directory gets the larger finite bound. Other e2e files keep the default.
E2E_UPGRADE_ROOT = 'tests/e2e/core/upgrade'
E2E_UPGRADE_FILE_TIMEOUT = 900


def e2e_tests(env: dict[str, str], workers: int) -> None:
    upgrade = ROOT / E2E_UPGRADE_ROOT
    files = sorted(
        path.relative_to(ROOT).as_posix() for path in (ROOT / 'tests/e2e').rglob('test_*.py')
        if not path.is_relative_to(upgrade)
        and not {'integration', 'docker'} & set(path.relative_to(ROOT).parts)
    )
    run_all((lambda: python_files(env, files, workers),
             lambda: upgrade_tests(env, workers)))


def upgrade_tests(env: dict[str, str], workers: int) -> None:
    """Run the upgrade suite under its 900 s bound, and each FILE_TIMEOUTS group under its own."""
    groups: dict[int, list[str]] = {}
    for path in sorted(path.relative_to(ROOT).as_posix()
                       for path in (ROOT / E2E_UPGRADE_ROOT).rglob('test_*.py')):
        groups.setdefault(FILE_TIMEOUTS.get(path, E2E_UPGRADE_FILE_TIMEOUT), []).append(path)
    run_all([lambda roots=roots, timeout=timeout: python_tests(env, roots, workers, file_timeout=timeout)
             for timeout, roots in sorted(groups.items())])


def native_os(env: dict[str, str], workers: int) -> None:
    marker = {'darwin': 'macos', 'win32': 'windows'}.get(sys.platform)
    if marker is None:
        raise RuntimeError('native-os requires an actual macOS or Windows host.')
    selected = subprocess.check_output(
        [python(env), 'scripts/ci/list_os_marked_tests.py', marker],
        cwd=ROOT, env=env, text=True, encoding='utf-8', errors='replace',
    )
    files = [line.strip() for line in selected.splitlines() if line.strip()]
    if not files:
        raise RuntimeError(f'No files selected for {marker}. Refusing an empty native OS lane.')
    actions = [(marker, lambda: python_files(env, files, workers, pytest_args=['-m', 'platforms and not integration']))]
    if sys.platform == 'win32':
        for shell in ('powershell', 'pwsh'):
            for case in ('longpath', 'node-compatibility', 'uv-shim-validation'):
                command = [shell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                           f'scripts/tests/test-install-ps1-{case}.ps1']
                actions.append((f'{shell} installer {case}', lambda command=command: run(command, env=env)))
    if not aggregate(actions):
        raise RuntimeError('Native OS checks failed.')


def node_environment(env: dict[str, str]) -> dict[str, str]:
    """Compare the entire PR, including on a synthetic queue merge.

    Compare a release sync to its verified upstream ancestor. Ordinary PRs
    use the fork merge base. On main retain the normal first-parent diff.
    """
    from scripts.ci.release_baseline import accepted_release_baseline

    result = dict(env, HERMES_PYTHON=python(env))
    result.pop('OXLINT_WARN_BASE', None)
    base = git('merge-base', 'origin/main', 'HEAD').strip()
    if base != git('rev-parse', 'HEAD').strip():
        release = accepted_release_baseline(ROOT, 'HEAD')
        if release and git('merge-base', base, release).strip() != release:
            base = release
        result['OXLINT_WARN_BASE'] = base
    return result


def node_gate(env: dict[str, str], workers: int) -> None:
    # Admit fast cross-workspace checks on every PR; the full nine-unit Node
    # profile, including desktop UI and TUI suites, runs in nightly.
    env = node_environment(env)
    # CI disables Vitest's shared worker pool. Bound each concurrent workspace
    # on macOS so process-start and event-loop probes still get CPU time.
    if sys.platform == 'darwin':
        env['VITEST_MAX_WORKERS'] = str(max(1, min(4, (os.cpu_count() or 1) // workers)))
    require_tools(('node', 'pnpm'), env)
    run(['node', '--test', 'scripts/ci/tests/workspace-checks.test.mjs'], env=env)
    command = ['node', 'scripts/run-workspace-checks.mjs', '--concurrency', str(workers),
               '--skip', 'check:test:ui', '--skip', 'check:test:desktop:all',
               '--skip', 'ui-tui/packages/hermes-ink', '--skip', 'ui-tui :: check']
    if sys.platform.startswith('linux'):
        command = ['xvfb-run', '-a', *command]
    run(command, env=env)


def node(env: dict[str, str], workers: int) -> None:
    env = node_environment(env)
    require_tools(('node', 'pnpm'), env)
    run(['node', '--test', 'scripts/ci/tests/workspace-checks.test.mjs'], env=env)
    command = ['node', 'scripts/run-workspace-checks.mjs', '--concurrency', str(workers), '--skip', 'check:test:desktop:all']
    if sys.platform.startswith('linux'):
        # A display is required, not an excuse to silently skip Electron tests.
        command = ['xvfb-run', '-a', *command]
    run(command, env=env)


def docs_inventory(root: Path) -> dict[str, str]:
    paths = []
    for relative in ('apps/docs/content', 'apps/docs/src/lib/navigation-data.ts'):
        path = root / relative
        paths.extend(str(p.relative_to(root)) for p in path.rglob('*') if p.is_file()) if path.is_dir() else paths.append(relative)
    return fingerprints(root, paths)


def check_docs_parity(before: dict[str, str], after: dict[str, str]) -> None:
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    if changed:
        raise RuntimeError('Generated docs differ (run generators and commit): ' + ', '.join(changed))


def docs(env: dict[str, str]) -> None:
    require_tools(('node', 'npm'), env)
    if not docs_python().is_file():
        raise RuntimeError('Docs Python environment missing. Run bin/ci setup first.')
    env = dict(env)
    env['PATH'] = str(docs_python().parent) + os.pathsep + env['PATH']
    with tempfile.TemporaryDirectory(prefix='docs-', dir=STATE) as temp:
        snapshot = Path(temp)
        for relative in source_files():
            source = ROOT / relative
            target = snapshot / relative
            if source.is_file() or source.is_symlink():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
        # Turbopack resolves real paths only inside apps/docs. Keep npm's relative
        # bin links intact and all build writes inside the disposable snapshot.
        modules = Path('apps/docs/node_modules')
        shutil.copytree(ROOT / modules, snapshot / modules, symlinks=True)
        before = docs_inventory(snapshot)
        for script in ('extract-skills.py', 'generate-skill-docs.py'):
            run([str(docs_python()), f'apps/docs/scripts/{script}'], cwd=snapshot, env=env)
        check_docs_parity(before, docs_inventory(snapshot))
        run([str(docs_python()), 'apps/docs/scripts/check_doc_links.py'], cwd=snapshot, env=env)
        run(['node', 'apps/docs/scripts/check-source-links.mjs'], cwd=snapshot, env=env)
        for script in ('lint:diagrams', 'typecheck'):
            run(['npm', 'run', script], cwd=snapshot / 'apps/docs', env=env)
        # Match the upstream docs-site-checks build. This disposable bundle
        # configures search at build time but never contacts Algolia or deploys.
        run(['npm', 'run', 'build'], cwd=snapshot / 'apps/docs',
            env={**env, 'NEXT_PUBLIC_ALGOLIA_APP_ID': 'TESTAPP', 'NEXT_PUBLIC_ALGOLIA_SEARCH_KEY': 'fixture'})


def rust_environment(env: dict[str, str]) -> dict[str, str]:
    env = dict(env)
    # Resolve an installed rustup toolchain before entering the isolated HOME.
    # Only its executable directory is shared, never rustup config or credentials.
    if shutil.which('rustup'):
        result = subprocess.run(['rustup', 'which', 'rustc'], capture_output=True, text=True, encoding='utf-8', errors='replace', check=False, timeout=30)
        if result.returncode == 0:
            env['PATH'] = str(Path(result.stdout.strip()).parent) + os.pathsep + env['PATH']
    require_tools(('rustc',), env)
    return env


def rust(env: dict[str, str]) -> None:
    env = rust_environment(env)
    run(['cargo', 'test', '--locked', '--lib'], cwd=ROOT / 'apps/bootstrap-installer/src-tauri', env=env)


def container_lint(env: dict[str, str]) -> None:
    require_tools(('hadolint', 'shellcheck'), env)
    scripts = sorted(str(p.relative_to(ROOT)) for p in (ROOT / 'docker').rglob('*.sh'))
    actions = [('hadolint', lambda: run(['hadolint', '--config', '.hadolint.yaml', '--failure-threshold', 'warning', 'Dockerfile'], env=env)),
               ('shellcheck', lambda: run(['shellcheck', '--severity=error', *scripts], env=env))]
    if not scripts or not aggregate(actions):
        raise RuntimeError('Container lint failed or found no shell scripts')


@contextmanager
def checkout_lock() -> Iterator[None]:
    # Kernel-owned locks release after crashes, unlike a lock-directory sentinel.
    with (STATE / 'running.lock').open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                lock.write(b'0')
                lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError('Another CI invocation is using this checkout.') from error
        yield


def require_case_sensitive_tmpdir(parent: Path) -> None:
    with tempfile.TemporaryDirectory(prefix='hermes-ci-case-probe-', dir=parent) as directory:
        probe = Path(directory)
        (probe / 'a').touch()
        if (probe / 'A').exists():
            raise RuntimeError(
                f'macOS CI scratch is case-insensitive: {parent}. '
                'Desktop security tests require distinct case-only paths: '
                'run with TMPDIR on a case-sensitive volume. '
                'Provision and run: '
                'TMPDIR="$(scripts/ci/case-sensitive-tmpdir.sh)" '
                './bin/ci gate "$(git rev-parse HEAD)". '
                'See maintenance/portable-ci.md for cleanup.'
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', nargs='?', default='full', choices=('full', 'setup', 'check', 'list', 'preflight', 'gate', 'nightly', 'nightly-native'))
    parser.add_argument('expected_sha', nargs='?', help='Exact committed SHA required by gate/nightly')
    parser.add_argument('--lane', choices=(*LANES, *OPTIONAL_LANES, 'node-gate', 'nightly-only-e2e'), action='append', help='Select exact-SHA lanes or partial check lanes')
    parser.add_argument('--shard', help='Run only Python/e2e file shard I/N (1-indexed, gate/nightly only)')
    parser.add_argument('--workers', type=int, default=4, help='Python file workers (default 4)')
    parser.add_argument('--node-workers', type=int, default=2)
    args = parser.parse_args()
    if args.workers < 1 or args.node_workers < 1:
        parser.error('Worker counts must be positive')
    if args.command not in ('check', 'gate', 'nightly') and args.lane:
        parser.error('--lane is only valid for check/gate/nightly')
    shard_index = shard_count = 0
    if args.shard:
        if args.command not in ('gate', 'nightly') or args.lane:
            parser.error('--shard requires gate/nightly without --lane')
        match = re.fullmatch(r'([1-9][0-9]*)/([1-9][0-9]*)', args.shard)
        if not match or int(match[1]) > int(match[2]):
            parser.error('--shard must be I/N with 1 <= I <= N')
        shard_index, shard_count = map(int, match.groups())
    exact = args.command in ('gate', 'nightly', 'nightly-native')
    if exact != bool(args.expected_sha):
        parser.error('gate/nightly require a positional full SHA; other commands do not accept one')
    if args.command == 'preflight':
        preflight()
        return 0
    if exact:
        assert_exact_checkout(args.expected_sha)
    if args.command == 'list':
        for name, description in {**LANES, **OPTIONAL_LANES}.items():
            print(f'{name}: {description}')
        print('Residual platform/integration/release coverage: maintenance/portable-ci.md')
        return 0
    STATE.mkdir(exist_ok=True)
    global OUTCOME_FILE
    if args.command in ('nightly', 'nightly-native'):
        shutil.rmtree(OUTCOMES, ignore_errors=True)
        OUTCOMES.mkdir(parents=True)
        OUTCOME_FILE = OUTCOMES / 'runner.jsonl'
    with checkout_lock(), external_temporary_directory('hermes-ci-home-') as home, source_unchanged():
        if sys.platform == 'darwin':
            require_case_sensitive_tmpdir(home)
        env = resolve_local_toolchain(environment(home))
        if args.command in ('setup', 'full', 'gate', 'nightly', 'nightly-native'):
            setup(env)
            if args.command == 'setup':
                return 0
        # Dependency setup is allowed to write ignored state, not tracked source.
        # Assert immediately before checks and again after successful lanes.
        if exact:
            assert_exact_checkout(args.expected_sha)
        lanes = {
            'static': lambda: static(env),
            'node-gate': lambda: node_gate(env, args.node_workers),
            'nightly-only-e2e': lambda: nightly_only_e2e(env, args.workers),
            'python': lambda: python_tests(env, ['tests'], args.workers),
            'e2e': lambda: e2e_tests(env, args.workers),
            'node': lambda: node(env, args.node_workers),
            'docs': lambda: docs(env),
            'rust': lambda: rust(env),
            'container-lint': lambda: container_lint(env),
            'native-os': lambda: native_os(env, args.workers),
        }
        selected = (['python-shard'] if args.shard else args.lane or
                    (list(GATE_LANES) if args.command == 'gate' else
                     ['native-os'] if args.command == 'nightly-native' else list(LANES)))
        if args.shard:
            lanes['python-shard'] = lambda: python_shard(env, args.workers, shard_index, shard_count)
        passed = aggregate([(name, lanes[name]) for name in dict.fromkeys(selected)],
                           summary=OUTCOMES / 'summary.json' if OUTCOME_FILE is not None else None)
        if exact:
            assert_exact_checkout(args.expected_sha)
        scope = ('GATE' if args.command == 'gate' else 'NIGHTLY' if exact else
                 'PARTIAL' if args.lane else f'FULL SOURCE GATE ({sys.platform})')
        print(f'{scope}: {"PASS" if passed else "FAIL"}. Native OS, external integration and release lanes are separate.')
        return 0 if passed else 1


def record_exit(code: int) -> None:
    """Mark a nightly profile that ran to completion, after every post-run source and checkout check."""
    if OUTCOME_FILE is not None:
        (OUTCOMES / 'exit.json').write_text(json.dumps({'exit': code}) + '\n', encoding='utf-8')


if __name__ == '__main__':
    try:
        code = main()
        record_exit(code)
        sys.exit(code)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f'CI failed: {exc}', file=sys.stderr)
        sys.exit(1)
