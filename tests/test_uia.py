"""Offline tests for ElementRegistry and UIA control filtering."""

from types import SimpleNamespace

from sylvan.windows.uia import ElementRegistry, _is_meaningful_control


def test_element_registry_update_and_lookup():
    reg = ElementRegistry()
    reg.update([
        {"id": 1, "type": "Button", "name": "Add New Tab", "x": 850, "y": 24},
        {"id": 2, "type": "Document", "name": "Text Editor", "x": 500, "y": 400},
    ])

    elem = reg.get(1)
    assert elem is not None
    assert elem["name"] == "Add New Tab"
    assert elem["x"] == 850
    assert reg.get(999) is None

    by_text = reg.find_by_text("new tab")
    assert by_text is not None
    assert by_text["id"] == 1
    assert reg.find_by_text("nonexistent") is None


def test_element_registry_prefer_editable_and_window_title():
    reg = ElementRegistry()
    reg.update(
        [
            {"id": 1, "type": "OcrText", "name": "Ask", "x": 500, "y": 200},
            {"id": 2, "type": "Edit", "name": "Ask ChatGPT", "x": 500, "y": 600},
        ],
        window_title="ChatGPT - Google Chrome",
    )

    assert reg.window_title == "ChatGPT - Google Chrome"
    # Default prefers shortest match
    default_hit = reg.find_by_text("ask")
    assert default_hit is not None and default_hit["id"] == 1
    # prefer_editable prefers the Edit control over static OcrText
    edit_hit = reg.find_by_text("ask", prefer_editable=True)
    assert edit_hit is not None and edit_hit["id"] == 2


def test_element_registry_prefers_webpage_content_over_browser_toolbar():
    reg = ElementRegistry()
    reg.update(
        [
            {"id": 1, "type": "Button", "name": "Hateem. Google membership", "x": 1861, "y": 63},
            {"id": 2, "type": "OcrText", "name": "Hateem", "x": 681, "y": 345},
        ],
        window_title="Boards | Trello - Google Chrome",
    )
    hit = reg.find_by_text("Hateem", prefer_content_y=115)
    assert hit is not None and hit["id"] == 2


def test_meaningful_control_filtering():
    assert _is_meaningful_control("DocumentControl", "", SimpleNamespace()) is True
    assert _is_meaningful_control("ButtonControl", "Add New Tab", SimpleNamespace()) is True
    assert _is_meaningful_control("ButtonControl", "", SimpleNamespace()) is False
    assert _is_meaningful_control("CustomControl", "Tab", SimpleNamespace(IsKeyboardFocusable=True)) is True
    assert _is_meaningful_control("CustomControl", "Tab", SimpleNamespace(IsKeyboardFocusable=False)) is False
    assert _is_meaningful_control("ButtonControl", "Minimize Settings", SimpleNamespace()) is False
    assert _is_meaningful_control("ButtonControl", "Restore Settings", SimpleNamespace()) is False
    assert _is_meaningful_control("ButtonControl", "Close Settings", SimpleNamespace()) is False


def test_ocr_best_match_fuzzy_single_word_and_prefers_content_over_toolbar():
    from sylvan.windows.ocr import _best_match

    items = [
        {"type": "OcrWord", "name": "hateem", "x": 692, "y": 20},
        {"type": "OcrWord", "name": "Hateem", "x": 681, "y": 345},
        {"type": "OcrWord", "name": "Jalaali", "x": 120, "y": 430},
    ]

    content_hit = _best_match(items, "hateem", prefer_content_y=115)
    assert content_hit is not None and content_hit["y"] == 345

    fuzzy_hit = _best_match(items, "jai_aali")
    assert fuzzy_hit is not None and fuzzy_hit["name"] == "Jalaali"


def test_element_registry_fuzzy_single_word_fallback():
    reg = ElementRegistry()
    reg.update([
        {"id": 1, "type": "OcrText", "name": "Niggore", "x": 107, "y": 257},
        {"id": 2, "type": "OcrText", "name": "Jalaali", "x": 107, "y": 430},
    ])

    hit = reg.find_by_text("JAI_AALI")
    assert hit is not None and hit["id"] == 2


def test_word_boundary_prevents_play_matching_gameplay_in_ocr_and_uia():
    from sylvan.windows.ocr import _best_match

    ocr_items = [{"type": "OcrWord", "name": "Settings—iGameplay", "x": 687, "y": 1032}]
    assert _best_match(ocr_items, "play") is None
    ocr_items.append({"type": "OcrWord", "name": "Play Now", "x": 931, "y": 286})
    hit = _best_match(ocr_items, "play")
    assert hit is not None and hit["name"] == "Play Now"

    reg = ElementRegistry()
    reg.update([
        {"id": 1, "type": "OcrWord", "name": "Settings—iGameplay", "x": 687, "y": 1032},
    ])
    assert reg.find_by_text("Play") is None
    reg.update([
        {"id": 1, "type": "OcrWord", "name": "Settings—iGameplay", "x": 687, "y": 1032},
        {"id": 2, "type": "Button", "name": "Play Now", "x": 931, "y": 286},
    ])
    uia_hit = reg.find_by_text("Play")
    assert uia_hit is not None and uia_hit["id"] == 2


def test_overlay_and_system_window_filter():
    from sylvan.windows.uia import _is_overlay_or_system_window

    assert _is_overlay_or_system_window("[Overlay]System Vitals Compact View", 0) is True
    assert _is_overlay_or_system_window("GeForce Overlay", 0) is True
    assert _is_overlay_or_system_window("Some Widget", 0x00000020) is True  # WS_EX_TRANSPARENT
    assert _is_overlay_or_system_window("Some Widget", 0x08000000) is True  # WS_EX_NOACTIVATE
    assert _is_overlay_or_system_window("Some Widget", 0x00000080) is True  # WS_EX_TOOLWINDOW
    assert _is_overlay_or_system_window("Google Gemini - Google Chrome", 0) is False
    assert _is_overlay_or_system_window("Discord", 0) is False
