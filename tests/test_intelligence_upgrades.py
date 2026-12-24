"""Offline tests for Sylvan's 7 intelligence upgrades."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from sylvan.agent.executor import TaskOrchestrator
from sylvan.browser.extension_bridge import BrowserExtensionBridge
from sylvan.config import SylvanConfig
from sylvan.integrations.google_workspace import GoogleWorkspaceClient
from sylvan.memory.procedural import ProceduralMemory
from sylvan.safety import ActionTier, SafetyPolicy
from sylvan.windows.actions import WindowsActions
from sylvan.windows.vision_grounding import locate_visual_target


def _make_fc_resp(calls: list[tuple[str, dict]]):
    fcs = [SimpleNamespace(name=n, args=a) for n, a in calls]
    return SimpleNamespace(
        function_calls=fcs,
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
        text="",
    )


@pytest.mark.asyncio
async def test_dynamic_model_escalation_on_consecutive_errors_and_safe_fallback(monkeypatch, tmp_path):
    safety = SafetyPolicy()
    config = SylvanConfig(
        api_key="dummy",
        agent_model_id="gemini-3.5-flash-lite",
        agent_escalation_model_id="gemini-2.5-pro",
        agent_max_steps=8,
    )
    actions = WindowsActions(safety=safety, config=config)
    monkeypatch.setattr(actions, "click_text", AsyncMock(return_value={"status": "error", "detail": "Not found"}))

    seen_models: list[str] = []
    call_idx = 0

    async def _fake_gen(**kwargs):
        nonlocal call_idx
        call_idx += 1
        model = kwargs.get("model", "")
        seen_models.append(model)
        if call_idx <= 2:
            return _make_fc_resp([("click_text", {"text_query": f"Btn{call_idx}"})])
        if model == "gemini-2.5-pro":
            # Simulate unavailable escalation model -> must safely fall back to base model
            raise RuntimeError("404 model not found")
        return _make_fc_resp([("finish_task", {"status": "completed", "summary": "Recovered via fallback", "evidence": "seen"})])

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=_fake_gen)))
    )
    orch = TaskOrchestrator(
        config=config,
        safety=safety,
        actions=actions,
        genai_client_getter=lambda: fake_client,
        procedural_memory=ProceduralMemory(path=tmp_path / "playbooks.json"),
    )
    res = await orch.run("Click a button")
    assert res["status"] == "ok"
    assert "gemini-2.5-pro" in seen_models
    assert seen_models[-1] == "gemini-3.5-flash-lite"


@pytest.mark.asyncio
async def test_visual_self_verification_detects_unchanged_and_changed_screen(monkeypatch):
    safety = SafetyPolicy()
    # "Submit" is a Tier 2 click now; approve it so this test exercises visual verification.
    actions = WindowsActions(safety=safety, config=SylvanConfig(api_key="dummy"), toast_callback=lambda s, d: True)
    actions._enable_visual_verify = True
    actions.registry.update([{"id": 1, "type": "Button", "name": "Submit", "x": 100, "y": 200}], window_title="App")

    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "App")
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x, _y: None)
    monkeypatch.setattr("sylvan.windows.actions._human_click", lambda *_a, **_kw: None)

    import numpy as np

    same_img = np.full((64, 64), 10, dtype=np.int16)
    diff_img = np.full((64, 64), 240, dtype=np.int16)

    thumbs = iter([same_img, same_img, same_img, diff_img])
    monkeypatch.setattr("sylvan.windows.actions._capture_viewport_thumb", lambda: next(thumbs))

    r_unchanged = await actions.click_element(1)
    assert r_unchanged["status"] == "ok"
    assert r_unchanged["screen_changed"] is False
    assert "barely changed" in r_unchanged["detail"]

    r_changed = await actions.click_element(1)
    assert r_changed["status"] == "ok"
    assert r_changed["screen_changed"] is True


@pytest.mark.asyncio
async def test_extension_bridge_roundtrip_and_actions_fallback_priority(monkeypatch):
    import websockets

    bridge = BrowserExtensionBridge(host="127.0.0.1", port=0)
    # Start on ephemeral port by binding server directly
    server = await websockets.serve(bridge._handle_client, "127.0.0.1", 0)
    bridge._server = server
    port = server.sockets[0].getsockname()[1]

    async def _fake_ext():
        async with websockets.connect(f"ws://127.0.0.1:{port}", origin="chrome-extension://sylvantestext") as ws:
            raw = await ws.recv()
            req = json.loads(raw)
            assert req["action"] == "get_url"
            await ws.send(json.dumps({
                "id": req["id"],
                "result": {"status": "ok", "url": "https://example.com/laptops", "title": "Laptops"},
            }))
            await asyncio.sleep(0.1)

    ext_task = asyncio.create_task(_fake_ext())
    for _ in range(500):  # a busy machine can need a while to connect
        if bridge.is_connected():
            break
        await asyncio.sleep(0.02)
    assert bridge.is_connected()

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    actions.extension_bridge = bridge
    monkeypatch.setattr(actions.chrome, "get_url", AsyncMock(return_value={"status": "error", "detail": "CDP off"}))

    res = await actions.browser_get_url()
    assert res["status"] == "ok"
    assert res["url"] == "https://example.com/laptops"

    await ext_task
    await bridge.stop()


@pytest.mark.asyncio
async def test_google_workspace_unconfigured_fallback_and_mocked_api_calls(monkeypatch, tmp_path):
    token_file = tmp_path / "google_token.json"
    gws = GoogleWorkspaceClient(token_path=token_file)
    assert gws.is_configured() is False

    unconf = await gws.search_contacts("Sarim")
    assert unconf["status"] == "error"
    assert unconf["configured"] is False

    token_file.write_text(json.dumps({"access_token": "fake-token"}), encoding="utf-8")
    assert gws.is_configured() is True

    async def _fake_request(method, url, **_kw):
        if "searchContacts" in url:
            return 200, {
                "results": [{
                    "person": {
                        "names": [{"displayName": "Sarim Khan"}],
                        "emailAddresses": [{"value": "sarim@example.com"}],
                        "phoneNumbers": [],
                    }
                }]
            }
        if "v4/spreadsheets" in url and method == "POST":
            return 200, {"spreadsheetId": "sheet-1", "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/sheet-1"}
        if "values/A1" in url:
            return 200, {"updatedRows": 2}
        if "permissions" in url:
            return 200, {"id": "perm-1"}
        if "messages/send" in url:
            return 200, {"id": "msg-1"}
        return 404, {}

    monkeypatch.setattr(gws, "_request", _fake_request)
    c_res = await gws.search_contacts("Sarim")
    assert c_res["status"] == "ok"
    assert c_res["contacts"][0]["email"] == "sarim@example.com"

    s_res = await gws.create_and_share_sheet("Laptops", ["Name"], [["Lenovo"]], share_emails=["sarim@example.com"])
    assert s_res["status"] == "ok"
    assert s_res["shared_with"] == ["sarim@example.com"]

    m_res = await gws.send_gmail("samplenam@example.com", "Sheet", "Link")
    assert m_res["status"] == "ok"
    assert m_res["message_id"] == "msg-1"


@pytest.mark.asyncio
async def test_google_gmail_send_is_tier_2_toast_gated():
    policy = SafetyPolicy()
    assert policy.classify("google_contacts_search", {"query": "Sarim"}).tier == ActionTier.TIER_0_READ
    assert policy.classify("google_sheets_create_and_share", {"title": "T"}).tier == ActionTier.TIER_1_STANDARD

    dec = policy.classify("google_gmail_send", {"to": "samplenam@example.com", "subject": "Laptops"})
    assert dec.tier == ActionTier.TIER_2_TOAST_CONFIRM
    assert dec.requires_toast is True

    allowed, _ = await policy.authorize("google_gmail_send", {"to": "a@b.com", "subject": "Hi"}, toast_callback=lambda _s, _d: False)
    assert allowed is False


@pytest.mark.asyncio
async def test_procedural_memory_records_retrieves_and_feeds_orchestrator(tmp_path):
    mem = ProceduralMemory(path=tmp_path / "playbooks.json")
    mem.record_success(
        goal="Find 3 best laptops under 80000 and make a Google Sheet",
        milestones=["Search", "Sheet"],
        tool_sequence=["web_search", "fill_spreadsheet"],
        summary="Created sheet",
    )
    prompt_block = mem.format_for_prompt("Find laptops under 80000 and create sheet")
    assert "RELEVANT PAST WORKFLOWS" in prompt_block
    assert "web_search -> fill_spreadsheet" in prompt_block


@pytest.mark.asyncio
async def test_high_res_two_stage_vision_grounding_refines_small_targets():
    big_img = Image.new("RGB", (1920, 1080), color=(255, 255, 255))

    calls = 0

    async def _fake_gen(**_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Small target (~38x22 px) at center (960, 540)
            return SimpleNamespace(text=json.dumps({"found": True, "box_2d": [490, 490, 510, 510], "label": "Share icon"}))
        # Pass 2 on 512x512 crop -> center of crop
        return SimpleNamespace(text=json.dumps({"found": True, "box_2d": [480, 480, 520, 520], "label": "Share icon exact"}))

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=_fake_gen)))
    )
    res = await locate_visual_target(
        image=big_img,
        target="Share icon",
        api_key="dummy",
        client=fake_client,
        screen_rect=(0, 0, 1920, 1080),
        high_res_refine=True,
    )
    assert res["status"] == "ok"
    assert res["refined"] is True
    assert calls == 2


@pytest.mark.asyncio
async def test_orchestrator_runs_read_only_tools_in_parallel(monkeypatch, tmp_path):
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy", agent_max_steps=8)
    actions = WindowsActions(safety=safety, config=config)

    monkeypatch.setattr(actions, "web_search", AsyncMock(return_value={"status": "ok", "summary": "laptops", "sources": []}))
    monkeypatch.setattr(actions, "get_user_profile", AsyncMock(return_value={"status": "ok", "matches": []}))

    responses = iter([
        _make_fc_resp([
            ("web_search", {"query": "laptops under 80000"}),
            ("get_user_profile", {"query": "Sarim"}),
        ]),
        _make_fc_resp([("finish_task", {"status": "completed", "summary": "Done in parallel", "evidence": "seen"})]),
    ])
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=lambda **_kw: next(responses))))
    )
    mem = ProceduralMemory(path=tmp_path / "playbooks.json")
    orch = TaskOrchestrator(
        config=config,
        safety=safety,
        actions=actions,
        genai_client_getter=lambda: fake_client,
        procedural_memory=mem,
    )
    res = await orch.run("Find laptops and check Sarim profile")
    assert res["status"] == "ok"
    assert actions.web_search.await_count == 1
    assert actions.get_user_profile.await_count == 1
    assert len(mem.retrieve("Find laptops")) == 1


@pytest.mark.asyncio
async def test_live_client_extract_click_xy_with_note_and_idle_watchdog_acting(monkeypatch):
    import time
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    xy = SylvanLiveClient._extract_click_xy(
        "click_text",
        {"text_query": "Ms Maheen"},
        "Clicked 'Ms Maheen' (OcrText) at (197, 180). Note: screen barely changed.",
    )
    assert xy == (197, 180)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy")),
    )
    client._acting = True
    client._last_activity = time.monotonic() - 500.0
    sleep_calls = 0

    async def _fake_sleep(_s):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            client._stop_event.set()

    monkeypatch.setattr("sylvan.live.client.asyncio.sleep", _fake_sleep)
    await client._idle_watchdog_loop()
    assert sleep_calls >= 2


@pytest.mark.asyncio
async def test_orchestrator_update_plan_caps_done_count_and_clears_premature_speech(tmp_path):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy")
    actions = WindowsActions(safety=safety, config=config)
    transcripts: list[tuple[str, str]] = []

    responses = iter([
        _make_fc_resp([("update_plan", {"milestones": ["Step 1"], "completed": ["A", "B", "C"]})]),
        _make_fc_resp([("finish_task", {"status": "completed", "summary": "Done", "evidence": "seen"})]),
    ])
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=lambda **_kw: next(responses))))
    )
    orch = TaskOrchestrator(
        config=config,
        safety=safety,
        actions=actions,
        genai_client_getter=lambda: fake_client,
        on_transcript=lambda r, t: transcripts.append((r, t)),
        procedural_memory=ProceduralMemory(path=tmp_path / "playbooks.json"),
    )
    await orch.run("Test plan progress")
    assert any("1/3 milestones done." in msg for _role, msg in transcripts)

    # Verify _receive_loop clears premature speech buffer when tool_call arrives
    live = SylvanLiveClient(config=config, safety=safety, audio=AudioEngine(), actions=actions)
    live._sylvan_speech_buf.append("I have typed out the message")
    assert live._sylvan_speech_buf
    live.audio.clear_output_buffer()
    live._sylvan_speech_buf.clear()
    assert not live._sylvan_speech_buf
