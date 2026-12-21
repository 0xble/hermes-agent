"""The canonical shell must run tests and propagate a failing test's status."""
from pathlib import Path
import os
import shutil
import subprocess
import sys

import pytest


def _cache_runner(tmp_path):
    source = Path(__file__).resolve().parents[2]
    root = tmp_path / "repo"
    # run_tests.sh sources the live-home guard library beside it, and that library runs
    # setup_guard.py, which imports hermes_constants and pm.environments.
    for relative in ("scripts/run_tests.sh", "scripts/run_tests_parallel.py", "scripts/run_tests_launch.py",
                     "scripts/run_tests_timeout.py", "scripts/_activation.sh",
                     "scripts/_setup_guard.sh", "scripts/setup_guard.py", "hermes_constants.py",
                     "scripts/ci/list_os_marked_tests.py"):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    for package in ("pm", "scripts/run_tests"):
        shutil.copytree(source / package, root / package, ignore=shutil.ignore_patterns("__pycache__"))
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "add", "scripts"], check=True, capture_output=True)
    return root


@pytest.mark.platforms("posix")
def test_shell_runner_executes_tests_and_propagates_failure(tmp_path):
    case = tmp_path / "test_runner_canary.py"
    marker = tmp_path / "executed"
    case.write_text(
        "from pathlib import Path\nimport os\n"
        "def test_canary():\n"
        f"    Path({str(marker)!r}).write_text('executed')\n"
        "    assert os.environ['PATHEXT'] == '.COM;.EXE;.BAT;.CMD'\n"
        "    assert os.environ['ProgramFiles(x86)'] == 'Program Files (x86)'\n"
        "    assert os.environ['COMSPEC'] == 'cmd.exe'\n"
        "    assert os.environ['SYSTEMDRIVE'] == 'C:'\n"
        "    assert os.environ['HERMES_E2E_STRICT_ACCEPTANCE'] == '1'\n"
        "    assert False, 'runner failure propagation canary'\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env={**os.environ, "HERMES_PYTHON": sys.executable, "HERMES_TEST_FILE_RETRIES": "0",
             "HERMES_E2E_STRICT_ACCEPTANCE": "1",
             # Git for Windows' bash uppercases these names; vswhere discovery and cmd.exe need them.
             "PATHEXT": ".COM;.EXE;.BAT;.CMD", "PROGRAMFILES(X86)": "Program Files (x86)",
             "COMSPEC": "cmd.exe", "SYSTEMDRIVE": "C:"},
             check=False,
    )
    assert marker.read_text(encoding="utf-8") == "executed", result.stdout + result.stderr
    assert result.returncode != 0, result.stdout + result.stderr
    assert "runner failure propagation canary" in result.stdout + result.stderr


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("module_path", ["", "runner modules;second module directory"])
def test_shell_runner_preserves_explicit_power_shell_module_path(tmp_path, module_path):
    """An empty value must survive env -i too: PowerShell distinguishes it from unset."""
    case = tmp_path / "test_module_path.py"
    case.write_text(
        "import os\n"
        "def test_module_path():\n"
        f"    assert os.environ['PSModulePath'] == {module_path!r}\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "HERMES_PYTHON": sys.executable,
           "HERMES_TEST_FILE_RETRIES": "0", "PSModulePath": module_path}
    env.pop("__HERMES_ACTIVATED", None)
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, env=env, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("posix")
def test_shell_runner_preserves_powershell_analysis_cache_path(tmp_path):
    """The isolated runner must retain the parent's explicit PS cache location."""
    case = tmp_path / "test_analysis_cache_path.py"
    cache_path = str(tmp_path / "powershell-cache")
    case.write_text(
        "import os\n"
        "def test_analysis_cache_path():\n"
        f"    assert os.environ['PSModuleAnalysisCachePath'] == {cache_path!r}\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "HERMES_PYTHON": sys.executable,
           "HERMES_TEST_FILE_RETRIES": "0", "PSModuleAnalysisCachePath": cache_path}
    env.pop("__HERMES_ACTIVATED", None)
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, env=env, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("live_guard", [False, True])
def test_explicit_interpreter_keeps_pythonpath_across_clean_environment(tmp_path, live_guard):
    """Nix's HERMES_PYTHON finds its editable environment through PYTHONPATH."""
    modules = tmp_path / "nix site-packages"
    modules.mkdir()
    (modules / "runner_nix_dependency.py").write_text("VALUE = 'inherited'\n", encoding="utf-8")
    account = tmp_path / "account"
    account.mkdir()
    if live_guard:
        (account / ".hermes").mkdir()
        (account / ".hermes" / "pytest_live_guard.py").write_text("", encoding="utf-8")
    case = tmp_path / "test_nix_dependency.py"
    case.write_text(
        "from runner_nix_dependency import VALUE\n"
        "def test_dependency():\n"
        "    assert VALUE == 'inherited'\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "HERMES_PYTHON": sys.executable, "PYTHONPATH": str(modules),
           "HERMES_TEST_FILE_RETRIES": "0", "HOME": str(account)}
    env.pop("__HERMES_ACTIVATED", None)
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, env=env, check=False,
    )
    assert "using HERMES_PYTHON" in result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("opt_in", [False, True])
