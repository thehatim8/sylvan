"""Offline tests for WindowsActions Tier 2 Allow/Block gating on file/folder deletion."""

import pytest

from sylvan.config import SylvanConfig
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions


@pytest.mark.asyncio
async def test_delete_file_and_folder_respects_allow_block(tmp_path):
    target_file = tmp_path / "sample.txt"
    target_file.write_text("hello", encoding="utf-8")

    target_dir = tmp_path / "old_folder"
    target_dir.mkdir()
    (target_dir / "nested.txt").write_text("nested", encoding="utf-8")

    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy")

    # 1. User clicks Block -> file must remain
    actions_block = WindowsActions(safety=safety, config=config, toast_callback=lambda s, d: False)
    res_block = await actions_block.delete_path(str(target_file))
    assert res_block["status"] == "blocked"
    assert target_file.exists()

    # 2. User clicks Allow -> file and folder are deleted
    actions_allow = WindowsActions(safety=safety, config=config, toast_callback=lambda s, d: True)
    res_file = await actions_allow.delete_path(str(target_file))
    assert res_file["status"] == "ok"
    assert not target_file.exists()

    res_dir = await actions_allow.delete_path(str(target_dir))
    assert res_dir["status"] == "ok"
    assert not target_dir.exists()


@pytest.mark.asyncio
async def test_click_element_and_wait_seconds(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update([{"id": 5, "type": "Button", "name": "Add New Tab", "x": 400, "y": 30}])

    clicked = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)
    res_ok = await actions.click_element(5)
    assert res_ok["status"] == "ok"
    assert clicked == [{"x": 400, "y": 30, "clicks": 1, "button": "left"}]

    res_missing = await actions.click_element(99)
    assert res_missing["status"] == "error"

    res_wait = await actions.wait_seconds(0.1)
    assert res_wait["status"] == "ok"


@pytest.mark.asyncio
async def test_file_create_read_overwrite_and_move(tmp_path):
    note = tmp_path / "note.txt"
    moved = tmp_path / "renamed.txt"
    config = SylvanConfig(api_key="dummy")

    # New file creation is Tier 1 (auto-allowed even with deny toast)
    actions_deny = WindowsActions(safety=SafetyPolicy(), config=config, toast_callback=lambda s, d: False)
    res_create = await actions_deny.write_file(str(note), "hello sylvan")
    assert res_create["status"] == "ok"
    assert (await actions_deny.read_file(str(note)))["content"] == "hello sylvan"

    # Its own unchanged file is updated without asking...
    assert (await actions_deny.write_file(str(note), "hello again"))["status"] == "ok"
    note.write_text("the user's edit", encoding="utf-8")

    # ...but overwriting anything the user wrote or changed is Tier 2 -> blocked when toast denies
    res_overwrite_blocked = await actions_deny.write_file(str(note), "changed")
    assert res_overwrite_blocked["status"] == "blocked"
    assert note.read_text(encoding="utf-8") == "the user's edit"

    # Moving is Tier 2 -> allowed when toast approves
    actions_allow = WindowsActions(safety=SafetyPolicy(), config=config, toast_callback=lambda s, d: True)
    res_move = await actions_allow.move_or_rename_path(str(note), str(moved))
    assert res_move["status"] == "ok"
    assert moved.exists() and not note.exists()


@pytest.mark.asyncio
async def test_click_normalized_formats_fractions_and_thousands(monkeypatch):
    clicked = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    res_frac = await actions.click_normalized(0.39, 0.65)
    assert res_frac["status"] == "ok"
    assert "(0.39, 0.65)" in res_frac["detail"]

    res_1000 = await actions.click_normalized(500, 250)
    assert res_1000["status"] == "ok"
    assert "(500, 250)" in res_1000["detail"]
    assert len(clicked) == 2


@pytest.mark.asyncio
async def test_browser_cdp_fallbacks_when_cdp_inactive(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update([{"id": 7, "type": "Button", "name": "Send", "x": 600, "y": 700}], window_title="ChatGPT - Google Chrome")
    # "Send" is a Tier 2 click now; approve it so this test exercises the CDP fallback path.
    actions = WindowsActions(
        safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg, toast_callback=lambda s, d: True
    )

    cdp_err = {"status": "error", "detail": "Chrome CDP is not active on port 9222."}

    async def _fake_err(*args, **kwargs):
        return cdp_err

    monkeypatch.setattr(actions.chrome, "scroll", _fake_err)
    monkeypatch.setattr(actions.chrome, "click_dom", _fake_err)
    monkeypatch.setattr(actions.chrome, "get_dom_elements", _fake_err)

    scrolled = []
    clicked = []
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "ChatGPT - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "ChatGPT - Google Chrome")
    monkeypatch.setattr("pyautogui.scroll", lambda delta: scrolled.append(delta))
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))

    async def _fake_screen(include_screenshot: bool = False):
        controls = [{"id": 7, "type": "Button", "name": "Send", "x": 600, "y": 700}]
        reg.update(controls, window_title="ChatGPT - Google Chrome")
        return {"status": "ok", "window": "ChatGPT - Google Chrome", "controls": controls}

    monkeypatch.setattr(actions, "get_screen_and_ui", _fake_screen)

    res_scroll = await actions.browser_scroll("down")
    assert res_scroll["status"] == "ok"
    assert scrolled == [-600]

    res_dom = await actions.browser_get_dom_elements()
    assert res_dom["status"] == "ok"
    assert res_dom["cdp_active"] is False

    res_click = await actions.browser_click(7)
    assert res_click["status"] == "ok"
    assert clicked == [{"x": 600, "y": 700, "clicks": 1, "button": "left"}]


@pytest.mark.asyncio
async def test_live_client_deduplicates_rapid_identical_tool_calls(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    calls = []

    async def _fake_type_text(text: str, press_enter: bool = False, clear_first: bool = False):
        calls.append(text)
        return {"status": "ok", "detail": f"Entered {len(text)} characters."}

    monkeypatch.setattr(actions, "type_text", _fake_type_text)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    r1 = await client._dispatch_tool("type_text", {"text": "https://chatgpt.com", "press_enter": True})
    r2 = await client._dispatch_tool("type_text", {"text": "https://chatgpt.com", "press_enter": True})
    r3 = await client._dispatch_tool("type_text", {"text": "different text", "press_enter": True})

    assert r1["status"] == "ok"
    assert r2["status"] == "ok" and r2.get("already_done") is True
    assert r3["status"] == "ok"
    assert calls == ["https://chatgpt.com", "different text"]


@pytest.mark.asyncio
async def test_type_into_text_falls_back_from_reply_alias_to_message_box(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update(
        [{"id": 12, "type": "Edit", "name": "Type a message", "x": 700, "y": 960}],
        window_title="WhatsApp",
    )
    asked = []
    actions = WindowsActions(
        safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg,
        toast_callback=lambda summary, detail: asked.append(summary) or True,
    )

    monkeypatch.setattr("sylvan.windows.actions.get_active_window_title", lambda: "WhatsApp")
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: None)
    monkeypatch.setattr("sylvan.windows.actions.find_text_in_image", lambda _img, _q, *_a: None)

    async def _fake_screen(include_screenshot: bool = False):
        return {"status": "ok", "window": "WhatsApp", "controls": []}

    monkeypatch.setattr(actions, "get_screen_and_ui", _fake_screen)
    clicked = []
    typed = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    monkeypatch.setattr("pyautogui.write", lambda text, interval=0: typed.append(text))
    monkeypatch.setattr("pyautogui.press", lambda key: typed.append(f"<{key}>"))

    res = await actions.type_into_text("Type a reply", "hello again", press_enter=True)
    assert asked == ["Send Message"]
    assert res["status"] == "ok"
    assert clicked == [{"x": 700, "y": 960}]
    assert typed == ["hello again", "<enter>"]


@pytest.mark.asyncio
async def test_read_screen_text_respects_privacy_and_falls_back_to_ocr(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    # 1. Privacy-blocked window must be redacted
    monkeypatch.setattr("sylvan.windows.actions.get_active_window_title", lambda: "1Password Vault")
    res_priv = await actions.read_screen_text()
    assert res_priv["status"] == "ok"
    assert res_priv["redacted"] is True
    assert res_priv["text"] == ""

    # 2. Normal desktop app falls back to OCR
    monkeypatch.setattr("sylvan.windows.actions.get_active_window_title", lambda: "WhatsApp")
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: object())
    monkeypatch.setattr("sylvan.windows.actions.extract_screen_text", lambda _img, _lim: "Step 1: Marinate chicken")
    res_ocr = await actions.read_screen_text()
    assert res_ocr["status"] == "ok"
    assert res_ocr["source"] == "ocr"
    assert "Marinate chicken" in res_ocr["text"]


@pytest.mark.asyncio
async def test_type_text_preserves_user_clipboard(monkeypatch):
    clip_state = {"val": "user-important-clipboard"}
    monkeypatch.setattr("sylvan.windows.actions.get_active_window_title", lambda: "Notepad")
    monkeypatch.setattr("pyperclip.paste", lambda: clip_state["val"])
    monkeypatch.setattr("pyperclip.copy", lambda s: clip_state.__setitem__("val", s))
    monkeypatch.setattr("pyautogui.hotkey", lambda *keys: None)

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    long_msg = "This is a long message over twenty characters that uses clipboard paste."
    res = await actions.type_text(long_msg)
    assert res["status"] == "ok"
    assert clip_state["val"] == "user-important-clipboard"


def test_thinking_level_and_non_blocking_tools():
    from google.genai import types
    from sylvan.live.client import _build_tool_declarations

    cfg = SylvanConfig(api_key="dummy")
    assert cfg.thinking_level == "DYNAMIC"
    tools_sync = _build_tool_declarations(non_blocking=False)
    assert all(d.behavior is None for d in tools_sync[0].function_declarations)
    tools_nb = _build_tool_declarations(non_blocking=True)
    assert all(d.behavior == types.Behavior.NON_BLOCKING for d in tools_nb[0].function_declarations)


@pytest.mark.asyncio
async def test_media_control_set_and_get_volume(monkeypatch):
    state = {"vol": 30, "muted": False}
    monkeypatch.setattr("sylvan.windows.actions._set_master_volume_percent", lambda lvl: state.__setitem__("vol", lvl) or lvl)
    monkeypatch.setattr("sylvan.windows.actions._get_master_volume_percent", lambda: (state["vol"], state["muted"]))

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    res_set = await actions.media_control("set_volume", level=70)
    assert res_set["status"] == "ok"
    assert res_set["volume"] == 70

    res_get = await actions.media_control("get_volume")
    assert res_get["status"] == "ok"
    assert res_get["volume"] == 70


@pytest.mark.asyncio
async def test_live_client_suppresses_second_duplicate_confirmation_speech():
    from types import SimpleNamespace
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    played = []
    transcripts = []
    audio = AudioEngine()
    audio.enqueue_playback = lambda data: played.append(data)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=audio,
        actions=WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy")),
        on_transcript=lambda role, text: transcripts.append((role, text)),
    )

    events = [
        # First confirmation turn (must play)
        SimpleNamespace(data=b"audio1", server_content=None, tool_call=None),
        SimpleNamespace(
            data=None,
            server_content=SimpleNamespace(
                interrupted=False,
                interaction_status=None,
                input_transcription=None,
                output_transcription=SimpleNamespace(text="I've created the new folder."),
                turn_complete=True,
            ),
            tool_call=None,
        ),
        # Unsolicited duplicate second confirmation turn (must be suppressed)
        SimpleNamespace(data=b"audio2", server_content=None, tool_call=None),
        SimpleNamespace(
            data=None,
            server_content=SimpleNamespace(
                interrupted=False,
                interaction_status=None,
                input_transcription=None,
                output_transcription=SimpleNamespace(text="Everything is all set."),
                turn_complete=True,
            ),
            tool_call=None,
        ),
    ]

    class _FakeSession:
        def __init__(self):
            self._done = False

        async def receive(self):
            if self._done:
                return
            self._done = True
            for ev in events:
                yield ev

    await client._receive_loop(_FakeSession())
    assert played == [b"audio1"]
    assert transcripts == [("Sylvan", "I've created the new folder.")]


