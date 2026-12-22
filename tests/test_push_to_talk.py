"""Push-to-talk key matching, the mic send order, and the speech-language setting."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from sylvan.config import SylvanConfig, parse_language_codes
from sylvan.windows.push_to_talk import (
    VK_CONTROL,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_SYSKEYDOWN,
    PushToTalk,
    format_shortcut,
    parse_shortcut,
    same_shortcut,
    shortcut_label,
)

BACKTICK, SPACE, LCTRL, LSHIFT = 0xC0, 0x20, 0xA2, 0xA0


def _ptt(spec: str = "`", key_down=lambda _vk: True):
    events: list[str] = []
    ptt = PushToTalk(spec, on_press=lambda: events.append("press"), on_release=lambda: events.append("release"),
                     is_key_down=key_down)
    return ptt, events


# ------------------------------------------------------------ parsing


def test_parse_and_format_shortcuts():
    assert parse_shortcut("`") == (frozenset(), BACKTICK)
    assert parse_shortcut("<ctrl>+<space>") == (frozenset({VK_CONTROL}), SPACE)
    assert parse_shortcut("<f8>") == (frozenset(), 0x77)
    assert format_shortcut({VK_CONTROL}, SPACE) == "<ctrl>+<space>"
    assert format_shortcut(set(), BACKTICK) == "`"
    assert shortcut_label("<ctrl>+<space>") == "Ctrl+Space"
    assert shortcut_label("`") == "`"
    assert same_shortcut("<ctrl>+<space>", "<control>+<space>")
    assert not same_shortcut("`", "<ctrl>+<space>")
    for bad in ("", "<ctrl>", "a+b", "<nope>"):
        with pytest.raises(ValueError):
            parse_shortcut(bad)


# ------------------------------------------------------------ matching


def test_single_key_press_hold_release():
    ptt, events = _ptt("`")
    assert ptt.handle(WM_KEYDOWN, BACKTICK) is True  # swallowed: no backtick typed
    assert ptt.handle(WM_KEYDOWN, BACKTICK) is True  # auto-repeat: still swallowed
    assert ptt.handle(WM_KEYDOWN, BACKTICK) is True
    assert events == ["press"]  # repeat does not re-fire
    assert ptt.handle(WM_KEYUP, BACKTICK) is True
    assert events == ["press", "release"]


def test_other_modifiers_pass_through():
    """Shift+` still types '~': different modifiers are not the shortcut."""
    ptt, events = _ptt("`")
    ptt.handle(WM_KEYDOWN, LSHIFT)
    assert ptt.handle(WM_KEYDOWN, BACKTICK) is False
    assert ptt.handle(WM_KEYUP, BACKTICK) is False
    ptt.handle(WM_KEYUP, LSHIFT)
    assert events == []
    assert ptt.handle(WM_KEYDOWN, 0x41) is False  # ordinary keys untouched


def test_injected_input_never_triggers():
    ptt, events = _ptt("`")
    assert ptt.handle(WM_KEYDOWN, BACKTICK, injected=True) is False
    assert ptt.handle(WM_KEYUP, BACKTICK, injected=True) is False
    assert events == []


def test_combo_ctrl_space_and_release_order():
    ptt, events = _ptt("<ctrl>+<space>")
    assert ptt.handle(WM_KEYDOWN, LCTRL) is False  # modifiers are never swallowed
    assert ptt.handle(WM_KEYDOWN, SPACE) is True
    assert events == ["press"]
    # Ctrl released first: talking ends right away.
    assert ptt.handle(WM_KEYUP, LCTRL) is False
    assert events == ["press", "release"]
    # The space key-up matches the swallowed key-down, so it is swallowed too.
    assert ptt.handle(WM_KEYUP, SPACE) is True
    assert events == ["press", "release"]
    # Space alone is just a space.
    assert ptt.handle(WM_KEYDOWN, SPACE) is False
    assert ptt.handle(WM_KEYUP, SPACE) is False