def test_shell_runner_forwards_only_explicit_vault_fixture_paths(tmp_path, opt_in):
    """Companion opt-in reaches pytest without opening the environment allowlist."""
    paths = {
        "VAULT_BROWSER_FIXTURE_MODULES": str(tmp_path / "native modules"),
        "VAULT_BROWSER_FIXTURE_SOURCE": str(tmp_path / "companion source"),
    }
    expected = paths if opt_in else dict.fromkeys(paths)
    case = tmp_path / "test_vault_fixture_environment.py"
    case.write_text(
        "import os\n"
        "def test_fixture_environment():\n"
        f"    expected = {expected!r}\n"
        "    assert {key: os.environ.get(key) for key in expected} == expected\n"
        "    assert 'VAULT_BROWSER_FIXTURE_UNRELATED' not in os.environ\n"
        "    assert 'OPENAI_API_KEY' not in os.environ\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "HERMES_PYTHON": sys.executable,
           "HERMES_TEST_FILE_RETRIES": "0", "OPENAI_API_KEY": "synthetic-canary",
           "VAULT_BROWSER_FIXTURE_UNRELATED": "synthetic-canary"}
    env.pop("__HERMES_ACTIVATED", None)
    for key in paths:
        env.pop(key, None)
    if opt_in:
        env.update(paths)
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, env=env, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("posix")
def test_shell_runner_preserves_only_explicit_download_caches(tmp_path):
    """Only upgrade files reuse downloads, even in a mixed parallel invocation."""
    root = _cache_runner(tmp_path)
    upgrade = root / "tests/e2e/core/upgrade/test_download_cache_paths.py"
    ordinary = root / "tests/test_download_cache_paths.py"
    upgrade.parent.mkdir(parents=True)
    caches = {key: str(tmp_path / key) for key in
              ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "npm_config_cache")}
    forbidden = {key: str(tmp_path / key) for key in
                 ("UV_PROJECT_ENVIRONMENT", "HERMES_HOME", "HERMES_RUNTIME_DIR", "OPENAI_API_KEY")}
    upgrade.write_text(
        "import os\n"
        "def test_download_caches():\n"
        f"    assert {{key: os.environ.get(key) for key in {tuple(caches)!r}}} == {caches!r}\n"
        f"    assert all(key not in os.environ for key in {tuple(forbidden)!r})\n",
        encoding="utf-8",
    )
    ordinary.write_text(
        "import os, subprocess, sys\n"
        "def test_download_caches():\n"
        f"    keys = {tuple(caches)!r}\n"
        "    assert all(key not in os.environ for key in keys)\n"
        "    assert not any(key.startswith('_HERMES_UPGRADE_') for key in os.environ)\n"
        "    subprocess.run([sys.executable, '-c', 'import os; assert not any(k in os.environ for k in '"
        " + repr(keys) + ')'], check=True)\n",
        encoding="utf-8",
    )
    env = {**os.environ, **caches, **forbidden, "HERMES_PYTHON": sys.executable,
           "HOME": str(tmp_path / "home"), "HERMES_TEST_FILE_RETRIES": "0"}
    Path(env["HOME"]).mkdir()
    env.pop("__HERMES_ACTIVATED", None)
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "2", str(upgrade), str(ordinary)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, env=env, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("location", [".hermes", ".cache/uv", ".npm", ".local/share/uv", "symlink", "relative"])
def test_shell_runner_refuses_real_account_download_caches(tmp_path, location):
    """A sandbox HOME must not disguise live caches, including symlinked descendants."""
    # Read in a fresh interpreter: pytest's machine-home fixtures may patch pwd in-process.
    real_home = Path(subprocess.check_output(
        [sys.executable, "-c", "import os,pwd; print(pwd.getpwuid(os.getuid()).pw_dir)"],
        text=True,
    ).strip())
    if location == "symlink":
        alias = tmp_path / "cache-alias"
        alias.symlink_to(real_home / ".hermes", target_is_directory=True)
        unsafe = alias / "cache" / "uv"
    elif location == "relative":
        unsafe = Path("relative-cache")
    else:
        unsafe = real_home / location / "runner-refusal-canary"
    keys = ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "npm_config_cache")
    root = _cache_runner(tmp_path)
    case = root / "tests/e2e/core/upgrade/test_refused_cache_paths.py"
    case.parent.mkdir(parents=True)
    case.write_text(
        "import os\n"
        "def test_caches_are_scrubbed():\n"
        f"    assert all(key not in os.environ for key in {keys!r})\n",
        encoding="utf-8",
    )
    env = {**os.environ, **dict.fromkeys(keys, str(unsafe)), "HERMES_PYTHON": sys.executable,
           "HOME": str(tmp_path / "fake-home"), "HERMES_TEST_FILE_RETRIES": "0"}
    Path(env["HOME"]).mkdir()
    env.pop("__HERMES_ACTIVATED", None)
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, env=env, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("posix")
def test_shell_runner_forwards_the_upgrade_suite_ref_knobs(tmp_path):
    """tests/e2e/core/upgrade reads its start, install and object-store refs inside the runner's
    `env -i`; a dropped one silently runs the default refs instead (#150040)."""
    knobs = {"HERMES_E2E_UPGRADE_BASE": "v0.23.0", "HERMES_E2E_N1_REF": "v0.22.7",
             "HERMES_E2E_INSTALL_REF": "0123abcd", "HERMES_E2E_GIT_OBJECTS": str(tmp_path / "objects"),
             "HERMES_E2E_KEEP_ROOT": "1"}
    case = tmp_path / "test_upgrade_knobs_canary.py"
    case.write_text(
        "import os\n"
        "def test_canary():\n"
        f"    expected = {knobs!r}\n"
        "    assert {k: os.environ.get(k) for k in expected} == expected\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env={**os.environ, "HERMES_PYTHON": sys.executable, "HERMES_TEST_FILE_RETRIES": "0", **knobs},
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
