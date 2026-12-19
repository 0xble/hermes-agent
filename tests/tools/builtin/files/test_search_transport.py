"""Fork search behavior for bounded walkers, per-root transport and explicit retries."""
import os
import re
import shlex
import shutil
from unittest.mock import MagicMock

import pytest

from terminal_backends.local import LocalEnvironment
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.search import _FILE_ROW_MARK


class RecordingEnvironment:
    is_local = False
    cwd = "/repo"

    def __init__(self, *, rg_output="/repo/one.py\n/repo/two.py\n", rg_code=0):
        self.commands = []
        self.rg_output = rg_output
        self.rg_code = rg_code

    def execute(self, command, **kwargs):
        self.commands.append(command)
        if command.startswith("test -e "):
            return {"output": "exists\n", "returncode": 0}
        if command.startswith("command -v rg"):
            return {"output": "/opt/Rip Grep/rg\n", "returncode": 0}
        if "--version" in command:
            return {"output": "ripgrep 14.1.1\n", "returncode": 0}
        if "--files" in command:
            return {"output": self.rg_output, "returncode": self.rg_code}
        return {"output": "", "returncode": 1}

    @property
    def rg_commands(self):
        return [command for command in self.commands if "--files" in command]


def test_filename_rg_command_has_bounded_walker_threads(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 28)
    env = RecordingEnvironment()

    ShellFileOperations(env).search("*.py", path="/repo", target="files")

    assert len(env.rg_commands) == 1
    assert "--threads 4" in env.rg_commands[0]


@pytest.mark.parametrize("order", ["discovery", "modified"])
@pytest.mark.parametrize(
    ("cpu_count", "expected_threads"),
    [(None, 1), (1, 1), (3, 1), (4, 1), (8, 2), (12, 3), (16, 4), (28, 4), (128, 4)],
)
def test_filename_thread_budget_scales_but_never_exceeds_four(
    monkeypatch, order, cpu_count, expected_threads,
):
    monkeypatch.setattr(os, "cpu_count", lambda: cpu_count)
    env = RecordingEnvironment()

    result = ShellFileOperations(env).searcher._search_files(
        "*.py", ["/repo", "/other"], 50, 0, order,
    )

    assert result.error is None
    assert len(env.rg_commands) == 2
    command = shlex.split(env.rg_commands[0])
    assert command[command.index("--threads") + 1] == str(expected_threads)
    assert ("--sortr=modified" in command) == (order == "modified")


def test_content_search_keeps_existing_rg_parallelism(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 28)
    env = RecordingEnvironment()
    ops = ShellFileOperations(env)

    ops.searcher._search_with_rg("needle", "/repo", None, 50, 0, "content", 0)

    commands = [command for command in env.commands if "--line-number" in command]
    assert len(commands) == 1
    assert "--threads" not in shlex.split(commands[0])
    assert "--files" not in shlex.split(commands[0])


def test_modified_multi_path_search_preserves_exact_order_request():
    env = RecordingEnvironment()

    def execute(command, **kwargs):
        env.commands.append(command)
        if command.startswith("test -e "):
            if "'/one /two'" in command:
                return {"output": "not_found\n", "returncode": 0}
            return {"output": "exists\n", "returncode": 0}
        if command.startswith("command -v rg"):
            return {"output": "/usr/bin/rg\n", "returncode": 0}
        if "--version" in command:
            return {"output": "ripgrep 14.1.1\n", "returncode": 0}
        if "--files" in command:
            return {"output": "/two/new.py\n/one/old.py\n", "returncode": 0}
        return {"output": "", "returncode": 1}

    env.execute = execute
    result = ShellFileOperations(env).search(
        "*.py", path="/one /two", target="files", order="modified"
    )

    assert result.files == ["/two/new.py", "/one/old.py"]
    assert len(env.rg_commands) == 2
    assert all("--sortr=modified" in command for command in env.rg_commands)
    assert " -- 'one')" in env.rg_commands[0]
    assert " -- 'two')" in env.rg_commands[1]


