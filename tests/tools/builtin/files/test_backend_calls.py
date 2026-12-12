"""Fork-specific backend and nested-read contracts across file tool calls."""
import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from tools.builtin.files.tool import read_file_tool, write_file_tool
from tools.builtin.files.tracking import _read_tracker


class _FakeReadResult:
    """Minimal stand-in for FileOperations.read_file return value."""
    def __init__(self, content="line1\nline2\n", total_lines=2, file_size=100):
        self.content = content
        self._total_lines = total_lines
        self._file_size = file_size

    def to_dict(self):
        return {
            "content": self.content,
            "total_lines": self._total_lines,
            "file_size": self._file_size,
        }


def _make_fake_ops(content="hello\n", total_lines=1, file_size=6):
    fake = MagicMock(env=None)
    fake.read_file = lambda path, offset=1, limit=500: _FakeReadResult(
        content=content, total_lines=total_lines, file_size=file_size,
    )
    return fake


def _make_safe_tempdir(prefix: str) -> str:
    """Keep transient fixtures outside the checkout walked by other pytest workers."""
    return tempfile.mkdtemp(prefix=prefix)


class TestFileDedup(unittest.TestCase):
    """Re-reading an unchanged file should return a lightweight stub."""

    def setUp(self):
        _read_tracker.clear()
        self._tmpdir = _make_safe_tempdir("hermes-dedup-")
        self._tmpfile = os.path.join(self._tmpdir, "dedup_test.txt")
        with open(self._tmpfile, "w", encoding="utf-8") as f:
            f.write("line one\nline two\n")

    def tearDown(self):
        _read_tracker.clear()
        try:
            os.unlink(self._tmpfile)
            os.rmdir(self._tmpdir)
        except OSError:
            pass

    @patch("tools.builtin.files.tool._get_file_ops")
    def test_sandbox_read_bypasses_dedup_before_write(self, mock_ops):
        """A sandbox read after a parent read must not hand write_file an empty stub."""
        from tools.code_execution_rpc import _handle_rpc_request

        fake = _make_fake_ops(content="line one\nline two\n", file_size=20)
        fake.write_file = MagicMock(return_value=_FakeReadResult())
        mock_ops.return_value = fake
        path = self._tmpfile

        parent = json.loads(read_file_tool(path, task_id="dup"))
        assert parent["content"] == "line one\nline two\n"

        def dispatch(name, args):
            return read_file_tool(args["path"], task_id="dup")

        nested = json.loads(_handle_rpc_request(
            {"tool": "read_file", "args": {"path": path}},
            allowed_tools=frozenset({"read_file"}), tool_call_counter=[0], max_tool_calls=2,
            dispatch=dispatch, tool_call_log=[], call_start=time.monotonic(), where="test",
        ))
        self.assertEqual(nested["content"], parent["content"])
        written = json.loads(write_file_tool(path, nested.get("content", ""), task_id="dup"))
        self.assertNotIn("error", written)
        fake.write_file.assert_called_once_with(os.path.realpath(path), "line one\nline two\n")

    @patch("tools.builtin.files.tool._get_file_ops")
    def test_session_kernel_sandbox_read_bypasses_dedup(self, mock_ops):
        """Local session kernels run tools in the cell-start context copy, which lacks a
        flag set later by the RPC handler; the bypass must still reach read_file_tool."""
        from tools.code_execution_rpc import _handle_rpc_request
        from tools.code_kernel import CellAuthority

        mock_ops.return_value = _make_fake_ops(content="line one\nline two\n", file_size=20)
        path = self._tmpfile
        authority = CellAuthority("dup")  # snapshot taken before the RPC sets the flag

        parent = json.loads(read_file_tool(path, task_id="dup"))
        assert parent["content"] == "line one\nline two\n"

        def run_nested():
            return json.loads(_handle_rpc_request(
                {"tool": "read_file", "args": {"path": path}},
                allowed_tools=frozenset({"read_file"}), tool_call_counter=[0], max_tool_calls=2,
                dispatch=authority.dispatch, tool_call_log=[], call_start=time.monotonic(),
                where="test",
            ))

        with patch("model_tools.handle_function_call",
                   side_effect=lambda name, args, task_id, tool_call_id: read_file_tool(
                       args["path"], task_id=task_id)):
            first, second = run_nested(), run_nested()
        self.assertEqual(first.get("content"), parent["content"])
        self.assertEqual(second.get("content"), parent["content"])
        # The parent's ordinary reads keep their deduplication.
        self.assertTrue(json.loads(read_file_tool(path, task_id="dup")).get("dedup"))


class TestBackendCalls:
    @patch("tools.builtin.files.tool._get_file_ops")
    def test_writes_content(self, mock_get):
        mock_ops = MagicMock()
        result_obj = MagicMock()
        result_obj.to_dict.return_value = {"status": "ok", "path": "/tmp/out.txt", "bytes": 13}
        mock_ops.write_file.return_value = result_obj
        mock_get.return_value = mock_ops

        from tools.builtin.files.tool import write_file_tool
        result = json.loads(write_file_tool("/tmp/out.txt", "hello world!\n"))
        assert result["status"] == "ok"
        mock_ops.write_file.assert_called_once_with(os.path.realpath("/tmp/out.txt"), "hello world!\n")

    @patch("tools.builtin.files.tool._get_file_ops")
    def test_replace_mode_calls_patch_replace(self, mock_get):
        mock_ops = MagicMock()
        result_obj = MagicMock()
        result_obj.to_dict.return_value = {"status": "ok", "replacements": 1}
        mock_ops.patch_replace.return_value = result_obj
        mock_get.return_value = mock_ops

        from tools.builtin.files.tool import patch_tool
        result = json.loads(patch_tool(
            mode="replace", path="/tmp/f.py",
            old_string="foo", new_string="bar"
        ))
        assert result["status"] == "ok"
        mock_ops.patch_replace.assert_called_once_with(os.path.realpath("/tmp/f.py"), "foo", "bar", False)