@pytest.mark.fakes_windows_api
def test_bring_window_to_front_does_not_restore_non_minimized_window(monkeypatch):
    import ctypes
    from sylvan.windows.actions import _bring_window_to_front

    calls = []

    class _FakeUser32:
        def EnumWindows(self, cb, _lparam):
            cb(12345, 0)

        def IsWindowVisible(self, _hwnd):
            return True

        def GetWindowTextLengthW(self, _hwnd):
            return 13

        def GetWindowTextW(self, _hwnd, buf, _n):
            buf.value = "Google Chrome"
            return 13

        def IsIconic(self, _hwnd):
            return False

        def ShowWindow(self, hwnd, cmd):
            calls.append(("ShowWindow", hwnd, cmd))

        def GetForegroundWindow(self):
            return 99999

        def GetWindowThreadProcessId(self, _hwnd, _pid):
            return 2222

        def AttachThreadInput(self, _cur, _fg, _attach):
            return True

        def BringWindowToTop(self, hwnd):
            calls.append(("BringWindowToTop", hwnd))

        def keybd_event(self, *_args):
            pass

        def SetForegroundWindow(self, hwnd):
            calls.append(("SetForegroundWindow", hwnd))

    monkeypatch.setattr(ctypes.windll, "user32", _FakeUser32())
    matched = _bring_window_to_front("Google Chrome")
    assert matched == "Google Chrome"
    assert ("SetForegroundWindow", 12345) in calls
    assert not any(c[0] == "ShowWindow" for c in calls)


@pytest.mark.asyncio
async def test_browser_list_and_switch_tab_uia_fallback(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    cdp_err = {"status": "error", "detail": "Chrome CDP is not active on port 9222."}

    async def _fake_list():
        return cdp_err

    async def _fake_switch(_q):
        return cdp_err

    monkeypatch.setattr(actions.chrome, "list_tabs", _fake_list)
    monkeypatch.setattr(actions.chrome, "switch_tab", _fake_switch)
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions.get_chrome_tabs_uia", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        "sylvan.windows.actions.get_active_window_summary",
        lambda *_a, **_kw: {
            "status": "ok",
            "window": "Google Chrome",
            "controls": [
                {"id": 1, "type": "TabItem", "name": "ChatGPT", "x": 150, "y": 20},
                {"id": 2, "type": "TabItem", "name": "(4) Instagram", "x": 320, "y": 20},
            ],
        },
    )
    clicked = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))

    res_list = await actions.browser_list_tabs()
    assert res_list["status"] == "ok"
    assert [t["title"] for t in res_list["tabs"]] == ["ChatGPT", "(4) Instagram"]

    res_switch_name = await actions.browser_switch_tab("instagram")
    assert res_switch_name["status"] == "ok"
    assert clicked[-1] == {"x": 320, "y": 20}

    res_switch_idx = await actions.browser_switch_tab("1")
    assert res_switch_idx["status"] == "ok"
    assert clicked[-1] == {"x": 150, "y": 20}


@pytest.mark.asyncio
async def test_set_watch_screen_default_on_and_toggle():
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    synced = []
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy")),
        on_watch_changed=lambda val: synced.append(val),
    )
    assert client.watch_screen is True

    res_off = await client._dispatch_tool("set_watch_screen", {"enabled": False})
    assert res_off["status"] == "ok" and client.watch_screen is False

    res_on = await client._dispatch_tool("set_watch_screen", {"enabled": True})
    assert res_on["status"] == "ok" and client.watch_screen is True
    assert synced == [False, True]


def test_available_voices_and_client_voice_default():
    from sylvan.audio.stream import AudioEngine
    from sylvan.config import AVAILABLE_VOICES
    from sylvan.live.client import SylvanLiveClient

    names = [v[0] for v in AVAILABLE_VOICES]
    assert len(names) >= 8
    assert "Puck" in names and "Aoede" in names and "Zephyr" in names

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy", voice_name="Aoede"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy")),
    )
    assert client.voice_name == "Aoede"


def test_audio_engine_recovers_from_portaudio_mme_error(monkeypatch):
    import asyncio
    import sounddevice as sd
    from sylvan.audio.stream import AudioEngine

    attempts = {"in": 0, "reinit": 0}

    class _FakeStream:
        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    def _fake_input_stream(**_kw):
        attempts["in"] += 1
        if attempts["in"] == 1:
            raise sd.PortAudioError("Error opening InputStream: MME error 1")
        return _FakeStream()

    monkeypatch.setattr("sounddevice.InputStream", _fake_input_stream)
    monkeypatch.setattr("sounddevice.OutputStream", lambda **_kw: _FakeStream())
    monkeypatch.setattr("sounddevice._terminate", lambda: None)
    monkeypatch.setattr("sounddevice._initialize", lambda: attempts.__setitem__("reinit", attempts["reinit"] + 1))

    engine = AudioEngine()
    loop = asyncio.new_event_loop()
    try:
        engine.start(loop)
        assert attempts["in"] == 2
        assert attempts["reinit"] == 1
        assert engine.mic_error is None
        engine.stop()
    finally:
        loop.close()


def test_audio_engine_speaker_mute_drops_and_clears_playback():
    from sylvan.audio.stream import AudioEngine

    engine = AudioEngine()
    engine.enqueue_playback(b"\x01\x02" * 50)
    assert len(engine._out_buffer) == 1

    engine.set_speaker_muted(True)
    assert engine.speaker_muted is True
    assert len(engine._out_buffer) == 0

    engine.enqueue_playback(b"\x03\x04" * 50)
    assert len(engine._out_buffer) == 0

    engine.set_speaker_muted(False)
    engine.enqueue_playback(b"\x05\x06" * 50)
    assert len(engine._out_buffer) == 1


@pytest.mark.asyncio
async def test_silent_mode_suppresses_both_audio_and_sylvan_text():
    from types import SimpleNamespace
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    played = []
    transcripts = []
    statuses = []
    audio = AudioEngine()
    audio.set_speaker_muted(True)
    audio.enqueue_playback = lambda data: played.append(data)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=audio,
        actions=WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy")),
        on_status=lambda s: statuses.append(s),
        on_transcript=lambda role, text: transcripts.append((role, text)),
    )

    events = [
        SimpleNamespace(data=b"audio1", server_content=None, tool_call=None),
        SimpleNamespace(
            data=None,
            server_content=SimpleNamespace(
                interrupted=False,
                interaction_status=None,
                input_transcription=None,
                output_transcription=SimpleNamespace(text="Done."),
                turn_complete=True,
            ),
            tool_call=None,
        ),
    ]

    class _FakeSession:
        def __init__(self):
            self._done = False

        async def receive(self):
            if self._done:
                return
            self._done = True
            for ev in events:
                yield ev

    await client._receive_loop(_FakeSession())
    assert played == []
    assert transcripts == []
    assert "Speaking" not in statuses


@pytest.mark.asyncio
async def test_diagnose_windows_issue_memory_is_tier0_and_runs_without_toast(monkeypatch):
    from types import SimpleNamespace

    captured_cmds = []
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **_kw: (
            captured_cmds.append(cmd[-1]),
            SimpleNamespace(returncode=0, stdout="Used: 10.5 GB / 32.0 GB (32.8%) | Free: 21.5 GB", stderr=""),
        )[1],
    )

    # Even with a deny-all toast callback, memory diagnostics must succeed as Tier 0
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), toast_callback=lambda s, d: False)
    res = await actions.diagnose_windows_issue("ram")
    assert res["status"] == "ok"
    assert "32.8%" in res["report"]
    assert captured_cmds and "Win32_OperatingSystem" in captured_cmds[0]


@pytest.mark.asyncio
async def test_uipi_elevated_window_blocks_click_and_loop_breaker_stops_repeats(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    # 1. Elevated window (e.g. Task Manager) returns clear error instead of silent no-op
    monkeypatch.setattr(
        "sylvan.windows.actions._uipi_block_reason",
        lambda _x=None, _y=None: "Cannot click or type in 'Task Manager' because it is running as Administrator.",
    )
    res_uipi = await actions.click_at(585, 395)
    assert res_uipi["status"] == "error"
    assert res_uipi.get("elevated_window") is True

    # 2. Loop breaker stops repeated clicks in the same 50px region after 3 attempts
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x=None, _y=None: None)
    monkeypatch.setattr("pyautogui.click", lambda **_kw: None)

    async def _fake_screen(include_screenshot: bool = False):
        return {"status": "ok", "window": "Settings", "controls": []}

    monkeypatch.setattr(actions, "get_screen_and_ui", _fake_screen)
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    r1 = await client._dispatch_tool("click_at", {"x": 585, "y": 395})
    await client._dispatch_tool("get_screen_and_ui", {"include_screenshot": False})
    r2 = await client._dispatch_tool("click_at", {"x": 580, "y": 395})
    await client._dispatch_tool("get_screen_and_ui", {"include_screenshot": False})
    r3 = await client._dispatch_tool("click_at", {"x": 576, "y": 395})
    await client._dispatch_tool("get_screen_and_ui", {"include_screenshot": False})
    r4 = await client._dispatch_tool("click_at", {"x": 575, "y": 395})
    assert r1["status"] == "ok" and r2["status"] == "ok" and r3["status"] == "ok"
    assert r4["status"] == "error" and "Loop detected" in r4["detail"]


@pytest.mark.asyncio
async def test_user_profile_remember_reload_prompt_and_forget(tmp_path):
    from sylvan.memory.profile import UserProfile

    prof_path = tmp_path / "user_profile.json"
    prof = UserProfile(path=prof_path)
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), profile=prof)

    r_app = await actions.remember_user_info("preferred_app", "email", "Gmail in Chrome")
    r_ig = await actions.remember_user_info("preferred_app", "instagram", "Instagram in Chrome")
    r_gf = await actions.remember_user_info("contact", "gf", "Mimi", platform="Instagram in Chrome", notes="DM on Instagram")
    assert r_app["status"] == "ok" and r_ig["status"] == "ok" and r_gf["status"] == "ok"

    # Reload from disk into a fresh UserProfile instance
    reloaded = UserProfile(path=prof_path)
    prompt_block = reloaded.format_for_prompt()
    assert "Gmail in Chrome" in prompt_block
    assert "gf: Mimi" in prompt_block
    assert "instagram in chrome=Mimi" in prompt_block
    assert "DM on Instagram" in prompt_block

    snap = (await actions.get_user_profile())["profile"]
    assert snap["contacts"]["gf"]["name"] == "Mimi"

    r_forget = await actions.forget_user_info("contact", "gf")
    assert r_forget["status"] == "ok"
    assert "gf" not in UserProfile(path=prof_path).snapshot()["contacts"]