def test_comma_delimited_file_roots_preserve_internal_spaces_in_one_search():
    env = RecordingEnvironment(rg_output="C:/root one/a.py\nC:/root two/b.py\n")
    combined = "C:/root one, C:/root two"

    path_checks = 0

    def execute(command, **kwargs):
        nonlocal path_checks
        env.commands.append(command)
        if command.startswith("test -e "):
            path_checks += 1
            output = "not_found\n" if path_checks == 1 else "exists\n"
            return {"output": output, "returncode": 0}
        if command.startswith("command -v rg"):
            return {"output": "/usr/bin/rg\n", "returncode": 0}
        if "--files" in command:
            return {"output": env.rg_output, "returncode": 0}
        return {"output": "", "returncode": 1}

    env.execute = execute
    result = ShellFileOperations(env).search(
        "*.py", path=combined, target="files"
    )

    assert result.error is None
    assert result.files == ["C:/root one/a.py", "C:/root two/b.py"]
    assert len(env.rg_commands) == 2
    assert all("(cd -- 'C:/' &&" in command for command in env.rg_commands)
    assert " -- 'root one')" in env.rg_commands[0]
    assert " -- 'root two')" in env.rg_commands[1]


class DiagnosticEnvironment:
    """Minimal non-local env fake matching the engine-selection test harness."""

    is_local = False
    cwd = "/repo"

    def __init__(self, *, rg_output="", rg_code=0, rg_version="ripgrep 14.1.0\n"):
        self.commands = []
        self.rg_output = rg_output
        self.rg_code = rg_code
        self.rg_version = rg_version

    def execute(self, command, **kwargs):
        self.commands.append(command)
        if command.startswith("test -e "):
            return {"output": "exists\n", "returncode": 0}
        if command.startswith("command -v rg"):
            return {"output": "/usr/bin/rg\n", "returncode": 0}
        if "--version" in command:
            return {"output": self.rg_version, "returncode": 0}
        if "--files" in command:
            # Filename transport frames stderr separately from head-bounded paths.
            marker = re.search(r"__HERMES_RG_STDERR_[0-9a-f]+__", command)
            if marker:
                diagnostics, paths = [], []
                for line in self.rg_output.splitlines():
                    (diagnostics if line.startswith(("rg: ", "grep: ", "find: ", "bash: ")) else paths).append(line)
                framed = "\n".join(paths) + "\n" + marker.group(0) + "\n".join(diagnostics)
                return {"output": framed, "returncode": self.rg_code}
            return {"output": self.rg_output, "returncode": self.rg_code}
        if "--line-number" in command:
            # rg content-search invocation (goes through the same canned output).
            return {"output": self.rg_output, "returncode": self.rg_code}
        if "--count-matches" in command:
            return {"output": "", "returncode": 1}
        return {"output": "", "returncode": 1}

    @property
    def rg_commands(self):
        return [command for command in self.commands if "--files" in command]


EACCES_DIR = "rg: /srv/locked: Permission denied (os error 13)\n"
EACCES_DIR_SORTED = (
    "rg: /srv/locked: IO error for operation on /srv/locked: "
    "Permission denied (os error 13)\n"
)


# --- file discovery (rg lane) ----------------------------------------------------


@pytest.mark.parametrize("order", ["discovery", "modified"])
def test_file_search_with_unreadable_dir_returns_partial_results(order):
    output = EACCES_DIR + "/repo/partial.py\n"
    env = DiagnosticEnvironment(rg_output=output, rg_code=2)

    result = ShellFileOperations(env).search(
        "*.py", path="/repo", target="files", order=order)

    assert result.error is None
    assert result.files == ["/repo/partial.py"]
    assert result.total_count == 1
    assert "unreadable path" in (result.warning or "")
    assert "/srv/locked" in (result.warning or "")


def test_file_search_modified_uses_io_error_diagnostic_shape():
    env = DiagnosticEnvironment(rg_output=EACCES_DIR_SORTED + "/repo/partial.py\n", rg_code=2)

    result = ShellFileOperations(env).search(
        "*.py", path="/repo", target="files", order="modified")

    assert result.error is None
    assert result.files == ["/repo/partial.py"]
    assert "/srv/locked" in (result.warning or "")


@pytest.mark.parametrize("order", ["discovery", "modified"])
def test_file_search_fully_unreadable_degrades_to_actionable_empty(order):
    env = DiagnosticEnvironment(rg_output=EACCES_DIR, rg_code=2)

    result = ShellFileOperations(env).search(
        "*.py", path="/srv", target="files", order=order)

    assert result.error is None
    assert result.files == []
    assert result.total_count == 0
    assert "unreadable path" in (result.warning or "")
    assert "fix permissions" in (result.warning or "")


