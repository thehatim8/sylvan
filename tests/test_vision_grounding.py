"""Offline unit tests for vision grounding, click accuracy fixes, and overlay filtering."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from PIL import Image

from sylvan.config import SylvanConfig
from sylvan.live.client import _build_tool_declarations
from sylvan.safety import ActionTier, SafetyPolicy
from sylvan.windows.actions import WindowsActions
from sylvan.windows.screen import encode_image_to_jpeg
from sylvan.windows.uia import ElementRegistry, _is_overlay_or_system_window
from sylvan.windows.vision_grounding import parse_grounding_response


def test_parse_grounding_response_normal_and_offset():
    raw = '{"found": true, "box_2d": [100, 200, 300, 400], "label": "Back button"}'
    res = parse_grounding_response(raw, screen_width=1920, screen_height=1080)
    assert res["status"] == "ok"
    assert res["label"] == "Back button"
    assert res["x"] == int(0.3 * 1920)
    assert res["y"] == int(0.2 * 1080)
    assert res["rect"] == [int(0.2 * 1920), int(0.1 * 1080), int(0.4 * 1920), int(0.3 * 1080)]

    # Multi-monitor offset
    res_off = parse_grounding_response(raw, screen_width=1920, screen_height=1080, offset_x=1920, offset_y=100)
    assert res_off["status"] == "ok"
    assert res_off["x"] == 1920 + int(0.3 * 1920)
    assert res_off["y"] == 100 + int(0.2 * 1080)


def test_parse_grounding_response_fenced_and_error_cases():
    fenced = '```json\n{"found": true, "box_2d": [0, 0, 100, 100], "label": "Icon"}\n```'
    res = parse_grounding_response(fenced, screen_width=1000, screen_height=1000)
    assert res["status"] == "ok"
    assert res["x"] == 50 and res["y"] == 50

    not_found = '{"found": false, "label": "No play button visible"}'
    res_nf = parse_grounding_response(not_found, screen_width=1000, screen_height=1000)
    assert res_nf["status"] == "error"

    degenerate = '{"found": true, "box_2d": [500, 200, 400, 300], "label": "Bad"}'
    res_deg = parse_grounding_response(degenerate, screen_width=1000, screen_height=1000)
    assert res_deg["status"] == "error"


@pytest.mark.asyncio
async def test_click_visual_tier1_and_privacy_blocklist(monkeypatch):
    safety = SafetyPolicy()
    assert safety.classify("click_visual", {"target": "Back"}).tier == ActionTier.TIER_1_STANDARD

    actions = WindowsActions(safety=safety, config=SylvanConfig(api_key="real-key"))
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "1Password - Vault")
    res_priv = await actions.click_visual("Unlock button")
    assert res_priv["status"] == "error"
    assert res_priv.get("redacted") is True


@pytest.mark.asyncio
async def test_click_visual_clicks_and_notifies_overlay(monkeypatch):
    clicked = []
    notified = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "YouTube - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: Image.new("RGB", (1920, 1080)))
    monkeypatch.setattr("sylvan.windows.actions.get_primary_screen_rect", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda x, y: None)

    async def _fake_locate(**kwargs):
        return {"status": "ok", "x": 64, "y": 82, "rect": [50, 70, 78, 94], "label": "Chrome Back button"}

    monkeypatch.setattr("sylvan.windows.actions.locate_visual_target", _fake_locate)

    actions = WindowsActions(
        safety=SafetyPolicy(),
        config=SylvanConfig(api_key="real-key"),
        on_click=lambda x, y: notified.append((x, y)),
    )
    res = await actions.click_visual("Chrome back arrow button")
    assert res["status"] == "ok"
    assert res["x"] == 64 and res["y"] == 82
    assert "(64, 82)" in res["detail"]
    assert clicked == [{"x": 64, "y": 82, "clicks": 1, "button": "left"}]
    assert notified == [(64, 82)]


@pytest.mark.asyncio
async def test_click_text_browser_toolbar_prefers_toolbar_button_and_visual_fallback(monkeypatch):
    reg = ElementRegistry()
    reg.update(
        [
            {"id": 1, "type": "Button", "name": "Back", "x": 22, "y": 60},
            {"id": 2, "type": "OcrText", "name": "Go back to home", "x": 600, "y": 500},
        ],
        window_title="YouTube - Google Chrome",
    )

    clicked = []
    monkeypatch.setattr("pyautogui.click", lambda **kw: clicked.append(kw))
    monkeypatch.setattr("sylvan.windows.actions._get_target_window_title", lambda: "YouTube - Google Chrome")
    monkeypatch.setattr("sylvan.windows.actions._uipi_block_reason", lambda x, y: None)
    monkeypatch.setattr("sylvan.windows.actions.grab_raw_screen", lambda: Image.new("RGB", (1920, 1080)))
    monkeypatch.setattr("sylvan.windows.actions.find_text_in_image", lambda *a, **kw: None)

    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"), registry=reg)
    res = await actions.click_text("Back")
    assert res["status"] == "ok"
    assert clicked == [{"x": 22, "y": 60, "clicks": 1, "button": "left"}]

    # When UIA/OCR misses and genai_client is present, click_text falls back to click_visual
    clicked.clear()
    monkeypatch.setattr("sylvan.windows.actions.get_active_window_summary", lambda *a, **kw: {"status": "ok", "window": "YouTube - Google Chrome", "controls": []})
    monkeypatch.setattr("sylvan.windows.actions.extract_ocr_lines", lambda *a, **kw: [])
    monkeypatch.setattr("sylvan.windows.actions.get_primary_screen_rect", lambda: (0, 0, 1920, 1080))

    async def _fake_locate(**kwargs):
        return {"status": "ok", "x": 320, "y": 420, "rect": [200, 350, 440, 490], "label": "Second video"}

    monkeypatch.setattr("sylvan.windows.actions.locate_visual_target", _fake_locate)

    actions_vis = WindowsActions(
        safety=SafetyPolicy(),
        config=SylvanConfig(api_key="dummy"),
        registry=ElementRegistry(),
        genai_client=SimpleNamespace(),
    )
    res_vis = await actions_vis.click_text("second video thumbnail")
    assert res_vis["status"] == "ok"
    assert clicked == [{"x": 320, "y": 420, "clicks": 1, "button": "left"}]


def test_encode_image_to_jpeg_default_no_grid():
    img = Image.new("RGB", (1280, 720), color=(20, 20, 20))
    jpeg_bytes, width, height = encode_image_to_jpeg(img, max_width=1280, max_height=720, quality=95)
    assert width == 1280 and height == 720
    decoded = Image.open(io.BytesIO(jpeg_bytes))
    # Top ruler tick at 500 -> (640, 6) should remain close to background (20, 20, 20), not dark-blue ruler box
    r, g, b = decoded.getpixel((640, 6))
    assert abs(r - 20) <= 3 and abs(g - 20) <= 3 and abs(b - 20) <= 3


def test_tool_declarations_use_click_visual_not_click_normalized():
    tools = _build_tool_declarations(non_blocking=False)
    names = {decl.name for decl in tools[0].function_declarations}
    assert "click_visual" in names
    assert "click_normalized" not in names


def test_overlay_filter_recognizes_click_overlay():
    assert _is_overlay_or_system_window("SylvanClickOverlay", 0) is True


def test_default_reasoning_model_is_gemini_35_flash_lite(monkeypatch):
    monkeypatch.delenv("SYLVAN_REASONING_MODEL", raising=False)
    cfg = SylvanConfig(api_key="dummy")
    assert cfg.reasoning_model_id == "gemini-3.5-flash-lite"


@pytest.mark.asyncio
async def test_locate_visual_target_times_out_cleanly():
    import asyncio
    from sylvan.windows.vision_grounding import locate_visual_target

    class _SlowModels:
        async def generate_content(self, **_kwargs):
            await asyncio.sleep(1.0)
            return SimpleNamespace(text='{"found": false}')

    slow_client = SimpleNamespace(aio=SimpleNamespace(models=_SlowModels()))
    res = await locate_visual_target(
        image=Image.new("RGB", (640, 360)),
        target="Play button",
        api_key="dummy",
        client=slow_client,
        timeout=0.05,
    )
    assert res["status"] == "error"
    assert "timed out" in res["detail"].lower()


@pytest.mark.asyncio
async def test_locate_visual_target_uses_thinking_level_minimal_and_falls_back_on_400():
    from google.genai import types
    from sylvan.windows.vision_grounding import locate_visual_target

    seen_configs = []

    class _FallbackModels:
        async def generate_content(self, **kwargs):
            cfg = kwargs.get("config")
            seen_configs.append(cfg)
            if getattr(cfg, "thinking_config", None) is not None:
                raise RuntimeError("400 INVALID_ARGUMENT: thinking not supported")
            return SimpleNamespace(text='{"found": true, "box_2d": [100, 100, 200, 200], "label": "Back"}')

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=_FallbackModels()))
    res = await locate_visual_target(
        image=Image.new("RGB", (640, 360)),
        target="Back button",
        api_key="dummy",
        client=fake_client,
    )
    assert res["status"] == "ok"
    assert len(seen_configs) == 2
    assert seen_configs[0].thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert seen_configs[1].thinking_config is None


def test_parse_grounding_response_handles_list_payload():
    raw = '[{"box_2d": [103, 61, 230, 191], "label": "blue rectangle button"}, {"found": true}]'
    res = parse_grounding_response(raw, screen_width=640, screen_height=360)
    assert res["status"] == "ok"
    assert res["label"] == "blue rectangle button"
    assert 40 <= res["x"] <= 125 and 35 <= res["y"] <= 85