@pytest.mark.asyncio
async def test_open_application_falls_back_from_broken_uri_to_start_menu(monkeypatch):
    from types import SimpleNamespace

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    launched = []

    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: None)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr("os.startfile", lambda _t: (_ for _ in ()).throw(OSError("no handler")))

    def _fake_run(cmd, **_kw):
        ps = cmd[-1]
        if "*outlook*" in ps.lower() and "msoutlook" not in ps.lower():
            return SimpleNamespace(returncode=0, stdout="Outlook (new)|Microsoft.OutlookForWindows!App\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr("subprocess.Popen", lambda args, **_kw: launched.append(args))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    res = await actions.open_application("msoutlook://")
    assert res["status"] == "ok"
    assert "Outlook (new)" in res["detail"]
    assert launched == [["explorer.exe", "shell:AppsFolder\\Microsoft.OutlookForWindows!App"]]

    # Non-existent app must report error + installed=False (not fake ok)
    res_missing = await actions.open_application("DefinitelyNotInstalledXYZ")
    assert res_missing["status"] == "error"
    assert res_missing.get("installed") is False


@pytest.mark.asyncio
async def test_browser_navigate_preserves_chrome_internal_scheme(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _fake_cdp_err(*_args, **_kwargs):
        return {"status": "error", "detail": "Chrome CDP is not active on port 9222."}

    pasted = []
    hotkeys = []
    pressed = []
    monkeypatch.setattr(actions.chrome, "navigate", _fake_cdp_err)
    title = ["New Tab - Google Chrome"]
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: title[0])
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: title[0])
    monkeypatch.setattr("sylvan.windows.actions._wait_for_new_tab", lambda _before: True)
    monkeypatch.setattr("sylvan.windows.actions.get_chrome_address_bar_url", lambda: "instagram.com")
    monkeypatch.setattr("sylvan.windows.actions.get_chrome_tabs_uia", lambda *_a, **_kw: [])
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda txt: pasted.append(txt))
    monkeypatch.setattr("pyautogui.hotkey", lambda *keys: hotkeys.append(keys))
    monkeypatch.setattr("pyautogui.press", lambda key: pressed.append(key))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    res_cur = await actions.browser_navigate("chrome://settings/appearance", new_tab=False)
    assert res_cur["status"] == "ok"
    assert "https://chrome://" not in res_cur["detail"]
    assert pasted[-1] == "chrome://settings/appearance"
    assert hotkeys == [("ctrl", "l")]  # an empty tab is used as it is

    title[0] = "Instagram - Google Chrome"
    res_new = await actions.browser_navigate("chrome://settings/appearance", new_tab=True)
    assert res_new["status"] == "ok"
    assert "https://chrome://" not in res_new["detail"]
    assert pasted[-1] == "chrome://settings/appearance"
    assert ("ctrl", "t") in hotkeys
    assert "enter" in pressed


@pytest.mark.asyncio
async def test_live_client_blocks_blind_repeat_click_normalized_until_observed(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    clicked = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))

    async def _fake_screen(include_screenshot: bool = False):
        return {"status": "ok", "window": "Settings - Appearance - Google Chrome", "controls": []}

    monkeypatch.setattr(actions, "get_screen_and_ui", _fake_screen)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    # First click succeeds
    r1 = await client._dispatch_tool("click_normalized", {"nx": 655, "ny": 418, "button": "left", "clicks": 1})
    assert r1["status"] == "ok"
    assert len(clicked) == 1

    # Second blind click at the same spot (even in 0-1 fraction form) is blocked
    r2 = await client._dispatch_tool("click_normalized", {"nx": 0.655, "ny": 0.418, "button": "left", "clicks": 1})
    assert r2["status"] == "error"
    assert "Blocked blind repeat click" in r2["detail"]
    assert len(clicked) == 1

    # Observing the screen clears the blind-click lock
    r_obs = await client._dispatch_tool("get_screen_and_ui", {"include_screenshot": True})
    assert r_obs["status"] == "ok"

    # Now clicking again is allowed
    r3 = await client._dispatch_tool("click_normalized", {"nx": 655, "ny": 418, "button": "left", "clicks": 1})
    assert r3["status"] == "ok"
    assert len(clicked) == 2


@pytest.mark.asyncio
async def test_live_client_deduplicates_media_play_pause(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    media_calls = []

    async def _fake_media(action: str, level: int | None = None, steps: int = 3):
        media_calls.append(action)
        return {"status": "ok", "detail": f"Executed {action}"}

    monkeypatch.setattr(actions, "media_control", _fake_media)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    r1 = await client._dispatch_tool("media_control", {"action": "play_pause"})
    r2 = await client._dispatch_tool("media_control", {"action": "play_pause"})
    r3 = await client._dispatch_tool("media_control", {"action": "play_pause"})

    assert r1["status"] == "ok"
    assert r2.get("already_done") is True
    assert r3.get("already_done") is True
    assert media_calls == ["play_pause"]


@pytest.mark.asyncio
async def test_open_application_focuses_existing_chrome_without_spawning(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    spawned = []
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda t: "Google Chrome" if "chrome" in t.lower() else None)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: spawned.append(a))

    res = await actions.open_application("Google Chrome")
    assert res["status"] == "ok"
    assert "Focused already-open window" in res["detail"]
    assert spawned == []


@pytest.mark.asyncio
async def test_click_element_rejects_stale_window_and_hover_moves_without_clicking(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update(
        [{"id": 10, "type": "OcrText", "name": "aqa.org.uk", "x": 397, "y": 271}],
        window_title="Mail - Outlook",
    )
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg, toast_callback=lambda s, d: False)

    # 1. Stale window check blocks click_element when window changed
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Google Chrome")
    stale_res = await actions.click_element(10)
    assert stale_res["status"] == "error"
    assert "Active window changed" in stale_res["detail"]

    # 2. hover_element and hover_text are Tier 1 (auto-allowed even with deny toast) and move cursor without clicking
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Mail - Outlook")
    moved = []
    clicked = []
    monkeypatch.setattr("pyautogui.moveTo", lambda x, y, duration=0.0: moved.append((x, y)))
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))

    h1 = await actions.hover_element(10)
    assert h1["status"] == "ok"
    h2 = await actions.hover_text("aqa.org.uk")
    assert h2["status"] == "ok"
    assert moved == [(397, 271), (397, 271)]
    assert clicked == []


@pytest.mark.asyncio
async def test_live_client_blocks_blind_repeat_click_element_until_observed(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update([{"id": 10, "type": "OcrText", "name": "Sarim", "x": 153, "y": 540}], window_title="@HUX - Discord")
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    clicked = []
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "@HUX - Discord")
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x=None, _y=None: None)
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))

    async def _fake_screen(include_screenshot: bool = False):
        return {"status": "ok", "window": "@HUX - Discord", "controls": []}

    monkeypatch.setattr(actions, "get_screen_and_ui", _fake_screen)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    r1 = await client._dispatch_tool("click_element", {"element_id": 10})
    assert r1["status"] == "ok"
    r2 = await client._dispatch_tool("click_element", {"element_id": 10})
    assert r2["status"] == "error"
    assert "Blocked blind repeat click" in r2["detail"]
    assert len(clicked) == 1

    await client._dispatch_tool("get_screen_and_ui", {"include_screenshot": False})
    r3 = await client._dispatch_tool("click_element", {"element_id": 10})
    assert r3["status"] == "ok"
    assert len(clicked) == 2


@pytest.mark.asyncio
async def test_live_client_stop_cancels_active_tasks():
    import asyncio
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    dummy_task = asyncio.create_task(asyncio.sleep(60))
    client._active_tasks = [dummy_task]

    client.stop()
    assert client._stop_event.is_set()
    with pytest.raises(asyncio.CancelledError):
        await dummy_task


@pytest.mark.asyncio
async def test_open_application_strips_player_suffix_to_focus_existing_window(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    spawned = []
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda t: "Roblox" if t.lower() == "roblox" else None)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: spawned.append(a))

    res = await actions.open_application("Roblox Player")
    assert res["status"] == "ok"
    assert "Focused already-open window 'Roblox'" in res["detail"]
    assert spawned == []


@pytest.mark.fakes_windows_api
def test_human_click_uses_move_and_held_mousedown_mouseup(monkeypatch):
    from sylvan.windows.actions import _human_click

    events = []
    monkeypatch.setattr("pyautogui.moveTo", lambda x, y: events.append(("move", x, y)))
    monkeypatch.setattr("pyautogui.mouseDown", lambda x, y, button="left": events.append(("down", x, y, button)))
    monkeypatch.setattr("pyautogui.mouseUp", lambda x, y, button="left": events.append(("up", x, y, button)))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    _human_click(500, 300, clicks=1, button="left")
    assert events == [
        ("move", 500, 300),
        ("down", 500, 300, "left"),
        ("up", 500, 300, "left"),
    ]


@pytest.mark.asyncio
async def test_type_into_text_skips_heading_and_avoids_plus_icon(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update(
        [
            {"id": 1, "type": "OcrText", "name": "Where should we start?", "x": 1099, "y": 505},
            {"id": 2, "type": "OcrText", "name": "+ Ask Gemini", "x": 871, "y": 600, "rect": [750, 580, 1150, 620]},
        ],
        window_title="Google Gemini - Google Chrome",
    )
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Google Gemini - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x=None, _y=None: None)
    clicked = []
    typed = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    monkeypatch.setattr("pyautogui.write", lambda text, interval=0: typed.append(text))
    monkeypatch.setattr("pyautogui.press", lambda key: typed.append(f"<{key}>"))

    res = await actions.type_into_text("Where should we start?", "hello gemini", press_enter=True)
    assert res["status"] == "ok"
    # Redirected from heading (y=505) to '+ Ask Gemini' (y=600), and clicked at 65% width (1010) away from '+'
    assert clicked == [{"x": 1010, "y": 600}]
    assert typed == ["hello gemini", "<enter>"]


