"""Background mode (no pointer) and user takeover (real input pauses Sylvan)."""

from __future__ import annotations

import asyncio
import time

from sylvan.safety import SafetyPolicy
from sylvan.windows import background
from sylvan.windows.takeover import TakeoverMonitor


def test_injected_input_is_not_a_takeover():
    mon = TakeoverMonitor(idle_s=1.0)
    mon._on_move(10, 10, True)
    mon._on_move(400, 400, True)  # Sylvan's own pointer movement
    mon._on_key("a", True)
    mon._on_scroll(0, 0, 0, -1, True)
    assert not mon.user_active()


def test_physical_input_is_a_takeover_but_jitter_is_not():
    mon = TakeoverMonitor(idle_s=1.0, jitter_px=8)
    mon._on_move(100, 100, False)
    mon._on_move(103, 101, False)  # 3 px: a nudge of the desk
    assert not mon.user_active()
    mon._on_move(140, 100, False)
    assert mon.user_active()


async def test_gate_waits_for_the_user_then_resumes():
    mon = TakeoverMonitor(idle_s=0.3)
    events = []
    mon.on_change = events.append
    safety = SafetyPolicy()
    safety.takeover = mon
    mon.note_user_input()
    started = time.monotonic()
    allowed, _ = await safety.authorize("scroll", {"clicks": -1})
    assert allowed
    assert time.monotonic() - started >= 0.2  # it waited for the user to stop
    assert events == [True, False]


async def test_reads_never_wait_for_takeover():
    mon = TakeoverMonitor(idle_s=5)
    safety = SafetyPolicy()
    safety.takeover = mon
    mon.note_user_input()
    allowed, _ = await asyncio.wait_for(safety.authorize("get_current_datetime", {}), 0.5)
    assert allowed


async def test_long_takeover_stops_the_task():
    mon = TakeoverMonitor(idle_s=10, max_wait_s=0.2)
    safety = SafetyPolicy()
    safety.takeover = mon
    mon.note_user_input()
    allowed, reason = await safety.authorize("click_at", {"x": 1, "y": 1})
    assert not allowed and reason.startswith("TAKEOVER")


async def test_kill_switch_ends_a_takeover_wait():
    mon = TakeoverMonitor(idle_s=10, max_wait_s=30)
    safety = SafetyPolicy()
    safety.takeover = mon
    mon.note_user_input()

    async def kill_soon():
        await asyncio.sleep(0.15)
        safety.trigger_kill_switch()

    asyncio.create_task(kill_soon())
    allowed, reason = await asyncio.wait_for(safety.authorize("scroll", {"clicks": 1}), 2)
    assert not allowed and "kill switch" in reason.lower()


def test_disabled_takeover_never_pauses():
    mon = TakeoverMonitor(idle_s=10)
    mon.enabled = False
    mon.note_user_input()
    assert not mon.user_active()


def test_background_click_only_for_plain_left_clicks(monkeypatch):
    monkeypatch.setattr(background.STATE, "enabled", True)
    calls = []
    monkeypatch.setattr(background, "_run_with_timeout", lambda fn, t: (calls.append(1), (True, "invoke Button 'OK'"))[1])
    assert background.try_background_click(5, 5, "right", 1) is None
    assert background.try_background_click(5, 5, "left", 2) is None
    assert background.try_background_click(5, 5, "left", 1) == "invoke Button 'OK'"
    assert calls == [1]


def test_background_off_falls_through(monkeypatch):
    monkeypatch.setattr(background.STATE, "enabled", False)
    assert background.try_background_click(5, 5) is None
    assert background.try_background_set_value(5, 5, "hi", True) is False


def test_pointer_restore(monkeypatch):
    monkeypatch.setattr(background.STATE, "enabled", True)
    moved = []
    monkeypatch.setattr(background, "_cursor_pos", lambda: (11, 22))
    monkeypatch.setattr(background, "_set_cursor", lambda pos: moved.append(pos))
    with background.PointerRestore():
        pass
    assert moved == [(11, 22)]


# ---------------------------------------------------------------- claude-code (subscription CLI) provider

import json as _json

from google.genai import types as _types

from sylvan.providers import parse_model_spec, vendor_ready
from sylvan.providers import chat as _chat
from sylvan.providers import cli as _cli


class _FakeCompleted:
    def __init__(self, stdout):
        self.stdout = stdout
        self.stderr = b""
        self.returncode = 0


def _fake_exec(monkeypatch, payload):
    record: dict = {}

    def fake_run(args, **kwargs):
        record["args"] = args
        record["env"] = kwargs.get("env") or {}
        record["stdin"] = _json.loads(kwargs["input"].decode("utf-8"))
        lines = [_json.dumps({"type": "system", "subtype": "init"}), _json.dumps(payload)]
        return _FakeCompleted("\n".join(lines).encode("utf-8"))

    monkeypatch.setattr(_cli, "claude_cli_path", lambda: "claude")
    monkeypatch.setattr(_cli.subprocess, "run", fake_run)
    return record


def _scroll_config():
    decl = _types.FunctionDeclaration(
        name="scroll", description="Scroll", parameters=_types.Schema(
            type="OBJECT", properties={"clicks": _types.Schema(type="INTEGER")}, required=["clicks"]))
    return _types.GenerateContentConfig(system_instruction="be brief", tools=[_types.Tool(function_declarations=[decl])])


