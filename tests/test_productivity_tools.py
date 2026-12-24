"""Offline unit tests for Sylvan's web research and productivity tools."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sylvan.config import SylvanConfig
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions


@pytest.mark.asyncio
async def test_web_search_parses_grounding_metadata_sources():
    safety = SafetyPolicy()
    config = SylvanConfig(api_key="dummy")

    fake_resp = SimpleNamespace(
        text="1. Lenovo ThinkBook 16 - ₹74,990 (4.5/5)\n2. ASUS Vivobook 16 - ₹69,990 (4.4/5)",
        candidates=[
            SimpleNamespace(
                grounding_metadata=SimpleNamespace(
                    grounding_chunks=[
                        SimpleNamespace(web=SimpleNamespace(title="Amazon India", uri="https://amazon.in/dp/B001")),
                        SimpleNamespace(web=SimpleNamespace(title="Flipkart", uri="https://flipkart.com/laptop1")),
                        SimpleNamespace(web=SimpleNamespace(title="Duplicate", uri="https://amazon.in/dp/B001")),
                    ]
                )
            )
        ],
    )
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=AsyncMock(return_value=fake_resp))
        )
    )

    actions = WindowsActions(safety=safety, config=config, genai_client=fake_client)
    res = await actions.web_search("best laptops under 80000 in India", max_results=5)

    assert res["status"] == "ok"
    assert "Lenovo ThinkBook 16" in res["summary"]
    assert len(res["sources"]) == 2
    assert res["sources"][0] == {"title": "Amazon India", "url": "https://amazon.in/dp/B001"}
    assert res["sources"][1] == {"title": "Flipkart", "url": "https://flipkart.com/laptop1"}


@pytest.mark.asyncio
async def test_browser_get_url_uses_cdp_then_uia_fallback(monkeypatch):
    safety = SafetyPolicy()
    actions = WindowsActions(safety=safety, config=SylvanConfig(api_key="dummy"))

    monkeypatch.setattr(
        actions.chrome,
        "get_url",
        AsyncMock(return_value={"status": "ok", "url": "https://docs.google.com/spreadsheets/d/abc", "title": "Laptops"}),
    )
    res_cdp = await actions.browser_get_url()
    assert res_cdp["status"] == "ok"
    assert res_cdp["url"] == "https://docs.google.com/spreadsheets/d/abc"

    monkeypatch.setattr(
        actions.chrome,
        "get_url",
        AsyncMock(return_value={"status": "error", "detail": "CDP off"}),
    )
    monkeypatch.setattr("sylvan.windows.actions.get_chrome_address_bar_url", lambda: "docs.google.com/spreadsheets/d/xyz")
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "Laptops - Google Chrome")

    res_uia = await actions.browser_get_url()
    assert res_uia["status"] == "ok"
    assert res_uia["source"] == "uia"
    assert res_uia["url"] == "https://docs.google.com/spreadsheets/d/xyz"


@pytest.mark.asyncio
async def test_fill_spreadsheet_sanitizes_tsv_and_returns_url(monkeypatch):
    safety = SafetyPolicy()
    actions = WindowsActions(safety=safety, config=SylvanConfig(api_key="dummy"))

    pasted_payloads: list[str] = []
    hotkeys: list[tuple[str, ...]] = []

    monkeypatch.setattr("sylvan.windows.actions._bring_window_to_front", lambda _t: "Google Sheets")
    monkeypatch.setattr("sylvan.windows.actions._press_key_reliable", lambda _k: None)
    monkeypatch.setattr("sylvan.windows.actions.pyautogui.hotkey", lambda *keys: hotkeys.append(keys))
    monkeypatch.setattr("sylvan.windows.actions._paste_preserving_clipboard", lambda txt: pasted_payloads.append(txt))
    monkeypatch.setattr("sylvan.windows.actions.time.sleep", lambda _s: None)
    monkeypatch.setattr(actions, "browser_navigate", AsyncMock(return_value={"status": "ok", "window": "Untitled spreadsheet"}))
    monkeypatch.setattr(actions, "type_into_text", AsyncMock(return_value={"status": "ok"}))
    monkeypatch.setattr(actions, "browser_get_url", AsyncMock(return_value={"status": "ok", "url": "https://docs.google.com/spreadsheets/d/123"}))

    res = await actions.fill_spreadsheet(
        headers=["Name", "Price\tINR", "Rating", "Link"],
        rows=[["Lenovo\nThinkBook", "74990", "4.5", "https://example.com/1"]],
        title="Top Laptops",
        open_new_sheet=True,
    )

    assert res["status"] == "ok"
    assert res["rows_written"] == 2
    assert res["url"] == "https://docs.google.com/spreadsheets/d/123"
    assert ("ctrl", "home") in hotkeys
    # Data is pasted first; the rename (File > Rename via menu search) comes after.
    assert pasted_payloads[0] == "Name\tPrice INR\tRating\tLink\nLenovo ThinkBook\t74990\t4.5\thttps://example.com/1"
    assert "Rename" in pasted_payloads[1:] and "Top Laptops" in pasted_payloads[1:]


@pytest.mark.asyncio
async def test_compose_gmail_builds_encoded_url(monkeypatch):
    safety = SafetyPolicy()
    actions = WindowsActions(safety=safety, config=SylvanConfig(api_key="dummy"))

    nav_mock = AsyncMock(return_value={"status": "ok", "window": "Gmail - Google Chrome"})
    monkeypatch.setattr(actions, "browser_navigate", nav_mock)

    res = await actions.compose_gmail(
        to="samplenam@example.com",
        subject="Top 3 Laptops",
        body="Here is the sheet:\nhttps://docs.google.com/spreadsheets/d/123",
    )

    assert res["status"] == "ok"
    called_url = nav_mock.call_args.kwargs["url"]
    assert called_url.startswith("https://mail.google.com/mail/?")
    assert "to=samplenam%40example.com" in called_url
    assert "su=Top+3+Laptops" in called_url
    assert "view=cm" in called_url


@pytest.mark.asyncio
async def test_write_in_notepad_creates_unique_file_and_launches(monkeypatch, tmp_path):
    safety = SafetyPolicy()
    actions = WindowsActions(safety=safety, config=SylvanConfig(api_key="dummy"))

    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    launched: list[list[str]] = []
    monkeypatch.setattr("sylvan.windows.actions.subprocess.Popen", lambda cmd: launched.append(cmd))

    res1 = await actions.write_in_notepad("Hello Script", filename="laptop_video.txt")
    assert res1["status"] == "ok"
    p1 = Path(res1["path"])
    assert p1 == desktop / "laptop_video.txt"
    assert p1.read_text(encoding="utf-8") == "Hello Script"

    p1.write_text("the user's own changes", encoding="utf-8")
    res2 = await actions.write_in_notepad("Second Script", filename="laptop_video")
    assert res2["status"] == "ok"
    p2 = Path(res2["path"])
    assert p2 == desktop / "laptop_video_2.txt"
    assert p2.read_text(encoding="utf-8") == "Second Script"
    assert launched == [["notepad.exe", str(p1)], ["notepad.exe", str(p2)]]