@pytest.mark.asyncio
async def test_media_control_mute_and_unmute_are_idempotent(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    mute_calls = []

    def _fake_set_mute(muted: bool):
        mute_calls.append(muted)
        return (50, muted)

    monkeypatch.setattr("sylvan.windows.actions._set_master_mute", _fake_set_mute)

    r_mute = await actions.media_control("mute", level=0)
    assert r_mute["status"] == "ok" and r_mute["muted"] is True
    r_unmute = await actions.media_control("unmute")
    assert r_unmute["status"] == "ok" and r_unmute["muted"] is False
    assert mute_calls == [True, False]


@pytest.mark.asyncio
async def test_live_client_turn_scoped_media_guard_blocks_loops_and_resets_per_turn(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    calls = []

    async def _fake_media(action: str, level: int | None = None, steps: int = 3):
        calls.append((action, level))
        return {"status": "ok", "detail": f"Executed {action}"}

    monkeypatch.setattr(actions, "media_control", _fake_media)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    r1 = await client._dispatch_tool("media_control", {"action": "unmute"})
    assert r1["status"] == "ok"
    r2 = await client._dispatch_tool("media_control", {"action": "unmute"})
    assert r2["status"] == "ok" and r2.get("already_done") is True
    r3 = await client._dispatch_tool("media_control", {"action": "set_volume", "level": 50})
    assert r3["status"] == "ok"
    r4 = await client._dispatch_tool("media_control", {"action": "volume_up", "steps": 3})
    assert r4["status"] == "error" and "Already executed media/volume control" in r4["detail"]
    assert len(calls) == 2

    # Simulate new user turn reset
    client._turn_completed_sigs.clear()
    client._turn_media_calls = 0
    r5 = await client._dispatch_tool("media_control", {"action": "unmute"})
    assert r5["status"] == "ok"
    assert len(calls) == 3


def test_user_profile_live_reloads_external_edits_and_validates_raw_json(tmp_path):
    import json
    import os
    from sylvan.memory.profile import UserProfile

    prof_path = tmp_path / "user_profile.json"
    prof = UserProfile(path=prof_path)
    prof.ensure_file()
    assert prof_path.exists()

    # Invalid raw JSON is rejected without corrupting disk
    bad_res = prof.save_raw_json("{not valid json")
    assert bad_res["status"] == "error"

    # Valid raw JSON persists cleanly
    good_res = prof.save_raw_json(json.dumps({
        "preferred_apps": {"email": "Gmail in Chrome"},
        "contacts": {"gf": {"name": "Mimi"}},
        "preferences": {},
        "facts": ["Likes dark mode"],
    }))
    assert good_res["status"] == "ok"

    # External edit on disk (e.g. via Notepad) is automatically picked up without overwriting
    edited = json.loads(prof_path.read_text(encoding="utf-8"))
    edited["facts"].append("Lives in Karachi")
    prof_path.write_text(json.dumps(edited, indent=2), encoding="utf-8")
    # Bump mtime forward by 2s to avoid filesystem timestamp granularity issues
    st = prof_path.stat()
    os.utime(prof_path, (st.st_atime + 2, st.st_mtime + 2))

    assert "Lives in Karachi" in prof.snapshot()["facts"]
    prof.remember("preferred_app", "music", "Spotify")
    final_disk = json.loads(prof_path.read_text(encoding="utf-8"))
    assert "Lives in Karachi" in final_disk["facts"]
    assert final_disk["preferred_apps"]["music"] == "Spotify"


@pytest.mark.asyncio
async def test_get_current_datetime_returns_local_date_and_time():
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), toast_callback=lambda s, d: False)
    res = await actions.get_current_datetime()
    assert res["status"] == "ok"
    assert len(res["date"]) == 10 and "-" in res["date"]
    assert res["day_of_week"] in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    assert ":" in res["time_24h"] and ("AM" in res["time_12h"] or "PM" in res["time_12h"])
    assert "T" in res["iso"]


@pytest.mark.asyncio
async def test_browser_navigate_waits_for_page_ready_and_clears_registry(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update([{"id": 1, "type": "Button", "name": "Old", "x": 100, "y": 200}], window_title="Old Page")
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    async def _fake_cdp_err(*_args, **_kwargs):
        return {"status": "error", "detail": "Chrome CDP is not active on port 9222."}

    monkeypatch.setattr(actions.chrome, "navigate", _fake_cdp_err)
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda _txt: None)
    monkeypatch.setattr("pyautogui.hotkey", lambda *_keys: None)
    monkeypatch.setattr("pyautogui.press", lambda _key: None)
    monkeypatch.setattr("time.sleep", lambda _s: None)

    titles = iter(["Old Page - Google Chrome", "Untitled - Google Chrome", "Midasbuy Official - Google Chrome"])
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: next(titles, "Midasbuy Official - Google Chrome"))

    async def _fast_sleep(_s):
        return None

    monkeypatch.setattr("sylvan.windows.actions.asyncio.sleep", _fast_sleep)

    res = await actions.browser_navigate("https://www.midasbuy.com", new_tab=False)
    assert res["status"] == "ok"
    assert res["page_ready"] is True
    assert res["window"] == "Midasbuy Official - Google Chrome"
    assert reg.get(1) is None


@pytest.mark.asyncio
async def test_browser_scroll_clears_stale_registry(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update([{"id": 31, "type": "OcrText", "name": "PUBG MOBILE", "x": 399, "y": 592}], window_title="Midasbuy - Google Chrome")
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    async def _fake_cdp_err(*_args, **_kwargs):
        return {"status": "error", "detail": "Chrome CDP is not active on port 9222."}

    monkeypatch.setattr(actions.chrome, "scroll", _fake_cdp_err)
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "Midasbuy - Google Chrome")
    monkeypatch.setattr("pyautogui.scroll", lambda _d: None)
    monkeypatch.setattr("time.sleep", lambda _s: None)

    res = await actions.browser_scroll("down")
    assert res["status"] == "ok"
    assert reg.get(31) is None


@pytest.mark.asyncio
async def test_get_screen_and_ui_flags_page_loading(monkeypatch):
    from PIL import Image

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Midasbuy - Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.get_active_window_summary",
        lambda *_a, **_kw: {"status": "ok", "window": "Midasbuy - Google Chrome", "controls": []},
    )
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: Image.new("RGB", (1280, 720)))
    monkeypatch.setattr(
        "sylvan.windows.actions.extract_ocr_lines",
        lambda *_a, **_kw: [{"id": 1, "type": "OcrText", "name": "Loading...", "x": 400, "y": 300}],
    )

    res = await actions.get_screen_and_ui(include_screenshot=False)
    assert res["status"] == "ok"
    assert res["page_loading"] is True
    assert "wait_seconds" in res["detail"]


@pytest.mark.asyncio
async def test_live_client_allows_returning_to_previous_url_after_navigating_elsewhere(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    navs = []

    async def _fake_nav(url: str, new_tab: bool = False):
        navs.append(url)
        return {"status": "ok", "detail": f"Navigated to {url}"}

    monkeypatch.setattr(actions, "browser_navigate", _fake_nav)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    r1 = await client._dispatch_tool("browser_navigate", {"url": "https://www.midasbuy.com", "new_tab": False})
    r_dup = await client._dispatch_tool("browser_navigate", {"url": "https://www.midasbuy.com", "new_tab": False})
    r2 = await client._dispatch_tool("browser_navigate", {"url": "https://www.google.com", "new_tab": False})
    r3 = await client._dispatch_tool("browser_navigate", {"url": "https://www.midasbuy.com", "new_tab": False})

    assert r1["status"] == "ok" and not r1.get("already_done")
    assert r_dup["status"] == "ok" and r_dup.get("already_done") is True
    assert r2["status"] == "ok" and not r2.get("already_done")
    assert r3["status"] == "ok" and not r3.get("already_done")
    assert navs == [
        "https://www.midasbuy.com",
        "https://www.google.com",
        "https://www.midasbuy.com",
    ]


@pytest.mark.asyncio
async def test_type_into_text_gmail_message_body_never_hits_chatgpt_and_uses_subject_anchor(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update(
        [
            {"id": 1, "type": "OcrText", "name": "ChatGPT", "x": 393, "y": 541},
            {"id": 2, "type": "OcrText", "name": "New Message", "x": 1327, "y": 467},
            {"id": 3, "type": "Edit", "name": "Subject", "x": 944, "y": 546},
        ],
        window_title="Inbox - Gmail - Google Chrome",
    )
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Inbox - Gmail - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions.find_editable_controls_uia", lambda: [])
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: None)
    monkeypatch.setattr("sylvan.windows.actions.find_text_in_image", lambda *_a, **_kw: None)
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x, _y: None)

    async def _fake_screen(include_screenshot: bool = False):
        return {"status": "ok", "window": "Inbox - Gmail - Google Chrome", "controls": []}

    monkeypatch.setattr(actions, "get_screen_and_ui", _fake_screen)

    clicked = []
    pasted = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda txt: pasted.append(txt))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    res = await actions.type_into_text("Message Body", "Dear Emaar Properties Team, please let me know.")
    assert res["status"] == "ok"
    assert clicked == [{"x": 944, "y": 546 + 85}]
    assert pasted == ["Dear Emaar Properties Team, please let me know."]


@pytest.mark.asyncio
async def test_type_into_text_gmail_to_prefers_deep_uia_and_ignores_subject_word_to(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update(
        [{"id": 1, "type": "OcrWord", "name": "to", "x": 546, "y": 267}],
        window_title="Inbox - Gmail - Google Chrome",
    )
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Inbox - Gmail - Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.find_editable_controls_uia",
        lambda: [{"id": 1, "type": "ComboBox", "name": "To recipients", "x": 1350, "y": 506, "rect": [1260, 494, 1600, 518]}],
    )
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x, _y: None)

    clicked = []
    typed = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    monkeypatch.setattr("pyautogui.write", lambda txt, interval=0: typed.append(txt))
    monkeypatch.setattr("pyautogui.press", lambda key: typed.append(f"<{key}>"))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    res = await actions.type_into_text("To", "info@emaar.ae", press_enter=True)
    assert res["status"] == "ok"
    assert clicked == [{"x": 1350, "y": 506}]
    assert typed == ["info@emaar.ae", "<enter>"]


@pytest.mark.asyncio
async def test_live_client_resets_typing_dedup_after_clicking_compose(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    typed_calls = []

    async def _fake_type_into_text(text_query: str, text: str, press_enter: bool = False, clear_first: bool = False):
        typed_calls.append((text_query, text))
        return {"status": "ok", "detail": f"Entered {len(text)} chars"}

    async def _fake_click_text(text_query: str, button: str = "left", clicks: int = 1):
        return {"status": "ok", "detail": f"Clicked '{text_query}' (OcrText) at (95, 222)."}

    monkeypatch.setattr(actions, "type_into_text", _fake_type_into_text)
    monkeypatch.setattr(actions, "click_text", _fake_click_text)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    r1 = await client._dispatch_tool("type_into_text", {"text_query": "To", "text": "info@emaar.ae"})
    r_dup = await client._dispatch_tool("type_into_text", {"text_query": "To", "text": "info@emaar.ae"})
    r_click = await client._dispatch_tool("click_text", {"text_query": "Compose"})
    r2 = await client._dispatch_tool("type_into_text", {"text_query": "To", "text": "info@emaar.ae"})

    assert r1["status"] == "ok" and not r1.get("already_done")
    assert r_dup["status"] == "ok" and r_dup.get("already_done") is True
    assert r_click["status"] == "ok"
    assert r2["status"] == "ok" and not r2.get("already_done")
    assert typed_calls == [("To", "info@emaar.ae"), ("To", "info@emaar.ae")]


@pytest.mark.asyncio
async def test_get_screen_and_ui_filters_chrome_bookmarks_bar_ocr(monkeypatch):
    from PIL import Image
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Inbox - Gmail - Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.get_active_window_summary",
        lambda *a, **kw: {"status": "ok", "window": "Inbox - Gmail - Google Chrome", "controls": []},
    )
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: Image.new("RGB", (1920, 1080)))
    monkeypatch.setattr(
        "sylvan.windows.actions.extract_ocr_lines",
        lambda *a, **kw: [
            {"id": 1, "type": "OcrText", "name": "O", "x": 578, "y": 100},
            {"id": 2, "type": "OcrText", "name": "Vercel Bookmark", "x": 450, "y": 95},
            {"id": 3, "type": "OcrText", "name": "x", "x": 220, "y": 25},
            {"id": 4, "type": "OcrText", "name": "Compose", "x": 95, "y": 222},
        ],
    )

    res = await actions.get_screen_and_ui(include_screenshot=False)
    assert res["status"] == "ok"
    names = [c["name"] for c in res["controls"]]
    assert names == ["Compose"]
    assert res["controls"][0]["id"] == 1


