"""A real run sent a Google Slides link with a made-up ID into whichever Instagram chat was open, with no confirmation.

Covers: links must come from something Sylvan read; Enter in a chat box asks first; draft mode knows a search box from a
message box; long tasks survive an overloaded model; unreadable fields and missing tabs are reported as what they are.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import types

from sylvan.agent.executor import TaskOrchestrator
from sylvan.agent.intent import DraftGuard, enter_sends_to_person, is_message_field
from sylvan.agent.provenance import SeenLinks
from sylvan.agent.session_memory import SessionArtifacts
from sylvan.audio.stream import AudioEngine
from sylvan.config import SylvanConfig
from sylvan.live.client import SylvanLiveClient
from sylvan.safety import ActionTier, SafetyPolicy, approved_sends
from sylvan.windows.actions import WindowsActions

FAKE = "https://docs.google.com/presentation/d/1w87a9U9Qh03tQnI1g_k9a0wWbC_5xZ8yXw0/edit?usp=sharing"
REAL = "https://docs.google.com/presentation/d/1AbCdEfGh2IjKlMnOp3QrStUvWx4YzAbCdEfGhIjKlMn/edit"
INSTAGRAM = "Instagram • Messages - Google Chrome"


def _cfg(**kw):
    return SylvanConfig(api_key="dummy", api_keys=("dummy",), **kw)


# ---------------------------------------------------------------- links

def test_made_up_link_is_refused_until_it_was_read():
    seen = SeenLinks()
    call = {"text": f"here are the slides {REAL}?usp=sharing", "press_enter": True}
    assert seen.unseen_link("type_text", call)
    seen.note_result("browser_get_url", {}, {"status": "ok", "url": REAL + "#slide=id.p"})
    assert seen.unseen_link("type_text", call) is None
    assert seen.unseen_link("type_text", {"text": FAKE}) == FAKE


@pytest.mark.parametrize("text", [
    "see https://github.com/python/cpython",
    "https://www.google.com/maps/dir/Lahore/Murree",
    "meeting at 10:30, budget 45000 PKR, order AB12CD34EF",  # IDs outside links are not judged
    "https://www.bbc.com/news/2026/12/21/story-title-3",
    "https://calendar.google.com/calendar/render?dates=20261225T090000Z/20261225T100000Z",
])
def test_ordinary_links_and_text_pass(text):
    assert SeenLinks().unseen_link("type_text", {"text": text}) is None


def test_links_from_the_user_pass_and_model_written_text_is_no_proof():
    seen = SeenLinks()
    assert seen.unseen_link("type_text", {"text": FAKE}, trusted_text=f"send ali {FAKE}") is None
    seen.note_result("think_through", {}, {"status": "ok", "plan": FAKE})
    seen.note_result("browser_navigate", {"url": FAKE}, {"status": "ok", "detail": f"Navigated to {FAKE}"})
    seen.note_result("web_search", {"query": "q"}, {"status": "ok", "summary": FAKE, "sources": []})
    seen.note_result("read_screen_text", {}, {"status": "ok", "source": "ocr", "text": FAKE})  # OCR misreads IDs
    seen.note_result("get_screen_and_ui", {}, {"status": "ok", "controls": [{"type": "OcrText", "name": FAKE}]})
    assert seen.unseen_link("type_text", {"text": FAKE}) == FAKE
    assert seen.unseen_link("fill_spreadsheet", {"headers": ["Link"], "rows": [["Slides", FAKE]]}) == FAKE


def test_opening_a_made_up_link_does_not_make_it_real():
    seen = SeenLinks()
    seen.note_result("browser_navigate", {"url": FAKE}, {"status": "ok", "detail": f"Navigated to {FAKE}"})
    seen.note_result("get_screen_and_ui", {}, {"status": "ok", "controls": [{"type": "Edit", "name": FAKE}],
                                               "recent_actions": [{"summary": f"Navigated to {FAKE}"}]})
    seen.note_result("browser_get_url", {}, {"status": "ok", "url": FAKE})
    assert seen.unseen_link("type_text", {"text": FAKE}) == FAKE
    # A link that was read first stays good after it is opened, and the page's Copy button settles any doubt.
    seen.note_result("browser_get_url", {}, {"status": "ok", "url": REAL})
    seen.note_result("browser_navigate", {"url": REAL}, {"status": "ok"})
    seen.note_result("browser_get_url", {}, {"status": "ok", "url": REAL})
    assert seen.unseen_link("type_text", {"text": REAL}) is None
    seen.note_result("click_text", {"text_query": "Copy link"}, {"status": "ok", "copied_link": FAKE})
    assert seen.unseen_link("type_text", {"text": FAKE}) is None


def test_recent_actions_alone_are_no_proof():
    seen = SeenLinks()
    seen.note_result("get_screen_and_ui", {}, {"status": "ok", "recent_actions": [{"summary": f"x {FAKE}"}]})
    assert seen.unseen_link("type_text", {"text": FAKE}) == FAKE


@pytest.mark.asyncio
async def test_live_client_refuses_the_made_up_link_then_allows_the_real_one(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg())
    typed: list[str] = []

    async def _type_text(text, press_enter=False, clear_first=False):
        typed.append(text)
        return {"status": "ok", "detail": "typed"}

    monkeypatch.setattr(actions, "type_text", _type_text)
    monkeypatch.setattr(actions, "read_clipboard", AsyncMock(return_value={"status": "ok", "content": REAL}))
    client = SylvanLiveClient(config=_cfg(), safety=SafetyPolicy(), audio=AudioEngine(), actions=actions)
    client._note_user_request("send the slides link to my wife on instagram")
    res = await client._dispatch_tool("type_text", {"text": FAKE, "press_enter": True})
    assert res["status"] == "error" and "read_clipboard" in res["detail"] and typed == []
    await client._dispatch_tool("read_clipboard", {})
    res = await client._dispatch_tool("type_text", {"text": REAL, "press_enter": True})
    assert res["status"] == "ok" and typed == [REAL]


@pytest.mark.asyncio
async def test_copy_button_returns_the_link_but_never_other_clipboard_text(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg())
    monkeypatch.setattr("sylvan.windows.actions._clipboard_sequence", lambda: 7)
    monkeypatch.setattr("pyperclip.paste", lambda: REAL)
    out = await actions._click_outcome("Clicked 'Copy link' at (5, 5).", False, 0.1)
    assert out["copied_link"] == REAL and "barely changed" not in out["detail"]
    monkeypatch.setattr("pyperclip.paste", lambda: "hunter2")
    out = await actions._click_outcome("Clicked 'Copy password' at (5, 5).", True, 5.0)
    assert "copied_link" not in out and "hunter2" not in str(out)
    # Nothing new on the clipboard: an older link there is not what this click copied.
    actions._clipboard_seq = 7
    monkeypatch.setattr("pyperclip.paste", lambda: REAL)
    assert "copied_link" not in await actions._click_outcome("Clicked 'Copy link' at (5, 5).", True, 5.0)


# ---------------------------------------------------------------- sending with Enter

@pytest.mark.parametrize("label,window,sends", [
    ("Message..", INSTAGRAM, True),
    ("", INSTAGRAM, True),
    ("Type a message to Ali", "WhatsApp", True),
    ("Search or start a new chat", "WhatsApp", False),
    ("Add a comment...", "Video - YouTube - Google Chrome", True),
    ("Message ChatGPT", "ChatGPT - Google Chrome", False),
    ("Message Body", "Compose - Gmail - Google Chrome", False),
    ("Search Google Maps", "Google Maps - Google Chrome", False),
    ("Rename", "Untitled presentation - Google Slides - Google Chrome", False),
    ("", "Untitled - Notepad", False),
])
def test_which_enter_reaches_a_person(label, window, sends):
    assert enter_sends_to_person(label, window) is sends


@pytest.mark.asyncio
async def test_enter_in_a_chat_asks_with_the_chat_and_text_and_block_means_nothing_is_typed(monkeypatch):
    asked: list[str] = []
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg(),
                             toast_callback=lambda summary, detail: asked.append(detail) and False)
    actions.target_context_fn = lambda: ("chrome.exe", INSTAGRAM)
    keys: list[str] = []
    monkeypatch.setattr("pyautogui.write", lambda text, interval=0: keys.append(text))
    monkeypatch.setattr("pyautogui.hotkey", lambda *k: keys.append("+".join(k)))
    res = await actions.type_text("love you", press_enter=True)
    assert res["status"] == "blocked" and keys == []
    assert INSTAGRAM in asked[0] and "love you" in asked[0]
    assert (await actions.press_hotkey(["enter"]))["status"] == "blocked" and len(asked) == 2
    assert (await actions.type_text("love you"))["status"] == "ok" and len(asked) == 2  # typing alone never asks


@pytest.mark.asyncio
async def test_each_message_and_chat_is_approved_separately():
    policy, asked = SafetyPolicy(), []

    async def _send(text, window):
        return await policy.authorize("type_text", {"text": text, "press_enter": True, "_target_window": window,
                                                    "_sends_to_person": True}, lambda s, d: asked.append(d) or True)

    # WhatsApp's title is the same for every chat: the same text there may be going to someone else.
    await _send("Happy new year", "WhatsApp")
    await _send("Happy new year", "WhatsApp")
    await _send("", "WhatsApp")
    await _send("", "WhatsApp")
    assert len(asked) == 4
    with approved_sends():
        assert policy.classify("type_text", {"text": "x", "_sends_to_person": True}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("type_text", {"text": "x", "_sends_to_person": True}).requires_toast


def test_the_toast_shows_the_whole_message_and_never_takes_the_keyboard(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from sylvan.ui.toast import ApprovalToast

    app = QApplication.instance() or QApplication([])
    toast = ApprovalToast()
    toast._set_detail(f"<b>not bold</b> {FAKE} " + "word " * 300 + "THE END")
    app.processEvents()
    shown = toast._detail_label.toPlainText()
    assert shown.startswith("<b>not bold</b>") and shown.endswith("THE END")
    assert toast._detail_label.height() <= toast.MAX_DETAIL_HEIGHT
    assert toast.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus


def test_a_long_command_is_not_cut_silently():
    decision = SafetyPolicy().classify("type_text", {"text": "echo hi; " * 60 + "Remove-Item C:/x", "_target_process": "cmd.exe"})
    assert "Remove-Item" in decision.detail


# ---------------------------------------------------------------- draft mode

@pytest.mark.asyncio
async def test_draft_mode_keeps_enter_in_misread_search_boxes_but_not_after_a_chat_opens():
    assert not is_message_field("earch Google Maps")
    assert is_message_field("Type a message to Ali")
    guard = DraftGuard()
    guard.note_focus({"name": "Search input textbox"})
    args, _ = guard.apply("type_text", {"text": "Ali", "press_enter": True}, True)
    assert args["press_enter"] is True
    # That Enter opened Ali's chat, and the message box has focus now.
    actions = SimpleNamespace(_focused_text_field=AsyncMock(return_value={"name": "Type a message"}))
    await guard.look_at_focus("press_hotkey", {"keys": ["enter"]}, True, actions)
    assert guard.apply("press_hotkey", {"keys": ["enter"]}, True)[1] is not None


@pytest.mark.asyncio
async def test_draft_mode_assumes_a_message_box_when_focus_cannot_be_read_after_enter():
    guard = DraftGuard()
    guard.note_focus({"name": "Search"})
    guard.apply("type_text", {"text": "Ali", "press_enter": True}, True)
    actions = SimpleNamespace(_focused_text_field=AsyncMock(return_value=None))
    await guard.look_at_focus("type_text", {"text": "hi", "press_enter": True}, True, actions)
    args, _ = guard.apply("type_text", {"text": "hi", "press_enter": True}, True)
    assert args["press_enter"] is False


# ---------------------------------------------------------------- overloaded model

def _orch(gen, cfg=None):
    cfg = cfg or _cfg(agent_model_id="lite", agent_escalation_model_id="big")
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=gen)))
    return TaskOrchestrator(config=cfg, safety=SafetyPolicy(), actions=WindowsActions(safety=SafetyPolicy(), config=cfg),
                            genai_client_getter=lambda: client)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["503 UNAVAILABLE. high demand", "429 RESOURCE_EXHAUSTED"])
async def test_an_unavailable_model_falls_back_to_the_other_one(first):
    asked: list[str] = []

    async def _gen(model, contents, config):
        asked.append(model)
        if model == "lite":
            raise RuntimeError(first if len(asked) == 1 else "503 UNAVAILABLE. high demand")
        return "ok-response"

    assert await _orch(_gen)._generate_step([]) == "ok-response"
    assert asked[-1] == "big" and set(asked[:-1]) == {"lite"}


@pytest.mark.asyncio
async def test_waits_out_an_overload_of_every_model():
    asked: list[str] = []

    async def _gen(model, contents, config):
        asked.append(model)
        if len(asked) <= 5:  # first try, two retries, the other model, then one more round
            raise RuntimeError("503 UNAVAILABLE. high demand")
        return "ok-response"

    assert await _orch(_gen)._generate_step([]) == "ok-response"
    assert asked == ["lite", "lite", "lite", "big", "lite", "big"]


@pytest.mark.asyncio
async def test_stops_waiting_for_an_overload_after_the_kill_switch():
    asked: list[str] = []

    async def _gen(model, contents, config):
        asked.append(model)
        if model == "big":
            orch.safety.trigger_kill_switch()
        raise RuntimeError("503 UNAVAILABLE. high demand")

    orch = _orch(_gen)
    with pytest.raises(RuntimeError, match="503"):
        await orch._generate_step([])
    assert asked == ["lite", "lite", "lite", "big"]


def _fc(name, args):
    part = types.Part(function_call=types.FunctionCall(name=name, args=args))
    return SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(role="model", parts=[part]))],
                           function_calls=[part.function_call], text="")


@pytest.mark.asyncio
async def test_losing_the_model_mid_task_returns_a_resumable_result():
    script = [_fc("update_plan", {"milestones": ["Research", "Slides"], "completed": ["Research"]}),
              _fc("get_user_profile", {"query": "x"})]

    async def _gen(model, contents, config):
        if script:
            return script.pop(0)
        raise RuntimeError("503 UNAVAILABLE. high demand")

    res = await _orch(_gen).run("Research Murree and make slides")
    assert res["status"] == "partial" and res["remaining"] == ["Slides"]
    assert "stopped answering" in res["summary"] and "Research Murree" in res["resume_goal"]


@pytest.mark.asyncio
async def test_agent_refuses_a_made_up_link_too():
    script = [_fc("type_text", {"text": FAKE}), _fc("finish_task", {"status": "blocked", "summary": "no link"})]
    seen: list = []

    async def _gen(model, contents, config):
        seen.append(contents)
        return script.pop(0)

    orch = _orch(_gen)
    orch.actions.type_text = AsyncMock(return_value={"status": "ok"})
    await orch.run(f"send {FAKE}", context="USER'S EXACT WORDS: send her the slides")
    orch.actions.type_text.assert_not_awaited()


def test_only_stale_control_lists_are_dropped():
    def _res(name, payload):
        return types.Content(role="user", parts=[types.Part.from_function_response(name=name, response={"result": payload})])

    history = [_res("get_screen_and_ui", {"window": f"w{i}", "controls": [{"id": 1}]}) for i in range(5)]
    history.insert(0, _res("web_search", {"summary": "Murree is 65 km away"}))
    assert TaskOrchestrator._drop_old_control_lists(history) == 3
    results = [c.parts[0].function_response.response["result"] for c in history]
    assert results[0]["summary"] == "Murree is 65 km away"
    assert [bool(r["controls"]) for r in results[1:]] == [False, False, False, True, True]
    assert TaskOrchestrator._drop_old_control_lists(history) == 0


# ---------------------------------------------------------------- honest results

@pytest.mark.asyncio
async def test_canvas_editor_is_not_reported_as_empty(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg())
    monkeypatch.setattr("pyautogui.write", lambda text, interval=0: None)
    field = {"type": "Edit", "name": "Document content", "value": "", "readable": True, "multiline": False}
    monkeypatch.setattr(actions, "_focused_text_field", AsyncMock(return_value=field))
    for clear in (False, True):
        monkeypatch.setattr("pyautogui.hotkey", lambda *k: None)
        res = await actions.type_text("Murree", clear_first=clear)
        assert "Field now reads" not in res["detail"] and "field_value" not in res
        assert "screenshot" in res["detail"]


@pytest.mark.asyncio
async def test_missing_tab_lists_the_open_ones(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg())
    monkeypatch.setattr(actions.chrome, "switch_tab", AsyncMock(return_value={"status": "error", "detail": "remote-debugging-port"}))
    monkeypatch.setattr("sylvan.windows.actions.get_chrome_tabs_uia", lambda *a, **k: [{"title": "THE 10 BEST Restaurants", "x": 5, "y": 5}])
    monkeypatch.setattr("sylvan.windows.actions.get_chrome_address_bar_url", lambda: "tripadvisor.com/Restaurants-Murree")
    res = await actions.browser_switch_tab("AccuWeather")
    assert res["status"] == "error" and "THE 10 BEST" in res["detail"] and "debugging" not in res["detail"]
    res = await actions.browser_switch_tab("tripadvisor")
    assert res["status"] == "ok" and res["already_active"]


@pytest.mark.asyncio
async def test_search_stops_asking_google_after_a_403(monkeypatch):
    import sylvan.providers.search as search

    monkeypatch.setattr(search, "search_web", AsyncMock(return_value=[{"title": "t", "url": "https://x", "snippet": "s"}]))
    gen = AsyncMock(side_effect=RuntimeError("403 PERMISSION_DENIED free tier is not available"))
    actions = WindowsActions(safety=SafetyPolicy(), config=_cfg())
    actions.genai_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=gen)))
    await actions.web_search("weather Murree")
    await actions.web_search("restaurants Murree")
    assert gen.await_count == 1
