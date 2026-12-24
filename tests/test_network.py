"""IPv4-first resolution, transient network retries, and the Gemini-search quota pause."""

from __future__ import annotations

import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sylvan import net
from sylvan.config import SylvanConfig
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions

V6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:4860::1", 443, 0, 0))
V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.217.0.1", 443))


def test_prefer_ipv4_returns_only_ipv4_when_there_is_any(monkeypatch):
    answers = {"dual.example": [V6, V4, V6], "v6only.example": [V6]}
    monkeypatch.setattr(net, "_ORIGINAL_GETADDRINFO", lambda host, *a, **k: answers[host])
    monkeypatch.setattr(net, "_installed", False)
    monkeypatch.setattr(socket, "getaddrinfo", socket.getaddrinfo)
    assert net.prefer_ipv4(True) is True
    assert [r[0] for r in socket.getaddrinfo("dual.example", 443)] == [socket.AF_INET]
    assert [r[0] for r in socket.getaddrinfo("v6only.example", 443)] == [socket.AF_INET6]
    assert net.prefer_ipv4(False) is False
    assert [r[0] for r in socket.getaddrinfo("dual.example", 443)][0] == socket.AF_INET6


def test_prefer_ipv4_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(net, "_installed", False)
    monkeypatch.setattr(socket, "getaddrinfo", socket.getaddrinfo)
    monkeypatch.setenv("SYLVAN_PREFER_IPV4", "false")
    assert net.prefer_ipv4() is False


def test_transient_network_errors():
    class ConnectError(Exception):
        pass

    assert net.is_transient_network_error(ConnectError(""))
    assert net.is_transient_network_error(RuntimeError("Server disconnected without sending a response"))
    assert not net.is_transient_network_error(RuntimeError("400 INVALID_ARGUMENT"))


@pytest.mark.asyncio
async def test_agent_retries_a_stalled_connection_once():
    from sylvan.agent.executor import TaskOrchestrator

    class ConnectError(Exception):
        pass

    calls = {"n": 0}

    async def _gen(**_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectError("")
        return "ok-response"

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=_gen))))
    cfg = SylvanConfig(api_key="k1", api_keys=("k1",))
    orch = TaskOrchestrator(config=cfg, safety=SafetyPolicy(), actions=WindowsActions(safety=SafetyPolicy(), config=cfg),
                            genai_client_getter=lambda: client)
    assert await orch._generate_step([]) == "ok-response"
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_search_skips_gemini_after_a_quota_error(monkeypatch):
    import sylvan.providers.search as search

    monkeypatch.setattr(search, "search_web", AsyncMock(return_value=[{"title": "t", "url": "https://x", "snippet": "s"}]))
    gen = AsyncMock(side_effect=RuntimeError("429 RESOURCE_EXHAUSTED"))
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy", api_keys=("dummy",)))
    actions.genai_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=gen)))
    first = await actions.web_search("weather Murree")
    second = await actions.web_search("restaurants Murree")
    assert first["status"] == second["status"] == "ok"
    assert gen.await_count == 1  # the second search went straight to the fallback
    assert "paused" in second["detail"]


@pytest.mark.parametrize("err", ["503 UNAVAILABLE. The model is overloaded.", "500 INTERNAL. An internal error occurred."])
def test_server_errors_are_transient(err):
    assert net.is_transient_error(RuntimeError(err))
    assert not net.is_transient_error(RuntimeError("400 INVALID_ARGUMENT"))


@pytest.mark.asyncio
async def test_agent_first_step_survives_an_overloaded_model():
    """The step-0 failures: the first model call errors twice, the task still starts."""
    from sylvan.agent.executor import TaskOrchestrator

    calls = {"n": 0}

    async def _gen(**_kw):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("503 UNAVAILABLE. The model is overloaded. Please try again later.")
        return "ok-response"

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=_gen))))
    cfg = SylvanConfig(api_key="k1", api_keys=("k1",))
    orch = TaskOrchestrator(config=cfg, safety=SafetyPolicy(), actions=WindowsActions(safety=SafetyPolicy(), config=cfg),
                            genai_client_getter=lambda: client)
    assert await orch._generate_step([]) == "ok-response"
    assert calls["n"] == 3


def test_loop_watchdog_logs_the_blocking_code(caplog):
    import asyncio
    import logging
    import time

    from sylvan import loopwatch

    logger = logging.getLogger("test.loopwatch")

    def blocking_call():
        time.sleep(loopwatch.BLOCK_S + 1.2)

    async def main():
        loopwatch._started = False
        assert loopwatch.start_loop_watchdog(logger)
        await asyncio.sleep(0.6)
        blocking_call()
        await asyncio.sleep(1.2)

    with caplog.at_level(logging.WARNING, logger="test.loopwatch"):
        asyncio.run(main())
    text = caplog.text
    assert "LOOP_BLOCKED:" in text and "blocking_call" in text
    assert "LOOP_BLOCKED_END" in text


@pytest.mark.asyncio
async def test_slow_tab_lookup_is_skipped_not_waited_on(monkeypatch, caplog):
    import logging
    import time as _time

    import sylvan.windows.actions as A

    monkeypatch.setattr(A, "_bring_window_to_front", lambda *_a, **_k: True)
    monkeypatch.setattr(A, "get_chrome_tabs_uia", lambda *_a, **_k: _time.sleep(0.6) or [])
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="k1", api_keys=("k1",)))
    monkeypatch.setattr(actions, "NAV_LOOKUP_TIMEOUT_S", 0.1)
    monkeypatch.setattr(actions.chrome, "list_tabs", AsyncMock(return_value={"status": "error", "detail": "off"}))
    monkeypatch.setattr(actions.chrome, "get_url", AsyncMock(return_value={"status": "error", "detail": "off"}))
    monkeypatch.setattr(actions.chrome, "navigate", AsyncMock(return_value={"status": "ok", "detail": "navigated"}))
    with caplog.at_level(logging.WARNING, logger="sylvan.live"):
        t = _time.monotonic()
        res = await actions.browser_navigate("https://www.google.com/maps/dir/Lahore/Murree")
    assert res["status"] == "ok" and _time.monotonic() - t < 0.5
    assert "NAV_SLOW: tab lookup gave up" in caplog.text