@pytest.mark.asyncio
async def test_type_into_text_to_clear_first_removes_recipient_chip(monkeypatch):
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    reg.update(
        [{"id": 1, "type": "ComboBox", "name": "To recipients", "x": 1535, "y": 506}],
        window_title="Inbox - Gmail - Google Chrome",
    )
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Inbox - Gmail - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x, _y: None)

    events = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: events.append(("click", kw)))
    monkeypatch.setattr("pyautogui.hotkey", lambda *keys: events.append(("hotkey", keys)))
    monkeypatch.setattr("pyautogui.press", lambda key: events.append(("press", key)))
    monkeypatch.setattr("pyautogui.write", lambda txt, interval=0: events.append(("write", txt)))
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda txt: events.append(("paste", txt)))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    res = await actions.type_into_text("To", "sam1@example.com", press_enter=True, clear_first=True)
    assert res["status"] == "ok"
    assert ("hotkey", ("ctrl", "a")) in events
    assert events.count(("press", "backspace")) == 2
    assert ("write", "sam1@example.com") in events
    assert events[-1] == ("press", "enter")


@pytest.mark.asyncio
async def test_live_client_recent_actions_and_think_through_level(monkeypatch):
    from types import SimpleNamespace
    from google.genai import types
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _fake_type_into_text(text_query: str, text: str, press_enter: bool = False, clear_first: bool = False):
        return {"status": "ok", "window": "Gmail - Google Chrome", "detail": f"Entered {len(text)} chars into '{text_query}'."}

    async def _fake_get_screen(include_screenshot: bool = False):
        return {"status": "ok", "window": "Gmail - Google Chrome", "controls": []}

    monkeypatch.setattr(actions, "type_into_text", _fake_type_into_text)
    monkeypatch.setattr(actions, "get_screen_and_ui", _fake_get_screen)

    seen_thinking = []

    class _FakeModels:
        async def generate_content(self, **kwargs):
            seen_thinking.append(kwargs["config"].thinking_config.thinking_level)
            return SimpleNamespace(text="1. Step one")

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    client._genai_client = SimpleNamespace(aio=SimpleNamespace(models=_FakeModels()))

    r_think = await client._dispatch_tool("think_through", {"task": "Draft email", "complexity": "high"})
    assert r_think["status"] == "ok"
    assert seen_thinking == [types.ThinkingLevel.HIGH]

    await client._dispatch_tool("type_into_text", {"text_query": "To", "text": "sam1@example.com"})
    r_screen = await client._dispatch_tool("get_screen_and_ui", {"include_screenshot": False})
    assert "recent_actions" in r_screen
    assert any(a["tool"] == "type_into_text" for a in r_screen["recent_actions"])

    r_recent = await client._dispatch_tool("get_recent_actions", {"limit": 5})
    assert r_recent["status"] == "ok"
    assert any(a["tool"] == "type_into_text" for a in r_recent["actions"])
    assert "RECENT SESSION ACTIONS" in client._format_recent_actions_for_prompt()


@pytest.mark.asyncio
async def test_send_text_pushes_fresh_screen_frame_and_active_window(monkeypatch):
    from types import SimpleNamespace
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient
    from sylvan.windows.screen import ScreenCapture

    sent_video = []
    sent_turns = []

    class _FakeSession:
        async def send_realtime_input(self, **kwargs):
            if "video" in kwargs:
                sent_video.append(kwargs["video"])

        async def send_client_content(self, turns=None, turn_complete=True):
            sent_turns.append((turns.parts[0].text, turn_complete))

    monkeypatch.setattr(
        "sylvan.live.client.capture_screen_jpeg",
        lambda *a, **kw: ScreenCapture(
            jpeg_bytes=b"fake-jpeg",
            width=1280,
            height=720,
            screen_width=1920,
            screen_height=1080,
            redacted=False,
            window_title="WhatsApp",
        ),
    )

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    client._session = _FakeSession()
    client._connected_event.set()

    await client.send_text("Send Saim Epicgames code")
    assert len(sent_video) == 1
    assert sent_turns == [("[Active window: WhatsApp]\nSend Saim Epicgames code", True)]


@pytest.mark.asyncio
async def test_watch_screen_loop_sends_initial_frame_immediately(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient
    from sylvan.windows.screen import ScreenCapture

    sent_video = []

    class _FakeSession:
        async def send_realtime_input(self, **kwargs):
            if "video" in kwargs:
                sent_video.append(kwargs["video"])

    monkeypatch.setattr(
        "sylvan.live.client.capture_screen_jpeg",
        lambda *a, **kw: ScreenCapture(
            jpeg_bytes=b"initial-frame",
            width=1280,
            height=720,
            screen_width=1920,
            screen_height=1080,
            redacted=False,
            window_title="WhatsApp",
        ),
    )

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy", watch_interval_seconds=60.0),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )

    async def _fake_sleep(_secs):
        client._stop_event.set()

    monkeypatch.setattr("asyncio.sleep", _fake_sleep)
    await client._watch_screen_loop(_FakeSession())
    assert len(sent_video) == 1


@pytest.mark.asyncio
async def test_read_screen_text_crops_browser_chrome_and_list_running_apps_marks_active(monkeypatch):
    from types import SimpleNamespace
    from PIL import Image
    from sylvan.windows.uia import ElementRegistry

    reg = ElementRegistry()
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)

    # 1. read_screen_text crops top 115px of browser chrome when OCR fallback runs
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Inbox - Gmail - Google Chrome")

    async def _cdp_off(*a, **kw):
        return {"status": "error", "detail": "CDP off"}

    monkeypatch.setattr(actions.chrome, "get_page_text", _cdp_off)
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: Image.new("RGB", (1920, 1080)))
    monkeypatch.setattr("sylvan.windows.actions._crop_to_target_window", lambda img: img)

    seen_heights = []

    def _fake_extract(img, limit):
        seen_heights.append(img.height)
        return "Epic Games verification code: 123456"

    monkeypatch.setattr("sylvan.windows.actions.extract_screen_text", _fake_extract)
    res_ocr = await actions.read_screen_text()
    assert res_ocr["status"] == "ok"
    assert seen_heights == [1080 - 115]

    # 2. list_running_apps returns active_window and marks it first
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "WhatsApp")
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stdout="chrome: Inbox - Gmail\nWhatsApp: WhatsApp\n",
            stderr="",
        ),
    )
    res_apps = await actions.list_running_apps()
    assert res_apps["status"] == "ok"
    assert res_apps["active_window"] == "WhatsApp"
    assert res_apps["apps"][0] == "WhatsApp: WhatsApp (ACTIVE)"


def test_system_prompt_is_concise_and_retains_core_capabilities():
    from sylvan.live.client import SYSTEM_PROMPT

    assert len(SYSTEM_PROMPT) < 5500
    for token in (
        "SEE THE SCREEN FIRST",
        "FINISH THE FULL END-TO-END GOAL",
        "click_visual",
        "start_automated_task",
        "remember_user_info",
        "get_recent_actions",
    ):
        assert token in SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_browser_pin_tab_pins_unpins_and_is_idempotent(monkeypatch):
    from sylvan.live.client import _build_tool_declarations
    from sylvan.safety import ActionTier

    safety = SafetyPolicy()
    assert safety.classify("browser_pin_tab", {"query": "", "pinned": True}).tier == ActionTier.TIER_1_STANDARD

    tools = _build_tool_declarations(non_blocking=False)[0].function_declarations
    by_name = {d.name: d for d in tools}
    assert "browser_pin_tab" in by_name
    assert "pin" in by_name["browser_navigate"].parameters.properties

    actions = WindowsActions(safety=safety, config=SylvanConfig(api_key="dummy"))
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Google Chrome")
    monkeypatch.setattr("time.sleep", lambda _s: None)

    sample_tabs = [
        {"index": 1, "title": "Inbox - Gmail - Pinned", "x": 120, "y": 20, "selected": False, "pinned": True},
        {"index": 2, "title": "Jibble - Dashboard", "x": 340, "y": 20, "selected": True, "pinned": False},
    ]
    monkeypatch.setattr("sylvan.windows.actions.get_chrome_tabs_uia", lambda _m=50: [dict(t) for t in sample_tabs])

    # 1. Idempotent skip when already pinned
    res_already = await actions.browser_pin_tab(query="Inbox", pinned=True)
    assert res_already["status"] == "ok"
    assert "already pinned" in res_already["detail"].lower()

    # 2. Pin active/selected tab via UIA context menu
    clicks = []

    def _click(**kw):
        clicks.append((kw["x"], kw["y"], kw["button"]))
        if kw["button"] == "left":  # the menu item: the right-clicked tab changes, as in Chrome
            tab = next(t for t in sample_tabs if t["x"] == clicks[-2][0])
            tab["pinned"] = not tab["pinned"]

    monkeypatch.setattr("pyautogui.click", _click)
    monkeypatch.setattr(
        "sylvan.windows.actions.find_menu_item_uia",
        lambda labels: {"name": labels[0].title(), "x": 360, "y": 140},
    )
    res_pin = await actions.browser_pin_tab(query="", pinned=True)
    assert res_pin["status"] == "ok"
    assert res_pin["pinned"] is True
    assert clicks == [(340, 20, "right"), (360, 140, "left")]

    # 3. Unpin pinned tab
    clicks.clear()
    res_unpin = await actions.browser_pin_tab(query="Inbox", pinned=False)
    assert res_unpin["status"] == "ok"
    assert res_unpin["pinned"] is False
    assert clicks == [(120, 20, "right"), (360, 140, "left")]


