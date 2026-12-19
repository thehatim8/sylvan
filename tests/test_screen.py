"""Offline tests for screen resizing and privacy blocklist."""

from PIL import Image, ImageDraw

from sylvan.windows.ocr import find_text_in_image
from sylvan.windows.screen import encode_image_to_jpeg, is_sensitive_window


def test_encode_image_to_jpeg_caps_resolution():
    img = Image.new("RGB", (2560, 1440), color=(30, 60, 90))
    controls = [{"id": 1, "x": 1280, "y": 720}, {"id": 2, "x": 200, "y": 100}]
    jpeg_bytes, width, height = encode_image_to_jpeg(
        img, max_width=1280, max_height=720, quality=70, controls=controls
    )

    assert len(jpeg_bytes) > 0
    assert width <= 1280
    assert height <= 720
    assert width == 1280 and height == 720


def test_privacy_blocklist_detection():
    blocklist = ("1password", "incognito", "windows security")
    assert is_sensitive_window("1Password - Vault", blocklist) is True
    assert is_sensitive_window("New Tab - Google Chrome (Incognito)", blocklist) is True
    assert is_sensitive_window("Visual Studio Code", blocklist) is False


def test_dark_mode_ocr_finds_subscribed_over_banner():
    img = Image.new("RGB", (600, 200), color=(15, 15, 15))
    draw = ImageDraw.Draw(img)
    draw.text((20, 20), "subscribe for a cookie", fill=(200, 200, 200), font_size=24)
    draw.rounded_rectangle([40, 100, 220, 150], radius=20, fill=(45, 45, 45))
    draw.text((60, 112), "Subscribed", fill=(245, 245, 245), font_size=24)

    hit = find_text_in_image(img, "Subscribed")
    assert hit is not None
    assert hit["name"].lower() == "subscribed"
    assert 40 <= hit["x"] <= 220 and 100 <= hit["y"] <= 150


def test_ocr_fuzzy_token_overlap_handles_garbled_placeholder():
    from sylvan.windows.ocr import _best_match

    items = [
        {"type": "OcrText", "name": "Chats", "x": 100, "y": 100},
        {"type": "OcrText", "name": "b'pe a message", "x": 700, "y": 960},
    ]
    hit = _best_match(items, "type a message")
    assert hit is not None
    assert hit["name"] == "b'pe a message"


def test_draw_coordinate_grid_preserves_size_and_draws_ruler_ticks():
    from sylvan.windows.screen import draw_coordinate_grid

    img = Image.new("RGB", (1280, 720), color=(20, 20, 20))
    gridded = draw_coordinate_grid(img)
    assert gridded.size == (1280, 720)
    # Top ruler tick at 500 -> x = 640, y = 6 should differ from background (20, 20, 20)
    assert gridded.getpixel((640, 6)) != (20, 20, 20)
