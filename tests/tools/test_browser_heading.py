"""Set CAMOFOX_HEADING_FIXTURE to the paired tests/helpers/headingFixture.js."""

import json
import os
import subprocess

import pytest

from hermes_platform.resolver.core import locate_command
from hermes_platform.resolver.known_dirs import node_tool_dirs
from tools import browser_camofox as fox, browser_tool as browser


def bind(monkeypatch, base):
    session = dict(
        task_id="owner",
        user_id="fixture",
        session_key="group",
        tab_id="tab",
        server=base,
    )
    monkeypatch.setattr(fox, "_sessions", {"owner": session})
    monkeypatch.setattr(fox, "_owned_tabs", {})
    monkeypatch.setattr(fox, "_get_session", lambda task: session)
    monkeypatch.setattr(fox, "_protected_tabs_on_disk", set)
    monkeypatch.setattr(fox, "_protected_tab_ids", set())
    monkeypatch.setattr(fox, "_auth_headers", lambda *_: {})
    monkeypatch.setattr(fox, "get_camofox_url", lambda: base)
    monkeypatch.setattr(browser._task_cdp, "use_camofox", lambda _: True)
    fox._record_owned_tab(session, "tab")


def test_heading_guard(monkeypatch):
    bind(monkeypatch, "http://127.0.0.1:1")
    monkeypatch.setattr(
        fox, "_post", lambda *a, **kw: pytest.fail("unexpected request")
    )
    for task in ["other", "owner"]:
        if task == "owner":
            fox._protected_tab_ids.add("tab")
        assert "task-created" in browser.browser_snapshot(task_id=task, heading={})
        for ref in ["@heading-fake", "heading-fake"]:
            assert "task-created" in browser.browser_click(ref, task_id=task)


@pytest.mark.parametrize("change", ["kept", "handoff", "protected", "rebound"])
def test_heading_rechecks_eligibility_after_probe(monkeypatch, change):
    bind(monkeypatch, "http://127.0.0.1:1")
    monkeypatch.setattr(fox, "_handoffs_in_flight", {})
    record = next(iter(fox._owned_tabs.values()))
    record["heading_ref"] = ("owner", "@heading-test")

    def probe(*args):
        if change == "kept":
            fox.keep_task_tabs("owner")
        elif change == "handoff":
            fox._handoffs_in_flight["fixture"] = 1
        elif change == "protected":
            fox._protected_tab_ids.add("tab")
        else:
            fox._sessions["owner"]["tab_id"] = "other"

    monkeypatch.setattr(fox, "_camofox_private_page_block", probe)
    monkeypatch.setattr(fox, "_post", lambda *a, **kw: pytest.fail("unauthorized click"))
    assert not json.loads(browser.browser_click("@heading-test", task_id="owner"))["success"]
    assert "heading_ref" not in record


@pytest.mark.parametrize("rebound", [False, True])
@pytest.mark.parametrize("probe", [False, True])
def test_heading_stale_response_releases_only_original_tab(monkeypatch, rebound, probe):
    from agent import redact_vault_values as marks
    from tools import browser_camofox_leases as leases, browser_tool_eval_policy as policy

    monkeypatch.setattr(marks, "_VAULT_DATE_PARTS", {})
    monkeypatch.setattr(marks, "_VAULT_CARD_PARTS", {})

    bind(monkeypatch, "http://127.0.0.1:1")
    monkeypatch.setattr(fox, "_stale_tab_ids", {})
    monkeypatch.setattr(policy, "_eval_ssrf_guard_active", lambda task: probe)
    session = fox._sessions["owner"]
    session["tab_ids"] = {"tab"}
    released = []
    monkeypatch.setattr(leases, "release", lambda server, user, tab: released.append(tab))

    def gone(path, *args, **kwargs):
        assert path == ("/tabs/tab/evaluate" if probe else "/tabs/tab/heading")
        if rebound:
            session.update(tab_id="new")
            session["tab_ids"].add("new")
            fox._record_owned_tab(session, "new")
            marks.mark_vault_protected_tab("owner", "https://fixture.invalid")
        response = fox.requests.Response()
        response.status_code = 410
        raise fox.requests.HTTPError(response=response)

    monkeypatch.setattr(fox, "_post", gone)
    assert "tab is gone" in browser.browser_snapshot(task_id="owner", heading={})
    assert session["tab_id"] == ("new" if rebound else None)
    assert session["tab_ids"] == ({"new"} if rebound else set())
    assert released == ["tab"]
    assert marks.has_vault_scoped_components("owner") is rebound
    assert {key[-1] for key in fox._owned_tabs} == session["tab_ids"]


def test_heading_never_adopts_or_probes_unowned_tabs(monkeypatch):
    bind(monkeypatch, "http://127.0.0.1:1")
    session = fox._sessions["owner"]
    session.update(tab_id=None, fresh=True)
    fox._owned_tabs.clear()
    for name in ("_adopt_existing_tab", "_camofox_private_page_block", "_post"):
        monkeypatch.setattr(fox, name, lambda *a, **kw: pytest.fail("unowned tab access"))
    for tab in (None, "shared"):
        session["tab_id"] = tab
        assert "task-created" in browser.browser_snapshot(task_id="owner", heading={})
        assert session["tab_id"] == tab and not fox._owned_tabs