@pytest.mark.asyncio
async def test_browser_navigate_with_pin_true_pins_opened_tab(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _cdp_err(*a, **kw):
        return {"status": "error", "detail": "CDP off"}

    monkeypatch.setattr(actions.chrome, "navigate", _cdp_err)
    monkeypatch.setattr("os.startfile", lambda _u: None, raising=False)
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Trello - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._capture_viewport_thumb", lambda: None)

    pin_calls = []

    async def _fake_pin(query: str = "", pinned: bool = True):
        pin_calls.append((query, pinned))
        return {"status": "ok", "pinned": True, "detail": "Pinned Chrome tab 'Trello'."}

    monkeypatch.setattr(actions, "browser_pin_tab", _fake_pin)
    res = await actions.browser_navigate("https://trello.com/b/ExAmpLe1/hateem", new_tab=True, pin=True)
    assert res["status"] == "ok"
    assert res["pinned"] is True
    assert pin_calls == [("", True)]


@pytest.mark.asyncio
async def test_live_client_esc_interrupt_and_hotkey_loop_breaker(monkeypatch):
    import asyncio
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    cleared = []
    audio = AudioEngine()
    monkeypatch.setattr(audio, "clear_output_buffer", lambda: cleared.append(True))

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=audio,
        actions=actions,
    )

    # 1. Idle -> interrupt_current_turn returns False
    assert client.interrupt_current_turn() is False

    # 2. Self-triggered Escape ignores user interrupt briefly
    async def _fake_hotkey(keys):
        return {"status": "ok", "detail": f"Pressed {keys}"}

    monkeypatch.setattr(actions, "press_hotkey", _fake_hotkey)
    await client._dispatch_tool("press_hotkey", {"keys": ["escape"]})
    client._acting = True
    assert client.interrupt_current_turn() is False

    # 3. Busy -> interrupt_current_turn cancels active tool task and clears audio
    client._self_escape_until = 0.0
    tool_task = asyncio.create_task(asyncio.sleep(5.0))
    client._current_tool_task = tool_task
    assert client.interrupt_current_turn() is True
    assert client._turn_interrupted is True
    assert cleared == [True]
    with pytest.raises(asyncio.CancelledError):
        await tool_task

    # 4. Repeated press_hotkey(['ctrl', 'k']) is blocked on 3rd call in one turn
    client._turn_tool_calls = 0
    r1 = await client._dispatch_tool("press_hotkey", {"keys": ["ctrl", "k"]})
    r2 = await client._dispatch_tool("press_hotkey", {"keys": ["ctrl", "k"]})
    r3 = await client._dispatch_tool("press_hotkey", {"keys": ["ctrl", "k"]})
    assert r1["status"] == "ok"
    assert r2["status"] == "ok"
    assert r3["status"] == "error"
    assert "Loop detected" in r3["detail"]

    # 5. Max turn tool calls (> 20) is blocked
    client._turn_tool_calls = 20
    r_max = await client._dispatch_tool("wait_seconds", {"seconds": 0.1})
    assert r_max["status"] == "error"
    assert "maximum 20 tool calls" in r_max["detail"]


@pytest.mark.asyncio
async def test_live_client_chat_history_text_mode_and_button_normalization(monkeypatch):
    from google.genai import types
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SYSTEM_PROMPT, SylvanLiveClient
    from sylvan.windows.screen import ScreenCapture

    assert "ASK WHEN UNCERTAIN OR AMBIGUOUS" in SYSTEM_PROMPT
    assert len(SYSTEM_PROMPT) < 5500

    # 1. click_at normalizes invalid button="center" -> "left"
    clicked = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x, _y: None)
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    res_click = await actions.click_at(100, 200, button="center")
    assert res_click["status"] == "ok"
    assert clicked == [{"x": 100, "y": 200, "clicks": 1, "button": "left"}]

    # 2. Chat history persists across sessions and send_text tags [Mode: Text Message] when mic is muted
    sent_turns = []

    class _FakeSession:
        async def send_realtime_input(self, **_kwargs):
            pass

        async def send_client_content(self, turns=None, turn_complete=True):
            sent_turns.append(turns.parts[0].text)

    monkeypatch.setattr(
        "sylvan.live.client.capture_screen_jpeg",
        lambda *a, **kw: ScreenCapture(
            jpeg_bytes=b"",
            width=0,
            height=0,
            screen_width=1920,
            screen_height=1080,
            redacted=False,
            window_title="WhatsApp",
        ),
    )

    audio = AudioEngine()
    audio.muted = True
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=audio,
        actions=actions,
    )
    client._session = _FakeSession()
    client._connected_event.set()

    await client.send_text("Message my wife")
    assert sent_turns == ["[Active window: WhatsApp] [Mode: Text Message]\nMessage my wife"]

    client._emit_transcript("Sylvan", "Which app should I use: WhatsApp, Instagram, or Discord?")
    client._flush_speech_buffers()

    cfg = client._build_live_config(types.ThinkingLevel.MINIMAL, False)
    sys_text = cfg.system_instruction.parts[0].text
    assert "RECENT CONVERSATION HISTORY" in sys_text
    assert "User: Message my wife" in sys_text
    assert "Sylvan: Which app should I use: WhatsApp, Instagram, or Discord?" in sys_text


@pytest.mark.asyncio
async def test_auto_see_after_focus_window_and_click_text_prefers_uia_button(monkeypatch):
    from PIL import Image
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient
    from sylvan.windows.screen import ScreenCapture
    from sylvan.windows.uia import ElementRegistry

    # 1. focus_window / open_application automatically stages fresh screenshot
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _fake_focus(title_substring: str):
        return {"status": "ok", "detail": f"Focused window '{title_substring}'."}

    monkeypatch.setattr(actions, "focus_window", _fake_focus)
    monkeypatch.setattr(
        "sylvan.live.client.capture_screen_jpeg",
        lambda *a, **kw: ScreenCapture(
            jpeg_bytes=b"fresh-window-jpeg",
            width=1280,
            height=720,
            screen_width=1920,
            screen_height=1080,
            redacted=False,
            window_title="@Mahii - Discord",
        ),
    )

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    res_focus = await client._dispatch_tool("focus_window", {"title_substring": "Discord"})
    assert res_focus["status"] == "ok"
    assert res_focus["window"] == "@Mahii - Discord"
    assert client._pending_screen == b"fresh-window-jpeg"

    # 2. click_text("Subscribe") keeps interactive UIA Button ("Subscribed to MrBeast") over plain OcrWord ("subscribe")
    reg = ElementRegistry()
    reg.update(
        [{"id": 1, "type": "Button", "name": "Subscribed to MrBeast", "x": 640, "y": 420}],
        window_title="MrBeast - YouTube - Google Chrome",
    )
    actions_yt = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)
    clicked = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "MrBeast - YouTube - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda _x, _y: None)
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: Image.new("RGB", (1920, 1080)))
    monkeypatch.setattr(
        "sylvan.windows.actions.find_text_in_image",
        lambda *a, **kw: {"id": 99, "type": "OcrWord", "name": "subscribe", "x": 862, "y": 269},
    )

    res_sub = await actions_yt.click_text("Subscribe")
    assert res_sub["status"] == "ok"
    assert clicked == [{"x": 640, "y": 420, "clicks": 1, "button": "left"}]


def test_multi_key_config_and_rotation(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    monkeypatch.setenv("GEMINI_API_KEY", "key-alpha")
    monkeypatch.setenv("GEMINI_API_KEYS", "key-alpha, key-beta\nkey-gamma")
    cfg = SylvanConfig()
    assert cfg.api_keys == ("key-alpha", "key-beta", "key-gamma")
    assert cfg.api_key == "key-alpha"

    actions = WindowsActions(safety=SafetyPolicy(), config=cfg)
    client = SylvanLiveClient(
        config=cfg,
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    assert client._current_api_key() == "key-alpha"
    assert client._is_quota_error(RuntimeError("429 RESOURCE_EXHAUSTED")) is True
    assert client._rotate_api_key("429 RESOURCE_EXHAUSTED") is True
    assert client._current_api_key() == "key-beta"
    assert client._rotate_api_key("429 RESOURCE_EXHAUSTED") is True
    assert client._current_api_key() == "key-gamma"
    assert client._rotate_api_key("429 RESOURCE_EXHAUSTED") is True
    assert client._current_api_key() == "key-alpha"


def test_proxy_config_has_auth_and_build_genai_client():
    cfg_empty = SylvanConfig(api_key="", api_keys=(), proxy_url="", proxy_token="")
    assert cfg_empty.has_auth() is False

    cfg_proxy = SylvanConfig(
        api_key="",
        api_keys=(),
        proxy_url="https://sylvan-proxy.example.workers.dev/",
        proxy_token="tok-123",
    )
    assert cfg_proxy.has_auth() is True
    client = cfg_proxy.build_genai_client()
    assert client._api_client._http_options.base_url == "https://sylvan-proxy.example.workers.dev/"
    assert client._api_client._http_options.headers["X-Sylvan-Token"] == "tok-123"


def test_windows_startup_helper_command_and_registry(monkeypatch, tmp_path):
    import sys
    import types
    from sylvan.windows import startup

    # 1. Frozen .exe mode
    fake_exe = tmp_path / "Sylvan.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    assert startup.get_startup_command() == f'"{fake_exe.resolve()}"'

    # 2. Dev pythonw.exe mode
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    py_exe = tmp_path / "python.exe"
    pyw_exe = tmp_path / "pythonw.exe"
    py_exe.write_text("", encoding="utf-8")
    pyw_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(py_exe))
    assert startup.get_startup_command() == f'"{pyw_exe.resolve()}" -m sylvan.main'

    # 3. Mocked winreg set/check/remove
    store = {}

    class _FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        KEY_READ=1,
        KEY_SET_VALUE=2,
        REG_SZ=1,
        OpenKey=lambda *args: _FakeKey(),
        SetValueEx=lambda _k, name, _res, _t, val: store.__setitem__(name, val),
        QueryValueEx=lambda _k, name: (store[name], 1) if name in store else (_ for _ in ()).throw(FileNotFoundError()),
        DeleteValue=lambda _k, name: store.pop(name) if name in store else (_ for _ in ()).throw(FileNotFoundError()),
    )
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)
    monkeypatch.setattr(sys, "platform", "win32")

    assert startup.is_start_with_windows_enabled() is False
    assert startup.set_start_with_windows(True) is True
    assert startup.is_start_with_windows_enabled() is True
    assert startup.set_start_with_windows(False) is True
    assert startup.is_start_with_windows_enabled() is False


@pytest.mark.asyncio
async def test_live_client_run_overlaps_audio_start_and_recovers_from_connect_error(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    events = []
    audio = AudioEngine()
    monkeypatch.setattr(audio, "start", lambda _loop: events.append("audio_start"))
    monkeypatch.setattr(audio, "stop", lambda: events.append("audio_stop"))

    attempts = {"count": 0}

    class _FakeSession:
        async def receive(self):
            if False:
                yield None

    class _FakeConnectCtx:
        async def __aenter__(self):
            attempts["count"] += 1
            events.append(f"connect_{attempts['count']}")
            if attempts["count"] == 1:
                raise asyncio.TimeoutError("stalled handshake")
            return _FakeSession()

        async def __aexit__(self, *args):
            return False

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(live=SimpleNamespace(connect=lambda **_kw: _FakeConnectCtx()))
    )
    cfg = SylvanConfig(api_key="dummy-key")
    monkeypatch.setattr(SylvanConfig, "build_genai_client", lambda *_a, **_kw: fake_client)

    actions = WindowsActions(safety=SafetyPolicy(), config=cfg)
    client = SylvanLiveClient(config=cfg, safety=SafetyPolicy(), audio=audio, actions=actions)

    async def _fake_watch(_s):
        client._stop_event.set()

    monkeypatch.setattr(client, "_watch_screen_loop", _fake_watch)
    await client.run()

    assert attempts["count"] == 2
    assert "audio_start" in events
    assert "audio_stop" in events


