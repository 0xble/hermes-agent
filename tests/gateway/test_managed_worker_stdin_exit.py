import os
import subprocess
import sys
import textwrap

import pytest

from agent import managed_worker as worker


def _reader(*chunks):
    read, write = os.pipe()
    for chunk in chunks:
        os.write(write, chunk)
    os.close(write)
    return worker.RawLines(read), read


def test_raw_lines_splits_frames_like_a_buffered_reader():
    reader, fd = _reader(b'{"a":1}\n{"b"', b':2}\n')
    try:
        assert worker.read_frame(reader) == {'a': 1}
        assert worker.read_frame(reader) == {'b': 2}
        with pytest.raises(EOFError):
            worker.read_frame(reader)
    finally:
        os.close(fd)


def test_raw_lines_unterminated_tail_is_rejected():
    reader, fd = _reader(b'{"a":1}')
    try:
        with pytest.raises(ValueError, match='managed_worker_frame_too_large'):
            worker.read_frame(reader)
    finally:
        os.close(fd)


def test_raw_lines_oversized_line_is_rejected(monkeypatch):
    monkeypatch.setattr(worker, 'MAX_FRAME', 10)
    reader, fd = _reader(b'a' * 50 + b'\n')
    try:
        with pytest.raises(ValueError, match='managed_worker_frame_too_large'):
            worker.read_frame(reader)
    finally:
        os.close(fd)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX pipe semantics')
def test_exit_with_the_controls_reader_parked_on_stdin_is_not_a_fatal_abort():
    # A daemon thread parked in a buffered stdin read aborts the interpreter at exit
    # (_enter_buffered_busy), which the owner sees as EOF. The raw reader exits cleanly.
    code = textwrap.dedent('''
        import sys, threading, time
        from agent import managed_worker as worker
        reader = worker.RawLines(sys.stdin.fileno())
        threading.Thread(target=lambda: reader.readline(100), daemon=True).start()
        time.sleep(0.3)
    ''')
    child = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE, stderr=subprocess.PIPE,  # noqa: ASYNC220 -- Popen returns immediately; the test drives the child through its handle
                             cwd=os.getcwd())
    try:
        rc = child.wait(timeout=20)
        err = child.stderr.read().decode()
    finally:
        child.stdin.close()
        child.stderr.close()
    assert rc == 0, err


def test_raw_lines_reads_a_socket_for_a_reattached_owner():
    import socket
    left, right = socket.socketpair()
    try:
        left.settimeout(5)
        right.sendall(b'{"type":"finish"}\n')
        assert worker.read_frame(worker.RawLines(None, left.recv)) == {'type': 'finish'}
    finally:
        left.close()
        right.close()
