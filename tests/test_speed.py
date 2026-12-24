"""A "check a price, screenshot it, send it" task took 217 s: 163 s waiting for the model (one call took 51 s), the rest in
detours. Covers: no model call can stall a task, several steps per reply that stop at the first problem, the screenshot
tool, text boxes not counted as missed clicks, and a chat session that goes silent."""

from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import types

from sylvan.agent.executor import TaskOrchestrator, _build_orchestrator_tools
from sylvan.audio.stream import AudioEngine
from sylvan.config import SylvanConfig
from sylvan.live.client import SylvanLiveClient
from sylvan.safety import ActionTier, SafetyPolicy
from sylvan.windows.actions import WindowsActions, _names_a_text_box


def _cfg(**kw):
    return SylvanConfig(api_key="dummy", api_keys=("dummy",), agent_model_id="lite", agent_escalation_model_id="big", **kw)


def _orch(gen):
    cfg = _cfg()
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=gen)))
    return TaskOrchestrator(config=cfg, safety=SafetyPolicy(), actions=WindowsActions(safety=SafetyPolicy(), config=cfg),
                            genai_client_getter=lambda: client)


def _reply(*calls):
    parts = [types.Part(function_call=types.FunctionCall(name=n, args=a)) for n, a in calls]
    return SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(role="model", parts=parts))],
                           function_calls=[p.function_call for p in parts], text="")


DONE = ("finish_task", {"status": "completed", "summary": "done", "evidence": "seen"})


# ---------------------------------------------------------------- model calls

@pytest.mark.asyncio
async def test_a_slow_model_call_is_overtaken_by_the_fast_model():
    cancelled: list[str] = []

    async def _gen(model, contents, config):
        if model == "big":
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(model)
                raise
        return f"from {model}"

    orch = _orch(_gen)
    orch.SLOW_CALL_S = 0.05
    assert await asyncio.wait_for(orch._generate_step([], escalate=True), 2) == "from lite"
    await asyncio.sleep(0)
    assert cancelled == ["big"]


@pytest.mark.asyncio
async def test_a_slow_call_still_wins_when_it_finishes_first_or_the_backup_fails():
    calls = {"n": 0}

    async def _gen(model, contents, config):
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(0.15)
            return "slow but fine"
        raise RuntimeError("503 UNAVAILABLE")

    orch = _orch(_gen)
    orch.SLOW_CALL_S = 0.03
    assert await orch._generate_step([]) == "slow but fine" and calls["n"] == 2


@pytest.mark.asyncio
async def test_a_dead_model_gives_up_within_the_limit_instead_of_stacking_retries():
    asked: list[str] = []

    async def _gen(model, contents, config):
        asked.append(model)
        if model == "lite":
            await asyncio.sleep(30)
        return "from big"

    orch = _orch(_gen)
    orch.SLOW_CALL_S, orch.MODEL_CALL_LIMIT_S = 0.03, 0.08
    assert await asyncio.wait_for(orch._generate_step([]), 2) == "from big"
    assert asked == ["lite", "lite", "big"]


# ---------------------------------------------------------------- several steps per reply

@pytest.mark.asyncio
async def test_a_batch_stops_at_the_first_problem_and_must_look_before_finishing():
    script = [
        _reply(("click_text", {"text_query": "A"}), ("click_text", {"text_query": "B"}), ("type_text", {"text": "x"})),
        _reply(("type_text", {"text": "y"}), DONE),
        _reply(DONE),
    ]
    sent: list = []

    async def _gen(model, contents, config):
        sent.append(list(contents))
        return script.pop(0)

    orch = _orch(_gen)
    orch.actions.click_text = AsyncMock(side_effect=lambda text_query: (
        {"status": "ok", "detail": "ok"} if text_query == "A" else {"status": "error", "detail": "not found"}))
    orch.actions.type_text = AsyncMock(return_value={"status": "ok", "detail": "typed"})
    res = await orch.run("do it")
    assert res["status"] == "ok" and script == []
    orch.actions.type_text.assert_awaited_once_with(text="y")  # "x" never ran: B failed before it
    results = [p.function_response.response["result"]["status"] for c in sent[-1] for p in c.parts if p.function_response]
    assert results == ["ok", "error", "skipped", "ok", "skipped"]


