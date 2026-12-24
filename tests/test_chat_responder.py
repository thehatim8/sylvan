"""Background chat responder: replies only to new messages, only in the chat window, and stops cleanly."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sylvan.agent.chat_responder import ChatResponder
from sylvan.automation import AutomationManager
from sylvan.safety import ActionTier, SafetyPolicy


def _responder(monkeypatch, decisions, idle=99.0, focus_ok=True, **kw):
    actions = SimpleNamespace(
        type_into_text=AsyncMock(return_value={"status": "ok"}),
        click_visual=AsyncMock(return_value={"status": "ok"}),
        type_text=AsyncMock(return_value={"status": "ok"}),
    )
    seq = iter(decisions)
    r = ChatResponder(
        actions, SimpleNamespace(), app="Discord", contact="Sarim", window_key="Sarim",
        decide_fn=lambda _jpeg, _ctx: next(seq), capture_fn=lambda: b"jpeg", idle_fn=lambda: idle, **kw,
    )

    async def _focus():
        return focus_ok, ""

    async def _restore(_t):
        return None

    monkeypatch.setattr(r, "_focus_chat", _focus)
    monkeypatch.setattr(r, "_restore", _restore)
    return r, actions


def _d(frm, msg, reply, chat_open=True):
    return {"chat_open": chat_open, "newest_message_from": frm, "contact_newest_message": msg,
            "input_box_text": "Message @Sarim", "reply": reply}


@pytest.mark.asyncio
async def test_replies_once_per_new_contact_message(monkeypatch):
    r, actions = _responder(monkeypatch, [
        _d("contact", "tare bndi q bni", "kuch nahi yaar, tu suna"),
        _d("contact", "tare bndi q bni", "same again"),      # same message -> no second reply
        _d("user", "", ""),                                  # our turn was last -> wait
        _d("contact", "acha theek hai", "haan chal baad mein baat karte"),
    ])
    assert await r.tick() == "replied"
    assert await r.tick() == "already_answered"
    assert await r.tick() == "waiting"
    assert await r.tick() == "replied"
    sent = [c.kwargs["text"] for c in actions.type_into_text.await_args_list]
    assert sent == ["kuch nahi yaar, tu suna", "haan chal baad mein baat karte"]
    assert all(c.kwargs["text_query"] == "Message @Sarim" and c.kwargs["press_enter"] for c in actions.type_into_text.await_args_list)


@pytest.mark.asyncio
async def test_never_types_when_wrong_chat_window_or_user_busy(monkeypatch):
    r, actions = _responder(monkeypatch, [_d("contact", "hi", "hello", chat_open=False)])
    assert await r.tick() == "wrong_chat"
    r2, actions2 = _responder(monkeypatch, [_d("contact", "hi", "hello")], focus_ok=False)
    assert await r2.tick() == "window_missing"
    r3, actions3 = _responder(monkeypatch, [_d("contact", "hi", "hello")], idle=0.5)
    assert await r3.tick() == "user_busy"
    for a in (actions, actions2, actions3):
        assert a.type_into_text.await_count == 0


@pytest.mark.asyncio
async def test_opening_message_then_reply_cap(monkeypatch):
    r, actions = _responder(
        monkeypatch,
        [_d("user", "", ""), _d("contact", "m1", "r1"), _d("contact", "m2", "r2"), _d("contact", "m3", "r3")],
        opening_message="kya ker raha hai", max_replies=2,
    )
    task = SimpleNamespace(runs_completed=0)
    await r.run(task, 0.0, lambda: False)
    sent = [c.kwargs["text"] for c in actions.type_into_text.await_args_list]
    assert sent == ["kya ker raha hai", "r1", "r2"]  # stopped at the reply cap


@pytest.mark.asyncio
async def test_responder_is_stoppable_via_automation_manager(monkeypatch):
    r, _ = _responder(monkeypatch, [_d("user", "", "")] * 1000)
    mgr = AutomationManager(actions=SimpleNamespace(), safety=SafetyPolicy())
    res = mgr.start_runner("Chat with Sarim", "chat_responder", lambda t, stop: r.run(t, 0.01, stop), 0.01)
    assert res["status"] == "ok" and mgr.list_tasks()
    await asyncio.sleep(0.05)
    assert mgr.stop_task("sarim")["stopped"] == 1
    await asyncio.sleep(0.02)
    assert not mgr.list_tasks()


def test_blind_repeated_send_automations_are_refused():
    actions = SimpleNamespace(type_text=AsyncMock(), press_hotkey=AsyncMock(), scroll=AsyncMock())
    mgr = AutomationManager(actions=actions, safety=SafetyPolicy())
    res = mgr.start_task("reply", "type_text", {"text": "sahi hai", "press_enter": True}, 10, 10)
    assert res["status"] == "error" and "start_chat_responder" in res["detail"]
    assert mgr.start_task("enter", "press_hotkey", {"keys": ["enter"]}, 10)["status"] == "error"


def test_chat_responder_needs_one_approval():
    d = SafetyPolicy().classify("start_chat_responder", {"contact": "Sarim", "app": "Discord"})
    assert d.tier == ActionTier.TIER_2_TOAST_CONFIRM and "Sarim" in d.detail


def test_draft_mode_only_removes_enter_and_never_rewrites_text():
    from sylvan.agent.intent import DraftGuard

    args, _ = DraftGuard().apply("type_into_text", {"text_query": "Message...", "text": "hey dont send the message", "press_enter": True}, True)
    assert args == {"text_query": "Message...", "text": "hey dont send the message", "press_enter": False}
