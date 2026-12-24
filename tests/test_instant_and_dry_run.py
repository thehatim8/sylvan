"""Instant (no-model) commands and dry-run mode."""

from __future__ import annotations

import pytest

from sylvan.agent.instant import InstantCommands, describe
from sylvan.config import SylvanConfig
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions


@pytest.mark.parametrize("text,expected", [
    ("scroll down", [("scroll", {"clicks": -5})]),
    ("Scroll up a bit.", [("scroll", {"clicks": 2})]),
    ("please scroll down 10", [("scroll", {"clicks": -10})]),
    ("next tab", [("press_hotkey", {"keys": ["ctrl", "tab"]})]),
    ("Sylvan, new tab please", [("press_hotkey", {"keys": ["ctrl", "t"]})]),
    ("press control shift t", [("press_hotkey", {"keys": ["ctrl", "shift", "t"]})]),
    ("press ctrl+f5", [("press_hotkey", {"keys": ["ctrl", "f5"]})]),
    ("hit enter", [("press_hotkey", {"keys": ["enter"]})]),
    ("zoom in", [("press_hotkey", {"keys": ["ctrl", "="]})]),
    ("volume up", [("media_control", {"action": "volume_up"})]),
    ("set volume to 30%", [("media_control", {"action": "set_volume", "level": 30})]),
    ("pause", [("media_control", {"action": "play_pause"})]),
    ("minimize the window", [("window_action", {"action": "minimize"})]),
    ('type "see you at 5, ok"', [("type_text", {"text": "see you at 5, ok"})]),
    ("type hello world", [("type_text", {"text": "hello world"})]),
    ("open notepad", [("open_application", {"target": "notepad"})]),
    ("launch spotify", [("open_application", {"target": "spotify"})]),
])
def test_instant_matches(text, expected):
    assert InstantCommands().match(text) == expected


@pytest.mark.parametrize("text", [
    "open chrome and go to youtube",
    "scroll down until you find the pricing table",
    "what does this button do",
    "type an email to my boss",
    "open my latest invoice",
    "press the big blue button",
    "how do I zoom in",
    "close everything",
    "",
])
def test_instant_leaves_tasks_to_the_model(text):
    assert InstantCommands().match(text) is None


def test_again_repeats_recent_scroll_only():
    inst = InstantCommands()
    assert inst.match("again") is None  # nothing to repeat
    inst.match("scroll down 6")
    assert inst.match("again") == [("scroll", {"clicks": -6})]
    assert inst.match("a little more") == [("scroll", {"clicks": -3})]
    inst._last_scroll_at -= 60
    assert inst.match("again") is None  # too long ago


def test_describe():
    assert describe([("press_hotkey", {"keys": ["ctrl", "t"]})]) == "press ctrl+t"
    assert describe([("scroll", {"clicks": -5})]) == "scroll down 5"


async def test_dry_run_simulates_actions_but_allows_reads():
    safety = SafetyPolicy()
    safety.dry_run = True
    allowed, reason = await safety.authorize("scroll", {"clicks": -3})
    assert not allowed and reason.startswith("DRY RUN:")
    assert (await safety.authorize("get_current_datetime", {}))[0] is True
    assert (await safety.authorize("think_through", {"task": "x"}))[0] is True


async def test_dry_run_action_returns_dry_run_status(monkeypatch):
    import sylvan.windows.actions as actions_mod

    safety = SafetyPolicy()
    safety.dry_run = True
    acts = WindowsActions(safety=safety, config=SylvanConfig(api_key="", api_keys=(), proxy_url=""))
    monkeypatch.setattr(actions_mod.pyautogui, "scroll", lambda *_a, **_k: pytest.fail("must not scroll"))
    res = await acts.scroll(-3)
    assert res["status"] == "dry_run"
    assert "Nothing was executed" in res["detail"]


async def test_dry_run_never_hides_a_kill_switch():
    safety = SafetyPolicy()
    safety.dry_run = True
    safety.trigger_kill_switch()
    allowed, reason = await safety.authorize("scroll", {"clicks": 1})
    assert not allowed and "kill switch" in reason.lower()