@pytest.mark.asyncio
async def test_the_model_is_told_this_pcs_folders():
    seen: list[str] = []

    async def _gen(model, contents, config):
        seen.append(contents[0].parts[0].text)
        return _reply(DONE)

    await _orch(_gen).run("list my downloads", context="USER'S EXACT WORDS: list my downloads")
    assert "Downloads folder" in seen[0] and "THIS PC" in seen[0]


def test_opened_page_controls_are_sent_compactly_and_dropped_when_stale():
    text = TaskOrchestrator._controls_text({"controls": [{"id": i, "type": "Button", "name": f"B{i}", "x": 1, "y": 2} for i in range(120)]})
    assert "[3] Button 'B3' (1, 2)" in text and "+30 more" in text
    history = [types.Content(role="user", parts=[types.Part.from_text(text=text)]) for _ in range(5)]
    assert TaskOrchestrator._drop_old_control_lists(history) == 3
    assert [len(c.parts[0].text) > 100 for c in history] == [False, False, False, True, True]


# ---------------------------------------------------------------- screenshot and file copy

@pytest.mark.asyncio
async def test_take_screenshot_saves_and_copies_the_window(monkeypatch, tmp_path):
    from PIL import Image

    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg())
    actions.screenshot_dir = tmp_path
    copied: list = []
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Game - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._find_target_hwnd_excluding_self", lambda: 5)
    monkeypatch.setattr("sylvan.windows.actions.window_picture_rect", lambda h, t: (0, 100, 40, 130))
    monkeypatch.setattr("sylvan.windows.actions.grab_rect", lambda r: Image.new("RGB", (r[2] - r[0], r[3] - r[1]), "red"))
    monkeypatch.setattr("sylvan.windows.rich_clipboard.set_clipboard_file", lambda p, dib=None: copied.append((p, dib)))
    res = await actions.take_screenshot(filename="..\\..\\game page.png")
    assert res["status"] == "ok" and Image.open(res["path"]).size == (40, 30)
    assert res["path"].startswith(str(tmp_path)) and "game page" in res["path"]
    path, dib = copied[0]
    assert path == res["path"] and struct.unpack("<I", dib[:4])[0] == 40  # starts with BITMAPINFOHEADER, not "BM"


@pytest.mark.asyncio
async def test_open_tabs_never_slip_into_a_page_picture(monkeypatch, tmp_path):
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg())
    actions.screenshot_dir = tmp_path
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Game - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._find_target_hwnd_excluding_self", lambda: 5)
    monkeypatch.setattr("sylvan.windows.uia.find_page_rect", lambda h: None)
    res = await actions.take_screenshot()
    assert res["status"] == "error" and "tabs" in res["detail"] and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_take_screenshot_respects_the_privacy_list_and_copy_file_needs_a_file(monkeypatch, tmp_path):
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg(privacy_blocklist=("My Bank",)))
    actions.screenshot_dir = tmp_path
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "My Bank - Google Chrome")
    assert (await actions.take_screenshot())["status"] == "error" and not list(tmp_path.iterdir())
    assert (await actions.copy_file(str(tmp_path / "nope.pdf")))["status"] == "error"


def test_new_tools_are_offered_and_need_no_confirmation():
    names = {d.name for t in _build_orchestrator_tools() for d in t.function_declarations}
    assert {"take_screenshot", "copy_file"} <= names
    for tool in ("take_screenshot", "copy_file"):
        assert SafetyPolicy().classify(tool, {}).tier == ActionTier.TIER_1_STANDARD


# ---------------------------------------------------------------- clicks on text boxes

@pytest.mark.asyncio
async def test_clicking_a_text_box_is_not_reported_as_a_miss():
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg())
    out = await actions._click_outcome("Clicked 'Type a message' (OcrText) at (602, 1043).", False, 0.1)
    assert "screen_changed" not in out and "may have missed" not in out["detail"]
    out = await actions._click_outcome("Clicked 'Play' (OcrText) at (602, 1043).", False, 0.1)
    assert out["screen_changed"] is False
    for box in ("'Add a caption'", "'Message..'", "[4] Edit 'Subject'", "'Ask anything'", "'message input box at the bottom'"):
        assert _names_a_text_box(f"Clicked {box}"), box
    for button in ("'Message'", "'Reply'", "'Comment'", "'Search'", "'Search button'"):  # a miss here must be reported
        assert not _names_a_text_box(f"Clicked {button}"), button


# ---------------------------------------------------------------- attachments

def _drop(*paths):
    return struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(paths) + "\0\0").encode("utf-16-le")


