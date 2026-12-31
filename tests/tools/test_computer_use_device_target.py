"""computer_use(device="user") targets the user's screen: this machine's Bot Desktop lease never gates it."""
import contextlib
import json
from types import SimpleNamespace

from tools.computer_use import tool as cu


def test_a_device_action_ignores_this_machines_bot_desktop(monkeypatch):
    from bots.desktop import lease, runtime
    from tools.user_device import binding

    def human_has_it():
        raise lease.HumanHasControl("a person is driving this machine's screen")
    monkeypatch.setattr(lease, "assert_agent_may_act", human_has_it)
    monkeypatch.setattr(runtime, "ensure_started_for_tool", lambda: (_ for _ in ()).throw(AssertionError("started")))
    monkeypatch.setattr(binding, "device_task_for", lambda task_id: "device-task" if task_id == "dev" else None)
    seen = []

    @contextlib.contextmanager
    def backend_for_call(session_id, device_task=None):
        seen.append(device_task)
        yield SimpleNamespace(list_windows=lambda: [{"app_name": "Editor", "pid": 1, "window_id": 2}])
    monkeypatch.setattr(cu, "_backend_for_call", backend_for_call)
    monkeypatch.setattr(cu, "_dispatch", lambda backend, action, args, **_: json.dumps({"ok": True}))

    def no_node_lookup(*args, **kwargs):
        raise AssertionError("a device action must not consult nodes.default")

    with monkeypatch.context() as scoped:
        scoped.setattr("tools.computer_use.node_routing.resolve_node", no_node_lookup)
        assert json.loads(cu.handle_computer_use({"action": "capture"}, task_id="dev")) == {"ok": True}
        conflict = json.loads(cu.handle_computer_use({"action": "capture", "node": "other"}, task_id="dev"))
        assert conflict["code"] == "conflicting_targets"
    assert seen == ["device-task"]
    refused = json.loads(cu.handle_computer_use({"action": "capture"}, task_id="agent"))
    assert refused.get("code") == "human_has_control"  # this machine's own screen is still gated
