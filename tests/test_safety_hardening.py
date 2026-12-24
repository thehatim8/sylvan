"""Offline tests for Tier 1 -> Tier 2 context escalation, bridge auth, and session-scoped automation."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sylvan.agent.executor import TaskOrchestrator
from sylvan.audio.stream import AudioEngine
from sylvan.browser.extension_bridge import BrowserExtensionBridge, is_allowed_origin
from sylvan.config import SylvanConfig
from sylvan.live.client import SylvanLiveClient
from sylvan.safety import (
    ActionTier,
    SafetyPolicy,
    is_shell_target,
    normalize_key,
    risky_click_label,
)
from sylvan.windows.actions import WindowsActions
from sylvan.windows.uia import ElementRegistry


def _needs_toast(tool: str, args: dict) -> bool:
    decision = SafetyPolicy().classify(tool, args)
    return decision.requires_toast and decision.tier == ActionTier.TIER_2_TOAST_CONFIRM


# ---------- open_application ----------

@pytest.mark.parametrize(
    "target",
    [
        "powershell",
        "PowerShell.exe",
        "pwsh -c whoami",
        "cmd /c del x",
        "Windows Terminal",
        "Command Prompt",
        "wscript",
        r"C:\Users\x\Desktop\run.bat",
        r"C:\Users\x\Downloads\setup.exe",
        r"C:\Users\x\Desktop\tool.ps1",
        "file:///C:/Users/x/payload.hta",
        "ms-msdt:/id PCWDiagnostic",
        "search-ms:query=x",
    ],
)
def test_open_application_shells_and_executables_need_confirmation(target):
    assert _needs_toast("open_application", {"target": target})


@pytest.mark.parametrize(
    "target",
    ["notepad", "chrome", "spotify", "notepad.exe", "https://example.com", "youtube.com",
     "ms-settings:display", r"C:\Users\x\Documents\report.pdf", "whatsapp://"],
)
def test_open_application_normal_targets_stay_tier1(target):
    assert not _needs_toast("open_application", {"target": target})


# ---------- write_file ----------

def test_write_new_script_or_autorun_file_needs_confirmation(tmp_path):
    assert _needs_toast("write_file", {"path": str(tmp_path / "evil.bat")})
    assert _needs_toast("write_file", {"path": str(tmp_path / "x.ps1")})
    assert _needs_toast("write_file", {"path": str(tmp_path / "x.lnk")})
    startup = r"C:\Users\x\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\note.txt"
    assert _needs_toast("write_file", {"path": startup})
    assert _needs_toast("write_file", {"path": r"C:\Users\x\.ssh\authorized_keys"})


def test_write_new_plain_or_code_file_stays_tier1(tmp_path):
    for name in ("notes.txt", "site.html", "app.js", "script.py", "data.csv"):
        d = SafetyPolicy().classify("write_file", {"path": str(tmp_path / name)})
        assert d.tier == ActionTier.TIER_1_STANDARD, name


# ---------- hotkeys ----------

def test_hotkey_aliases_are_normalized():
    assert normalize_key("Control") == "ctrl"
    assert normalize_key("escape") == "esc"
    assert normalize_key("winleft") == "win"
    assert _needs_toast("press_hotkey", {"keys": ["control", "w"]})
    assert _needs_toast("press_hotkey", {"keys": ["W", "CTRL"]})
    assert _needs_toast("press_hotkey", {"keys": ["winleft", "r"]})
    assert _needs_toast("press_hotkey", {"keys": ["ctrl", "return"]})


def test_ordinary_hotkeys_stay_tier1():
    for keys in (["ctrl", "c"], ["ctrl", "t"], ["k"], ["space"], ["ctrl", "l"]):
        assert not _needs_toast("press_hotkey", {"keys": keys}), keys


# ---------- typing into terminals ----------

def test_shell_target_detection():
    assert is_shell_target("powershell.exe", "")
    assert is_shell_target("C:\\Windows\\System32\\cmd.exe", "")
    assert is_shell_target("WindowsTerminal.exe", "~")
    assert is_shell_target("explorer.exe", "Run")
    assert is_shell_target("", "Administrator: Windows PowerShell")
    assert not is_shell_target("notepad.exe", "Untitled - Notepad")
    assert not is_shell_target("chrome.exe", "Terminal emulator reviews - Google Chrome")


def test_typing_into_terminal_needs_confirmation():
    ctx = {"_target_process": "powershell.exe", "_target_window": "Windows PowerShell"}
    assert _needs_toast("type_text", {"text": "rm -r ~", **ctx})
    assert _needs_toast("type_into_text", {"text_query": "x", "text": "dir", **ctx})
    assert _needs_toast("press_hotkey", {"keys": ["enter"], **ctx})
    assert not _needs_toast("type_text", {"text": "hello", "_target_process": "notepad.exe"})


# ---------- risky GUI clicks ----------

def test_risky_click_labels():
    for label in ("Send", "Send now", "Submit", "Delete", "Place order", "Pay now", "Confirm", "Unsubscribe"):
        assert risky_click_label(label), label
    for label in ("Sent", "Inbox", "Deleted items", "Compose", "Posts", "Search", "", "x" * 80 + " send"):
        assert not risky_click_label(label), label


def test_click_tools_escalate_by_label():
    assert _needs_toast("click_text", {"text_query": "Send"})
    assert _needs_toast("click_visual", {"target": "the blue send button"})
    assert _needs_toast("click_element", {"element_id": 4, "_target_label": "Delete forever"})
    assert _needs_toast("browser_click", {"element_id": 2, "_target_label": "Place order"})
    assert not _needs_toast("click_text", {"text_query": "Inbox"})
    assert not _needs_toast("click_element", {"element_id": 4, "_target_label": "Reply"})


def test_sheet_sharing_needs_confirmation():
    assert _needs_toast("google_sheets_create_and_share", {"title": "T", "anyone_can_edit": True})
    assert _needs_toast("google_sheets_create_and_share", {"title": "T", "share_emails": ["a@b.c"]})
    assert not _needs_toast("google_sheets_create_and_share", {"title": "T", "share_emails": []})


# ---------- WindowsActions._guard injects context ----------

@pytest.mark.asyncio
async def test_guard_uses_registry_label_for_click_element():
    reg = ElementRegistry()
    reg.update([{"id": 7, "name": "Send", "type": "Button", "x": 10, "y": 10}], window_title="Gmail")
    prompts: list[tuple[str, str]] = []

    def _deny(summary: str, detail: str) -> bool:
        prompts.append((summary, detail))
        return False

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg, toast_callback=_deny)
    res = await actions.click_element(7)
    assert res["status"] == "blocked"
    assert prompts and "Send" in prompts[0][1]


@pytest.mark.asyncio
async def test_guard_uses_dom_label_for_browser_click():
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), toast_callback=lambda s, d: False)
    actions._remember_dom_labels({"elements": [{"id": 3, "text": "Buy now"}, {"id": 4, "text": "Details"}]})
    res = await actions.browser_click(3)
    assert res["status"] == "blocked"


@pytest.mark.asyncio
async def test_guard_blocks_typing_when_target_is_terminal(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), toast_callback=lambda s, d: False)
    actions.target_context_fn = lambda: ("cmd.exe", "C:\\WINDOWS\\system32\\cmd.exe")
    res = await actions.type_text("del /q *", press_enter=True)
    assert res["status"] == "blocked"


# ---------- extension bridge ----------

def test_bridge_origin_allowlist():
    assert is_allowed_origin("chrome-extension://abcdefghijklmnop")
    assert not is_allowed_origin("https://evil.example")
    assert not is_allowed_origin("http://localhost:3000")
    assert not is_allowed_origin("")
    assert not is_allowed_origin("null")
    assert is_allowed_origin("chrome-extension://abc", ("abc",))
    assert not is_allowed_origin("chrome-extension://other", ("abc",))


class _FakeWS:
    def __init__(self, origin: str) -> None:
        self.request = SimpleNamespace(headers={"Origin": origin})
        self.closed_with: int | None = None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = code

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


@pytest.mark.asyncio
async def test_bridge_rejects_web_page_and_keeps_extension_connection():
    bridge = BrowserExtensionBridge(allowed_extension_ids=())
    ext = _FakeWS("chrome-extension://sylvanext")
    bridge._ws = ext  # extension already connected
    attacker = _FakeWS("https://evil.example")
    await bridge._handle_client(attacker)
    assert attacker.closed_with == 1008
    assert bridge._ws is ext


# ---------- session-scoped automation & sub-agent ----------

@pytest.mark.asyncio
async def test_stopping_session_cancels_automations():
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _fake_scroll(clicks: int) -> dict:
        return {"status": "ok"}

    actions.scroll = _fake_scroll  # type: ignore[method-assign]
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    res = client.automation.start_task("scroller", "scroll", {"clicks": -3}, interval_seconds=60)
    assert res["status"] == "ok"
    assert client.automation.list_tasks()
    client.stop()
    await asyncio.sleep(0)
    assert client.automation.list_tasks() == []


@pytest.mark.asyncio
async def test_orchestrator_stops_when_action_is_blocked():
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy", agent_max_steps=10)
    actions = WindowsActions(safety=safety, config=config, toast_callback=lambda s, d: False)

    def _resp(calls):
        return SimpleNamespace(
            function_calls=[SimpleNamespace(name=n, args=a) for n, a in calls],
            candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
            text="",
        )

    responses = iter([
        _resp([("click_text", {"text_query": "Send"})]),
        _resp([("click_text", {"text_query": "Send"})]),  # must never be reached
    ])
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=lambda **_k: next(responses))))
    )
    orch = TaskOrchestrator(config=config, safety=safety, actions=actions, genai_client_getter=lambda: fake_client)
    res = await orch.run("email the report")
    assert res["status"] == "blocked"
    assert fake_client.aio.models.generate_content.await_count == 1


def test_clicking_executable_file_names_needs_confirmation():
    assert _needs_toast("click_text", {"text_query": "setup.exe", "clicks": 2})
    assert _needs_toast("click_element", {"element_id": 1, "_target_label": "invoice.pdf.bat"})
    assert not _needs_toast("click_text", {"text_query": "report.pdf", "clicks": 2})


@pytest.mark.asyncio
async def test_type_into_element_rechecks_terminal_behind_foreground(monkeypatch):
    reg = ElementRegistry()
    reg.update([{"id": 5, "name": "PS C:\\>", "type": "Edit", "x": 300, "y": 400}], window_title="Google Chrome")
    asked: list[str] = []

    def _deny(summary: str, detail: str) -> bool:
        asked.append(summary)
        return False

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg, toast_callback=_deny)
    actions.target_context_fn = lambda: ("chrome.exe", "Google Chrome")  # foreground looks harmless
    actions.point_context_fn = lambda _x, _y: ("powershell.exe", "Windows PowerShell")  # click lands in a shell
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x, _y: None)
    clicked: list[tuple] = []
    monkeypatch.setattr("sylvan.windows.actions._human_click", lambda *a, **k: clicked.append(a))

    res = await actions.type_into_element(5, "Remove-Item -Recurse ~", press_enter=True)
    assert res["status"] == "blocked"
    assert asked == ["Type Into Terminal"]
    assert clicked == []


# ---------- regressions from the "it got dumber" trace ----------

@pytest.mark.asyncio
async def test_orchestrator_never_composes_the_same_email_twice(monkeypatch):
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy", agent_max_steps=10)
    actions = WindowsActions(safety=safety, config=config)
    compose = AsyncMock(return_value={"status": "ok", "detail": "Opened draft"})
    navigate = AsyncMock(return_value={"status": "ok", "detail": "nav"})
    monkeypatch.setattr(actions, "compose_gmail", compose)
    monkeypatch.setattr(actions, "browser_navigate", navigate)

    def _resp(calls):
        return SimpleNamespace(
            function_calls=[SimpleNamespace(name=n, args=a) for n, a in calls],
            candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
            text="",
        )

    responses = iter([
        _resp([("compose_gmail", {"to": "samplename@example.com", "subject": "Laptops", "body": "x"})]),
        _resp([("compose_gmail", {"to": "SampleName@example.com", "subject": "Laptops", "body": "x"})]),
        _resp([("finish_task", {"status": "completed", "summary": "done", "evidence": "seen"})]),
    ])
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=lambda **_k: next(responses))))
    )
    orch = TaskOrchestrator(config=config, safety=safety, actions=actions, genai_client_getter=lambda: fake_client)
    res = await orch.run("email the sheet")
    assert res["status"] == "ok"
    assert compose.await_count == 1


def test_orchestrator_keeps_low_temperature():
    import inspect as _inspect

    from sylvan.agent import executor

    assert '"temperature": 0.1' in _inspect.getsource(executor.TaskOrchestrator._generate_step)


@pytest.mark.asyncio
async def test_complex_task_receives_users_exact_words():
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    client = SylvanLiveClient(config=SylvanConfig(api_key="dummy"), safety=SafetyPolicy(), audio=AudioEngine(), actions=actions)
    client._last_user_request = "share that sheet with mehateem on whatsapp"
    seen: dict = {}

    async def _fake_run(goal, context="", interrupt_event=None, session_artifacts=None):
        seen["goal"], seen["context"] = goal, context
        return {"status": "ok", "summary": "ok", "steps": 1}

    client.orchestrator.run = _fake_run  # type: ignore[method-assign]
    res = await client._dispatch_tool("execute_complex_task", {"goal": "share the link with me on WhatsApp"})
    assert res["status"] == "ok"
    assert "mehateem" in seen["context"]


@pytest.mark.asyncio
async def test_write_in_notepad_keeps_html_extension(monkeypatch, tmp_path):
    monkeypatch.setattr("sylvan.windows.actions.Path.home", lambda: tmp_path)
    monkeypatch.setattr("sylvan.windows.actions.subprocess.Popen", lambda *a, **k: None)
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    res = await actions.write_in_notepad("<html></html>", "coffee_website.html")
    assert res["path"].endswith("coffee_website.html")
    res2 = await actions.write_in_notepad("hi", "notes")
    assert res2["path"].endswith("notes.txt")


# ---------- repeat clicks on an already-open target (WhatsApp "Ms Maheen" trace) ----------

def test_no_change_guard_matches_name_variants_and_position():
    from sylvan.agent.click_guard import NoChangeClickGuard

    g = NoChangeClickGuard()
    unchanged = {"status": "ok", "detail": "Clicked 'Ms Maheen' (OcrText) at (197, 180). Note: screen barely changed."}
    g.record("click_text", {"text_query": "Ms Maheen"}, unchanged, label="Ms Maheen")
    assert g.check("click_text", {"text_query": "Ms Maheen"}, label="Ms Maheen") is None  # one retry allowed
    g.record("click_text", {"text_query": "Ms Maheen"}, unchanged, label="Ms Maheen")
    assert g.check("click_text", {"text_query": "Ms Maheen"}, label="Ms Maheen") is not None
    assert g.check("click_visual", {"target": "Ms Maheen in locked chats list"}, label="Ms Maheen in locked chats list") is not None
    assert g.check("click_at", {"x": 230, "y": 190}, label="", xy=(230, 190)) is not None
    assert g.check("click_text", {"text_query": "Sarim"}, label="Sarim") is None
    g.reset()
    assert g.check("click_text", {"text_query": "Ms Maheen"}, label="Ms Maheen") is None


def test_no_change_guard_ignores_clicks_that_worked():
    from sylvan.agent.click_guard import NoChangeClickGuard

    g = NoChangeClickGuard()
    for _ in range(3):
        g.record("click_text", {"text_query": "Next"}, {"status": "ok", "detail": "Clicked 'Next' at (5, 5)."}, label="Next")
    assert g.check("click_text", {"text_query": "Next"}, label="Next") is None


@pytest.mark.asyncio
async def test_live_client_stops_repeat_clicks_on_open_chat(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    calls: list[str] = []

    async def _click_text(text_query: str, button: str = "left", clicks: int = 1):
        calls.append(text_query)
        return {"status": "ok", "detail": f"Clicked '{text_query}' (OcrText) at (197, 180). Note: screen barely changed."}

    async def _click_visual(target: str, button: str = "left", clicks: int = 1):
        calls.append(target)
        return {"status": "ok", "detail": f"Clicked '{target}' (visual) at (249, 191). Note: screen barely changed."}

    monkeypatch.setattr(actions, "click_text", _click_text)
    monkeypatch.setattr(actions, "click_visual", _click_visual)
    client = SylvanLiveClient(config=SylvanConfig(api_key="dummy"), safety=SafetyPolicy(), audio=AudioEngine(), actions=actions)

    r1 = await client._dispatch_tool("click_text", {"text_query": "Ms Maheen"})
    r2 = await client._dispatch_tool("click_text", {"text_query": "Ms Maheen", "clicks": 2})
    r3 = await client._dispatch_tool("click_visual", {"target": "Ms Maheen chat item"})
    r4 = await client._dispatch_tool("click_text", {"text_query": "Ms Maheen"})
    assert r1["status"] == "ok" and r2["status"] == "ok"
    assert r3.get("repeat_no_change") and r4.get("repeat_no_change")
    assert calls == ["Ms Maheen", "Ms Maheen"]


# ---------- trace 2: partial OCR matches, draft-only, no-change hint ----------

def test_ocr_fallback_rejects_partial_label_matches():
    from sylvan.windows.ocr import _best_match

    def it(n):
        return {"name": n, "type": "OcrText", "x": 1, "y": 500}

    assert _best_match([it("Chats"), it("Archived")], "locked chats") is None
    assert _best_match([it("message"), it("Search")], "type a message") is None
    assert _best_match([it("These chats stay archived when new messages are")], "search or start a new chat") is None
    assert _best_match([it("b'pe a message")], "type a message")["name"] == "b'pe a message"  # OCR typo still ok
    assert _best_match([it("Jalaali")], "jai_aali")["name"] == "Jalaali"


def test_draft_only_intent():
    from sylvan.agent.intent import DraftGuard, is_draft_only

    assert is_draft_only("Draft a message for my wife on WhatsApp asking how her day was.")
    assert is_draft_only("type it but don't send")
    assert not is_draft_only("Draft an email to Ali and send it")
    assert not is_draft_only("Send the draft to Ali")
    assert not is_draft_only("Message Sarim on WhatsApp saying hi")

    g = DraftGuard()
    # Search boxes keep Enter (it opens the chat), message boxes lose it.
    args, refusal = g.apply("type_into_text", {"text_query": "Search or start a new chat", "text": "mymimi", "press_enter": True}, True)
    assert args["press_enter"] is True and refusal is None
    assert g.apply("press_hotkey", {"keys": ["enter"]}, True)[1] is None
    args, refusal = g.apply("type_into_text", {"text_query": "Type a message", "text": "hi", "press_enter": True}, True)
    assert args["press_enter"] is False and refusal is None
    assert g.apply("press_hotkey", {"keys": ["enter"]}, True)[1] is not None
    # Not a draft request: untouched.
    args, _ = DraftGuard().apply("type_into_text", {"text_query": "Type a message", "text": "hi", "press_enter": True}, False)
    assert args["press_enter"] is True


@pytest.mark.asyncio
async def test_live_client_draft_request_never_presses_enter(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    seen: list[bool] = []

    async def _type_into_text(text_query: str, text: str, press_enter: bool = False, clear_first: bool = False):
        seen.append(press_enter)
        return {"status": "ok", "detail": "typed"}

    monkeypatch.setattr(actions, "type_into_text", _type_into_text)
    client = SylvanLiveClient(config=SylvanConfig(api_key="dummy"), safety=SafetyPolicy(), audio=AudioEngine(), actions=actions)
    client._last_user_request = "Draft a message for my wife on WhatsApp asking how her day was."
    await client._dispatch_tool("type_into_text", {"text_query": "Type a message", "text": "How was your day?", "press_enter": True})
    assert seen == [False]
    blocked = await client._dispatch_tool("press_hotkey", {"keys": ["enter"]})
    assert blocked["status"] == "error"


@pytest.mark.asyncio
async def test_agent_draft_mode_uses_exact_words_not_goal_paraphrase():
    from sylvan.agent import executor as ex
    import inspect

    src = inspect.getsource(ex.TaskOrchestrator._run_task)
    assert "USER'S EXACT WORDS" in src and "is_draft_only(exact_m.group(1))" in src


def test_visual_not_found_detail_is_explicit():
    from sylvan.windows.vision_grounding import parse_grounding_response

    res = parse_grounding_response('{"found": false, "label": "Ms Maheen profile thumbnail or row"}', 1920, 1080)
    assert res["status"] == "error" and res["detail"].startswith("Target not found on screen")



# ---------- trace 3: permission prompts, sheet reuse, WhatsApp desktop ----------

@pytest.mark.asyncio
async def test_one_send_prompt_per_app_per_request():
    """Replays the 00:34 Gmail send: Send click, Ctrl+Enter, dialog Send, Send again -> one prompt."""
    policy = SafetyPolicy()
    asked: list[str] = []

    def toast(summary, detail):
        asked.append(summary)
        return True

    chrome = {"_target_process": "chrome.exe", "_target_window": "Inbox - Gmail - Google Chrome"}
    for tool, args in [
        ("click_text", {"text_query": "Send", **chrome}),
        ("press_hotkey", {"keys": ["ctrl", "enter"], **chrome}),
        ("click_visual", {"target": "Send button in access dialog", **chrome}),
        ("click_text", {"text_query": "Send", **chrome}),
    ]:
        ok, _ = await policy.authorize(tool, args, toast_callback=toast)
        assert ok
    assert len(asked) == 1

    # A different app still asks; a new request asks again.
    await policy.authorize("click_text", {"text_query": "Send", "_target_process": "whatsapp.exe"}, toast_callback=toast)
    assert len(asked) == 2
    policy.reset_approvals()
    await policy.authorize("click_text", {"text_query": "Send", **chrome}, toast_callback=toast)
    assert len(asked) == 3


@pytest.mark.asyncio
async def test_block_and_destructive_clicks_are_never_remembered():
    policy = SafetyPolicy()
    asked: list[str] = []
    chrome = {"_target_process": "chrome.exe"}

    await policy.authorize("click_text", {"text_query": "Send", **chrome}, toast_callback=lambda s, d: asked.append(s) or False)
    await policy.authorize("click_text", {"text_query": "Send", **chrome}, toast_callback=lambda s, d: asked.append(s) or True)
    assert len(asked) == 2  # a Block is not remembered

    for _ in range(2):
        await policy.authorize("click_text", {"text_query": "Delete forever", **chrome}, toast_callback=lambda s, d: asked.append(s) or True)
        await policy.authorize("click_text", {"text_query": "Buy now", **chrome}, toast_callback=lambda s, d: asked.append(s) or True)
    assert len(asked) == 6  # delete/buy ask every time


@pytest.mark.asyncio
async def test_click_text_visual_fallback_asks_only_once(monkeypatch):
    asked: list[str] = []
    actions = WindowsActions(
        safety=SafetyPolicy(),
        config=SylvanConfig(api_key="dummy"),
        toast_callback=lambda s, d: asked.append(s) or True,
        genai_client=object(),
    )
    monkeypatch.setattr("sylvan.windows.actions.find_text_in_image", lambda *_a, **_k: None)
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: None)
    monkeypatch.setattr(actions.registry, "find_by_text", lambda *_a, **_k: None)

    async def _no_screen(include_screenshot: bool = False):
        return {"status": "ok"}

    async def _not_found(**_kw):
        return {"status": "error", "detail": "Target not found on screen."}

    monkeypatch.setattr(actions, "get_screen_and_ui", _no_screen)
    monkeypatch.setattr("sylvan.windows.actions.locate_visual_target", _not_found)
    monkeypatch.setattr("sylvan.windows.actions.get_primary_screen_rect", lambda: (0, 0, 1920, 1080))
    res = await actions.click_text("Send")
    assert res["status"] == "error"
    assert len(asked) == 1


def test_session_artifacts_are_generic_over_creating_tools():
    from sylvan.agent.session_memory import SessionArtifacts

    mem = SessionArtifacts()
    url = "https://docs.google.com/spreadsheets/d/abc/edit"
    mem.record("fill_spreadsheet", {"title": "Top Laptops Under 80000 Pakistan"}, {"status": "ok", "url": url})
    dup = mem.check("fill_spreadsheet", {"title": "Top laptops under 80000 - Pakistan", "open_new_sheet": True})
    assert dup and dup["url"] == url and dup["already_done"]
    assert mem.check("fill_spreadsheet", {"title": "Grocery list", "open_new_sheet": True}) is None
    # Same for an email draft: same recipient+subject is the same draft; a different one is allowed.
    mail = {"to": "a@b.com", "subject": "Prices", "body": "x"}
    mem.record("compose_gmail", mail, {"status": "ok", "url": "https://mail.google.com/x"})
    assert mem.check("compose_gmail", {**mail, "body": "different body"})["already_done"]
    assert mem.check("compose_gmail", {**mail, "subject": "Other"}) is None
    # Files written in place are remembered (listed) but rewriting them is never refused.
    mem.record("write_file", {"path": "C:/x/site.html", "content": "a"}, {"status": "ok"})
    assert mem.check("write_file", {"path": "C:/x/site.html", "content": "b"}) is None
    listed = mem.describe()
    assert url in listed and "site.html" in listed and "compose_gmail" in listed


def test_markdown_wrapped_args_are_unwrapped_for_every_tool():
    from sylvan.agent.intent import unwrap_markdown_args

    out = unwrap_markdown_args({"target": "[www.google.com](https://www.google.com)", "n": 1})
    assert out == {"target": "https://www.google.com", "n": 1}
    plain = {"url": "https://x.com", "text": "see [docs](https://d.com) here"}
    assert unwrap_markdown_args(plain) is plain  # only whole-value links are unwrapped


def test_follow_up_keeps_earlier_request_and_resets_approvals():
    client = SylvanLiveClient(config=SylvanConfig(api_key="dummy"), safety=SafetyPolicy(), audio=AudioEngine(),
                              actions=WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy")))
    client.safety._remembered_approvals.add("send|chrome.exe")
    client._note_user_request("Find 3 laptops ... email it to samplename@example.com")
    assert not client.safety._remembered_approvals
    client._note_user_request("For whatsapp always use the whatsapp on my computer")
    assert client._earlier_user_requests() == ["Find 3 laptops ... email it to samplename@example.com"]


# ---------- trace 4: sheet rename, guessed home path ----------

@pytest.mark.asyncio
async def test_fill_spreadsheet_renames_after_paste_and_reports_failure(monkeypatch):
    from unittest.mock import AsyncMock

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    order: list[str] = []
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "Google Sheets")
    monkeypatch.setattr("sylvan.windows.actions._press_key_reliable", lambda _k: None)
    monkeypatch.setattr("sylvan.windows.actions.pyautogui.hotkey", lambda *k: None)
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda txt: order.append(f"paste:{txt[:12]}"))
    monkeypatch.setattr("sylvan.windows.actions.time.sleep", lambda _s: None)
    monkeypatch.setattr(actions, "browser_navigate", AsyncMock(return_value={"status": "ok"}))
    monkeypatch.setattr(actions, "browser_get_url", AsyncMock(return_value={"status": "ok", "url": "https://docs.google.com/spreadsheets/d/1"}))

    titles = iter(["Untitled spreadsheet - Google Sheets - Google Chrome"] * 3 + ["iPhone 16 Prices - Google Sheets - Google Chrome"] * 50)
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: next(titles))
    res = await actions.fill_spreadsheet(headers=["Store"], rows=[["Priceoye"]], title="iPhone 16 Prices", open_new_sheet=True)
    assert res["renamed"] is True and "Renamed the sheet" in res["detail"]
    assert order[0].startswith("paste:Store")  # data first, rename after
    assert "paste:Rename" in order and "paste:iPhone 16 Pr" in order

    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Untitled spreadsheet - Google Sheets - Google Chrome")
    res = await actions.fill_spreadsheet(headers=["Store"], rows=[["Priceoye"]], title="iPhone 16 Prices", open_new_sheet=True)
    assert res["renamed"] is False and "could not confirm the rename" in res["detail"]


def test_guessed_home_path_maps_to_real_home():
    from pathlib import Path

    from sylvan.windows.actions import fix_guessed_home_path

    assert fix_guessed_home_path(r"C:\Users\NoSuchUserXyz\Desktop\coffee.html") == str(Path.home() / "Desktop" / "coffee.html")
    assert fix_guessed_home_path(r"C:\Users\Public\Desktop\a.html") == r"C:\Users\Public\Desktop\a.html"
    assert fix_guessed_home_path(r"D:\Coding\x.txt") == r"D:\Coding\x.txt"