@pytest.mark.asyncio
async def test_the_send_popup_names_the_attachment_until_it_is_sent(monkeypatch):
    asked: list[str] = []
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg(), toast_callback=lambda s, d: asked.append(d) or True)
    actions.target_context_fn = lambda: ("WhatsApp.exe", "WhatsApp")
    monkeypatch.setattr("pyautogui.hotkey", lambda *k: None)
    monkeypatch.setattr("pyautogui.write", lambda *a, **k: None)
    monkeypatch.setattr("sylvan.windows.actions._press_key_reliable", lambda k: None)
    monkeypatch.setattr("sylvan.windows.rich_clipboard.save_attachments", lambda: [(15, _drop("C:\\x\\taxes.pdf", "C:\\x\\a.png"))])
    monkeypatch.setattr("sylvan.windows.rich_clipboard.restore_attachments", lambda saved: None)
    await actions.press_hotkey(["ctrl", "v"])
    assert asked == []
    await actions.type_text("lele?", press_enter=True)
    assert "lele?" in asked[0] and "Attached: taxes.pdf, a.png" in asked[0]
    await actions.type_text("second", press_enter=True)
    assert "Attached" not in asked[1]


def test_a_send_click_with_an_attachment_always_asks_and_names_it():
    args = {"text_query": "Send", "_target_process": "WhatsApp.exe", "_attached": "a.png"}
    decision = SafetyPolicy().classify("click_text", args)
    assert decision.requires_toast and "a.png" in decision.detail and decision.remember_key is None


def test_typing_puts_a_copied_file_back(monkeypatch):
    from sylvan.windows import actions as mod

    saved, restored = [(15, _drop("C:\\a.png"))], []
    monkeypatch.setattr("sylvan.windows.rich_clipboard.save_attachments", lambda: saved)
    monkeypatch.setattr("sylvan.windows.rich_clipboard.restore_attachments", restored.append)
    monkeypatch.setattr("pyautogui.hotkey", lambda *k: None)
    monkeypatch.setattr("pyperclip.copy", lambda t: None)
    monkeypatch.setattr("pyperclip.paste", lambda: "")
    mod._paste_preserving_clipboard("a longer caption than twenty characters")
    assert restored == [saved]


@pytest.mark.asyncio
async def test_waiting_between_missed_clicks_still_counts_as_stuck():
    script = [_reply(("click_text", {"text_query": "Play"})), _reply(("wait_seconds", {"seconds": 0.1})),
              _reply(("click_text", {"text_query": "Start"})), _reply(DONE)]
    models: list[str] = []

    async def _gen(model, contents, config):
        models.append(model)
        return script.pop(0)

    orch = _orch(_gen)
    orch.actions.click_text = AsyncMock(return_value={"status": "ok", "detail": "x", "screen_changed": False})
    orch.actions.wait_seconds = AsyncMock(return_value={"status": "ok", "detail": "Waited"})
    await orch.run("play it")
    assert models == ["lite", "lite", "lite", "big"]


# ---------------------------------------------------------------- silent session

def _client():
    client = SylvanLiveClient(config=_cfg(), safety=SafetyPolicy(), audio=AudioEngine(),
                              actions=WindowsActions(safety=SafetyPolicy(), config=_cfg()))
    client.REPLY_TIMEOUT_S = 0.02
    return client


@pytest.mark.asyncio
async def test_a_silent_session_is_replaced_and_the_message_sent_again_once():
    client = _client()
    dead, fresh = SimpleNamespace(), SimpleNamespace(send_client_content=AsyncMock())
    client._session = dead
    client._connected_event.set()
    client._watch_for_reply("use the desktop app")
    await asyncio.wait_for(client._reconnect_event.wait(), 1)
    assert not client._connected_event.is_set()
    client._session = fresh
    client._connected_event.set()
    await client._reply_watch
    fresh.send_client_content.assert_awaited_once()


@pytest.mark.asyncio
async def test_any_sign_of_life_means_no_reconnect_and_no_repeat():
    client = _client()
    client._session = SimpleNamespace(send_client_content=AsyncMock())
    client._connected_event.set()
    client._watch_for_reply("hi")
    await asyncio.sleep(0.005)
    client._last_server_message = float("inf")
    await client._reply_watch
    assert not client._reconnect_event.is_set()
    client._session.send_client_content.assert_not_awaited()