@pytest.mark.parametrize("cdp", [False, True])
def test_registry_refuses_heading_on_another_backend(monkeypatch, cdp):
    from unittest.mock import Mock
    from gateway import browser_control_broker as control
    from tools import browser_extension_router as router

    broker = Mock()
    monkeypatch.setattr(control, "browser_control_enabled", lambda: True)
    monkeypatch.setattr(control, "get_browser_control_broker", lambda: broker)
    monkeypatch.setattr(router, "_bound_identity", lambda: ("session", "user", "test"))
    monkeypatch.setattr(browser, "_is_camofox_mode", lambda: True)
    monkeypatch.setattr(browser._task_cdp, "task_browser_url", lambda _: "cdp" if cdp else None)
    for name in ("_guarded_action", "_camofox"):
        monkeypatch.setattr(browser, name, lambda *a, **kw: pytest.fail("wrong backend"))
    for action, args in [("browser_snapshot", {"heading": {}}),
                         ("browser_click", {"ref": "@heading-test"}),
                         ("browser_click", {"ref": "heading-test"})]:
        entry = browser.registry.get_entry(action)
        assert entry is not None
        result = entry.handler(args, task_id="owner")
        broker.dispatch.assert_not_called()
        assert not json.loads(result)["success"] and "Camofox" in result


def test_heading_schema_only_on_camofox(monkeypatch):
    base = browser._BROWSER_SCHEMA_MAP["browser_snapshot"]["parameters"]["properties"]
    assert "heading" not in base
    monkeypatch.setattr(browser, "_is_camofox_mode", lambda: False)
    assert browser._camofox_snapshot_schema_override() == {}
    monkeypatch.setattr(browser, "_is_camofox_mode", lambda: True)
    props = browser._camofox_snapshot_schema_override()["parameters"]["properties"]
    assert set(props) == {*base, "heading"}
    assert props["heading"]["required"] == ["top", "frames", "page", "id", "text"]


@pytest.mark.skipif(
    not os.getenv("CAMOFOX_HEADING_FIXTURE"),
    reason="requires paired offline Camofox fixture",
)
def test_nested_heading(monkeypatch):
    node = locate_command("node", known_dirs=node_tool_dirs()).command
    assert node, "node is required for the paired fixture"
    with subprocess.Popen(
        [*node, os.environ["CAMOFOX_HEADING_FIXTURE"]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.stdin and proc.stdout
        stdin, stdout = proc.stdin, proc.stdout
        base = stdout.readline().strip()
        assert base.startswith("http://127.0.0.1:")
        bind(monkeypatch, base)
        spec = dict(
            top=base + "/",
            frames=[base + "/builder", base + "/canvas"],
            page="cold",
            id="heading",
            text="Calendar",
        )

        def inspect(**changes):
            return json.loads(
                browser.browser_snapshot(task_id="owner", heading={**spec, **changes})
            )

        def click(ref):
            return json.loads(browser.browser_click(ref, task_id="owner"))

        def fixture(mode):
            print(mode, file=stdin, flush=True)
            return json.loads(stdout.readline())

        before = json.loads(
            browser.browser_snapshot(task_id="owner", scope='heading "Calendar"')
        )
        assert (
            before["element_count"] == 0 and before["snapshot"].count("Calendar") == 3
        )
        for wrong in [
            dict(top=base + "/warm"),
            dict(page="warm"),
            dict(frames=[base + "/canvas"]),
            dict(text="Other"),
            dict(id="line"),
            dict(id="missing"),
        ]:
            assert not inspect(**wrong)["success"]
        for mode in [
            "duplicate",
            "clone",
            "replace",
            "reload",
            "shared",
            "unmarked",
            "other",
            "input",
            "duplicateFrame",
            "sharedFrame",
            "wrongWrapper",
            "summary",
        ]:
            ref = inspect()["ref"]
            fixture(mode)
            assert not click(ref)["success"], mode
            if mode not in ("clone", "replace", "reload"):
                assert not inspect()["success"], mode
            assert fixture("reload")["clicks"] == [], mode
        fixture("ignored")
        for target, text in [("heading", "Calendar"), ("line", "Selected time")]:
            current = inspect(id=target, text=text)
            assert current["ancestry"][1]["page"] == "cold"
            result = click(current["ref"])
            assert (
                not result["success"]
                and result["clicked"]
                and not result["editableFocused"]
                and not result["focused"]
            ), (target, result)
            assert not result["selectionFocused"]
            assert fixture("read")["clicks"][-1] == target
            assert not click(current["ref"])["success"]
        fixture("caret")
        ignored = click(inspect()["ref"])
        assert ignored["clicked"] and ignored["selectionFocused"]
        assert not ignored["success"] and not ignored["editableFocused"]
        fixture("focusable")
        focused = click(inspect()["ref"])
        assert (
            focused["success"]
            and focused["focused"]
            and not focused["editableFocused"]
            and fixture("read")["active"] == "heading"
        )
        fixture("ignored")
        unchanged = click(inspect()["ref"])
        assert unchanged["focused"] and not unchanged["success"]
        fixture("redirect")
        result = click(inspect()["ref"])
        assert not result["success"] and result["clicked"]
        fixture("reload")
        fixture("editor")
        current = inspect()
        assert not current["focused"]
        edited = click(current["ref"])
        assert edited["success"] and edited["focused"] and edited["editableFocused"]
        assert fixture("read")["active"] == "heading"
        assert fixture("read")["clicks"] == ["heading", "line"] + ["heading"] * 5
        fixture("reload")
        fixture("focusable")
        assert click(inspect()["ref"])["focused"]
        fixture("editor")
        current = inspect()
        assert current["focused"] and not current["editableFocused"]
        transition = click(current["ref"])
        assert transition["success"] and transition["editableFocused"]
        stdin.close()
        assert proc.wait(timeout=10) == 0
