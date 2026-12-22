"""Offline unit tests for Sylvan's stateful TaskOrchestrator."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sylvan.agent.executor import TaskOrchestrator
from sylvan.config import SylvanConfig
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions


def _make_fc_resp(calls: list[tuple[str, dict]]):
    fcs = [SimpleNamespace(name=n, args=a) for n, a in calls]
    return SimpleNamespace(
        function_calls=fcs,
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
        text="",
    )


@pytest.mark.asyncio
async def test_orchestrator_completes_multi_app_workflow(monkeypatch):
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy", agent_max_steps=15)
    actions = WindowsActions(safety=safety, config=config)

    monkeypatch.setattr(actions, "web_search", AsyncMock(return_value={"status": "ok", "summary": "3 laptops", "sources": []}))
    monkeypatch.setattr(actions, "fill_spreadsheet", AsyncMock(return_value={"status": "ok", "url": "https://docs.google.com/spreadsheets/d/xyz"}))
    monkeypatch.setattr(actions, "compose_gmail", AsyncMock(return_value={"status": "ok"}))
    monkeypatch.setattr(actions, "write_in_notepad", AsyncMock(return_value={"status": "ok", "path": "C:\\Users\\Test\\Desktop\\script.txt"}))

    responses = iter([
        _make_fc_resp([("update_plan", {"milestones": ["Search", "Sheet", "Gmail", "Notepad"], "completed": []})]),
        _make_fc_resp([("web_search", {"query": "best laptops under 80000"})]),
        _make_fc_resp([("fill_spreadsheet", {"headers": ["Name"], "rows": [["Laptop A"]], "open_new_sheet": True})]),
        _make_fc_resp([("compose_gmail", {"to": "samplenam@example.com", "subject": "Laptops", "body": "Link"})]),
        _make_fc_resp([("write_in_notepad", {"content": "Video script", "filename": "script.txt"})]),
        _make_fc_resp([("finish_task", {"status": "completed", "summary": "All 4 milestones finished.", "evidence": "sheet, draft and note visible"})]),
    ])

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=AsyncMock(side_effect=lambda **_kw: next(responses)))
        )
    )
    transcripts: list[tuple[str, str]] = []
    orch = TaskOrchestrator(
        config=config,
        safety=safety,
        actions=actions,
        genai_client_getter=lambda: fake_client,
        on_transcript=lambda r, t: transcripts.append((r, t)),
    )

    res = await orch.run("Find laptops, make sheet, mail it, write script")
    assert res["status"] == "ok"
    assert "All 4 milestones finished." in res["summary"]
    assert res["milestones"] == ["Search", "Sheet", "Gmail", "Notepad"]
    assert actions.web_search.await_count == 1
    assert actions.fill_spreadsheet.await_count == 1
    assert actions.compose_gmail.await_count == 1
    assert actions.write_in_notepad.await_count == 1


@pytest.mark.asyncio
async def test_orchestrator_returns_needs_user_input_for_missing_contact(monkeypatch):
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy")
    actions = WindowsActions(safety=safety, config=config)
    monkeypatch.setattr(actions, "get_user_profile", AsyncMock(return_value={"status": "ok", "matches": []}))

    responses = iter([
        _make_fc_resp([("get_user_profile", {"query": "Sarim"})]),
        _make_fc_resp([("finish_task", {"status": "needs_user_input", "summary": "Sarim not in profile.", "question": "What is Sarim's email?"})]),
    ])
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=AsyncMock(side_effect=lambda **_kw: next(responses)))
        )
    )
    orch = TaskOrchestrator(config=config, safety=safety, actions=actions, genai_client_getter=lambda: fake_client)

    res = await orch.run("Share sheet with Sarim")
    assert res["status"] == "needs_user_input"
    assert res["question"] == "What is Sarim's email?"


@pytest.mark.asyncio
async def test_orchestrator_stops_on_interrupt_and_kill_switch():
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy")
    actions = WindowsActions(safety=safety, config=config)
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock()))
    )
    orch = TaskOrchestrator(config=config, safety=safety, actions=actions, genai_client_getter=lambda: fake_client)

    interrupt = asyncio.Event()
    interrupt.set()
    res1 = await orch.run("Do something", interrupt_event=interrupt)
    assert res1["status"] == "interrupted"

    safety.trigger_kill_switch()
    res2 = await orch.run("Do something")
    assert res2["status"] == "interrupted"


@pytest.mark.asyncio
async def test_orchestrator_detects_stagnation_and_rotates_key_on_429(monkeypatch):
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy", agent_max_steps=10)
    actions = WindowsActions(safety=safety, config=config)
    monkeypatch.setattr(actions, "read_screen_text", AsyncMock(return_value={"status": "ok", "text": "Same text"}))

    call_count = 0
    rotated = []

    async def _gen(**_kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return _make_fc_resp([("read_screen_text", {})])

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=_gen)))
    )
    orch = TaskOrchestrator(
        config=config,
        safety=safety,
        actions=actions,
        genai_client_getter=lambda: fake_client,
        rotate_key_fn=lambda reason: rotated.append(reason) or True,
    )

    res = await orch.run("Read screen repeatedly")
    assert len(rotated) == 1
    assert res["status"] == "error"
    assert "stagnant loop" in res["summary"].lower()
