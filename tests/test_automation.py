"""Offline tests for Sylvan's repeating automated task manager and Live tool dispatch."""

import asyncio
import pytest

from sylvan.audio.stream import AudioEngine
from sylvan.automation import AutomationManager
from sylvan.config import SylvanConfig
from sylvan.live.client import SylvanLiveClient
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions


@pytest.mark.asyncio
async def test_automation_manager_runs_fixed_max_runs_and_stops(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    calls = []

    async def _fake_scroll(direction: str = "down"):
        calls.append(direction)
        return {"status": "ok", "detail": f"Scrolled {direction}"}

    monkeypatch.setattr(actions, "browser_scroll", _fake_scroll)

    mgr = AutomationManager(actions=actions, safety=SafetyPolicy(), min_interval=0.01)
    res = mgr.start_task(
        name="Scroll down feed",
        tool_name="browser_scroll",
        tool_args={"direction": "down"},
        interval_seconds=0.02,
        max_runs=3,
    )
    assert res["status"] == "ok"

    await asyncio.sleep(0.15)
    assert calls == ["down", "down", "down"]
    assert mgr.list_tasks() == []


@pytest.mark.asyncio
async def test_automation_manager_stop_by_keyword_and_stop_all(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _fake_scroll(direction: str = "down"):
        return {"status": "ok"}

    async def _fake_hotkey(keys: list[str]):
        return {"status": "ok"}

    monkeypatch.setattr(actions, "browser_scroll", _fake_scroll)
    monkeypatch.setattr(actions, "press_hotkey", _fake_hotkey)

    mgr = AutomationManager(actions=actions, safety=SafetyPolicy(), min_interval=0.05)
    r1 = mgr.start_task("Scroll Instagram", "browser_scroll", {"direction": "down"}, interval_seconds=5.0)
    r2 = mgr.start_task("Refresh page", "press_hotkey", {"keys": ["f5"]}, interval_seconds=10.0)
    assert r1["status"] == "ok" and r2["status"] == "ok"
    assert len(mgr.list_tasks()) == 2

    stop_scroll = mgr.stop_task("scroll")
    assert stop_scroll["status"] == "ok" and stop_scroll["stopped"] == 1
    assert len(mgr.list_tasks()) == 1

    stopped_count = mgr.stop_all()
    assert stopped_count == 1
    assert mgr.list_tasks() == []


def test_automation_manager_rejects_destructive_tools():
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    mgr = AutomationManager(actions=actions, safety=SafetyPolicy())

    for bad_tool in ("delete_path", "run_powershell", "close_application"):
        res = mgr.start_task("Bad", bad_tool, {}, interval_seconds=5.0)
        assert res["status"] == "error"
        assert "not allowed" in res["detail"]


@pytest.mark.asyncio
async def test_live_client_dispatches_automated_task_tools(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    scrolled = []

    async def _fake_scroll(direction: str = "down"):
        scrolled.append(direction)
        return {"status": "ok"}

    monkeypatch.setattr(actions, "browser_scroll", _fake_scroll)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    r_start = await client._dispatch_tool(
        "start_automated_task",
        {
            "name": "Scroll every 5s",
            "tool_name": "browser_scroll",
            "tool_args_json": '{"direction": "down"}',
            "interval_seconds": 5.0,
            "max_runs": 0,
        },
    )
    assert r_start["status"] == "ok"
    await asyncio.sleep(0.05)
    assert scrolled == ["down"]

    r_list = await client._dispatch_tool("list_automated_tasks", {})
    assert r_list["status"] == "ok"
    assert len(r_list["tasks"]) == 1
    assert r_list["tasks"][0]["name"] == "Scroll every 5s"

    r_stop = await client._dispatch_tool("stop_automated_task", {"target": "scroll"})
    assert r_stop["status"] == "ok" and r_stop["stopped"] == 1
    assert client.automation.list_tasks() == []


@pytest.mark.asyncio
async def test_browser_scroll_accepts_clicks_and_automation_validates_args(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _cdp_off(*_a, **_kw):
        return {"status": "error", "detail": "CDP off"}

    scrolled = []
    monkeypatch.setattr(actions.chrome, "scroll", _cdp_off)
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "Google Chrome")
    monkeypatch.setattr("pyautogui.scroll", lambda delta: scrolled.append(delta))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    res_5 = await actions.browser_scroll(direction="down", clicks=5)
    assert res_5["status"] == "ok"
    assert scrolled == [-600]

    res_3 = await actions.browser_scroll(direction="up", clicks=3)
    assert res_3["status"] == "ok"
    assert scrolled == [-600, 360]

    events = []
    mgr = AutomationManager(
        actions=actions,
        safety=SafetyPolicy(),
        on_event=lambda role, text: events.append((role, text)),
        min_interval=0.02,
    )
    bad = mgr.start_task(
        name="Bad args",
        tool_name="browser_scroll",
        tool_args={"direction": "down", "unknown_param": 123},
        interval_seconds=1.0,
    )
    assert bad["status"] == "error"
    assert "unknown_param" in bad["detail"]
    assert "Valid parameters" in bad["detail"]
    assert mgr.list_tasks() == []


@pytest.mark.asyncio
async def test_automation_manager_auto_stops_after_three_consecutive_errors(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _boom(direction: str = "down"):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(actions, "browser_scroll", _boom)

    events = []
    mgr = AutomationManager(
        actions=actions,
        safety=SafetyPolicy(),
        on_event=lambda role, text: events.append((role, text)),
        min_interval=0.02,
    )
    res = mgr.start_task(
        name="Failing scroll",
        tool_name="browser_scroll",
        tool_args={"direction": "down"},
        interval_seconds=0.02,
    )
    assert res["status"] == "ok"
    await asyncio.sleep(0.18)
    assert mgr.list_tasks() == []
    assert any("auto-stopped after 3 consecutive errors" in msg for _r, msg in events)