@pytest.mark.asyncio
async def test_get_disk_usage_tier0_and_sorted_sizes(tmp_path):
    from sylvan.safety import ActionTier

    big_dir = tmp_path / "big_folder"
    big_dir.mkdir()
    (big_dir / "huge.bin").write_bytes(b"x" * 4096)
    small_dir = tmp_path / "small_folder"
    small_dir.mkdir()
    (small_dir / "tiny.txt").write_text("hi", encoding="utf-8")
    (tmp_path / "root_file.dat").write_bytes(b"y" * 1024)

    safety = SafetyPolicy()
    decision = safety.classify("get_disk_usage", {"path": str(tmp_path)})
    assert decision.tier == ActionTier.TIER_0_READ
    assert decision.requires_toast is False

    actions = WindowsActions(safety=safety, config=SylvanConfig(api_key="dummy"))
    res = await actions.get_disk_usage(str(tmp_path), top_n=5)
    assert res["status"] == "ok"
    assert res["drive_total_gb"] > 0
    assert [e["name"] for e in res["entries"]] == ["big_folder", "root_file.dat", "small_folder"]
    assert res["entries"][0]["type"] == "dir"
    assert res["entries"][1]["type"] == "file"


@pytest.mark.asyncio
async def test_open_application_bare_domain_vs_local_file(monkeypatch):
    launched = []
    monkeypatch.setattr("sylvan.windows.actions.os.startfile", lambda target: launched.append(target))
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _q: None)
    monkeypatch.setattr("sylvan.windows.actions.shutil.which", lambda _q: None)
    monkeypatch.setattr(
        "sylvan.windows.actions.subprocess.run",
        lambda *_a, **_kw: type("R", (), {"stdout": "", "stderr": "", "returncode": 0})(),
    )

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy", turbo_mode=True))
    res_web = await actions.open_application("instagram.com")
    assert res_web["status"] == "ok"
    assert launched == ["https://instagram.com"]

    res_ahk = await actions.open_application("mediacontrols.ahk")
    assert res_ahk["status"] == "error"
    assert launched == ["https://instagram.com"]


@pytest.mark.asyncio
async def test_browser_navigate_falls_back_to_startfile_when_chrome_focus_fails(monkeypatch):
    opened = []
    hotkeys = []
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _no_cdp(*_a, **_kw):
        return {"status": "error", "detail": "CDP off"}

    monkeypatch.setattr(actions.chrome, "navigate", _no_cdp)
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _q: None)
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Discord")
    monkeypatch.setattr("sylvan.windows.actions._capture_viewport_thumb", lambda: None)
    monkeypatch.setattr("sylvan.windows.actions.os.startfile", lambda url: opened.append(url))
    monkeypatch.setattr("sylvan.windows.actions.pyautogui.hotkey", lambda *k: hotkeys.append(k))

    async def _fast_ready(**_kw):
        return {"window": "Instagram - Google Chrome", "page_ready": True}

    monkeypatch.setattr(actions, "_wait_for_page_ready", _fast_ready)

    res = await actions.browser_navigate("https://www.instagram.com", new_tab=False)
    assert res["status"] == "ok"
    assert opened == ["https://www.instagram.com"]
    assert hotkeys == []


@pytest.mark.asyncio
async def test_auto_see_skips_sylvanhud_window_title(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient
    from sylvan.windows.screen import ScreenCapture

    monkeypatch.setattr(
        "sylvan.live.client.capture_screen_jpeg",
        lambda *_a, **_kw: ScreenCapture(
            jpeg_bytes=b"img",
            width=100,
            height=100,
            screen_width=1920,
            screen_height=1080,
            window_title="SylvanHUD",
            redacted=False,
        ),
    )
    monkeypatch.setattr("sylvan.live.client._get_target_window_title", lambda: "WhatsApp")

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _fake_focus(title_substring: str):
        return {"status": "ok", "detail": f"Focused {title_substring}"}

    monkeypatch.setattr(actions, "focus_window", _fake_focus)
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    res = await client._dispatch_tool("focus_window", {"title_substring": "WhatsApp"})
    assert res["status"] == "ok"
    assert res["window"] == "WhatsApp"


@pytest.mark.asyncio
async def test_browser_pin_tab_symmetric_left_crop_and_upscaled_ocr(monkeypatch):
    from PIL import Image

    clicks = []
    ocr_calls = []

    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _q: "Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.get_chrome_tabs_uia",
        lambda _m=50: [{"index": 1, "title": "Google Gemini", "x": 1850, "y": 20, "selected": True, "pinned": len(clicks) > 1}],
    )
    monkeypatch.setattr("sylvan.windows.actions.find_menu_item_uia", lambda _labels: None)
    monkeypatch.setattr(
        "sylvan.windows.actions._human_click",
        lambda x, y, c, btn, _ret: clicks.append((x, y, btn)),
    )
    monkeypatch.setattr(
        "sylvan.windows.actions.grab_raw_screen",
        lambda: Image.new("RGB", (1920, 1080), "white"),
    )

    def _fake_find_text(img, query, _y=0):
        ocr_calls.append((img.width, img.height, query))
        # Miss on 1x crop, succeed on 2x upscaled crop
        if len(ocr_calls) == 1:
            return None
        return {"name": "Pin", "x": 200, "y": 300}

    monkeypatch.setattr("sylvan.windows.actions.find_text_in_image", _fake_find_text)

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    res = await actions.browser_pin_tab(query="", pinned=True)
    assert res["status"] == "ok"
    assert res["pinned"] is True
    # Symmetric crop around x=1850 -> left = 1850 - 340 = 1510, right = 1920 -> width 410
    assert ocr_calls[0] == (410, 560, "pin")
    assert ocr_calls[1] == (820, 1120, "pin")
    # 2x coordinate mapping: left + 200/2 = 1610, top(20) + 300/2 = 170
    assert clicks == [(1850, 20, "right"), (1610, 170, "left")]


@pytest.mark.asyncio
async def test_browser_pin_tab_uia_hit(monkeypatch):
    clicks = []
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _q: "Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.get_chrome_tabs_uia",
        lambda _m=50: [{"index": 1, "title": "Gmail", "x": 300, "y": 20, "selected": True, "pinned": len(clicks) > 1}],
    )
    monkeypatch.setattr("sylvan.windows.actions.find_menu_item_uia", lambda _labels: {"name": "Pin", "x": 340, "y": 210})
    monkeypatch.setattr(
        "sylvan.windows.actions._human_click",
        lambda x, y, c, btn, _ret: clicks.append((x, y, btn)),
    )

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    res = await actions.browser_pin_tab(query="Gmail", pinned=True)
    assert res["status"] == "ok"
    assert res["pinned"] is True
    assert clicks == [(300, 20, "right"), (340, 210, "left")]


@pytest.mark.asyncio
async def test_activate_and_focus_starts_when_idle_and_never_idles_when_active():
    import asyncio
    from types import SimpleNamespace
    from sylvan.main import SylvanApp

    focused = []
    started = []

    app = SylvanApp.__new__(SylvanApp)
    app.config = SylvanConfig(api_key="dummy-key")
    app._session_task = None
    app.hud = SimpleNamespace(
        focus_input=lambda: focused.append(True),
        set_transcript=lambda *_a: None,
    )

    async def _fake_run():
        started.append(True)
        await asyncio.sleep(0.2)

    app._run_session = _fake_run

    # 1. When idle: starts session and focuses chatbox
    app.activate_and_focus()
    assert app._session_task is not None
    assert not app._session_task.done()
    assert len(focused) == 1

    # 2. When already active: does NOT cancel/idle session, still focuses chatbox
    first_task = app._session_task
    app.activate_and_focus()
    assert app._session_task is first_task
    assert not app._session_task.done()
    assert len(focused) == 2

    first_task.cancel()
    try:
        await first_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_browser_navigate_reuses_existing_tab_without_pinning(monkeypatch):
    opened = []
    clicks = []
    pinned_calls = []

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _no_cdp(*_a, **_kw):
        return {"status": "error", "detail": "CDP off"}

    monkeypatch.setattr(actions.chrome, "list_tabs", _no_cdp)
    monkeypatch.setattr(actions.chrome, "navigate", _no_cdp)
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _q: "Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Hateem | Trello - Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.get_chrome_tabs_uia",
        lambda _m=50: [
            {"index": 1, "title": "Gmail", "x": 150, "y": 20, "selected": True, "pinned": False},
            {"index": 2, "title": "Hateem | Trello", "x": 350, "y": 20, "selected": False, "pinned": False},
        ],
    )
    monkeypatch.setattr(
        "sylvan.windows.actions._human_click",
        lambda x, y, c, btn, _ret: clicks.append((x, y, btn)),
    )
    monkeypatch.setattr("sylvan.windows.actions.os.startfile", lambda url: opened.append(url))

    async def _track_pin(**kw):
        pinned_calls.append(kw)
        return {"status": "ok"}

    monkeypatch.setattr(actions, "browser_pin_tab", _track_pin)

    res = await actions.browser_navigate("https://trello.com/b/ExAmpLe1/hateem", new_tab=True, pin=False)
    assert res["status"] == "ok"
    assert res["reused_tab"] is True
    assert opened == []
    assert pinned_calls == []
    assert clicks == [(350, 20, "left")]


@pytest.mark.asyncio
async def test_browser_navigate_reuse_existing_false_opens_new_tab(monkeypatch):
    opened = []
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _no_cdp(*_a, **_kw):
        return {"status": "error", "detail": "CDP off"}

    monkeypatch.setattr(actions.chrome, "navigate", _no_cdp)
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Trello - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._capture_viewport_thumb", lambda: None)
    monkeypatch.setattr("sylvan.windows.actions.os.startfile", lambda url: opened.append(url))

    async def _fast_ready(**_kw):
        return {"window": "Trello - Google Chrome", "page_ready": True}

    monkeypatch.setattr(actions, "_wait_for_page_ready", _fast_ready)

    res = await actions.browser_navigate(
        "https://trello.com/b/ExAmpLe1/hateem",
        new_tab=True,
        pin=False,
        reuse_existing=False,
    )
    assert res["status"] == "ok"
    assert opened == ["https://trello.com/b/ExAmpLe1/hateem"]


@pytest.mark.asyncio
async def test_browser_get_dom_elements_fallback_includes_screenshot(monkeypatch):
    seen_args = []
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _no_cdp():
        return {"status": "error", "detail": "CDP off"}

    async def _fake_screen_ui(include_screenshot: bool = False):
        seen_args.append(include_screenshot)
        return {"status": "ok", "window": "Hateem | Trello - Google Chrome", "controls": []}

    monkeypatch.setattr(actions.chrome, "get_dom_elements", _no_cdp)
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Hateem | Trello - Google Chrome")
    monkeypatch.setattr(actions, "get_screen_and_ui", _fake_screen_ui)

    res = await actions.browser_get_dom_elements()
    assert res["status"] == "ok"
    assert seen_args == [True]


@pytest.mark.asyncio
async def test_receive_loop_silences_speech_after_esc_interrupt():
    from types import SimpleNamespace
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    played = []
    transcripts = []
    audio = AudioEngine()
    audio.enqueue_playback = lambda data: played.append(data)

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=audio,
        actions=WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy")),
        on_transcript=lambda role, text: transcripts.append((role, text)),
    )
    client._turn_interrupted = True

    events = [
        SimpleNamespace(data=b"ghost-audio", server_content=None, tool_call=None),
        SimpleNamespace(
            data=None,
            server_content=SimpleNamespace(
                interrupted=False,
                interaction_status=None,
                input_transcription=None,
                output_transcription=SimpleNamespace(text="I've drafted the message."),
                turn_complete=True,
            ),
            tool_call=None,
        ),
    ]

    class _FakeSession:
        def __init__(self):
            self._done = False

        async def receive(self):
            if self._done:
                return
            self._done = True
            for ev in events:
                yield ev

    await client._receive_loop(_FakeSession())
    assert played == []
    assert transcripts == []


