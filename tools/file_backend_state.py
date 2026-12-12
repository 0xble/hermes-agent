"""Metadata for named-node file guards, through the existing file backend.

Transport failures are not absence. Nothing in this module probes a target
path on the controller, including realpath, hashes and negative-cache checks.
"""
from __future__ import annotations

import json

from tools.node_execution import current_execution


def file_ops():
    from tools.builtin.files.tool import _get_file_ops
    execution = current_execution()
    if execution is None:
        raise RuntimeError("Remote file state requires a bound node")
    return _get_file_ops(execution.task_id)


def remote_home() -> str:
    env = file_ops().env
    if not getattr(env, "_remote_home_detected", False):
        env._remote_home = env._detect_remote_home()
        if not getattr(env, "_remote_home_detected", False):
            raise RuntimeError("Selected node home is unavailable; refusing an unscoped file operation")
    return env._remote_home


def remote_path(path: str, *, entry: bool = False) -> str:
    ops = file_ops()
    text = ops.shell.expand_path(str(path))
    if text.startswith("~"):
        raise RuntimeError("Cannot expand selected-node path")
    snippet = (
        "import os,json; p=" + repr(text) + "; "
        + ("p=os.path.join(os.path.realpath(os.path.dirname(p) or '.'),os.path.basename(p)); "
           if entry else "p=os.path.realpath(p); ")
        + "print(json.dumps(p))")
    result = ops._exec_python_snippet(snippet)
    if result.exit_code:
        raise RuntimeError(f"Selected-node path resolution failed: {result.stdout}")
    return json.loads(result.stdout)


def remote_state(path: str, *, digest: bool = False) -> dict:
    snippet = '''import hashlib,json,os,stat
p=PATH
try:
    st=os.stat(p)
except FileNotFoundError:
    print(json.dumps({"exists":False}))
else:
    fields=lambda s:[s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns]
    result={"exists":True,"mode":st.st_mode,"metadata":fields(st)}
    if DIGEST and stat.S_ISREG(st.st_mode):
        fd=os.open(p,os.O_RDONLY|getattr(os,"O_NONBLOCK",0))
        with os.fdopen(fd,"rb") as stream:
            before=os.fstat(stream.fileno())
            if stat.S_ISREG(before.st_mode):
                h=hashlib.sha256()
                for block in iter(lambda:stream.read(1048576),b""):h.update(block)
                if fields(before)==fields(os.stat(p)):
                    result.update(metadata=fields(before),sha256=h.hexdigest())
    print(json.dumps(result))
'''.replace("p=PATH\n", "p=" + repr(str(path)) + "\n").replace("if DIGEST and", f"if {digest!r} and")
    result = file_ops()._exec_python_snippet(snippet)
    if result.exit_code:
        raise RuntimeError(f"Selected-node metadata unavailable: {result.stdout}")
    return json.loads(result.stdout)


def metadata(path: str) -> tuple | None:
    state = remote_state(path)
    return tuple(state["metadata"]) if state.get("exists") else None


def version(path: str) -> tuple | None:
    state = remote_state(path, digest=True)
    if "sha256" not in state:
        if state.get("exists"):
            raise RuntimeError("Selected-node file could not be fingerprinted consistently. Re-read before editing.")
        return None
    return (*state["metadata"], bytes.fromhex(state["sha256"]))


def mtime(path: str) -> float | None:
    fields = metadata(path)
    return fields[3] / 1_000_000_000 if fields else None


def policy_realpath(path: str) -> str:
    """Resolve policy anchors on the target, just like the path being checked.

    Cache only inside this tool invocation. A later call must observe changed
    target symlinks, and a failed resolution must never become a lexical anchor.
    """
    execution = current_execution()
    if execution is None:
        raise RuntimeError("Remote policy resolution requires a bound node")
    text = str(path)
    if text not in execution.policy_paths:
        execution.policy_paths[text] = remote_path(text)
    return execution.policy_paths[text]


def confirm_policy_realpath(path: str) -> str:
    """Re-resolve one prefetched policy anchor through the normal failure boundary.

    Batches are an optimization only: a batch cannot observe test/runtime hooks that make one
    anchor unavailable. A caller that has a matching protected anchor must confirm that anchor
    with the ordinary resolver before returning a deny.
    """
    execution = current_execution()
    if execution is None:
        raise RuntimeError("Remote policy resolution requires a bound node")
    text = str(path)
    execution.policy_paths[text] = remote_path(text)
    return execution.policy_paths[text]


def prefetch_policy_realpaths(paths) -> None:
    """Resolve many policy anchors in ONE target round trip, filling the per-invocation cache.

    The write guards compare a target against dozens of credential anchors; resolving each with
    its own target interpreter costs one transport round trip apiece. This is only a batch of the
    same ``os.path.realpath`` that ``remote_path`` runs: any failure caches nothing, so the
    per-path resolution still runs and still fails closed rather than falling back lexically.
    """
    execution = current_execution()
    if execution is None:
        raise RuntimeError("Remote policy resolution requires a bound node")
    missing = [text for text in dict.fromkeys(str(p) for p in paths) if text not in execution.policy_paths]
    if len(missing) < 2:
        return
    ops = file_ops()
    expanded = [ops.shell.expand_path(text) for text in missing]
    if any(text.startswith("~") for text in expanded):
        return
    result = ops._exec_python_snippet(
        "import os,json; print(json.dumps([os.path.realpath(p) for p in " + repr(expanded) + "]))")
    if result.exit_code:
        return
    try:
        resolved = json.loads(result.stdout)
    except ValueError:
        return
    if not isinstance(resolved, list) or len(resolved) != len(missing):
        return
    execution.policy_paths.update(zip(missing, resolved))