def test_alt_combo_uses_syskey_messages():
    ptt, events = _ptt("<alt>+`")
    ptt.handle(WM_SYSKEYDOWN, 0xA4)
    assert ptt.handle(WM_SYSKEYDOWN, BACKTICK) is True
    assert events == ["press"]


def test_stuck_modifier_is_pruned():
    """A Ctrl key-up the hook never saw must not block the plain ` shortcut forever."""
    down = {VK_CONTROL: True}
    ptt, events = _ptt("`", key_down=lambda vk: down.get(vk, False))
    ptt.handle(WM_KEYDOWN, LCTRL)
    down[VK_CONTROL] = False  # released without the hook seeing it
    assert ptt.handle(WM_KEYDOWN, BACKTICK) is True
    assert events == ["press"]


def test_capturing_and_disabled_pass_everything():
    ptt, events = _ptt("`")
    ptt.capturing = True
    assert ptt.handle(WM_KEYDOWN, BACKTICK) is False
    ptt.capturing = False
    ptt.enabled = False
    assert ptt.handle(WM_KEYDOWN, BACKTICK) is False
    assert events == []


def test_disabling_while_held_releases():
    ptt, events = _ptt("`")
    ptt.handle(WM_KEYDOWN, BACKTICK)
    ptt.enabled = False
    ptt.handle(WM_KEYUP, BACKTICK)
    assert events == ["press", "release"]


def test_owns_key_for_takeover():
    ptt, _ = _ptt("<ctrl>+<space>")
    assert ptt.owns_key(SimpleNamespace(vk=SPACE))
    assert ptt.owns_key(SimpleNamespace(value=SimpleNamespace(vk=LCTRL)))
    assert not ptt.owns_key(SimpleNamespace(vk=0x41))
    ptt.enabled = False
    assert not ptt.owns_key(SimpleNamespace(vk=SPACE))


def test_takeover_ignores_push_to_talk_key():
    from sylvan.windows.takeover import TakeoverMonitor

    mon = TakeoverMonitor(idle_s=5)
    ptt, _ = _ptt("`")
    mon.ignore_key = ptt.owns_key
    before = mon.last_user_input
    mon._on_key(SimpleNamespace(vk=BACKTICK))
    assert mon.last_user_input == before


# ------------------------------------------------------------ live client send order


class _FakeSession:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_realtime_input(self, **kw):
        if kw.get("activity_start") is not None:
            self.sent.append("start")
        elif kw.get("activity_end") is not None:
            self.sent.append("end")
        elif kw.get("audio") is not None:
            self.sent.append("audio")


def _client():
    from sylvan.audio.stream import AudioEngine
    from sylvan.live.client import SylvanLiveClient
    from sylvan.safety import SafetyPolicy
    from sylvan.windows.actions import WindowsActions

    cfg = SylvanConfig(api_key="dummy", push_to_talk=True, speech_languages=("en-US", "ur-PK"))
    client = SylvanLiveClient(config=cfg, safety=SafetyPolicy(), audio=AudioEngine(),
                              actions=WindowsActions(safety=SafetyPolicy(), config=cfg))
    client.watch_screen = False
    return client


@pytest.mark.asyncio
async def test_ptt_sends_start_audio_end_in_order():
    client = _client()
    session = _FakeSession()
    client.audio._enqueue_mic_nonblocking(b"\x01\x00" * 160)  # captured before the press: dropped
    client.ptt_press()
    assert client.audio.ptt_open is True
    for _ in range(2):
        client.audio._enqueue_mic_nonblocking(b"\x01\x00" * 160)
        await client._ptt_audio_step(session)
    client.ptt_release()
    client._ptt_release_at -= 1.0  # tail over
    await client._ptt_audio_step(session)
    assert session.sent == ["start", "audio", "audio", "end"]
    assert client.audio.ptt_open is False