def test_claude_code_spec_and_readiness(monkeypatch):
    spec = parse_model_spec("claude-code:sonnet")
    assert spec.vendor == "claude-code" and spec.kind == "claude-cli"
    assert parse_model_spec("claude-subscription:haiku").vendor == "claude-code"
    monkeypatch.setenv("SYLVAN_CLAUDE_CLI", "C:/fake/claude.exe")
    assert vendor_ready("claude-code")[0]


async def test_claude_code_tool_call_round_trip(monkeypatch):
    rec = _fake_exec(monkeypatch, {"type": "result", "is_error": False, "result": "",
                                   "structured_output": {"reply": "", "tool_calls": [
                                       {"name": "scroll", "args": {"clicks": -3}},
                                       {"name": "rm_rf", "args": {}}]},
                                   "usage": {"input_tokens": 50, "output_tokens": 9}})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-leak")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-token")
    resp = await _chat.generate(parse_model_spec("claude-code:haiku"), "scroll down", _scroll_config())
    calls = resp.function_calls
    assert [c.name for c in calls] == ["scroll"]  # unknown tools are dropped
    assert calls[0].args == {"clicks": -3}
    assert "ANTHROPIC_API_KEY" not in rec["env"]  # the CLI must use its own sign-in
    assert rec["env"].get("CLAUDE_CODE_OAUTH_TOKEN") == "subscription-token"
    args = list(rec["args"])
    assert args[args.index("--tools") + 1] == "" and "--json-schema" in args and args[args.index("--model") + 1] == "haiku"
    assert "[USER] scroll down" in _json.dumps(rec["stdin"])


async def test_claude_code_error_surfaces(monkeypatch):
    _fake_exec(monkeypatch, {"type": "result", "is_error": True, "result": "Failed to authenticate"})
    import pytest

    with pytest.raises(RuntimeError, match="authenticate"):
        await _chat.generate(parse_model_spec("claude-code:sonnet"), "hi", None)


def test_slow_lookup_times_out_without_acting(monkeypatch):
    """A lookup still running at the timeout is cancelled: no late action, caller clicks for real."""
    import threading

    monkeypatch.setattr(background.STATE, "enabled", True)
    monkeypatch.setattr(background, "_INVOKE_TIMEOUT_S", 0.1)
    acted = threading.Event()
    release = threading.Event()

    def slow_find(x, y):
        release.wait(2)
        return (object(), "invoke")

    monkeypatch.setattr(background, "find_actionable", slow_find)
    monkeypatch.setattr(background, "_apply", lambda ctrl, how: acted.set())
    import types as _pytypes
    fake_ctrl_name = _pytypes.SimpleNamespace(ControlTypeName="ButtonControl", Name="x")
    monkeypatch.setattr(background, "find_actionable", lambda x, y: (release.wait(2), (fake_ctrl_name, "invoke"))[1])
    assert background.try_background_click(1, 1) is None
    release.set()
    time.sleep(0.2)
    assert not acted.is_set()


def test_typing_focus_click_is_always_physical(monkeypatch):
    from sylvan.windows import actions as _actions

    monkeypatch.setattr(background.STATE, "enabled", True)
    tried = []
    monkeypatch.setattr(background, "try_background_click", lambda *a, **k: tried.append(a) or "invoke")
    monkeypatch.setattr(_actions.pyautogui, "moveTo", lambda *a, **k: None)
    monkeypatch.setattr(_actions.pyautogui, "mouseDown", lambda *a, **k: None)
    monkeypatch.setattr(_actions.pyautogui, "mouseUp", lambda *a, **k: None)
    monkeypatch.setattr(background, "_cursor_pos", lambda: None)
    _actions._human_click(5, 5, pass_button_args=False, background_ok=False)
    assert tried == []


# ---------------------------------------------------------------- subscription usage ledger and caps

from sylvan.providers import usage as _usage


async def test_claude_code_usage_is_recorded_and_capped(monkeypatch, tmp_path):
    monkeypatch.setenv("SYLVAN_USAGE_PATH", str(tmp_path / "u.jsonl"))
    monkeypatch.setenv("SYLVAN_SUBSCRIPTION_MAX_CALLS_5H", "2")
    rec = _fake_exec(monkeypatch, {"type": "result", "is_error": False, "result": "",
                                   "structured_output": {"reply": "hi", "tool_calls": []}, "total_cost_usd": 0.004,
                                   "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 900}})
    for _ in range(2):
        await _chat.generate(parse_model_spec("claude-code:haiku"), "hello", None)
    rec.clear()
    import pytest

    with pytest.raises(RuntimeError, match="calls per 5 hours"):
        await _chat.generate(parse_model_spec("claude-code:haiku"), "hello", None)
    assert "args" not in rec  # the CLI was never started: no plan quota spent
    text = _usage.summary()
    assert "claude-code" in text and "1800" in text and "0.01" in text


def test_usage_caps_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("SYLVAN_USAGE_PATH", str(tmp_path / "u.jsonl"))
    monkeypatch.setenv("SYLVAN_SUBSCRIPTION_MAX_CALLS_5H", "0")
    monkeypatch.setenv("SYLVAN_SUBSCRIPTION_MAX_CALLS_DAY", "0")
    for _ in range(5):
        _usage.record("claude-code", "haiku", {"input_tokens": 1}, 0.0, 1.0)
    _usage.check_budget("claude-code")  # no raise
