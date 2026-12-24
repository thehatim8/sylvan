"""Figure-it-out loop: learn_how_to, save_skill, skill recall, stuck nudge, evidence before 'done'."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sylvan.agent.executor import TaskOrchestrator
from sylvan.config import SylvanConfig
from sylvan.memory.recent_work import RecentWork
from sylvan.memory.skills import SkillMemory
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions


def _fc(calls):
    return SimpleNamespace(
        function_calls=[SimpleNamespace(name=n, args=a) for n, a in calls],
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
        text="",
    )


def test_skill_memory_scrubs_personal_data_and_recalls(tmp_path):
    mem = SkillMemory(path=tmp_path / "skills.json")
    mem.save(
        "Google Sheets",
        "rename the spreadsheet",
        ["Press Alt+/", "Type Rename and press Enter", "Paste the new name for samplename@example.com, Enter",
         "Open https://docs.google.com/spreadsheets/d/1ExAmPLe0000000000000000000000000000000000/edit"],
        verify="Window title shows the new name",
    )
    raw = (tmp_path / "skills.json").read_text(encoding="utf-8")
    assert "samplename" not in raw and "docs.google.com" not in raw and "1ExAmPLe" not in raw

    assert mem.find("Google Sheets", "rename spreadsheet")["steps"][0] == "Press Alt+/"
    assert mem.find("Notepad", "rename spreadsheet") is None  # different app
    assert "Alt+/" in mem.format_for_prompt("Make a google sheet and rename the spreadsheet to Grocery List")
    assert mem.format_for_prompt("send an email to Ali") == ""

    mem.mark_failed("Google Sheets", "rename the spreadsheet")
    assert mem.find("Google Sheets", "rename the spreadsheet") is None  # failed skills are relearned


@pytest.mark.asyncio
async def test_learn_how_to_uses_saved_skill_without_calling_model(tmp_path):
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock())))
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), genai_client=client)
    actions.skills = SkillMemory(path=tmp_path / "s.json")
    actions.skills.save("Notepad", "turn on word wrap", ["Open the View menu", "Click Word wrap"], "Long lines wrap")

    res = await actions.learn_how_to("Notepad", "turn on word wrap")
    assert res["source"] == "learned_skill" and res["steps"][1] == "Click Word wrap"
    assert client.aio.models.generate_content.await_count == 0


@pytest.mark.asyncio
async def test_learn_how_to_works_when_search_quota_is_exhausted(tmp_path):
    async def _gen(model, contents, config):
        if getattr(config, "tools", None):
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return SimpleNamespace(text=json.dumps({
            "steps": ["Press Alt+/", "Type Rename, Enter", "Type the title, Enter"],
            "verify": "Title at top-left shows the new name",
            "confidence": "high",
        }))

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gen)))
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), genai_client=client)
    actions.skills = SkillMemory(path=tmp_path / "s.json")
    res = await actions.learn_how_to("Google Sheets", "rename the spreadsheet")
    assert res["status"] == "ok" and res["source"] == "model_knowledge"
    assert "Alt+/" in res["detail"] and "save_skill" in res["detail"]


@pytest.mark.asyncio
async def test_agent_figure_it_out_loop(tmp_path):
    """Stuck -> nudged -> learns -> acts -> must show evidence -> saves skill; the skill is recalled next time."""
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy", agent_max_steps=20)
    actions = WindowsActions(safety=safety, config=config)
    actions.skills = SkillMemory(path=tmp_path / "s.json")
    actions.click_text = AsyncMock(return_value={"status": "error", "detail": "Could not find 'Rename'."})
    actions.learn_how_to = AsyncMock(return_value={"status": "ok", "source": "model_knowledge", "detail": "1. Press Alt+/ ..."})
    actions.press_hotkey = AsyncMock(return_value={"status": "ok", "detail": "pressed"})

    seen_prompts: list[str] = []
    responses = iter([
        _fc([("click_text", {"text_query": "Rename"})]),
        _fc([("click_text", {"text_query": "Rename sheet"})]),
        _fc([("learn_how_to", {"app": "Google Sheets", "action": "rename the spreadsheet"})]),
        _fc([("press_hotkey", {"keys": ["alt", "/"]})]),
        _fc([("finish_task", {"status": "completed", "summary": "Renamed."})]),  # no evidence -> asked to check
        _fc([("save_skill", {"app": "Google Sheets", "action": "rename the spreadsheet",
                             "steps": ["Press Alt+/", "Type Rename, Enter", "Type title, Enter"],
                             "verify": "Window title shows the new name"})]),
        _fc([("finish_task", {"status": "completed", "summary": "Renamed.",
                              "evidence": "Window title reads 'Grocery List - Google Sheets'"})]),
    ])

    async def _gen(model, contents, config):
        seen_prompts.append(" ".join(
            str(getattr(p, "text", "") or "") for c in contents for p in (getattr(c, "parts", None) or [])
        ))
        return next(responses)

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gen)))
    orch = TaskOrchestrator(config=config, safety=safety, actions=actions, genai_client_getter=lambda: client)
    res = await orch.run("Rename the Google Sheet to Grocery List")

    assert res["status"] == "ok"
    assert any("You are stuck" in p for p in seen_prompts)
    assert actions.learn_how_to.await_count == 1
    assert actions.skills.find("Google Sheets", "rename the spreadsheet") is not None

    # Next time, the learned skill is in the agent's starting prompt.
    responses2 = iter([_fc([("finish_task", {"status": "completed", "summary": "ok", "evidence": "title shows it"})])])
    seen_prompts.clear()

    async def _gen2(model, contents, config):
        seen_prompts.append(" ".join(
            str(getattr(p, "text", "") or "") for c in contents for p in (getattr(c, "parts", None) or [])
        ))
        return next(responses2)

    orch2 = TaskOrchestrator(config=config, safety=safety, actions=actions,
                             genai_client_getter=lambda: SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gen2))))
    await orch2.run("Create a sheet called Budget and rename the spreadsheet")
    assert "SKILLS YOU LEARNED BEFORE" in seen_prompts[0] and "Alt+/" in seen_prompts[0]


def test_new_tools_have_safety_tiers():
    from sylvan.safety import ActionTier

    p = SafetyPolicy()
    assert p.classify("learn_how_to", {}).tier == ActionTier.TIER_0_READ
    assert p.classify("save_skill", {}).tier == ActionTier.TIER_1_STANDARD


@pytest.mark.asyncio
async def test_unverified_skill_is_never_saved(tmp_path):
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy", agent_max_steps=10)
    actions = WindowsActions(safety=safety, config=config)
    actions.skills = SkillMemory(path=tmp_path / "s.json")
    responses = iter([
        _fc([("save_skill", {"app": "Notepad", "action": "turn on word wrap", "steps": ["View", "Word wrap"]})]),
        _fc([("finish_task", {"status": "completed", "summary": "done"})]),  # asked for evidence
        _fc([("finish_task", {"status": "needs_user_input", "summary": "couldn't confirm", "question": "?"})]),
    ])
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=lambda **_k: next(responses)))))
    res = await TaskOrchestrator(config=config, safety=safety, actions=actions, genai_client_getter=lambda: client).run("word wrap")
    assert res["status"] == "needs_user_input"
    assert actions.skills.find("Notepad", "turn on word wrap") is None


@pytest.mark.asyncio
async def test_ok_but_unchanged_clicks_trigger_the_stuck_nudge(tmp_path):
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy", agent_max_steps=10)
    actions = WindowsActions(safety=safety, config=config)
    actions.skills = SkillMemory(path=tmp_path / "s.json")
    actions.click_text = AsyncMock(return_value={"status": "ok", "screen_changed": False, "detail": "Clicked. Note: screen barely changed"})
    prompts: list[str] = []
    responses = iter([
        _fc([("click_text", {"text_query": "Send"})]),
        _fc([("click_text", {"text_query": "Send button"})]),
        _fc([("click_text", {"text_query": "Send in dialog"})]),
        _fc([("finish_task", {"status": "needs_user_input", "summary": "stuck", "question": "?"})]),
    ])

    async def _gen(model, contents, config):
        prompts.append(" ".join(str(getattr(p, "text", "") or "") for c in contents for p in (getattr(c, "parts", None) or [])))
        return next(responses)

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gen)))
    await TaskOrchestrator(config=config, safety=safety, actions=actions, genai_client_getter=lambda: client).run("send it")
    assert any("You are stuck" in p for p in prompts)


@pytest.mark.asyncio
async def test_live_save_skill_requires_looking_first():
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    client = SylvanLiveClient(config=SylvanConfig(api_key="dummy"), safety=SafetyPolicy(), audio=AudioEngine(), actions=actions)
    res = await client._dispatch_tool("save_skill", {"app": "Notepad", "action": "word wrap", "steps": ["View"]})
    assert res["status"] == "error" and "Check the result" in res["detail"]


def test_two_requests_in_the_same_clock_tick_stay_separate(monkeypatch, tmp_path):
    monkeypatch.setattr("sylvan.memory.recent_work.time.time", lambda: 1_800_000_000.0)
    work, chart = RecentWork(), tmp_path / "chart.html"
    work.begin_request("make a chart")
    chart.write_text("v1", encoding="utf-8")
    work.note_file(chart)
    work.begin_request("make it more detailed")
    assert work.earlier_version_of(tmp_path / "chart_detailed.html") == chart
    assert work.made_for_something_earlier(chart) == "make a chart"
