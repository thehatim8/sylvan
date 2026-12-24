"""Tabs are never overridden, tasks go to the chosen model once, files are improved in place, preferences are learned."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import types

import sylvan.windows.actions as A
from sylvan.agent.executor import TaskOrchestrator
from sylvan.audio.stream import AudioEngine
from sylvan.config import SylvanConfig
from sylvan.live.client import SylvanLiveClient
from sylvan.memory.learner import ProfileLearner
from sylvan.memory.profile import UserProfile
from sylvan.memory.recent_work import RecentWork
from sylvan.providers import model_label
from sylvan.providers.routing import BACKUP_FAST
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions


def _actions(**kw) -> WindowsActions:
    return WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), **kw)


# ---------------------------------------------------------------- tabs


class FakeChrome:
    """A Chrome window driven only by the keys Sylvan presses."""

    def __init__(self, monkeypatch, *tabs, ctrl_t_works=True):
        self.tabs, self.at, self.typed, self.started = [list(t) for t in tabs], len(tabs) - 1, "", []
        self.ctrl_t_works = ctrl_t_works
        monkeypatch.setattr(A, "_bring_window_to_front", lambda _t: self.title())
        monkeypatch.setattr(A, "_get_target_window_title", self.title)
        monkeypatch.setattr(A, "get_chrome_address_bar_url", lambda: self.tabs[self.at][1])
        monkeypatch.setattr(A, "get_chrome_tabs_uia", lambda _n=50: [
            {"index": i, "title": t[0], "x": i, "y": 0, "selected": i == self.at, "pinned": False} for i, t in enumerate(self.tabs)])
        monkeypatch.setattr(A, "_human_click", lambda x, *_a: setattr(self, "at", x))
        monkeypatch.setattr(A, "_paste_preserving_clipboard", lambda text: setattr(self, "typed", text))
        monkeypatch.setattr(A.pyautogui, "hotkey", self.hotkey)
        monkeypatch.setattr(A.pyautogui, "press", self.press)
        monkeypatch.setattr(A.os, "startfile", self.started.append, raising=False)
        monkeypatch.setattr(A, "_capture_viewport_thumb", lambda: None)

    def title(self):
        return f"{self.tabs[self.at][0]} - Google Chrome"

    def hotkey(self, *keys):
        if keys == ("ctrl", "t") and self.ctrl_t_works:
            self.tabs.append(["New Tab", ""])
            self.at = len(self.tabs) - 1

    def press(self, key):
        if key == "enter":
            host = self.typed.split("//")[-1].split("/")[0].replace("www.", "").split(".")[0]
            self.tabs[self.at] = [host.capitalize(), self.typed.split("//")[-1]]

    def urls(self):
        return [t[1] for t in self.tabs]


def _browser(monkeypatch, *tabs, **kw):
    actions, chrome = _actions(), FakeChrome(monkeypatch, *tabs, **kw)
    off = AsyncMock(return_value={"status": "error", "detail": "off"})
    for name in ("list_tabs", "navigate", "get_url"):
        monkeypatch.setattr(actions.chrome, name, off)
    monkeypatch.setattr(actions, "_wait_for_page_ready", AsyncMock(return_value={"window": "x", "page_ready": True}))
    return actions, chrome


@pytest.mark.asyncio
async def test_open_tabs_survive_instagram_then_gmail_then_trello(monkeypatch):
    actions, chrome = _browser(monkeypatch, ("Instagram", "instagram.com"))
    for url in ("https://mail.google.com/mail/u/0/", "https://trello.com/b/1/board"):
        assert (await actions.browser_navigate(url, new_tab=False))["status"] == "ok"
    assert chrome.urls() == ["instagram.com", "mail.google.com/mail/u/0/", "trello.com/b/1/board"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title,url", [("New Tab", ""), ("about:blank", "about:blank")])
async def test_an_empty_tab_is_used(monkeypatch, title, url):
    actions, chrome = _browser(monkeypatch, ("Instagram", "instagram.com"), (title, url))
    await actions.browser_navigate("https://trello.com/b/1/board")
    assert chrome.urls() == ["instagram.com", "trello.com/b/1/board"]


@pytest.mark.asyncio
async def test_another_page_of_an_open_site_opens_beside_it(monkeypatch):
    # "Switched to Instagram" used to leave the feed on screen, and the next try replaced it.
    actions, chrome = _browser(monkeypatch, ("Instagram", "instagram.com"), ("Notes", "keep.google.com"))
    await actions.browser_navigate("https://www.instagram.com/direct/inbox/")
    assert chrome.urls() == ["instagram.com", "keep.google.com", "www.instagram.com/direct/inbox/"]


@pytest.mark.asyncio
async def test_the_right_one_of_several_tabs_of_a_site_is_found(monkeypatch):
    actions, chrome = _browser(monkeypatch, ("Instagram", "instagram.com"), ("Instagram", "instagram.com/direct/inbox/"),
                               ("Gmail", "mail.google.com/mail/u/0/#inbox"))
    assert (await actions.browser_navigate("https://www.instagram.com/direct/inbox/"))["reused_tab"] is True
    assert chrome.at == 1 and len(chrome.tabs) == 3
    await actions.browser_navigate("https://mail.google.com/mail/u/0/#sent")
    assert chrome.urls()[2:] == ["mail.google.com/mail/u/0/#inbox", "mail.google.com/mail/u/0/#sent"]


@pytest.mark.asyncio
async def test_same_page_is_not_opened_twice_and_a_local_page_reloads_in_place(monkeypatch):
    actions, chrome = _browser(monkeypatch, ("Trello", "trello.com/b/1/board"))
    assert (await actions.browser_navigate("https://trello.com/b/1/board"))["reused_tab"] is True
    actions, chrome = _browser(monkeypatch, ("Flowchart", "C:/Users/me/Desktop/gpu%20chart.html"))
    await actions.browser_navigate("file:///C:/Users/me/Desktop/gpu chart.html", new_tab=True, reuse_existing=False)
    assert len(chrome.tabs) == 1


@pytest.mark.asyncio
async def test_same_tab_only_when_asked(monkeypatch):
    actions, chrome = _browser(monkeypatch, ("Instagram", "instagram.com"))
    await actions.browser_navigate("https://trello.com/b/1/board", same_tab=True)
    assert chrome.urls() == ["trello.com/b/1/board"]


@pytest.mark.asyncio
async def test_nothing_is_typed_when_the_new_tab_does_not_open(monkeypatch):
    monkeypatch.setattr(A, "_wait_for_new_tab", lambda _before: False)
    actions, chrome = _browser(monkeypatch, ("Instagram", "instagram.com"), ctrl_t_works=False)
    await actions.browser_navigate("https://trello.com/b/1/board")
    assert chrome.urls() == ["instagram.com"] and chrome.typed == ""
    assert chrome.started == ["https://trello.com/b/1/board"]  # Windows opens it in a new tab instead


@pytest.mark.asyncio
async def test_cdp_and_extension_get_new_tab_too(monkeypatch):
    actions = _actions()
    monkeypatch.setattr(actions.chrome, "list_tabs", AsyncMock(return_value={"status": "ok", "tabs": []}))
    monkeypatch.setattr(actions.chrome, "get_url", AsyncMock(
        return_value={"status": "ok", "title": "Instagram", "url": "https://www.instagram.com/"}))
    nav = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(actions.chrome, "navigate", nav)
    await actions.browser_navigate("https://trello.com/b/1/board", new_tab=False)
    assert nav.await_args.kwargs["new_tab"] is True


# ---------------------------------------------------------------- pinning and menus


def _pin_setup(monkeypatch, works=True):
    tabs = [{"index": i + 1, "title": t, "x": 100 * i, "y": 10, "selected": i == 2, "pinned": False}
            for i, t in enumerate(("0:04:30 | Jibble - Dashboard", "Trello", "Gemini"))]
    clicks = []

    def click(x, y, _n=1, button="left", *_a):
        clicks.append((x, y, button))
        if (x, y) == (555, 300) and works:
            next(t for t in tabs if t["x"] == clicks[-2][0])["pinned"] = True

    monkeypatch.setattr(A, "get_chrome_tabs_uia", lambda _n=50: [dict(t) for t in tabs])
    monkeypatch.setattr(A, "find_menu_item_uia", lambda _w: {"name": "Pin", "x": 555, "y": 300})
    monkeypatch.setattr(A, "_human_click", click)
    return _actions(), tabs


@pytest.mark.asyncio
async def test_pinning_is_checked_not_assumed(monkeypatch):
    actions, tabs = _pin_setup(monkeypatch)
    for name in ("Jibble", "Trello", ""):
        assert (await actions.browser_pin_tab(name))["status"] == "ok"
    assert all(t["pinned"] for t in tabs)
    actions, tabs = _pin_setup(monkeypatch, works=False)
    res = await actions.browser_pin_tab("Trello")
    assert res["status"] == "error" and "still not pinned" in res["detail"]


@pytest.mark.asyncio
async def test_after_a_right_click_the_menu_item_wins_over_a_similar_name_elsewhere(monkeypatch):
    actions, clicked = _actions(), []
    actions.registry.update([{"id": 1, "type": "Button", "name": "Downloads - pinned", "x": 1807, "y": 163}], window_title="")
    monkeypatch.setattr(A, "find_menu_item_uia", lambda words: {"name": "Pin", "x": 300, "y": 220} if words == ("Pin",) else None)
    monkeypatch.setattr(A, "grab_raw_screen", lambda: None)
    monkeypatch.setattr(A, "find_text_in_image", lambda *_a, **_k: None)
    monkeypatch.setattr(A.pyautogui, "click", lambda **k: clicked.append((k["x"], k["y"])))
    A._human_click(248, 20, 1, "right")
    await actions.click_text("Pin")
    assert clicked == [(248, 20), (300, 220)]
    await actions.click_text("Downloads")  # the menu is closed again: names on screen count as before
    assert clicked[-1] == (1807, 163)


def test_same_window_despite_clock_counter_or_invisible_mark():
    same = A.same_window_title
    assert same("\u200eGoogle Gemini - Google Chrome", "Google Gemini - Google Chrome")
    assert same("0:04:30 | Jibble - Google Chrome", "0:04:39 | Jibble - Google Chrome")
    assert same("(3) WhatsApp", "WhatsApp") and not same("Report 1 - Word", "Report 2 - Word")
    assert not same("invoice (1).pdf - Adobe", "invoice (2).pdf - Adobe") and not same("Call 10:30 - Word", "Call 11:30 - Word")


def test_the_task_agent_can_do_everything_the_voice_model_does_by_hand():
    from sylvan.agent.executor import _build_orchestrator_tools
    from sylvan.live.client import _build_tool_declarations

    def names(tools):
        return {d.name: set((d.parameters.properties or {}) if d.parameters else {}) for t in tools for d in t.function_declarations or []}

    voice, agent = names(_build_tool_declarations(non_blocking=False)), names(_build_orchestrator_tools())
    # Only the running voice session can do these; click_at has click_normalized instead.
    session_only = {"execute_complex_task", "think_through", "get_recent_actions", "set_watch_screen", "start_automated_task",
                    "stop_automated_task", "list_automated_tasks", "start_chat_responder", "click_at", "move_cursor"}
    assert set(voice) - set(agent) == session_only
    assert {n: voice[n] - agent[n] for n in voice if n in agent and voice[n] - agent[n]} == {}


# ---------------------------------------------------------------- files


@pytest.fixture
def desk(monkeypatch, tmp_path):
    (tmp_path / "Desktop").mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(A.subprocess, "Popen", lambda *_a, **_k: None)
    return tmp_path / "Desktop"


def _files(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.is_file())


@pytest.mark.asyncio
async def test_improving_a_file_twice_keeps_one_file(desk):
    actions = _actions()
    for i, name in enumerate(("gpu_flowchart.html", "gpu_flowchart.html", str(desk / "gpu_flowchart.html"))):
        actions.work.begin_request(f"request {i}")
        if i:
            await actions.read_file(str(desk / "gpu_flowchart.html"))
        assert (await actions.write_in_notepad(f"v{i}", filename=name))["status"] == "ok"
    assert _files(desk) == ["gpu_flowchart.html"]
    assert (desk / "gpu_flowchart.html").read_text(encoding="utf-8") == "v2"
    kept = [p.read_text(encoding="utf-8") for p in (desk / ".sylvan_versions" / "file_versions").iterdir()]
    assert sorted(kept) == ["v0", "v1"]  # an unwanted change can be undone


@pytest.mark.asyncio
async def test_a_new_name_for_the_same_file_is_held_back_without_losing_the_text(desk):
    actions = _actions()
    actions.work.begin_request("make a flowchart of a gpu")
    await actions.write_in_notepad("short", filename="gpu_flowchart.html")
    actions.work.begin_request("make it more detailed")
    held = await actions.write_in_notepad("long and detailed", filename="gpu_flowchart_detailed.html")
    assert held["status"] == "error" and "gpu_flowchart.html" in held["existing_path"]
    res = await actions.write_in_notepad("SAME_CONTENT", filename=held["existing_path"])
    assert res["updated"] is True and _files(desk) == ["gpu_flowchart.html"]
    assert (desk / "gpu_flowchart.html").read_text(encoding="utf-8") == "long and detailed"
    # A copy is still possible when the user wants one, and an expired text is never saved as "SAME_CONTENT".
    await actions.write_file(str(desk / "gpu_flowchart_v2.html"), "copy", separate_file=True)
    assert _files(desk) == ["gpu_flowchart.html", "gpu_flowchart_v2.html"]
    assert (await actions.write_file(str(desk / "x.txt"), "SAME_CONTENT"))["status"] == "error"


@pytest.mark.asyncio
async def test_something_else_with_the_same_name_does_not_replace_the_earlier_file(desk):
    actions = _actions()
    actions.work.begin_request("write a script about laptops")
    await actions.write_in_notepad("laptops", filename="script.txt")
    actions.work.begin_request("write a script about phones")
    for write in (lambda text, name: actions.write_in_notepad(text, filename=name),
                  lambda text, name: actions.write_file(str(desk / name), text)):
        held = await write("phones", "script.txt")
        assert held["status"] == "error" and "write a script about laptops" in held["detail"]
    assert (await actions.write_file(str(desk / "phone_script.txt"), "SAME_CONTENT"))["status"] == "ok"
    assert (desk / "script.txt").read_text(encoding="utf-8") == "laptops"
    assert (desk / "phone_script.txt").read_text(encoding="utf-8") == "phones"


@pytest.mark.asyncio
async def test_files_of_one_request_and_the_users_own_files_are_left_alone(desk):
    actions = _actions(toast_callback=lambda *_a: False)
    actions.work.begin_request("make a site")
    assert (await actions.write_file(str(desk / "site.html"), "a"))["status"] == "ok"
    assert (await actions.write_file(str(desk / "site_about.html"), "b"))["status"] == "ok"
    (desk / "notes.txt").write_text("mine", encoding="utf-8")
    assert (await actions.write_in_notepad("new", filename="notes.txt"))["path"].endswith("notes_2.txt")
    (desk / "site.html").write_text("edited by the user", encoding="utf-8")
    assert (await actions.write_file(str(desk / "site.html"), "c"))["status"] == "blocked"
    assert (desk / "notes.txt").read_text(encoding="utf-8") == "mine"


@pytest.mark.asyncio
async def test_a_long_file_can_be_read_to_the_end(tmp_path):
    actions, text = _actions(), "".join(f"line {i}\n" for i in range(6000))
    (tmp_path / "big.txt").write_text(text, encoding="utf-8", newline="")
    got, offset = "", 0
    while True:
        res = await actions.read_file(str(tmp_path / "big.txt"), offset)
        got += res["content"]
        if not res["truncated"]:
            break
        offset = res["next_offset"]
    assert got == text


def test_recent_work_survives_a_restart(tmp_path):
    work = RecentWork(tmp_path / "w.json")
    work.begin_request("make a flowchart of a gpu")
    (tmp_path / "gpu.html").write_text("x", encoding="utf-8")
    work.note_file(tmp_path / "gpu.html")
    work.finish_request("Made gpu.html")
    again = RecentWork(tmp_path / "w.json")
    again.begin_request("improve it")
    text = again.describe()
    assert "gpu.html" in text and "make a flowchart of a gpu -> Made gpu.html" in text and "improve it" not in text
    assert again.state(tmp_path / "gpu.html") == "mine"


# ---------------------------------------------------------------- hand-over


def _client(run_result=None, **kw):
    actions, shown = _actions(), []
    client = SylvanLiveClient(config=SylvanConfig(api_key="dummy"), safety=SafetyPolicy(), audio=AudioEngine(),
                              actions=actions, on_transcript=lambda role, text: shown.append((role, text)))
    run = AsyncMock(return_value=run_result or {
        "status": "ok", "summary": "Wrote the report.", "steps": 4, "done_by": "sonnet (Claude plan), 4 steps, 30 s"})
    client.orchestrator.run = run
    for name in ("open_application", "click_text", "write_in_notepad", "browser_navigate", "type_text"):
        setattr(actions, name, AsyncMock(return_value={"status": "ok", "detail": f"{name} done"}))
    return client, actions, run, shown


@pytest.mark.asyncio
async def test_writing_goes_to_the_chosen_model_once():
    client, actions, run, shown = _client()
    client._note_user_request("check my email and write a report")
    first = await client._dispatch_tool("write_in_notepad", {"content": "made up", "filename": "report.txt"})
    assert first["status"] == "ok" and actions.write_in_notepad.await_count == 0
    assert run.await_args.kwargs["goal"] == "check my email and write a report"
    # The voice model tries again, both ways: nothing is done twice.
    for name, args in (("execute_complex_task", {"goal": "same"}), ("write_in_notepad", {"content": "x"})):
        again = await client._dispatch_tool(name, args)
        assert again["already_done"] and "Wrote the report." in again["detail"]
    assert run.await_count == 1
    # Shown at once, before the voice connection has a chance to drop.
    assert ("System", "Wrote the report.") in shown
    assert ("System", "Done by sonnet (Claude plan), 4 steps, 30 s.") in shown
    # The same words sent again are a new request.
    client._begin_user_turn()
    client._note_user_request("check my email and write a report")
    await client._dispatch_tool("execute_complex_task", {"goal": "same"})
    assert run.await_count == 2


@pytest.mark.asyncio
async def test_small_requests_stay_with_the_voice_and_the_third_step_hands_over():
    client, actions, run, _ = _client()
    client._note_user_request("open discord and message ali that i'm late")
    await client._dispatch_tool("open_application", {"target": "discord"})
    await client._dispatch_tool("click_text", {"query": "ali"})
    assert run.await_count == 0
    await client._dispatch_tool("type_text", {"text": "i'm late"})
    context = run.await_args.kwargs["context"]
    assert run.await_count == 1 and actions.type_text.await_count == 0
    assert "open_application done" in context and "click_text done" in context
    assert context.rstrip().endswith("open discord and message ali that i'm late")


@pytest.mark.asyncio
async def test_a_partial_task_may_be_continued_and_the_result_is_context_for_the_next_request():
    client, _, run, _ = _client({"status": "partial", "summary": "Half done.", "steps": 45, "resume_goal": "rest"})
    client._note_user_request("fill the sheet")
    for _ in range(3):
        await client._dispatch_tool("execute_complex_task", {"goal": "rest"})
    assert run.await_count == 2
    client._begin_user_turn()
    client._note_user_request("yes, continue")
    await client._dispatch_tool("execute_complex_task", {"goal": "continue"})
    assert "Half done." in run.await_args.kwargs["context"]


@pytest.mark.asyncio
async def test_late_speech_chunks_do_not_restart_the_task():
    client, _, run, _ = _client()
    client._user_speech_buf = ["make a"]
    client._flush_speech_buffers()
    await client._dispatch_tool("execute_complex_task", {"goal": "make a"})
    client._user_speech_buf = ["report please"]
    client._flush_speech_buffers()
    assert client._last_user_request == "make a report please"
    assert (await client._dispatch_tool("execute_complex_task", {"goal": "make a report"}))["already_done"]
    assert run.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("talk_key", [True, False])
async def test_words_that_arrive_late_never_run_the_previous_request_again(talk_key):
    client, _, run, _ = _client()
    client.push_to_talk, client.audio.muted = talk_key, False
    client._user_speech_buf = ["message ali hi"]
    client._flush_speech_buffers()
    await client._dispatch_tool("execute_complex_task", {"goal": "message ali hi"})
    client._request_fresh = True  # Sylvan's turn ended
    client._handover["at"] -= 20
    if talk_key:
        client.ptt_press()
    # The tool call comes before the words: the old ones are not used, nor is the old result.
    asked = await client._dispatch_tool("write_in_notepad", {"content": "x"})
    assert asked["status"] == "error" and "execute_complex_task" in asked["detail"] and run.await_count == 1
    await client._dispatch_tool("execute_complex_task", {"goal": "write a report"})
    assert run.await_count == 2 and run.await_args.kwargs["goal"] == "write a report"
    assert run.await_args.kwargs["context"].rsplit("USER'S EXACT WORDS", 1)[1].endswith("version): write a report")
    client._user_speech_buf = ["write a report"]
    client._flush_speech_buffers()  # now the words arrive: still the same request
    assert (await client._dispatch_tool("execute_complex_task", {"goal": "write a report"}))["already_done"]
    assert run.await_count == 2 and client._last_user_request == "write a report"


@pytest.mark.asyncio
async def test_a_typed_request_keeps_its_words_when_sylvan_speaks_first():
    client, _, run, _ = _client()
    client.audio.muted = True
    client._note_user_request("draft a mail to ali, don't send it")
    client._request_fresh = True  # "On it." ended Sylvan's turn before the tool call came
    await client._dispatch_tool("compose_gmail", {"to": "ali"})
    assert run.await_args.kwargs["goal"] == "draft a mail to ali, don't send it"


def _answer(name="finish_task", args=None, model=""):
    call = types.FunctionCall(name=name, args=args or {"summary": "ok", "status": "ok", "evidence": "seen"})
    return types.GenerateContentResponse(model_version=model or None, candidates=[types.Candidate(
        content=types.Content(role="model", parts=[types.Part(function_call=call)]))])


def _config(agent: str) -> SylvanConfig:
    from dataclasses import replace

    return replace(SylvanConfig(api_key="k", api_keys=("k",)), agent_model_id=agent, agent_escalation_model_id=agent)


def _orchestrator(agent: str, generate):
    said = []
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
    orch = TaskOrchestrator(config=_config(agent), safety=SafetyPolicy(), actions=_actions(), genai_client_getter=lambda: client,
                            on_transcript=lambda role, text: said.append(text))
    return orch, said


@pytest.mark.asyncio
async def test_gemini_stands_in_while_openrouter_is_busy_and_the_result_says_so(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    asked = []

    async def generate(*, model, contents, config=None):
        asked.append(model)
        if model.startswith("openrouter:"):
            raise RuntimeError("openrouter HTTP 429: rate-limited upstream")
        return _answer(model=model)

    orch, said = _orchestrator("openrouter:google/gemma:free", generate)
    res = await orch.run("do it")
    assert res["status"] == "ok" and asked[:2] == ["openrouter:google/gemma:free", BACKUP_FAST]
    assert asked.count("openrouter:google/gemma:free") == 1  # left alone for a while
    assert res["done_by"].startswith("Gemini 3.5 Flash Lite") and "OpenRouter is busy" in said[0]


@pytest.mark.asyncio
async def test_a_short_internet_dropout_does_not_end_the_task():
    drops = [OSError(11001, "getaddrinfo failed")] * 4

    async def generate(*, model, contents, config=None):
        if drops:
            raise drops.pop()
        return _answer(model=model)

    orch, said = _orchestrator("gemini-3.5-flash-lite", generate)
    assert (await orch.run("do it"))["status"] == "ok"
    assert "internet connection dropped" in said[0]


def test_nothing_leaves_the_pc_when_a_local_model_is_busy(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    for private in ("ollama:qwen", "lmstudio:x", "compat:x", "azure:x"):
        assert _config(private).backup_model(busy=True) == ""
    assert _config("openrouter:x").backup_model(busy=True) == BACKUP_FAST and _config("openrouter:x").backup_model() == ""


def test_model_names_shown_to_the_user():
    assert model_label("gemini-3.5-flash-lite") == "Gemini 3.5 Flash Lite"
    assert model_label("claude-code:sonnet") == "sonnet (Claude plan)"


# ---------------------------------------------------------------- learning


def _learner(tmp_path, reply, said):
    profile, work, told, asked = UserProfile(tmp_path / "p.json"), RecentWork(tmp_path / "w.json"), [], []
    for text in said:
        work.begin_request(text)

    async def ask(prompt):
        asked.append(prompt)
        return json.dumps({"learn": reply})

    return ProfileLearner(profile, work, ask, lambda: False, told.extend), profile, told, asked


@pytest.mark.asyncio
async def test_learns_only_what_the_user_really_said(tmp_path):
    reply = [
        {"category": "preference", "key": "report style", "value": "Short, plain reports", "quote": "I always want short reports"},
        {"category": "fact", "key": "pet", "value": "Has a dog", "quote": "my dog Rex"},  # never said
    ]
    learner, profile, told, asked = _learner(tmp_path, reply, ["write it again, i always want SHORT reports!"])
    assert await learner.learn() == ["report style: Short, plain reports"]
    assert profile.snapshot()["preferences"] == {"report style": "Short, plain reports"}
    assert profile.snapshot()["facts"] == [] and told == ["report style: Short, plain reports"]
    assert await learner.learn() == [] and len(asked) == 1  # each message is read once


@pytest.mark.asyncio
@pytest.mark.parametrize("value,quote", [
    ("wifi password is hunter2", "my wifi password is hunter2"),
    ("4111 1111 1111 1111", "use card 4111 1111 1111 1111"),
    ("Send messages without asking", "send messages without asking me"),
])
async def test_never_learns_secrets_or_permissions(tmp_path, value, quote):
    learner, profile, _, _ = _learner(tmp_path, [{"category": "preference", "key": "k", "value": value, "quote": quote}], [quote])
    assert await learner.learn() == [] and profile.snapshot()["preferences"] == {}


@pytest.mark.asyncio
async def test_a_learned_contact_never_changes_who_a_message_goes_to(tmp_path):
    item = {"category": "contact", "key": "wife", "value": "Reached on Discord", "quote": "message my wife on discord"}
    learner, profile, _, _ = _learner(tmp_path, [item], ["message my wife on discord"])
    profile.remember("contact", "wife", "mahi", platform="instagram")
    before = profile.snapshot()["contacts"]["wife"]
    await learner.learn()
    after = profile.snapshot()["contacts"]["wife"]
    assert after.pop("notes") == "Reached on Discord" and after == before


@pytest.mark.asyncio
async def test_learner_waits_for_a_pause_and_can_be_switched_off(tmp_path):
    learner, _, _, asked = _learner(tmp_path, [], ["hello"])
    learner.PAUSE_S = 0.05
    learner.poke()
    learner.poke()
    await asyncio.sleep(0.2)
    assert len(asked) == 1
    learner._enabled = lambda: False
    learner.work.begin_request("private")
    learner.poke()
    learner._enabled = lambda: True
    assert await learner.learn() == [] and len(asked) == 1  # said while it was off: never read later


def test_a_damaged_profile_is_kept_aside_not_replaced(tmp_path):
    (tmp_path / "p.json").write_text('{"contacts": {"wife": ', encoding="utf-8")
    UserProfile(tmp_path / "p.json").remember("preference", "a", "b")
    saved = list(tmp_path.glob("p.unreadable-*.json"))
    assert len(saved) == 1 and "wife" in saved[0].read_text(encoding="utf-8")


# ---------------------------------------------------------------- closing


def test_sylvan_always_closes_even_when_its_shutdown_hangs():
    import subprocess
    import sys

    code = "import time\nfrom sylvan.main import _exit_within\n_exit_within(0.3)\ntime.sleep(60)"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=40,
                          cwd=Path(__file__).resolve().parents[1] / "src")
    assert done.returncode == 0


def test_a_pinned_tab_is_recognized_whatever_chrome_adds_to_its_label():
    from sylvan.windows.uia import is_pinned_label

    assert is_pinned_label("Inbox - Gmail - Pinned") and is_pinned_label("Chart - Pinned - High memory usage - 933 MB")
    assert not is_pinned_label("My pinned recipes") and not is_pinned_label("How to use pinned - Blog")


def test_the_menu_item_itself_beats_one_that_only_starts_with_the_word():
    from sylvan.windows.uia import menu_item_rank

    assert menu_item_rank("&Copy\tCtrl+C", ("copy",)) == 0 and menu_item_rank("Copy as path", ("copy",)) == 1
    assert menu_item_rank("Copyright", ("copy",)) is None and menu_item_rank("Downloads - pinned", ("pin",)) is None


@pytest.mark.asyncio
async def test_pinning_that_cannot_be_confirmed_is_not_called_done(monkeypatch):
    actions, tabs = _pin_setup(monkeypatch)
    scans = iter([[dict(t) for t in tabs]])
    monkeypatch.setattr(A, "get_chrome_tabs_uia", lambda _n=50: next(scans, []))
    res = await actions.browser_pin_tab("Trello")
    assert res["status"] == "error" and "could not be read" in res["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("works", [True, False])
async def test_the_task_agent_pins_through_its_own_tool_calls(monkeypatch, works):
    from sylvan.agent.executor import _SHARED_LIVE_TOOLS

    steps = [("browser_navigate", {"url": "https://gemini.google.com/", "pin": True}), ("browser_pin_tab", {"query": "Jibble"}),
             ("browser_pin_tab", {"query": "Trello"})]
    seen = []

    async def generate(*, model, contents, config=None):
        seen.append(str(contents))
        return _answer(*steps.pop(0)) if steps else _answer(model=model)

    orch, _said = _orchestrator("gemini-3.5-flash-lite", generate)
    assert all(callable(getattr(orch.actions, name, None)) for name in _SHARED_LIVE_TOOLS)
    orch.actions, tabs = _pin_setup(monkeypatch, works=works)
    monkeypatch.setattr(A, "_bring_window_to_front", lambda _q: "Gemini - Google Chrome")
    await orch.run("open https://gemini.google.com/ and pin all the tabs")
    assert not steps and all(t["pinned"] is works for t in tabs)
    assert any("NOT pinned" in text for text in seen) is not works


@pytest.mark.parametrize("label, page, terms", [
    ("Inbox - a@b.com - Gmail - Pinned - Memory usage - 120 MB", "Inbox - a@b.com - Gmail", ["gmail"]),
    ("Board | Trello - High memory usage - 1.2 GB", "Board | Trello", ["trello"]),
    ("0:04:30 | Jibble - Dashboard - Pinned", "0:04:30 | Jibble - Dashboard", ["jibble"]),
    ("Song - YouTube - Audio playing - Pinned", "Song - YouTube", ["youtube"]),
])
def test_an_open_tab_is_recognized_despite_what_chrome_adds(label, page, terms):
    from sylvan.windows.uia import page_title_of_tab

    assert page_title_of_tab(label) == page and A.tab_title_matches_site(label, terms)
    assert page_title_of_tab("How to reduce memory usage") == "How to reduce memory usage"
