"""Fixes from a real failed run (Lahore -> Murree trip): search fallback, unread results, tab reuse, rate limits."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sylvan.agent.intent import DraftGuard, UnreadResultsGuard
from sylvan.config import SylvanConfig
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions, same_site, tab_title_matches_site

# ------------------------------------------------------------ tab reuse


@pytest.mark.parametrize("title,terms,expected", [
    ("Hateem's Daily Progress Report - Google Sheets - Pinned", ["google"], False),  # the real bug
    ("Google", ["google"], True),
    ("Report - Google Sheets", ["google sheets", "sheets"], True),
    ("(3) WhatsApp", ["whatsapp"], True),
    ("Board | Trello", ["trello"], True),
    ("Mountain Pictures | Download Free Images & Stock Photos on Unsplash", ["unsplash"], True),
    ("Inbox (9,133) - someone@gmail.com - Gmail", ["gmail", "mail.google"], True),
    ("Microsoft Teams", ["microsoft"], False),
    ("Murree Day Trip - Google Slides", ["google"], False),
    ("Discord | #general | My Server", ["discord"], True),
    ("Instagram \u2022 Direct", ["instagram"], True),
    ("Someone (@x) \u2022 Instagram photos and videos", ["instagram"], False),
    ("best laptops in Pakistan - Google Search", ["google"], False),
])
def test_tab_title_matches_site(title, terms, expected):
    assert tab_title_matches_site(title, terms) is expected


def test_same_site_uses_host_not_substring():
    assert not same_site("https://docs.google.com/spreadsheets/d/1", "https://www.google.com")
    assert same_site("https://www.google.com/search?q=x", "https://google.com")
    assert not same_site("https://docs.google.com/document/d/1", "https://docs.google.com/spreadsheets")
    assert same_site("https://docs.google.com/spreadsheets/d/1", "https://docs.google.com/spreadsheets/d/2")


# ------------------------------------------------------------ unread search results


def test_leaving_unread_search_is_refused_once():
    g = UnreadResultsGuard()
    g.note("type_into_element", {"text": "Lahore to Murree distance", "press_enter": True}, {"status": "ok"}, "Search")
    msg = g.check("browser_navigate")
    assert msg and "Lahore to Murree distance" in msg
    assert g.check("browser_navigate") is None  # second attempt goes through


def test_reading_clears_and_enter_hotkey_counts():
    g = UnreadResultsGuard()
    g.note("type_into_element", {"text": "weather Murree", "press_enter": False}, {"status": "ok"}, "Search")
    g.note("press_hotkey", {"keys": ["enter"]}, {"status": "ok"}, "Search")
    assert g.check("browser_navigate")
    g = UnreadResultsGuard()
    g.note("browser_type", {"text": "restaurants Murree", "press_enter": True}, {"status": "ok"}, "Search Google or type a URL")
    g.note("read_screen_text", {}, {"status": "ok"}, "")
    assert g.check("browser_navigate") is None


def test_message_boxes_titles_and_failures_do_not_count():
    g = UnreadResultsGuard()
    g.note("type_into_text", {"text": "hey", "press_enter": True}, {"status": "ok"}, "Type a message")
    g.note("type_into_element", {"text": "x", "press_enter": True}, {"status": "error"}, "Search")
    g.note("type_into_text", {"text": "Murree Day Trip", "press_enter": True}, {"status": "ok"}, "Rename")
    assert g.check("browser_navigate") is None
    assert g.check("click_text") is None


def test_title_rename_after_search_is_not_a_search():
    """search -> read -> rename the Slides title with Enter -> go to Calendar: nothing to refuse."""
    g = UnreadResultsGuard()
    g.note("type_into_element", {"text": "restaurants Murree", "press_enter": True}, {"status": "ok"}, "Search")
    g.note("read_screen_text", {}, {"status": "ok"}, "Search")
    g.note("click_text", {"text_query": "Untitled presentation"}, {"status": "ok"}, "Search")
    g.note("type_text", {"text": "Murree Day Trip", "press_enter": True}, {"status": "ok"}, "Search")
    g.note("press_hotkey", {"keys": ["enter"]}, {"status": "ok"}, "Search")
    assert g.check("browser_navigate") is None


def test_draft_guard_reads_browser_type_element_label():
    """browser_type(element_id=...) into Google's 'Search' box must keep Enter in draft mode."""
    registry = SimpleNamespace(get=lambda i: {"name": "Search"} if i == 12 else None)
    args, refusal = DraftGuard().apply("browser_type", {"element_id": 12, "text": "q", "press_enter": True}, True, registry)
    assert refusal is None and args["press_enter"] is True
    args, _ = DraftGuard().apply("browser_type", {"element_id": 99, "text": "hey", "press_enter": True}, True, registry)
    assert args["press_enter"] is False  # unknown field: treated as a message box