def test_file_search_non_permission_exit2_still_fails_closed_with_detail():
    env = DiagnosticEnvironment(
        rg_output="rg: error parsing glob '[': unclosed character class\n", rg_code=2)

    result = ShellFileOperations(env).search("*.py", path="/repo", target="files")

    assert result.error is not None
    assert result.files == []
    assert "File search failed while running ripgrep" in result.error
    assert "unclosed character class" in result.error


def test_content_search_hard_error_after_literal_retry_still_surfaced():
    env = DiagnosticEnvironment(
        rg_output="rg: regex parse error:\n    (?:[\n       ^\nerror: unclosed character class\n",
        rg_code=2)

    result = ShellFileOperations(env).search("[", path="/repo", target="content")

    assert result.error is not None
    assert result.error.startswith("Search failed: rg: regex parse error:")
    assert "unclosed character class" in result.error
    searches = [command for command in env.commands if "--line-number" in command]
    assert len(searches) == 2
    assert "--fixed-strings" not in searches[0]
    assert "--fixed-strings" in searches[1]
    assert result.warning == "Invalid regex; retried once as a fixed-string (literal) search."


def _ops(root):
    return ShellFileOperations(LocalEnvironment(cwd=str(root)), cwd=str(root))


@pytest.fixture
def match_tree(tmp_path):
    """A tree with several files all containing 'needle'."""
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text(f"needle line {i}\n")
    return tmp_path


# Run every test once per available backend method.
_METHODS = ["_search_with_grep"]
if shutil.which("rg"):
    _METHODS.append("_search_with_rg")


def _search(ops, method, pattern, path, **kw):
    fn = getattr(ops.searcher, method)
    return fn(pattern, str(path), kw.get("file_glob"), kw.get("limit", 50),
              kw.get("offset", 0), kw.get("output_mode", "content"),
              kw.get("context", 0))


@pytest.mark.parametrize("method", _METHODS)
class TestSearchErrorGuard:
    def test_happy_path_returns_matches(self, method, match_tree):
        res = _search(_ops(match_tree), method, "needle", match_tree)
        assert res.error is None
        assert len(res.matches) == 5

    def test_hard_error_is_surfaced_or_recovered_explicitly(self, method, match_tree):
        # rg recovers malformed regexes with an explicit literal-search warning;
        # grep still surfaces its hard error. Neither parses diagnostics as hits.
        res = _search(_ops(match_tree), method, "[", match_tree)
        if method == "_search_with_rg":
            assert res.error is None
            assert "fixed-string" in res.warning
        else:
            assert "Search failed" in res.error
        assert not res.matches


TIMEOUT = "[Command timed out after 60s]"


@pytest.fixture()
def ops():
    env = MagicMock(cwd="/tmp/test")
    env.execute.return_value = {"output": "", "returncode": 0}
    return ShellFileOperations(env)


def timeout_output(*lines: str) -> str:
    return "\n".join([*lines, TIMEOUT])


def path_exists_or(output: str, returncode: int = 124):
    def execute(command, **kwargs):
        if "test -e" in command:
            return {"output": "exists", "returncode": 0}
        return {"output": output, "returncode": returncode}

    return execute


def assert_timed_out(result):
    assert result.error is None
    assert result.truncated is True
    assert result.limit_reason == "search_timeout"
    assert result.to_dict()["limit_reason"] == "search_timeout"


@pytest.mark.parametrize(
    ("target", "output_mode", "raw", "expected"),
    [
        ("files", "content", timeout_output("big/src/a.py", "big/src/b.py"), ["/big/src/a.py", "/big/src/b.py"]),
        # files_only rows come back marked by the pipeline (stderr and banners never are).
        ("content", "files_only", timeout_output(f"{_FILE_ROW_MARK}src/a.py", f"{_FILE_ROW_MARK}src/b.py"),
         ["src/a.py", "src/b.py"]),
        ("content", "content", timeout_output("src/a.py:10:foo", "src/b.py:20:foo"), ["src/a.py", "src/b.py"]),
    ],
)
def test_rg_timeout_returns_partial_results_without_marker(ops, monkeypatch, target, output_mode, raw, expected):
    ops.env.execute.side_effect = path_exists_or(raw)
    monkeypatch.setattr(ops.shell, "has_command", lambda cmd: cmd == "rg")

    result = ops.search("foo", path="/big", target=target, output_mode=output_mode)

    assert_timed_out(result)
    if target == "content" and output_mode == "content":
        assert [match.path for match in result.matches] == expected
        assert all("timed out" not in match.content for match in result.matches)
    else:
        assert result.files == expected
        assert all("timed out" not in path for path in result.files)
