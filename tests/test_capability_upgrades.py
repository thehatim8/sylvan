"""Failures seen in a real 7-part task (Maps + weather + restaurants -> Slides -> Calendar -> WhatsApp draft):

- the agent re-worded web_search 15 times on snippet-only fallback results and ran out of steps;
- a fixed 45-step budget threw all progress away on a long task;
- clicking a filled-in title put the caret mid-word, so typing produced "Untitled prMurree Day Tripesentation";
- learn_how_to spent its whole budget waiting on a slow model once per key and returned nothing.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sylvan.agent.executor import TaskOrchestrator, _near_duplicate_query, _step_budget_for_plan
from sylvan.config import SylvanConfig
from sylvan.memory.skills import SkillMemory
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions, _describe_focused_field, _typed_into_middle


def _fc(calls):
    return SimpleNamespace(
        function_calls=[SimpleNamespace(name=n, args=a) for n, a in calls],
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
        text="",
    )


def _orchestrator(config, actions, responses):
    it = iter(responses)
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(
        generate_content=AsyncMock(side_effect=lambda **_kw: next(it)))))
    return TaskOrchestrator(config=config, safety=actions.safety, actions=actions, genai_client_getter=lambda: client)


# ---------------------------------------------------------------- research budget

def test_near_duplicate_queries_are_recognised():
    prev = ["Murree weather Saturday December 2026 forecast", "Cafe de Granby Murree rating"]
    assert _near_duplicate_query("weather forecast Murree December 26", prev) == prev[0]
    assert _near_duplicate_query("best restaurants Murree", ["top restaurants in Murree"]) is not None
    # Different places are different lookups, not re-wordings.
    assert _near_duplicate_query("Lintott's Murree rating", prev) is None
    assert _near_duplicate_query("Lahore to Murree driving distance", prev) is None


@pytest.mark.asyncio
async def test_agent_stops_rewording_searches_and_is_sent_to_the_source_page():
    config = SylvanConfig(api_key="dummy", agent_max_steps=30)
    actions = WindowsActions(safety=SafetyPolicy(), config=config)
    snippet = {"status": "ok", "summary": "- snippet", "sources": [], "fallback": True, "detail": "fallback"}
    actions.web_search = AsyncMock(return_value=snippet)  # type: ignore[method-assign]

    queries = [
        "Lahore to Murree driving distance",
        "Murree weather forecast Saturday",
        "restaurants in Murree ratings",
        "Cafe de Granby Murree rating",
        "Lintott's Murree rating",          # 5th snippet search: over budget
        "weather forecast Murree Saturday",  # re-worded repeat
    ]
    orch = _orchestrator(config, actions, [_fc([("web_search", {"query": q})]) for q in queries] + [
        _fc([("finish_task", {"status": "completed", "summary": "done", "evidence": "seen"})]),
    ])
    res = await orch.run("Plan a day trip")
    assert res["status"] == "ok"
    assert actions.web_search.await_count == 4  # the last two never ran


@pytest.mark.asyncio
async def test_repeat_search_refusal_names_the_earlier_query():
    config = SylvanConfig(api_key="dummy")
    actions = WindowsActions(safety=SafetyPolicy(), config=config)
    orch = TaskOrchestrator(config=config, safety=actions.safety, actions=actions, genai_client_getter=lambda: None)
    msg = orch._search_refusal("weather forecast Murree Saturday", ["Murree weather forecast Saturday"], 1)
    assert msg is not None and "Murree weather forecast Saturday" in msg and "browser_navigate" in msg
    assert orch._search_refusal("Lahore Murree distance", ["Murree weather forecast"], 1) is None


# ---------------------------------------------------------------- step budget

def test_step_budget_grows_with_the_plan_but_is_capped():
    assert _step_budget_for_plan(45, 2) == 45
    assert _step_budget_for_plan(45, 7) == 73
    assert _step_budget_for_plan(45, 40) == 135


@pytest.mark.asyncio
async def test_long_plan_gets_more_steps_and_running_out_returns_resumable_progress():
    config = SylvanConfig(api_key="dummy", agent_max_steps=5)
    actions = WindowsActions(safety=SafetyPolicy(), config=config)
    actions.wait_seconds = AsyncMock(return_value={"status": "ok", "detail": "waited"})  # type: ignore[method-assign]
    milestones = ["Research", "Slides", "Calendar", "WhatsApp draft"]
    plan = _fc([("update_plan", {"milestones": milestones, "completed": ["Research"]})])
    # Budget for 4 milestones is 46 steps (> base 5). Feed more distinct actions than that.
    steps = [_fc([("wait_seconds", {"seconds": 0.1 + i / 1000})]) for i in range(60)]
    orch = _orchestrator(config, actions, [plan, *steps])

    res = await orch.run("Make slides, an event and a draft")
    assert actions.wait_seconds.await_count == _step_budget_for_plan(5, 4)  # update_plan didn't eat a step
    assert res["status"] == "partial"
    assert res["remaining"] == ["Slides", "Calendar", "WhatsApp draft"]
    assert "Already done: Research" in res["resume_goal"] and "do NOT redo" in res["resume_goal"]


# ---------------------------------------------------------------- typing into filled-in fields

def test_typed_into_middle_detection():
    assert _typed_into_middle("Untitled presentation", "Untitled prMurree Day Tripesentation", "Murree Day Trip")
    assert not _typed_into_middle("Untitled presentation", "Murree Day Trip", "Murree Day Trip")
    assert not _typed_into_middle("Hello", "Hello world", " world")  # appended at the end
    assert not _typed_into_middle("", "Murree", "Murree")


def test_focused_field_description_warns_only_when_typing_would_insert():
    base = {"name": "Rename", "type": "Edit", "readable": True, "multiline": False}
    inside = _describe_focused_field({**base, "value": "Untitled presentation", "selected": ""})
    assert "does NOT replace" in inside and "clear_first=true" in inside
    selected = _describe_focused_field({**base, "value": "Untitled presentation", "selected": "Untitled presentation"})
    assert "typing replaces it" in selected
    # A document editor must never be told to clear_first: that would wipe the document.
    doc = _describe_focused_field({**base, "type": "Document", "multiline": True, "value": "Long doc text"})
    assert "clear_first" not in doc


@pytest.mark.asyncio
async def test_click_into_filled_field_reports_it_instead_of_a_miss(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    field = {"type": "Edit", "name": "Rename", "value": "Untitled presentation", "readable": True,
             "selected": "", "multiline": False}
    monkeypatch.setattr(actions, "_focused_text_field", AsyncMock(return_value=field))
    out = await actions._click_outcome("Clicked 'Untitled presentation'.", False, 0.1)
    assert out["screen_changed"] is True  # not counted as "no progress"
    assert "barely changed" not in out["detail"]
    assert "already contains \"Untitled presentation\"" in out["detail"]
    assert out["focused_field"]["value"] == "Untitled presentation"

    monkeypatch.setattr(actions, "_focused_text_field", AsyncMock(return_value=None))
    miss = await actions._click_outcome("Clicked 'X'.", False, 0.1)
    assert miss["screen_changed"] is False and "barely changed" in miss["detail"]


@pytest.mark.asyncio
async def test_type_text_repairs_a_word_split_by_mid_text_caret(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    monkeypatch.setattr("sylvan.windows.actions.get_active_window_title", lambda: "Untitled presentation - Google Slides")
    keys: list[str] = []
    monkeypatch.setattr("pyautogui.hotkey", lambda *k: keys.append("+".join(k)))
    monkeypatch.setattr("pyautogui.write", lambda text, interval=0: keys.append(f"write:{text}"))
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda text: keys.append(f"paste:{text}"))
    monkeypatch.setattr("sylvan.windows.actions._press_key_reliable", lambda k: keys.append(k))

    def _field(value):
        return {"type": "Edit", "name": "Rename", "value": value, "readable": True, "selected": "", "multiline": False}

    # The first read is the safety check on Enter (is this a chat box?).
    reads = iter([_field("Untitled presentation"), _field("Untitled presentation"), _field("Untitled prMurree Day Tripesentation"), _field("Murree Day Trip")])
    monkeypatch.setattr(actions, "_focused_text_field", AsyncMock(side_effect=lambda: next(reads)))

    res = await actions.type_text("Murree Day Trip", press_enter=True)
    assert res["status"] == "ok" and res.get("auto_replaced") is True
    assert res["field_value"] == "Murree Day Trip"
    assert "shift+home" in keys and keys[-1] == "enter"  # replaced, and Enter only after the repair


@pytest.mark.asyncio
async def test_type_text_reports_field_value(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    monkeypatch.setattr("sylvan.windows.actions.get_active_window_title", lambda: "Form")
    monkeypatch.setattr("pyautogui.write", lambda text, interval=0: None)
    reads = iter([{"type": "Edit", "name": "City", "value": "", "readable": True, "multiline": False},
                  {"type": "Edit", "name": "City", "value": "Murree", "readable": True, "multiline": False}])
    monkeypatch.setattr(actions, "_focused_text_field", AsyncMock(side_effect=lambda: next(reads)))
    res = await actions.type_text("Murree")
    assert res["field_value"] == "Murree" and "Field now reads \"Murree\"" in res["detail"]


# ---------------------------------------------------------------- learn_how_to

@pytest.mark.asyncio
async def test_learn_how_to_tries_the_fast_model_first_and_moves_on_after_a_timeout(tmp_path):
    import asyncio

    asked: list[str] = []

    async def _gen(model, contents, config):
        asked.append(model)
        if model == "slow-model":
            raise asyncio.TimeoutError()
        return SimpleNamespace(text=json.dumps({"steps": ["Click the title", "Type the name, Enter"], "verify": "title"}))

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gen)))
    cfg = SylvanConfig(api_key="dummy", agent_model_id="fast-model", agent_escalation_model_id="slow-model")
    actions = WindowsActions(safety=SafetyPolicy(), config=cfg, genai_client=client)
    actions.skills = SkillMemory(path=tmp_path / "s.json")
    res = await actions.learn_how_to("Google Slides", "rename presentation")
    assert res["status"] == "ok"
    assert asked == ["fast-model"]


@pytest.mark.asyncio
async def test_run_powershell_puts_output_in_detail(monkeypatch):
    import subprocess

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    monkeypatch.setattr(actions, "_guard", AsyncMock(return_value=None))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="Files moved: 3\r\nTotal size: 4.2 MB\r\n", stderr=""))
    res = await actions.run_powershell("Write-Output 'x'")
    assert res["status"] == "ok" and "Files moved: 3" in res["detail"]


# ---------------------------------------------------------------- screenshot history

@pytest.mark.asyncio
async def test_old_screenshots_are_dropped_so_long_tasks_dont_hit_the_quota():
    config = SylvanConfig(api_key="dummy", agent_max_steps=30)
    actions = WindowsActions(safety=SafetyPolicy(), config=config)
    actions.click_text = AsyncMock(return_value={"status": "ok", "detail": "clicked"})  # type: ignore[method-assign]
    steps = [_fc([("click_text", {"text_query": f"Item {i}"})]) for i in range(10)]
    steps.append(_fc([("finish_task", {"status": "completed", "summary": "done", "evidence": "seen"})]))
    it = iter(steps)
    sent: list[list] = []

    async def _gen(**kw):
        sent.append(list(kw["contents"]))
        return next(it)

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gen)))
    orch = TaskOrchestrator(config=config, safety=actions.safety, actions=actions, genai_client_getter=lambda: client)
    orch._capture_visual_context = AsyncMock(return_value=("Slides", b"\xff\xd8fake-jpeg"))  # type: ignore[method-assign]

    res = await orch.run("Click through ten items")
    assert res["status"] == "ok"

    def _images(contents):
        return sum(1 for c in contents for p in (c.parts or []) if getattr(p, "inline_data", None) is not None)

    # Dropped a few at a time (each trim voids the provider's prompt cache), and never below the newest ones.
    assert max(_images(c) for c in sent) <= TaskOrchestrator.SCREENSHOTS_KEPT + TaskOrchestrator.TRIM_EVERY
    assert _images(sent[-1]) >= TaskOrchestrator.SCREENSHOTS_KEPT
    # Tool results are never touched.
    assert sum(1 for c in sent[-1] for p in (c.parts or []) if getattr(p, "function_response", None)) == 10