# ------------------------------------------------------------ web_search fallback


def _actions_with_gemini(side_effect):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    actions.genai_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=side_effect)))
    )
    return actions


ROWS = [{"title": "Murree 10-Day Weather | AccuWeather", "url": "https://www.accuweather.com/x", "snippet": "Forecast"}]


@pytest.mark.asyncio
async def test_web_search_falls_back_when_quota_is_used_up(monkeypatch):
    import sylvan.providers.search as search

    monkeypatch.setattr(search, "search_web", AsyncMock(return_value=ROWS))
    actions = _actions_with_gemini(RuntimeError("429 RESOURCE_EXHAUSTED"))
    res = await actions.web_search("weather Murree Saturday")
    assert res["status"] == "ok" and res["fallback"] is True
    assert res["sources"][0]["url"] == "https://www.accuweather.com/x"
    assert "READ the page" in res["detail"]


@pytest.mark.asyncio
async def test_web_search_falls_back_on_timeout(monkeypatch):
    import asyncio

    import sylvan.providers.search as search

    async def _slow(**_kw):
        await asyncio.sleep(5)

    monkeypatch.setattr(search, "search_web", AsyncMock(return_value=ROWS))
    actions = _actions_with_gemini(_slow)
    monkeypatch.setattr(WindowsActions, "WEB_SEARCH_TIMEOUT_S", 0.05)
    res = await actions.web_search("restaurants Murree")
    assert res["status"] == "ok" and "timed out" in res["detail"]


@pytest.mark.asyncio
async def test_web_search_reports_both_failures(monkeypatch):
    import sylvan.providers.search as search

    monkeypatch.setattr(search, "search_web", AsyncMock(side_effect=RuntimeError("offline")))
    actions = _actions_with_gemini(RuntimeError("429 quota"))
    res = await actions.web_search("x")
    assert res["status"] == "error" and "offline" in res["detail"] and "google.com/search" in res["detail"]


# ------------------------------------------------------------ rate limits in the agent


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", [("k1",), ("k1", "k2"), ("k1", "k2", "k3")])
async def test_agent_waits_out_rate_limit_instead_of_failing(keys):
    """Every key 429s: try each backup key, then wait once and retry, instead of failing the task."""
    from sylvan.agent.executor import TaskOrchestrator

    rotations = max(1, len(keys) - 1)
    failures = 1 + rotations  # the first call plus one per backup key
    calls = {"n": 0}

    async def _gen(**_kw):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return "ok-response"

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=_gen))))
    cfg = SylvanConfig(api_key="k1", api_keys=keys)
    rotated: list[str] = []
    orch = TaskOrchestrator(config=cfg, safety=SafetyPolicy(), actions=WindowsActions(safety=SafetyPolicy(), config=cfg),
                            genai_client_getter=lambda: client, rotate_key_fn=lambda r: rotated.append(r) or True)
    assert await orch._generate_step([]) == "ok-response"
    assert calls["n"] == failures + 1 and len(rotated) == rotations
