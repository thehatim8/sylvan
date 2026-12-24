"""Screen capture, Set-of-Mark annotation, and privacy-blocklist filtering."""

from __future__ import annotations

import ctypes
import io
from dataclasses import dataclass
from typing import Any, Iterable, Optional

import mss
from PIL import Image, ImageDraw, ImageFont


@dataclass(frozen=True)
class ScreenCapture:
    """Result of capturing the primary Windows display."""

    jpeg_bytes: Optional[bytes]
    width: int
    height: int
    screen_width: int
    screen_height: int
    redacted: bool
    window_title: str


def get_active_window_title() -> str:
    """Return the title of the current foreground window on Windows."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()
    except Exception:
        return ""


def is_sensitive_window(title: str, blocklist: Iterable[str]) -> bool:
    """Return True if the window title matches any privacy blocklist entry."""
    if not title:
        return False
    lowered = title.lower()
    return any(entry.lower() in lowered for entry in blocklist)


def annotate_som(
    image: Image.Image,
    controls: Iterable[dict[str, Any]],
    screen_width: int,
    screen_height: int,
) -> Image.Image:
    """Draw numbered Set-of-Mark badges onto a copy of the resized screenshot."""
    if screen_width <= 0 or screen_height <= 0:
        return image
    annotated = image.copy()
    draw = ImageDraw.Draw(annotated)
    font = ImageFont.load_default()
    scale_x = annotated.width / float(screen_width)
    scale_y = annotated.height / float(screen_height)

    for ctrl in controls:
        elem_id = ctrl.get("id")
        cx = ctrl.get("x")
        cy = ctrl.get("y")
        if elem_id is None or cx is None or cy is None:
            continue
        px = max(8, min(annotated.width - 18, int(cx * scale_x)))
        py = max(8, min(annotated.height - 14, int(cy * scale_y)))
        label = str(elem_id)
        pad_w = 5 + len(label) * 6
        box = [px - 4, py - 7, px + pad_w, py + 7]
        draw.rectangle(box, fill=(220, 38, 38), outline=(255, 255, 255), width=1)
        draw.text((px - 1, py - 6), label, fill=(255, 255, 255), font=font)

    return annotated


def draw_coordinate_grid(image: Image.Image) -> Image.Image:
    """Overlay faint 0-1000 guide lines and edge ruler ticks so visual clicks are pinpoint-accurate."""
    w, h = image.size
    if w < 100 or h < 100:
        return image
    base = image.convert("RGBA")
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    # Faint major guide lines at 200, 400, 600, 800
    for frac in (0.2, 0.4, 0.6, 0.8):
        gx = int(w * frac)
        gy = int(h * frac)
        draw.line([(gx, 0), (gx, h)], fill=(0, 220, 255, 55), width=1)
        draw.line([(0, gy), (w, gy)], fill=(0, 220, 255, 55), width=1)

    # Crisp 0-1000 ruler labels every 100 units along top & left edges
    for val in range(100, 1000, 100):
        tx = int(w * (val / 1000.0))
        label = str(val)
        draw.rectangle([tx - 11, 2, tx + 11, 14], fill=(15, 23, 42, 185))
        draw.text((tx - 9, 3), label, fill=(125, 211, 252, 230), font=font)

        ty = int(h * (val / 1000.0))
        draw.rectangle([2, ty - 6, 24, ty + 6], fill=(15, 23, 42, 185))
        draw.text((4, ty - 5), label, fill=(125, 211, 252, 230), font=font)

    return Image.alpha_composite(base, overlay).convert("RGB")


def encode_image_to_jpeg(
    image: Image.Image,
    max_width: int = 1280,
    max_height: int = 720,
    quality: int = 70,
    controls: Optional[Iterable[dict[str, Any]]] = None,
    screen_width: Optional[int] = None,
    screen_height: Optional[int] = None,
    draw_grid: bool = False,
) -> tuple[bytes, int, int]:
    """Resize an image, optionally draw 0-1000 ruler + SoM badges, and encode as JPEG."""
    src_w, src_h = image.size
    rgb = image.convert("RGB")
    rgb.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
    if draw_grid:
        rgb = draw_coordinate_grid(rgb)
    if controls:
        rgb = annotate_som(
            rgb,
            controls=controls,
            screen_width=screen_width or src_w,
            screen_height=screen_height or src_h,
        )
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue(), rgb.width, rgb.height


def get_primary_screen_rect() -> tuple[int, int, int, int]:
    """Return (left, top, width, height) for the primary monitor."""
    try:
        with mss.mss() as sct:
            monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            left = int(monitor.get("left", 0))
            top = int(monitor.get("top", 0))
            width = int(monitor.get("width", 0))
            height = int(monitor.get("height", 0))
            if width > 0 and height > 0:
                return (left, top, width, height)
    except Exception:
        pass
    try:
        user32 = ctypes.windll.user32
        width = int(user32.GetSystemMetrics(0) or 1920)
        height = int(user32.GetSystemMetrics(1) or 1080)
        return (0, 0, width, height)
    except Exception:
        return (0, 0, 1920, 1080)


def grab_raw_screen() -> Image.Image:
    """Capture the primary monitor as a full-resolution PIL RGB Image."""
    with mss.mss() as sct:
        monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(monitor)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


_BROWSER_TITLE_ENDS = ("google chrome", "microsoft edge", "microsoft\u200b edge", "brave")


def is_browser_title(title: str) -> bool:
    return title.lower().endswith(_BROWSER_TITLE_ENDS)


def window_picture_rect(hwnd: int, title: str) -> Optional[tuple[int, int, int, int]]:
    """Screen rect to photograph for a window; for a browser only its page (no tabs, bookmarks or address).

    None when a browser's page area can't be found: these pictures get sent to people, so open tabs must not slip in.
    """
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    if is_browser_title(title):
        from sylvan.windows.uia import find_page_rect

        best = find_page_rect(hwnd)
        if best is None:
            return None
    else:
        rect = wintypes.RECT()
        # DWMWA_EXTENDED_FRAME_BOUNDS: the visible edge, without the invisible border GetWindowRect includes.
        if ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect)) != 0:
            user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
        best = (rect.left, rect.top, rect.right, rect.bottom)
    # Stay on the desktop: a maximised window's frame hangs a few pixels over the edge.
    vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
    vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
    left, top = max(best[0], vx), max(best[1], vy)
    right, bottom = min(best[2], vx + vw), min(best[3], vy + vh)
    return (left, top, right, bottom) if right - left > 20 and bottom - top > 20 else None


def grab_rect(rect: tuple[int, int, int, int]) -> Image.Image:
    left, top, right, bottom = rect
    with mss.mss() as sct:
        raw = sct.grab({"left": left, "top": top, "width": right - left, "height": bottom - top})
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def capture_screen_jpeg(
    max_width: int = 1280,
    max_height: int = 720,
    quality: int = 70,
    privacy_blocklist: Iterable[str] = (),
    controls: Optional[Iterable[dict[str, Any]]] = None,
) -> ScreenCapture:
    """Capture the primary monitor as a resized (and optional SoM-annotated) JPEG."""
    title = get_active_window_title()
    if is_sensitive_window(title, privacy_blocklist):
        return ScreenCapture(
            jpeg_bytes=None,
            width=0,
            height=0,
            screen_width=0,
            screen_height=0,
            redacted=True,
            window_title=title,
        )

    img = grab_raw_screen()

    screen_w, screen_h = img.size
    jpeg_bytes, width, height = encode_image_to_jpeg(
        img,
        max_width=max_width,
        max_height=max_height,
        quality=quality,
        controls=controls,
        screen_width=screen_w,
        screen_height=screen_h,
    )
    return ScreenCapture(
        jpeg_bytes=jpeg_bytes,
        width=width,
        height=height,
        screen_width=screen_w,
        screen_height=screen_h,
        redacted=False,
        window_title=title,
    )
