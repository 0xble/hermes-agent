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
        stdin.close()
        assert proc.wait(timeout=10) == 0