@pytest.mark.asyncio
async def test_ptt_tail_keeps_last_word():
    client = _client()
    session = _FakeSession()
    client.ptt_press()
    client.audio._enqueue_mic_nonblocking(b"\x01\x00" * 160)
    await client._ptt_audio_step(session)
    client.ptt_release()
    client.audio._enqueue_mic_nonblocking(b"\x02\x00" * 160)  # arrives just after release
    await client._ptt_audio_step(session)
    assert session.sent == ["start", "audio", "audio"]


@pytest.mark.asyncio
async def test_ptt_never_wraps_zero_audio():
    client = _client()
    session = _FakeSession()
    client.ptt_press()
    await client._ptt_audio_step(session)  # no audio arrived
    client.ptt_release()
    client._ptt_release_at -= 1.0
    await client._ptt_audio_step(session)
    assert session.sent == []


@pytest.mark.asyncio
async def test_ptt_ignored_when_hands_free():
    client = _client()
    client.push_to_talk = False
    client.ptt_press()
    assert client._ptt_held is False


def test_live_config_uses_manual_turns_and_language_hints():
    from google.genai import types

    client = _client()
    cfg = client._build_live_config(types.ThinkingLevel.LOW, use_non_blocking=False)
    assert cfg.input_audio_transcription.language_codes == ["en-US", "ur-PK"]
    assert cfg.realtime_input_config.automatic_activity_detection.disabled is True

    client.push_to_talk = False
    client.config = SylvanConfig(api_key="dummy", speech_languages=())
    cfg = client._build_live_config(types.ThinkingLevel.LOW, use_non_blocking=False)
    assert not cfg.input_audio_transcription.language_codes
    assert cfg.realtime_input_config is None


# ------------------------------------------------------------ languages


def test_parse_language_codes():
    assert parse_language_codes("en-US, ur-PK") == ("en-US", "ur-PK")
    assert parse_language_codes("auto") == ()
    assert parse_language_codes("") == ()
    assert parse_language_codes("en-US;en-US  hi-IN bad_code!") == ("en-US", "hi-IN")


def test_config_reads_env(monkeypatch):
    monkeypatch.setenv("SYLVAN_SPEECH_LANGUAGES", "en-US,ur-PK")
    monkeypatch.setenv("SYLVAN_PUSH_TO_TALK", "false")
    monkeypatch.setenv("SYLVAN_PTT_KEY", "<ctrl>+<space>")
    cfg = SylvanConfig(api_key="dummy")
    assert cfg.speech_languages == ("en-US", "ur-PK")
    assert cfg.push_to_talk is False
    assert cfg.ptt_key == "<ctrl>+<space>"


@pytest.mark.asyncio
async def test_turn_session_flushes_on_release():
    """Non-Gemini voice: releasing the key ends the utterance without waiting for silence."""
    import numpy as np

    from sylvan.providers.turn_live import TurnLiveSession

    sess = TurnLiveSession("x", None, generate=None)  # type: ignore[arg-type]
    handled: list[bytes] = []

    async def _fake_handle(pcm: bytes) -> None:
        handled.append(pcm)

    sess._handle_utterance = _fake_handle  # type: ignore[method-assign]
    loud = (np.ones(1600, dtype=np.int16) * 2000).tobytes()  # 0.1 s of speech
    await sess.send_realtime_input(activity_start=object())
    for _ in range(5):
        await sess.send_realtime_input(audio=SimpleNamespace(data=loud))
    await sess.send_realtime_input(activity_end=object())
    await asyncio.sleep(0)
    assert len(handled) == 1 and len(handled[0]) >= len(loud) * 5


@pytest.mark.asyncio
async def test_ptt_press_says_connecting_until_session_is_up():
    client = _client()
    statuses: list[str] = []
    client.on_status = statuses.append
    client.ptt_press()
    client.ptt_release()
    client._connected_event.set()
    client.ptt_press()
    assert statuses == ["Connecting...", "Listening"]


def test_connect_timeout_covers_slow_handshakes():
    from sylvan.live.client import SylvanLiveClient

    # Live handshakes were measured at 3-8 s; the first attempt used to give up at 5 s.
    assert SylvanLiveClient.CONNECT_TIMEOUT_S >= 15