def test_extract_screen_text_preserves_multi_column_board_layout(monkeypatch):
    from PIL import Image
    from sylvan.windows import ocr

    board_lines = [
        {"type": "OcrText", "name": "Hateem", "x": 400, "y": 40, "rect": [50, 30, 750, 50]},
        {"type": "OcrText", "name": "Still Pending", "x": 120, "y": 100, "rect": [20, 90, 220, 110]},
        {"type": "OcrText", "name": "+ Add a card", "x": 120, "y": 140, "rect": [20, 130, 220, 150]},
        {"type": "OcrText", "name": "Working on", "x": 400, "y": 100, "rect": [300, 90, 500, 110]},
        {"type": "OcrText", "name": "+ Add a card", "x": 400, "y": 140, "rect": [300, 130, 500, 150]},
        {"type": "OcrText", "name": "Completed", "x": 690, "y": 100, "rect": [580, 90, 800, 110]},
        {"type": "OcrText", "name": "Integrations - 6Storage", "x": 690, "y": 140, "rect": [580, 130, 800, 150]},
    ]
    monkeypatch.setattr(ocr, "extract_ocr_lines", lambda _img, max_lines=250: list(board_lines))

    out = ocr.extract_screen_text(Image.new("RGB", (1000, 600), "white"))
    assert "[Column 1]\nStill Pending\n+ Add a card" in out
    assert "[Column 2]\nWorking on\n+ Add a card" in out
    assert "[Column 3]\nCompleted\nIntegrations - 6Storage" in out


def test_extract_screen_text_keeps_single_column_flat(monkeypatch):
    from PIL import Image
    from sylvan.windows import ocr

    single_col = [
        {"type": "OcrText", "name": "Line B", "x": 100, "y": 140, "rect": [50, 130, 250, 150]},
        {"type": "OcrText", "name": "Line A", "x": 100, "y": 100, "rect": [50, 90, 250, 110]},
    ]
    monkeypatch.setattr(ocr, "extract_ocr_lines", lambda _img, max_lines=250: list(single_col))

    out = ocr.extract_screen_text(Image.new("RGB", (1000, 600), "white"))
    assert "[Column" not in out
    assert out == "Line A\nLine B"


def test_find_text_in_image_prefers_inverted_exact_match_over_native_fuzzy_match(monkeypatch):
    from PIL import Image
    from sylvan.windows import ocr

    call_idx = {"n": 0}

    def _fake_extract(_raw, max_lines=200):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            # Pass 1 (native): only fuzzy 'subscribe' banner text found
            return (
                [{"type": "OcrText", "name": "subscribe for a cookie :)", "x": 862, "y": 269}],
                [{"type": "OcrWord", "name": "subscribe", "x": 862, "y": 269}],
            )
        # Pass 2 (inverted): exact 'Subscribed' pill button found
        return (
            [{"type": "OcrText", "name": "Subscribed", "x": 680, "y": 500}],
            [{"type": "OcrWord", "name": "Subscribed", "x": 680, "y": 500}],
        )

    monkeypatch.setattr(ocr, "_run_winocr", lambda _img: object())
    monkeypatch.setattr(ocr, "_extract_lines_and_words", _fake_extract)

    hit = ocr.find_text_in_image(Image.new("RGB", (1280, 720), "black"), "Subscribed")
    assert hit is not None
    assert hit["name"] == "Subscribed"
    assert (hit["x"], hit["y"]) == (680, 500)


@pytest.mark.asyncio
async def test_browser_navigate_navigates_when_selected_tab_gets_specific_subpath(monkeypatch):
    hotkeys = []
    pasted = []
    pressed = []
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _no_cdp(*_a, **_kw):
        return {"status": "error", "detail": "CDP off"}

    monkeypatch.setattr(actions.chrome, "list_tabs", _no_cdp)
    monkeypatch.setattr(actions.chrome, "navigate", _no_cdp)
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _q: "Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "(90) mrbeast - YouTube - Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.get_chrome_tabs_uia",
        lambda _m=50: [{"index": 1, "title": "(90) mrbeast - YouTube", "x": 200, "y": 20, "selected": True, "pinned": False}],
    )
    monkeypatch.setattr("sylvan.windows.actions._capture_viewport_thumb", lambda: None)
    monkeypatch.setattr("sylvan.windows.actions._wait_for_new_tab", lambda _before: True)
    monkeypatch.setattr("sylvan.windows.actions.get_chrome_address_bar_url", lambda: "youtube.com/results?search_query=mrbeast")
    monkeypatch.setattr("sylvan.windows.actions.pyautogui.hotkey", lambda *k: hotkeys.append(k))
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda t: pasted.append(t))
    monkeypatch.setattr("sylvan.windows.actions.pyautogui.press", lambda k: pressed.append(k))
    monkeypatch.setattr("sylvan.windows.actions.time.sleep", lambda _s: None)

    async def _fast_ready(**_kw):
        return {"window": "MrBeast - YouTube - Google Chrome", "page_ready": True}

    monkeypatch.setattr(actions, "_wait_for_page_ready", _fast_ready)

    res = await actions.browser_navigate("https://www.youtube.com/@MrBeast", new_tab=False, reuse_existing=True)
    assert res["status"] == "ok"
    assert hotkeys == [("ctrl", "t")]  # the search page the user has open stays
    assert pasted == ["https://www.youtube.com/@MrBeast"]
    assert "enter" in pressed


def test_uipi_block_reason_detects_elevated_window_when_open_process_token_denied(monkeypatch):
    import ctypes
    from sylvan.windows.actions import _uipi_block_reason

    monkeypatch.setattr("sylvan.windows.actions._is_process_elevated", lambda: False)

    class _FakeUser32:
        def WindowFromPoint(self, _pt):
            return 101

        def GetAncestor(self, _hwnd, _flags):
            return 202

        def GetWindowThreadProcessId(self, _hwnd, pid_ref):
            pid_ref._obj.value = 99999
            return 1

        def GetWindowTextLengthW(self, _hwnd):
            return 12

        def GetWindowTextW(self, _hwnd, buf, _n):
            buf.value = "Task Manager"
            return 12

    closed = []

    class _FakeKernel32:
        def OpenProcess(self, *_a):
            return 555

        def CloseHandle(self, h):
            closed.append(h)

    class _FakeAdvapi32:
        def OpenProcessToken(self, *_a):
            return 0  # Access Denied

    monkeypatch.setattr(ctypes.windll, "user32", _FakeUser32())
    monkeypatch.setattr(ctypes.windll, "kernel32", _FakeKernel32())
    monkeypatch.setattr(ctypes.windll, "advapi32", _FakeAdvapi32())

    reason = _uipi_block_reason(357, 448)
    assert reason is not None
    assert "Task Manager" in reason
    assert "Administrator" in reason
    assert closed == [555]


@pytest.mark.asyncio
async def test_auto_see_captures_post_click_screenshot_for_verification(monkeypatch):
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient
    from sylvan.windows.screen import ScreenCapture

    monkeypatch.setattr(
        "sylvan.live.client.capture_screen_jpeg",
        lambda *_a, **_kw: ScreenCapture(
            jpeg_bytes=b"post-click-jpeg",
            width=1280,
            height=720,
            screen_width=1920,
            screen_height=1080,
            window_title="Task Manager",
            redacted=False,
        ),
    )

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))

    async def _fake_click_text(**_kw):
        return {"status": "ok", "detail": "Clicked 'Performance'."}

    monkeypatch.setattr(actions, "click_text", _fake_click_text)
    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    res = await client._dispatch_tool("click_text", {"text_query": "Performance"})
    assert res["status"] == "ok"
    assert client._pending_screen == b"post-click-jpeg"


@pytest.mark.asyncio
async def test_browser_switch_tab_already_active_preserves_registry(monkeypatch):
    from unittest.mock import AsyncMock

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    actions.registry.update([{"id": 36, "type": "Button", "name": "Share", "x": 1800, "y": 130}], window_title="Untitled spreadsheet - Google Sheets - Google Chrome")

    monkeypatch.setattr(actions.chrome, "switch_tab", AsyncMock(return_value={"status": "error", "detail": "CDP off"}))
    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "Untitled spreadsheet - Google Sheets - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Untitled spreadsheet - Google Sheets - Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.get_chrome_tabs_uia",
        lambda _n=50: [{"index": 1, "title": "Untitled spreadsheet - Google Sheets", "x": 936, "y": 20, "selected": True}],
    )
    clicked: list[tuple[int, int]] = []
    monkeypatch.setattr("sylvan.windows.actions._human_click", lambda x, y, *_a, **_kw: clicked.append((x, y)))

    res = await actions.browser_switch_tab("Untitled spreadsheet")
    assert res["status"] == "ok"
    assert res["already_active"] is True
    assert clicked == []
    assert actions.registry.get(36) is not None


@pytest.mark.asyncio
async def test_type_into_text_search_skips_footer_ocr_hit(monkeypatch):
    from PIL import Image

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Google - Google Chrome")
    monkeypatch.setattr(
        "sylvan.windows.actions.find_editable_controls_uia",
        lambda: [{"name": "Search", "type": "ComboBox", "x": 700, "y": 420}],
    )
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: Image.new("RGB", (1920, 1080)))
    monkeypatch.setattr("sylvan.windows.actions.find_text_in_image", lambda *_a, **_kw: {"name": "Search", "type": "OcrWord", "x": 406, "y": 1042})

    clicked: list[tuple[int, int]] = []
    monkeypatch.setattr("sylvan.windows.actions._human_click", lambda x, y, *_a, **_kw: clicked.append((x, y)))
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda _t: None)
    monkeypatch.setattr("sylvan.windows.actions.pyautogui.write", lambda *_a, **_kw: None)
    monkeypatch.setattr("sylvan.windows.actions._press_key_reliable", lambda _k: None)
    monkeypatch.setattr("sylvan.windows.actions.time.sleep", lambda _s: None)

    res = await actions.type_into_text(text_query="Search", text="laptops", press_enter=True)
    assert res["status"] == "ok"
    assert clicked == [(700, 420)]


@pytest.mark.asyncio
async def test_live_client_nudges_stagnant_read_screen_text_and_delegates_complex_task(monkeypatch):
    from unittest.mock import AsyncMock
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    monkeypatch.setattr(actions, "read_screen_text", AsyncMock(return_value={"status": "ok", "text": "Same AI Overview"}))

    client = SylvanLiveClient(
        config=SylvanConfig(api_key="dummy"),
        safety=SafetyPolicy(),
        audio=AudioEngine(),
        actions=actions,
    )
    r1 = await client._dispatch_tool("read_screen_text", {})
    assert "loop_warning" not in r1
    r2 = await client._dispatch_tool("read_screen_text", {})
    assert "loop_warning" in r2

    monkeypatch.setattr(
        client.orchestrator,
        "run",
        AsyncMock(return_value={"status": "ok", "summary": "Orchestrated done", "steps": 4}),
    )
    r3 = await client._dispatch_tool("execute_complex_task", {"goal": "Find 3 laptops and make sheet"})
    assert r3["status"] == "ok"
    assert r3["summary"] == "Orchestrated done"
