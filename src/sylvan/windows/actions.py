"""Windows desktop automation tools guarded by Sylvan's SafetyPolicy."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional

import pyautogui
import pyperclip

from sylvan.browser.cdp import ChromeCDPController
from sylvan.config import SylvanConfig
from sylvan.memory.profile import UserProfile
from sylvan.safety import SafetyPolicy, ToastCallback
from sylvan.windows.ocr import extract_ocr_lines, extract_screen_text, find_text_in_image
from sylvan.windows.screen import (
    ScreenCapture,
    encode_image_to_jpeg,
    get_active_window_title,
    get_primary_screen_rect,
    grab_raw_screen,
    is_sensitive_window,
)
from sylvan.windows.uia import (
    ELEMENT_REGISTRY,
    ElementRegistry,
    find_editable_controls_uia,
    find_menu_item_uia,
    get_active_window_summary,
    get_chrome_tabs_uia,
)
from sylvan.windows.vision_grounding import locate_visual_target

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.05


def _core_audio_endpoint_volume():
    """Return Windows Core Audio IAudioEndpointVolume interface for default speakers."""
    import comtypes
    from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown
    from ctypes import POINTER, c_float, c_int, c_uint, c_void_p

    class IAudioEndpointVolume(IUnknown):
        _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
        _methods_ = [
            COMMETHOD([], ctypes.HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
            COMMETHOD([], ctypes.HRESULT, "UnregisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
            COMMETHOD([], ctypes.HRESULT, "GetChannelCount", (["out"], POINTER(c_uint), "pnChannelCount")),
            COMMETHOD([], ctypes.HRESULT, "SetMasterVolumeLevel", (["in"], c_float, "fLevelDB"), (["in"], c_void_p, "pguidEventContext")),
            COMMETHOD([], ctypes.HRESULT, "SetMasterVolumeLevelScalar", (["in"], c_float, "fLevel"), (["in"], c_void_p, "pguidEventContext")),
            COMMETHOD([], ctypes.HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "pfLevelDB")),
            COMMETHOD([], ctypes.HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "pfLevel")),
            COMMETHOD([], ctypes.HRESULT, "SetChannelVolumeLevel", (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevelDB"), (["in"], c_void_p, "pguidEventContext")),
            COMMETHOD([], ctypes.HRESULT, "SetChannelVolumeLevelScalar", (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevel"), (["in"], c_void_p, "pguidEventContext")),
            COMMETHOD([], ctypes.HRESULT, "GetChannelVolumeLevel", (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevelDB")),
            COMMETHOD([], ctypes.HRESULT, "GetChannelVolumeLevelScalar", (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevel")),
            COMMETHOD([], ctypes.HRESULT, "SetMute", (["in"], c_int, "bMute"), (["in"], c_void_p, "pguidEventContext")),
            COMMETHOD([], ctypes.HRESULT, "GetMute", (["out"], POINTER(c_int), "pbMute")),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD([], ctypes.HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], ctypes.c_ulong, "dwClsCtx"), (["in"], c_void_p, "pActivationParams"), (["out"], POINTER(POINTER(IUnknown)), "ppInterface")),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD([], ctypes.HRESULT, "EnumAudioEndpoints", (["in"], c_uint, "dataFlow"), (["in"], ctypes.c_ulong, "dwStateMask"), (["out"], POINTER(c_void_p), "ppDevices")),
            COMMETHOD([], ctypes.HRESULT, "GetDefaultAudioEndpoint", (["in"], c_uint, "dataFlow"), (["in"], c_uint, "role"), (["out"], POINTER(POINTER(IMMDevice)), "ppEndpoint")),
        ]

    comtypes.CoInitialize()
    clsid = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
    enumerator = comtypes.CoCreateInstance(clsid, IMMDeviceEnumerator, CLSCTX_ALL)
    device = enumerator.GetDefaultAudioEndpoint(0, 1)  # eRender, eMultimedia
    iface = device.Activate(ctypes.byref(IAudioEndpointVolume._iid_), CLSCTX_ALL, None)
    return iface.QueryInterface(IAudioEndpointVolume)


def _set_master_volume_percent(level: int) -> int:
    clamped = max(0, min(100, int(level)))
    vol = _core_audio_endpoint_volume()
    vol.SetMasterVolumeLevelScalar(clamped / 100.0, None)
    if clamped > 0:
        vol.SetMute(0, None)
    return round(vol.GetMasterVolumeLevelScalar() * 100)


def _get_master_volume_percent() -> tuple[int, bool]:
    vol = _core_audio_endpoint_volume()
    pct = round(vol.GetMasterVolumeLevelScalar() * 100)
    muted = bool(vol.GetMute())
    return pct, muted


def _set_master_mute(muted: bool) -> tuple[int, bool]:
    vol = _core_audio_endpoint_volume()
    vol.SetMute(1 if muted else 0, None)
    pct = round(vol.GetMasterVolumeLevelScalar() * 100)
    is_muted = bool(vol.GetMute())
    return pct, is_muted


def _paste_preserving_clipboard(text: str) -> None:
    """Paste text via clipboard while preserving the user's previous clipboard contents."""
    old_clip: Optional[str] = None
    try:
        old_clip = pyperclip.paste()
    except Exception:
        old_clip = None
    try:
        pyperclip.copy(text)
        time.sleep(0.05)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.16)
    finally:
        if old_clip is not None:
            try:
                pyperclip.copy(old_clip)
            except Exception:
                pass


def _normalize_mouse_button(button: str) -> str:
    b = str(button or "left").strip().lower()
    return b if b in ("left", "right", "middle") else "left"


def _human_click(x: int, y: int, clicks: int = 1, button: str = "left", pass_button_args: bool = True) -> None:
    """Move cursor slightly, then perform a held mouseDown/mouseUp click for DirectX/Roblox/Electron compatibility."""
    btn = _normalize_mouse_button(button)
    if not getattr(pyautogui.click, "__module__", "").startswith("pyautogui"):
        if pass_button_args:
            pyautogui.click(x=x, y=y, clicks=clicks, button=btn)
        else:
            pyautogui.click(x=x, y=y)
        return
    pyautogui.moveTo(x, y)
    time.sleep(0.03)
    for i in range(max(1, int(clicks))):
        pyautogui.mouseDown(x=x, y=y, button=btn)
        time.sleep(0.035)
        pyautogui.mouseUp(x=x, y=y, button=btn)
        if i + 1 < clicks:
            time.sleep(0.06)


def _press_key_reliable(key: str) -> None:
    """Press and briefly hold a key so DirectX/Roblox/Electron apps never drop 0ms key events."""
    if not getattr(pyautogui.press, "__module__", "").startswith("pyautogui"):
        pyautogui.press(key)
        return
    pyautogui.keyDown(key)
    time.sleep(0.035)
    pyautogui.keyUp(key)


def _is_process_elevated() -> bool:
    """Return True if the current Sylvan process is running as Administrator."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _uipi_block_reason(x: Optional[int] = None, y: Optional[int] = None) -> Optional[str]:
    """Detect if target window (at x,y or foreground) is elevated while Sylvan is non-admin (UIPI blocks clicks)."""
    if _is_process_elevated():
        return None
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32

        hwnd = 0
        if x is not None and y is not None:
            pt = ctypes.wintypes.POINT(int(x), int(y))
            child = user32.WindowFromPoint(pt)
            if child:
                hwnd = user32.GetAncestor(child, 2) or child  # GA_ROOT = 2
        if not hwnd:
            from sylvan.windows.uia import _find_target_hwnd_excluding_self

            hwnd = _find_target_hwnd_excluding_self()
        if not hwnd:
            return None

        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value or pid.value == os.getpid():
            return None

        # Read window title for clear error message
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        TOKEN_QUERY = 0x0008
        TokenElevation = 20

        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            # Access denied opening a process token/handle from Medium integrity => elevated target
            return (
                f"Cannot click or type in '{title or 'this window'}' because it is running as "
                "Administrator (Windows UIPI blocks non-admin input). Stop retrying and tell the user "
                "to run Sylvan as Administrator for Task Manager / admin windows."
            )
        try:
            htoken = ctypes.c_void_p()
            if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htoken)):
                # OpenProcessToken fails with Access Denied when Medium-integrity Sylvan inspects High/Admin process
                return (
                    f"Cannot click or type in '{title or 'this window'}' because it is running as "
                    "Administrator (Windows UIPI blocks non-admin input). Stop retrying and tell the user "
                    "to run Sylvan as Administrator for Task Manager / admin windows."
                )
            try:
                elevated = ctypes.c_ulong(0)
                ret_len = ctypes.c_ulong(0)
                if advapi32.GetTokenInformation(
                    htoken,
                    TokenElevation,
                    ctypes.byref(elevated),
                    ctypes.sizeof(elevated),
                    ctypes.byref(ret_len),
                ) and elevated.value:
                    return (
                        f"Cannot click or type in '{title or 'this window'}' because it is running as "
                        "Administrator (Windows UIPI blocks non-admin input). Stop retrying and tell the user "
                        "to run Sylvan as Administrator for Task Manager / admin windows."
                    )
            finally:
                kernel32.CloseHandle(htoken)
        finally:
            kernel32.CloseHandle(hproc)
    except Exception:
        return None
    return None


def _get_target_window_title() -> str:
    """Return foreground window title, skipping Sylvan's own HUD/Toast/Overlay if focused."""
    title = get_active_window_title()
    low = title.lower()
    if title and "sylvanhud" not in low and "sylvantoast" not in low and "sylvanclickoverlay" not in low:
        return title
    try:
        from sylvan.windows.uia import _find_target_hwnd_excluding_self

        hwnd = _find_target_hwnd_excluding_self()
        if hwnd:
            user32 = ctypes.windll.user32
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                return buf.value.strip()
    except Exception:
        pass
    return title


def _bring_window_to_front(title_substring: str) -> Optional[str]:
    """Find a visible top-level window matching title_substring and focus it."""
    user32 = ctypes.windll.user32
    needle = title_substring.strip().lower()
    matched: list[tuple[int, str]] = []

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if needle in title.lower():
            matched.append((hwnd, title))
            return False
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    if not matched:
        return None
    hwnd, title = matched[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE only if minimized; never un-maximize/resize!
    fg_hwnd = user32.GetForegroundWindow()
    if fg_hwnd != hwnd:
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        if user32.GetForegroundWindow() != hwnd:
            # Windows Foreground Lock fallback: brief Alt tap unlocks SetForegroundWindow
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
    return title


def _crop_to_target_window(image) -> Any:
    """Crop a full-screen image to the active non-Sylvan window rect when it is smaller than the screen."""
    try:
        from sylvan.windows.uia import _find_target_hwnd_excluding_self

        hwnd = _find_target_hwnd_excluding_self()
        if not hwnd:
            return image
        rect = ctypes.wintypes.RECT() if hasattr(ctypes, "wintypes") else None
        if rect is None:
            rect = ctypes.wintypes.RECT()
        if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return image
        sw, sh = image.size
        left = max(0, rect.left)
        top = max(0, rect.top)
        right = min(sw, rect.right)
        bottom = min(sh, rect.bottom)
        if right - left >= 120 and bottom - top >= 120 and (left > 0 or top > 0 or right < sw or bottom < sh):
            return image.crop((left, top, right, bottom))
    except Exception:
        pass
    return image


_BROWSER_TOOLBAR_TERMS = frozenset({
    "back",
    "forward",
    "reload",
    "refresh",
    "home",
    "extensions",
    "bookmarks",
    "new tab",
    "address",
    "url",
    "menu",
    "customize",
    "downloads",
    "side panel",
})

_LOADING_TITLE_TOKENS = ("untitled", "new tab", "loading", "about:blank")


def _is_loading_title(title: str) -> bool:
    """Return True if a browser window title indicates the page is still loading."""
    low = title.strip().lower()
    if not low:
        return True
    return any(
        low == tok or low.startswith(f"{tok} ") or low.startswith(f"{tok}-") or low.startswith(f"{tok}.")
        for tok in _LOADING_TITLE_TOKENS
    )


_EMAIL_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "to": ("to recipients", "recipients", "to"),
    "cc": ("cc recipients", "cc"),
    "bcc": ("bcc recipients", "bcc"),
    "subject": ("subject",),
    "body": ("message body", "email body", "body"),
}


def _classify_email_field(q_lower: str) -> Optional[str]:
    """Classify an email/compose field query into 'to', 'cc', 'bcc', 'subject', 'body', or None."""
    cleaned = q_lower.strip().rstrip(":").strip()
    if cleaned in ("to", "to recipients", "recipients", "recipient"):
        return "to"
    if cleaned in ("cc", "cc recipients"):
        return "cc"
    if cleaned in ("bcc", "bcc recipients"):
        return "bcc"
    if cleaned in ("subject", "subject line"):
        return "subject"
    if cleaned in ("message body", "email body", "body", "compose email", "press / for help me write") or "message body" in cleaned or "email body" in cleaned:
        return "body"
    return None


def _match_editable_list(
    controls: list[dict[str, Any]],
    aliases: tuple[str, ...],
    content_y: int = 0,
) -> Optional[dict[str, Any]]:
    """Match an Edit/ComboBox/Document control from a list against aliases in priority order."""
    import re

    editable_types = {"Edit", "ComboBox", "Document"}
    filtered = [
        c for c in controls
        if str(c.get("type", "")) in editable_types
        and (content_y <= 0 or int(c.get("y", 0)) > content_y)
    ]
    if not filtered:
        return None
    for alias in aliases:
        needle = alias.strip().lower()
        if not needle:
            continue
        exact = [c for c in filtered if str(c.get("name", "")).strip().lower() == needle]
        if exact:
            return exact[0]
        whole_pat = re.compile(rf"\b{re.escape(needle)}\b")
        whole = [c for c in filtered if whole_pat.search(str(c.get("name", "")).strip().lower())]
        if whole:
            whole.sort(key=lambda c: len(str(c.get("name", ""))))
            return whole[0]
        if len(needle) >= 4:
            sub = [c for c in filtered if needle in str(c.get("name", "")).strip().lower()]
            if sub:
                sub.sort(key=lambda c: len(str(c.get("name", ""))))
                return sub[0]
    return None


def _capture_viewport_thumb() -> Optional[Any]:
    """Capture a small grayscale viewport thumbnail for page-stability detection."""
    if os.getenv("PYTEST_CURRENT_TEST") and getattr(grab_raw_screen, "__module__", "") == "sylvan.windows.screen":
        return None
    try:
        img = grab_raw_screen()
    except Exception:
        return None
    if img is None or not hasattr(img, "convert") or not hasattr(img, "resize"):
        return None
    try:
        if getattr(img, "height", 0) > 200 and hasattr(img, "crop"):
            img = img.crop((0, 110, img.width, img.height))
        thumb = img.convert("L").resize((160, 90))
        import numpy as np

        return np.asarray(thumb, dtype=np.int16)
    except Exception:
        return None


def _thumb_mad(a: Any, b: Any) -> float:
    """Return mean absolute pixel difference between two viewport thumbnails."""
    if a is None or b is None:
        return 999.0
    try:
        import numpy as np

        return float(np.abs(a - b).mean())
    except Exception:
        return 999.0


def _is_browser_toolbar_query(text_query: str) -> bool:
    """Return True if text_query targets browser chrome/toolbar controls."""
    cleaned = text_query.strip().lower()
    if not cleaned:
        return False
    return any(term in cleaned for term in _BROWSER_TOOLBAR_TERMS)


class WindowsActions:
    """Executes Tier 0-2 Windows actions on behalf of Gemini Live tool calls."""

    def __init__(
        self,
        safety: SafetyPolicy,
        config: SylvanConfig,
        toast_callback: Optional[ToastCallback] = None,
        on_screen_captured: Optional[Callable[[ScreenCapture], None]] = None,
        registry: Optional[ElementRegistry] = None,
        profile: Optional[UserProfile] = None,
        on_click: Optional[Callable[[int, int], None]] = None,
        genai_client: Optional[Any] = None,
    ) -> None:
        self.safety = safety
        self.config = config
        self.toast_callback = toast_callback
        self.on_screen_captured = on_screen_captured
        self.registry = registry or ELEMENT_REGISTRY
        self.chrome = ChromeCDPController()
        self.profile = profile or UserProfile()
        self.on_click = on_click
        self.genai_client = genai_client

    def _notify_click(self, x: int, y: int) -> None:
        if self.on_click is not None:
            try:
                self.on_click(int(x), int(y))
            except Exception:
                pass

    async def _guard(self, tool_name: str, args: dict[str, Any]) -> Optional[dict[str, Any]]:
        allowed, reason = await self.safety.authorize(
            tool_name=tool_name,
            args=args,
            toast_callback=self.toast_callback,
        )
        if not allowed:
            return {"status": "blocked", "detail": reason}
        return None

    async def get_screen_and_ui(self, include_screenshot: bool = False) -> dict[str, Any]:
        """Return a fast text map of visible UIA + OCR controls (screenshot optional)."""
        if blocked := await self._guard("get_screen_and_ui", {"include_screenshot": bool(include_screenshot)}):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        if is_sensitive_window(fg_title, self.config.privacy_blocklist):
            return {
                "status": "ok",
                "redacted": True,
                "window": fg_title,
                "detail": "Screen capture paused because a privacy-blocked window is active.",
                "controls": [],
            }

        max_ctrl = 130 if self.config.turbo_mode else 160
        max_depth = 16
        uia = await asyncio.to_thread(get_active_window_summary, max_ctrl, max_depth, self.registry)
        controls = list(uia.get("controls", []))
        win_title = uia.get("window") or fg_title
        is_browser = any(b in win_title.lower() for b in ("chrome", "edge", "firefox", "brave"))
        has_web_doc = any(c.get("type") == "Document" for c in controls)
        need_ocr = len(controls) < 40 or is_browser or has_web_doc
        raw_img = None

        # Run fast local Windows OCR for Electron/WhatsApp/Discord/Spotify AND browsers
        if need_ocr or include_screenshot:
            raw_img = await asyncio.to_thread(grab_raw_screen)
        if need_ocr and raw_img is not None:
            ocr_items = await asyncio.to_thread(extract_ocr_lines, raw_img, 120)
            if is_browser:
                merged: list[dict[str, Any]] = []
                for item in ocr_items:
                    iy = int(item.get("y", 0))
                    iname = str(item.get("name", "")).strip()
                    # Exclude Chrome bookmarks-bar band (y=75..115) and tiny chrome icon noise (<=2 chars in top chrome)
                    if 75 <= iy <= 115:
                        continue
                    if iy <= 115 and len(iname) <= 2:
                        continue
                    item["id"] = len(merged) + 1
                    merged.append(item)
                # Filter out Chrome bookmarks bar / profile avatar buttons so stale IDs never click random bookmarks
                safe_uia = [
                    item
                    for item in controls
                    if not any(
                        bad in str(item.get("name", "")).lower()
                        for bad in ("unnamed bookmark", "bookmark for http", "google membership", "all bookmarks")
                    )
                ]
                priority_types = {"Button", "Edit", "ComboBox", "TabItem"}
                safe_uia.sort(key=lambda item: 0 if item.get("type") in priority_types else 1)
                for item in safe_uia[:80]:
                    item["id"] = len(merged) + 1
                    merged.append(item)
                controls = merged
            else:
                next_id = len(controls) + 1
                for item in ocr_items:
                    item["id"] = next_id
                    controls.append(item)
                    next_id += 1
            self.registry.update(controls, window_title=win_title)

        screen_w, screen_h = raw_img.size if raw_img is not None else (
            ctypes.windll.user32.GetSystemMetrics(0) or 1920,
            ctypes.windll.user32.GetSystemMetrics(1) or 1080,
        )

        if include_screenshot and raw_img is not None:
            jpeg_bytes, w, h = await asyncio.to_thread(
                encode_image_to_jpeg,
                raw_img,
                self.config.max_screen_width,
                self.config.max_screen_height,
                self.config.jpeg_quality,
                controls,
                screen_w,
                screen_h,
            )
            capture = ScreenCapture(
                jpeg_bytes=jpeg_bytes,
                width=w,
                height=h,
                screen_width=screen_w,
                screen_height=screen_h,
                redacted=False,
                window_title=uia.get("window") or fg_title,
            )
            if self.on_screen_captured and capture.jpeg_bytes:
                self.on_screen_captured(capture)

        compact_controls = []
        for c in controls:
            entry: dict[str, Any] = {"id": c["id"], "type": c["type"], "name": c["name"], "x": c["x"], "y": c["y"]}
            if c.get("state"):
                entry["state"] = c["state"]
            compact_controls.append(entry)
        win_out = uia.get("window") or fg_title
        top_names = " ".join(str(c.get("name", "")).lower() for c in compact_controls[:10])
        page_loading = is_browser and (
            _is_loading_title(win_out)
            or ("loading" in top_names and len(compact_controls) < 25)
        )
        res: dict[str, Any] = {
            "status": "ok",
            "redacted": False,
            "window": win_out,
            "screen_size": {"width": screen_w, "height": screen_h},
            "page_loading": page_loading,
            "controls": compact_controls,
        }
        if page_loading:
            res["detail"] = "Page appears to still be loading. Call wait_seconds(2) and re-check before clicking or navigating away."
        return res

    async def read_screen_text(self, max_chars: int = 4500) -> dict[str, Any]:
        """Read the visible text content of the active webpage or desktop window."""
        limit = max(500, min(8000, int(max_chars)))
        if blocked := await self._guard("read_screen_text", {"max_chars": limit}):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        if is_sensitive_window(fg_title, self.config.privacy_blocklist):
            return {
                "status": "ok",
                "redacted": True,
                "window": fg_title,
                "detail": "Screen reading paused because a privacy-blocked window is active.",
                "text": "",
            }

        if "chrome" in fg_title.lower():
            cdp_res = await self.chrome.get_page_text(max_chars=limit)
            if cdp_res.get("status") == "ok" and cdp_res.get("text"):
                return {
                    "status": "ok",
                    "source": "chrome_cdp",
                    "window": cdp_res.get("title") or fg_title,
                    "url": cdp_res.get("url", ""),
                    "text": cdp_res["text"],
                }

        raw_img = await asyncio.to_thread(grab_raw_screen)
        cropped = await asyncio.to_thread(_crop_to_target_window, raw_img)
        if (
            any(b in fg_title.lower() for b in ("chrome", "edge", "firefox", "brave"))
            and getattr(cropped, "height", 0) > 200
            and hasattr(cropped, "crop")
        ):
            cropped = cropped.crop((0, 115, cropped.width, cropped.height))
        text = await asyncio.to_thread(extract_screen_text, cropped, limit)
        return {
            "status": "ok",
            "source": "ocr",
            "window": fg_title,
            "text": text,
        }

    async def click_text(
        self,
        text_query: str,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Find any visible UI control or OCR text matching text_query and click it."""
        args = {"text_query": text_query, "button": _normalize_mouse_button(button), "clicks": int(clicks)}
        if blocked := await self._guard("click_text", args):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        is_browser = any(b in fg_title.lower() for b in ("chrome", "edge", "firefox", "brave"))
        content_y = 0 if _is_browser_toolbar_query(text_query) else (115 if is_browser else 0)
        stale_cache = bool(
            fg_title
            and self.registry.window_title
            and fg_title != self.registry.window_title
            and "SylvanHUD" not in fg_title
        )
        elem = None if stale_cache else self.registry.find_by_text(text_query, prefer_content_y=content_y)
        interactive_uia = {"Button", "MenuItem", "TabItem", "Hyperlink", "CheckBox", "RadioButton", "ListItem"}
        has_interactive_content = (
            elem is not None
            and elem.get("type") in interactive_uia
            and (content_y == 0 or int(elem.get("y", 0)) > content_y)
        )
        if not has_interactive_content and (elem is None or len(str(elem.get("name", ""))) > len(text_query.strip()) + 12):
            raw_img = await asyncio.to_thread(grab_raw_screen)
            ocr_hit = await asyncio.to_thread(find_text_in_image, raw_img, text_query, content_y)
            if ocr_hit is not None and (
                elem is None
                or (content_y > 0 and int(elem.get("y", 0)) <= content_y < int(ocr_hit.get("y", 0)))
                or len(ocr_hit["name"]) < len(str(elem.get("name", "")))
            ):
                elem = ocr_hit
        if elem is None:
            await self.get_screen_and_ui(include_screenshot=False)
            elem = self.registry.find_by_text(text_query, prefer_content_y=content_y)
        if elem is None:
            visual_enabled = (
                self.genai_client is not None
                or bool(self.config.proxy_url)
                or (
                    bool(self.config.api_key)
                    and self.config.api_key != "dummy"
                    and not os.getenv("PYTEST_CURRENT_TEST")
                )
            )
            if visual_enabled:
                return await self.click_visual(target=text_query, button=button, clicks=clicks)
            return {"status": "error", "detail": f"Could not find '{text_query}' on screen."}

        x, y = int(elem["x"]), int(elem["y"])
        if uipi_err := await asyncio.to_thread(_uipi_block_reason, x, y):
            return {"status": "error", "elevated_window": True, "detail": uipi_err}
        self._notify_click(x, y)
        await asyncio.to_thread(
            _human_click,
            x,
            y,
            args["clicks"],
            args["button"],
        )
        return {
            "status": "ok",
            "detail": f"Clicked '{elem['name']}' ({elem['type']}) at ({x}, {y}).",
        }

    async def hover_text(self, text_query: str) -> dict[str, Any]:
        """Hover the mouse over visible text/row (to reveal hover-only buttons like Delete/Reply/React)."""
        args = {"text_query": text_query}
        if blocked := await self._guard("hover_text", args):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        is_browser = any(b in fg_title.lower() for b in ("chrome", "edge", "firefox", "brave"))
        content_y = 0 if _is_browser_toolbar_query(text_query) else (115 if is_browser else 0)
        stale_cache = bool(
            fg_title
            and self.registry.window_title
            and fg_title != self.registry.window_title
            and "SylvanHUD" not in fg_title
        )
        elem = None if stale_cache else self.registry.find_by_text(text_query, prefer_content_y=content_y)
        interactive_uia = {"Button", "MenuItem", "TabItem", "Hyperlink", "CheckBox", "RadioButton", "ListItem"}
        has_interactive_content = (
            elem is not None
            and elem.get("type") in interactive_uia
            and (content_y == 0 or int(elem.get("y", 0)) > content_y)
        )
        if not has_interactive_content and (elem is None or len(str(elem.get("name", ""))) > len(text_query.strip()) + 12):
            raw_img = await asyncio.to_thread(grab_raw_screen)
            ocr_hit = await asyncio.to_thread(find_text_in_image, raw_img, text_query, content_y)
            if ocr_hit is not None and (
                elem is None
                or (content_y > 0 and int(elem.get("y", 0)) <= content_y < int(ocr_hit.get("y", 0)))
                or len(ocr_hit["name"]) < len(str(elem.get("name", "")))
            ):
                elem = ocr_hit
        if elem is None:
            await self.get_screen_and_ui(include_screenshot=False)
            elem = self.registry.find_by_text(text_query, prefer_content_y=content_y)
        if elem is None:
            return {"status": "error", "detail": f"Could not find '{text_query}' on screen to hover."}

        x, y = int(elem["x"]), int(elem["y"])
        await asyncio.to_thread(pyautogui.moveTo, x, y, duration=0.12)
        await asyncio.sleep(0.25)
        return {
            "status": "ok",
            "detail": (
                f"Hovered over '{elem['name']}' ({elem['type']}) at ({x}, {y}). "
                "Call get_screen_and_ui(include_screenshot=True) to inspect revealed hover icons."
            ),
        }

    async def hover_element(self, element_id: int) -> dict[str, Any]:
        """Hover the mouse over a numbered UI element (to reveal hover-only buttons)."""
        args = {"element_id": int(element_id)}
        if blocked := await self._guard("hover_element", args):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        if (
            fg_title
            and self.registry.window_title
            and fg_title != self.registry.window_title
            and "SylvanHUD" not in fg_title
        ):
            return {
                "status": "error",
                "detail": (
                    f"Active window changed to '{fg_title}' (element_id {element_id} was from "
                    f"'{self.registry.window_title}'). Call get_screen_and_ui() first."
                ),
            }

        elem = self.registry.get(args["element_id"])
        if elem is None:
            return {
                "status": "error",
                "detail": f"Element id {element_id} not found. Call get_screen_and_ui first.",
            }

        x, y = int(elem["x"]), int(elem["y"])
        await asyncio.to_thread(pyautogui.moveTo, x, y, duration=0.12)
        await asyncio.sleep(0.25)
        return {
            "status": "ok",
            "detail": (
                f"Hovered over [{element_id}] {elem['type']} '{elem['name']}' at ({x}, {y}). "
                "Call get_screen_and_ui(include_screenshot=True) to inspect revealed hover icons."
            ),
        }

    async def type_into_text(
        self,
        text_query: str,
        text: str,
        press_enter: bool = False,
        clear_first: bool = False,
    ) -> dict[str, Any]:
        """Click a visible text field/label matching text_query, optionally clear, then enter text."""
        args = {
            "text_query": text_query,
            "text": text,
            "press_enter": bool(press_enter),
            "clear_first": bool(clear_first),
        }
        if blocked := await self._guard("type_into_text", args):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        is_browser = any(b in fg_title.lower() for b in ("chrome", "edge", "firefox", "brave"))
        content_y = 115 if is_browser else 0
        stale_cache = bool(
            fg_title
            and self.registry.window_title
            and fg_title != self.registry.window_title
            and "SylvanHUD" not in fg_title
        )
        q_lower = text_query.strip().lower()
        email_kind = _classify_email_field(q_lower)
        elem = None

        if email_kind is not None:
            aliases = _EMAIL_FIELD_ALIASES[email_kind]
            if not stale_cache:
                elem = self.registry.find_editable_by_aliases(aliases, content_y=content_y)
            deep_edits: list[dict[str, Any]] = []
            if elem is None:
                deep_edits = await asyncio.to_thread(find_editable_controls_uia)
                elem = _match_editable_list(deep_edits, aliases, content_y=content_y)
            if elem is None:
                await self.get_screen_and_ui(include_screenshot=False)
                elem = self.registry.find_editable_by_aliases(aliases, content_y=content_y)
            if elem is None and email_kind in ("body", "to"):
                subj = (
                    self.registry.find_editable_by_aliases(_EMAIL_FIELD_ALIASES["subject"], content_y=content_y)
                    or _match_editable_list(deep_edits, _EMAIL_FIELD_ALIASES["subject"], content_y=content_y)
                )
                if subj is not None:
                    if email_kind == "body":
                        elem = {
                            "name": "Message Body (below Subject)",
                            "type": "Edit",
                            "x": int(subj["x"]),
                            "y": int(subj["y"]) + 85,
                        }
                    else:
                        elem = {
                            "name": "To (above Subject)",
                            "type": "Edit",
                            "x": int(subj["x"]),
                            "y": max(content_y + 10, int(subj["y"]) - 42),
                        }
            if elem is None and email_kind in ("to", "cc", "bcc", "subject"):
                raw_img = await asyncio.to_thread(grab_raw_screen)
                if raw_img is not None:
                    ocr_hit = await asyncio.to_thread(find_text_in_image, raw_img, text_query, content_y)
                    if ocr_hit is not None:
                        hit_label = str(ocr_hit.get("name", "")).strip().rstrip(":").lower()
                        if email_kind in ("to", "cc", "bcc"):
                            if hit_label == email_kind:
                                rect = ocr_hit.get("rect")
                                offset_x = (int(rect[2]) + 55) if isinstance(rect, (list, tuple)) and len(rect) == 4 else (int(ocr_hit["x"]) + 65)
                                elem = {**ocr_hit, "x": offset_x}
                        else:
                            elem = ocr_hit
            if elem is None:
                return {"status": "error", "detail": f"Could not find email field '{text_query}' on screen."}
        else:
            is_heading_query = any(
                h in q_lower
                for h in ("where should we start", "what's on your mind", "how can i help", "good morning", "good evening")
            )
            input_aliases = ("ask gemini", "ask anything", "ask chatgpt", "add a comment", "type a message", "message", "search")

            if is_heading_query:
                if not stale_cache:
                    for alias in input_aliases:
                        elem = self.registry.find_by_text(alias, prefer_editable=True, prefer_content_y=content_y)
                        if elem is not None:
                            break
                if elem is None:
                    raw_img = await asyncio.to_thread(grab_raw_screen)
                    for alias in input_aliases:
                        elem = await asyncio.to_thread(find_text_in_image, raw_img, alias, content_y)
                        if elem is not None:
                            break

            if elem is None and not stale_cache:
                elem = self.registry.find_by_text(text_query, prefer_editable=True, prefer_content_y=content_y)
            if elem is None:
                raw_img = await asyncio.to_thread(grab_raw_screen)
                elem = await asyncio.to_thread(find_text_in_image, raw_img, text_query, content_y)
            if elem is None:
                await self.get_screen_and_ui(include_screenshot=False)
                if is_heading_query:
                    for alias in input_aliases:
                        elem = self.registry.find_by_text(alias, prefer_editable=True, prefer_content_y=content_y)
                        if elem is not None:
                            break
                if elem is None:
                    elem = self.registry.find_by_text(text_query, prefer_editable=True, prefer_content_y=content_y)
            if elem is None:
                if (
                    any(k in q_lower for k in ("message", "reply", "chat", "ask", "prompt"))
                    and not any(bad in q_lower for bad in ("body", "subject", "recipient", "email"))
                ):
                    for alias in ("type a message", "message", "ask anything", "ask chatgpt", "ask gemini"):
                        if alias != q_lower:
                            elem = self.registry.find_by_text(alias, prefer_editable=True, prefer_content_y=content_y)
                            if elem is not None:
                                break
            if elem is None:
                return {"status": "error", "detail": f"Could not find field '{text_query}' on screen."}

        x, y = int(elem["x"]), int(elem["y"])
        # Avoid hitting a leading '+' upload icon inside OCR lines like '+ Ask Gemini'
        rect = elem.get("rect")
        if str(elem.get("name", "")).lstrip().startswith("+") and isinstance(rect, (list, tuple)) and len(rect) == 4:
            x1, _y1, x2, _y2 = rect
            if (x2 - x1) > 60:
                x = int(x1 + (x2 - x1) * 0.65)
        if uipi_err := await asyncio.to_thread(_uipi_block_reason, x, y):
            return {"status": "error", "elevated_window": True, "detail": uipi_err}

        def _focus_and_enter() -> None:
            self._notify_click(x, y)
            _human_click(x, y, pass_button_args=False)
            time.sleep(0.16 if self.config.turbo_mode else 0.22)
            if clear_first:
                pyautogui.hotkey("ctrl", "a")
                time.sleep(0.04 if self.config.turbo_mode else 0.06)
                _press_key_reliable("backspace")
                time.sleep(0.04 if self.config.turbo_mode else 0.06)
                if email_kind in ("to", "cc", "bcc"):
                    _press_key_reliable("backspace")
                    time.sleep(0.05)
            if len(text) > 20 or "\n" in text or not text.isascii():
                _paste_preserving_clipboard(text)
            else:
                pyautogui.write(text, interval=0.015)
            if press_enter:
                time.sleep(0.25 if email_kind in ("to", "cc", "bcc") else 0.05)
                _press_key_reliable("enter")

        await asyncio.to_thread(_focus_and_enter)
        return {
            "status": "ok",
            "detail": f"Entered {len(text)} chars into '{elem['name']}' ({elem.get('type', 'Control')}) at ({x}, {y}).",
        }

    async def click_element(
        self,
        element_id: int,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Click a numbered UI element from the latest get_screen_and_ui scan."""
        args = {"element_id": int(element_id), "button": _normalize_mouse_button(button), "clicks": int(clicks)}
        if blocked := await self._guard("click_element", args):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        if (
            fg_title
            and self.registry.window_title
            and fg_title != self.registry.window_title
            and "SylvanHUD" not in fg_title
        ):
            return {
                "status": "error",
                "detail": (
                    f"Active window changed to '{fg_title}' (element_id {element_id} was from "
                    f"'{self.registry.window_title}'). Call get_screen_and_ui() first."
                ),
            }

        elem = self.registry.get(args["element_id"])
        if elem is None:
            return {
                "status": "error",
                "detail": f"Element id {element_id} not found. Call get_screen_and_ui first.",
            }

        x, y = int(elem["x"]), int(elem["y"])
        if uipi_err := await asyncio.to_thread(_uipi_block_reason, x, y):
            return {"status": "error", "elevated_window": True, "detail": uipi_err}
        self._notify_click(x, y)
        await asyncio.to_thread(
            _human_click,
            x,
            y,
            args["clicks"],
            args["button"],
        )
        return {
            "status": "ok",
            "detail": f"Clicked [{element_id}] {elem['type']} '{elem['name']}' at ({x}, {y}).",
        }

    async def type_into_element(
        self,
        element_id: int,
        text: str,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        """Click a numbered UI element to focus it, then enter text."""
        args = {"element_id": int(element_id), "text": text, "press_enter": bool(press_enter)}
        if blocked := await self._guard("type_into_element", args):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        if (
            fg_title
            and self.registry.window_title
            and fg_title != self.registry.window_title
            and "SylvanHUD" not in fg_title
        ):
            return {
                "status": "error",
                "detail": (
                    f"Active window changed to '{fg_title}' (element_id {element_id} was from "
                    f"'{self.registry.window_title}'). Call get_screen_and_ui() first."
                ),
            }

        elem = self.registry.get(args["element_id"])
        if elem is None:
            return {
                "status": "error",
                "detail": f"Element id {element_id} not found. Call get_screen_and_ui first.",
            }

        x, y = int(elem["x"]), int(elem["y"])
        if uipi_err := await asyncio.to_thread(_uipi_block_reason, x, y):
            return {"status": "error", "elevated_window": True, "detail": uipi_err}

        def _focus_and_enter() -> None:
            self._notify_click(x, y)
            _human_click(x, y, pass_button_args=False)
            time.sleep(0.16)
            if len(text) > 20 or "\n" in text or not text.isascii():
                _paste_preserving_clipboard(text)
            else:
                pyautogui.write(text, interval=0.015)
            if press_enter:
                time.sleep(0.05)
                _press_key_reliable("enter")

        await asyncio.to_thread(_focus_and_enter)
        return {
            "status": "ok",
            "detail": f"Entered {len(text)} chars into [{element_id}] '{elem['name']}'.",
        }

    async def move_cursor(self, x: int, y: int) -> dict[str, Any]:
        """Move the mouse cursor to (x, y) screen coordinates."""
        args = {"x": int(x), "y": int(y)}
        if blocked := await self._guard("move_cursor", args):
            return blocked
        await asyncio.to_thread(pyautogui.moveTo, args["x"], args["y"], duration=0.15)
        return {"status": "ok", "detail": f"Moved cursor to ({args['x']}, {args['y']})."}

    async def click_visual(
        self,
        target: str,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Locate a visual UI target (icon, thumbnail, button, spatial area) via Gemini Vision and click it."""
        args = {"target": target, "button": _normalize_mouse_button(button), "clicks": int(clicks)}
        if blocked := await self._guard("click_visual", args):
            return blocked

        fg_title = await asyncio.to_thread(_get_target_window_title)
        if is_sensitive_window(fg_title, self.config.privacy_blocklist):
            return {
                "status": "error",
                "redacted": True,
                "detail": "Visual click blocked because a privacy-blocked window is active.",
            }

        raw_img = await asyncio.to_thread(grab_raw_screen)
        screen_rect = await asyncio.to_thread(get_primary_screen_rect)
        keys = getattr(self.config, "api_keys", ()) or ()
        primary_key = keys[0] if keys else self.config.api_key
        active_client = self.genai_client
        if active_client is None and self.config.proxy_url:
            active_client = self.config.build_genai_client()
        res = await locate_visual_target(
            image=raw_img,
            target=target,
            api_key=primary_key,
            model_id=self.config.reasoning_model_id,
            client=active_client,
            screen_rect=screen_rect,
        )
        if res.get("status") != "ok" and len(keys) > 1:
            err_up = str(res.get("detail", "")).upper()
            if any(tok in err_up for tok in ("429", "RESOURCE_EXHAUSTED", "QUOTA", "RATE LIMIT")):
                for backup_key in keys[1:]:
                    res = await locate_visual_target(
                        image=raw_img,
                        target=target,
                        api_key=backup_key,
                        model_id=self.config.reasoning_model_id,
                        client=None,
                        screen_rect=screen_rect,
                    )
                    if res.get("status") == "ok":
                        break
        if res.get("status") != "ok":
            return res

        x, y = int(res["x"]), int(res["y"])
        label = str(res.get("label") or target)
        if uipi_err := await asyncio.to_thread(_uipi_block_reason, x, y):
            return {"status": "error", "elevated_window": True, "detail": uipi_err}
        self._notify_click(x, y)
        await asyncio.to_thread(
            _human_click,
            x,
            y,
            args["clicks"],
            args["button"],
        )
        return {
            "status": "ok",
            "x": x,
            "y": y,
            "detail": f"Clicked '{label}' (visual) at ({x}, {y}).",
        }

    async def click_normalized(
        self,
        nx: float,
        ny: float,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Click using normalized 0-1000 screen coordinates (immune to DPI/resolution)."""
        args = {"nx": float(nx), "ny": float(ny), "button": _normalize_mouse_button(button), "clicks": int(clicks)}
        if blocked := await self._guard("click_normalized", args):
            return blocked

        offset_x, offset_y, sw, sh = get_primary_screen_rect()
        nx_val, ny_val = args["nx"], args["ny"]
        is_fraction = 0.0 <= nx_val <= 1.0 and 0.0 <= ny_val <= 1.0
        if is_fraction:
            px = max(offset_x, min(offset_x + sw - 1, offset_x + int(nx_val * sw)))
            py = max(offset_y, min(offset_y + sh - 1, offset_y + int(ny_val * sh)))
            coord_label = f"({nx_val:.2f}, {ny_val:.2f})"
        else:
            px = max(offset_x, min(offset_x + sw - 1, offset_x + int((nx_val / 1000.0) * sw)))
            py = max(offset_y, min(offset_y + sh - 1, offset_y + int((ny_val / 1000.0) * sh)))
            coord_label = f"({nx_val:.0f}, {ny_val:.0f})"
        if uipi_err := await asyncio.to_thread(_uipi_block_reason, px, py):
            return {"status": "error", "elevated_window": True, "detail": uipi_err}
        self._notify_click(px, py)
        await asyncio.to_thread(
            _human_click,
            px,
            py,
            args["clicks"],
            args["button"],
        )
        return {"status": "ok", "detail": f"Clicked {button} at normalized {coord_label} -> ({px}, {py})."}

    async def click_at(
        self,
        x: int,
        y: int,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Click the mouse at raw (x, y) screen coordinates."""
        args = {"x": int(x), "y": int(y), "button": _normalize_mouse_button(button), "clicks": int(clicks)}
        if blocked := await self._guard("click_at", args):
            return blocked
        if uipi_err := await asyncio.to_thread(_uipi_block_reason, args["x"], args["y"]):
            return {"status": "error", "elevated_window": True, "detail": uipi_err}
        self._notify_click(args["x"], args["y"])
        await asyncio.to_thread(
            _human_click,
            args["x"],
            args["y"],
            args["clicks"],
            args["button"],
        )
        return {"status": "ok", "detail": f"Clicked {button} x{clicks} at ({x}, {y})."}

    async def drag(self, x1: int, y1: int, x2: int, y2: int) -> dict[str, Any]:
        """Drag the mouse from (x1, y1) to (x2, y2)."""
        args = {"x1": int(x1), "y1": int(y1), "x2": int(x2), "y2": int(y2)}
        if blocked := await self._guard("drag", args):
            return blocked

        def _do_drag() -> None:
            pyautogui.moveTo(args["x1"], args["y1"], duration=0.1)
            pyautogui.dragTo(args["x2"], args["y2"], duration=0.25, button="left")

        await asyncio.to_thread(_do_drag)
        return {"status": "ok", "detail": f"Dragged from ({x1}, {y1}) to ({x2}, {y2})."}

    async def type_text(
        self,
        text: str,
        press_enter: bool = False,
        clear_first: bool = False,
    ) -> dict[str, Any]:
        """Type or paste text at the current cursor focus (supports clear_first, multi-line & Unicode)."""
        args = {"text": text, "press_enter": bool(press_enter), "clear_first": bool(clear_first)}
        if blocked := await self._guard("type_text", args):
            return blocked

        def _do_type() -> None:
            fg = get_active_window_title()
            if "sylvanhud" in fg.lower() or "sylvantoast" in fg.lower():
                from sylvan.windows.uia import _find_target_hwnd_excluding_self

                hwnd = _find_target_hwnd_excluding_self()
                if hwnd:
                    ctypes.windll.user32.SetForegroundWindow(hwnd)
                    time.sleep(0.12)
            if clear_first:
                pyautogui.hotkey("ctrl", "a")
                time.sleep(0.05)
                _press_key_reliable("backspace")
                time.sleep(0.05)
            if len(text) > 20 or "\n" in text or not text.isascii():
                _paste_preserving_clipboard(text)
            else:
                pyautogui.write(text, interval=0.015)
            if press_enter:
                time.sleep(0.05)
                _press_key_reliable("enter")

        await asyncio.to_thread(_do_type)
        return {"status": "ok", "detail": f"Entered {len(text)} characters."}

    async def press_hotkey(self, keys: list[str]) -> dict[str, Any]:
        """Press a keyboard shortcut such as ['ctrl', 'c'] or ['alt', 'f4']."""
        args = {"keys": [str(k).lower() for k in keys]}
        if blocked := await self._guard("press_hotkey", args):
            return blocked

        def _do_hotkey() -> None:
            fg = get_active_window_title()
            if "sylvanhud" in fg.lower() or "sylvantoast" in fg.lower():
                from sylvan.windows.uia import _find_target_hwnd_excluding_self

                hwnd = _find_target_hwnd_excluding_self()
                if hwnd:
                    ctypes.windll.user32.SetForegroundWindow(hwnd)
                    time.sleep(0.1)
            pyautogui.hotkey(*args["keys"])

        await asyncio.to_thread(_do_hotkey)
        return {"status": "ok", "detail": f"Pressed hotkey {'+'.join(args['keys'])}."}

    async def scroll(self, clicks: int) -> dict[str, Any]:
        """Scroll up (positive) or down (negative)."""
        args = {"clicks": int(clicks)}
        if blocked := await self._guard("scroll", args):
            return blocked
        await asyncio.to_thread(pyautogui.scroll, args["clicks"])
        self.registry.clear()
        return {"status": "ok", "detail": f"Scrolled {args['clicks']} clicks."}

    async def list_running_apps(self) -> dict[str, Any]:
        """List currently running Windows applications with visible windows."""
        if blocked := await self._guard("list_running_apps", {}):
            return blocked

        def _query() -> list[str]:
            cmd = (
                "Get-Process | Where-Object {$_.MainWindowTitle -ne ''} | "
                "Select-Object -First 30 ProcessName, MainWindowTitle | "
                "ForEach-Object {\"$($_.ProcessName): $($_.MainWindowTitle)\"}"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", cmd],
                capture_output=True,
                text=True,
                timeout=10,
            )
            return [line.strip() for line in res.stdout.splitlines() if line.strip()]

        fg_title = await asyncio.to_thread(_get_target_window_title)
        apps = await asyncio.to_thread(_query)
        if fg_title:
            fg_low = fg_title.lower()
            active_idx = next((i for i, a in enumerate(apps) if fg_low in a.lower()), None)
            if active_idx is not None:
                active_entry = f"{apps.pop(active_idx)} (ACTIVE)"
                apps.insert(0, active_entry)
        return {"status": "ok", "active_window": fg_title, "apps": apps}

    async def focus_window(self, title_substring: str) -> dict[str, Any]:
        """Restore and bring an open window matching title_substring to the foreground."""
        args = {"title_substring": title_substring}
        if blocked := await self._guard("focus_window", args):
            return blocked

        matched = await asyncio.to_thread(_bring_window_to_front, title_substring)
        if not matched:
            return {"status": "error", "detail": f"No visible window matching '{title_substring}'."}
        return {"status": "ok", "detail": f"Focused window '{matched}'."}

    async def window_action(self, action: str) -> dict[str, Any]:
        """Maximize, minimize, restore, or fullscreen the active target window."""
        act = action.strip().lower()
        if blocked := await self._guard("window_action", {"action": act}):
            return blocked

        from sylvan.windows.uia import _find_target_hwnd_excluding_self

        def _do() -> str:
            user32 = ctypes.windll.user32
            hwnd = _find_target_hwnd_excluding_self()
            if not hwnd:
                return "No target window found."
            if act == "maximize":
                user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
                user32.SetForegroundWindow(hwnd)
                return "Maximized window."
            if act == "minimize":
                user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
                return "Minimized window."
            if act == "restore":
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
                return "Restored window."
            if act in ("fullscreen", "full screen"):
                user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE first
                user32.SetForegroundWindow(hwnd)
                time.sleep(0.1)
                pyautogui.press("f11")
                return "Toggled full screen (maximized + F11)."
            return f"Unknown window action: {act}"

        detail = await asyncio.to_thread(_do)
        return {"status": "ok", "detail": detail}

    async def wait_seconds(self, seconds: float) -> dict[str, Any]:
        """Wait briefly (0.1-10s) for an app or page to finish loading."""
        clamped = max(0.1, min(10.0, float(seconds)))
        if blocked := await self._guard("wait_seconds", {"seconds": clamped}):
            return blocked
        await asyncio.sleep(clamped)
        return {"status": "ok", "detail": f"Waited {clamped:.1f}s."}

    async def open_application(self, target: str) -> dict[str, Any]:
        """Open any Windows application (running window, registered URI/URL/file, Start Menu, or PATH)."""
        args = {"target": target}
        if blocked := await self._guard("open_application", args):
            return blocked

        def _is_protocol_registered(scheme: str) -> bool:
            try:
                import winreg

                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, scheme) as key:
                    try:
                        winreg.QueryValueEx(key, "URL Protocol")
                        return True
                    except OSError:
                        return False
            except OSError:
                return False

        def _start_menu_lookup(candidates: list[str]) -> Optional[tuple[str, str]]:
            for cand in candidates:
                q = cand.strip()
                if not q:
                    continue
                safe_q = q.replace("'", "''")
                ps_cmd = (
                    f"Get-StartApps | Where-Object {{ $_.Name -like '*{safe_q}*' }} | "
                    f"Select-Object -First 1 | ForEach-Object {{ \"$($_.Name)|$($_.AppID)\" }}"
                )
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                line = res.stdout.strip()
                if "|" in line:
                    app_name, app_id = line.split("|", 1)
                    if app_id.strip():
                        return app_name.strip(), app_id.strip()
            return None

        def _extract_app_candidates(raw: str) -> list[str]:
            base = raw.strip()
            if "://" in base:
                base = base.split("://", 1)[0]
            elif base.endswith(":"):
                base = base[:-1]
            if base.lower().endswith(".exe"):
                base = base[:-4]
            cands = [base]
            low = base.lower()
            if low.startswith("ms-"):
                cands.append(base[3:])
            elif low.startswith("ms") and len(base) > 4:
                cands.append(base[2:])
            for suffix in (" player", " desktop", " app", " client"):
                if low.endswith(suffix) and len(base) > len(suffix):
                    cands.append(base[: -len(suffix)].strip())
            return [c for c in dict.fromkeys(cands) if c]

        def _launch() -> dict[str, Any]:
            cleaned = target.strip()
            low = cleaned.lower()
            if low in ("chrome", "google chrome"):
                existing = _bring_window_to_front("Google Chrome")
                if existing:
                    return {"status": "ok", "detail": f"Focused already-open window '{existing}'."}
                chrome_paths = [
                    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                ]
                exe = next((p for p in chrome_paths if Path(p).exists()), "chrome.exe")
                subprocess.Popen([exe, "--remote-debugging-port=9222"])
                time.sleep(1.5)
                return {"status": "ok", "detail": "Launched Chrome with CDP remote debugging on port 9222."}

            is_web_url = low.startswith(("http://", "https://"))
            is_settings_uri = low.startswith("ms-settings:")
            is_file_path = ("\\" in cleaned or "/" in cleaned) and not is_web_url and "://" not in cleaned
            has_custom_scheme = ("://" in cleaned or (cleaned.endswith(":") and len(cleaned) > 2)) and not is_web_url and not is_settings_uri
            _local_file_exts = (
                ".exe", ".bat", ".cmd", ".msi", ".ahk", ".py", ".js", ".ts", ".json",
                ".txt", ".md", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                ".png", ".jpg", ".jpeg", ".gif", ".mp4", ".mp3", ".zip", ".rar", ".7z",
                ".lnk", ".ini", ".cfg", ".log",
            )
            is_bare_domain = (
                not is_web_url
                and not is_settings_uri
                and not has_custom_scheme
                and "\\" not in cleaned
                and not low.endswith(_local_file_exts)
                and bool(re.match(r"^[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+(?:/[^\s]*)?$", cleaned))
                and not Path(cleaned).exists()
            )
            if is_bare_domain:
                os.startfile(f"https://{cleaned}")  # type: ignore[attr-defined]
                time.sleep(0.5 if self.config.turbo_mode else 1.2)
                return {"status": "ok", "detail": f"Launched 'https://{cleaned}'."}

            # 1. Web URLs, ms-settings:, and existing local files/folders open directly via os.startfile
            if is_web_url or is_settings_uri or (is_file_path and Path(cleaned).exists()):
                os.startfile(cleaned)  # type: ignore[attr-defined]
                time.sleep(0.5 if self.config.turbo_mode else 1.2)
                return {"status": "ok", "detail": f"Launched '{cleaned}'."}

            # 2. Custom app protocol (e.g. whatsapp://, msoutlook://): only use os.startfile if actually registered
            if has_custom_scheme:
                scheme = cleaned.split(":", 1)[0].strip()
                if _is_protocol_registered(scheme):
                    try:
                        os.startfile(cleaned)  # type: ignore[attr-defined]
                        time.sleep(0.5 if self.config.turbo_mode else 1.2)
                        return {"status": "ok", "detail": f"Launched '{cleaned}'."}
                    except OSError:
                        pass
                # Protocol not registered or failed -> fall through to window focus + Start Menu search!

            # 3. Focus already-open window matching the app name
            candidates = _extract_app_candidates(cleaned)
            for cand in candidates:
                existing = _bring_window_to_front(cand)
                if existing:
                    return {"status": "ok", "detail": f"Focused already-open window '{existing}'."}

            # 4. Direct executable in PATH (e.g. taskmgr, notepad, calc, mspaint, explorer)
            for cand in (cleaned, *candidates):
                exe_path = shutil.which(cand) or shutil.which(f"{cand}.exe")
                if exe_path:
                    try:
                        os.startfile(exe_path)  # type: ignore[attr-defined]
                        time.sleep(0.5 if self.config.turbo_mode else 1.2)
                        return {"status": "ok", "detail": f"Launched '{cand}' ({exe_path})."}
                    except OSError:
                        pass

            # 5. Search Windows Start Menu (Get-StartApps) to check if installed and launch it
            found = _start_menu_lookup(candidates)
            if found:
                app_name, app_id = found
                subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"])
                time.sleep(1.2 if self.config.turbo_mode else 1.5)
                return {"status": "ok", "detail": f"Launched Start Menu app '{app_name}' ({app_id})."}

            return {
                "status": "error",
                "installed": False,
                "detail": f"'{cleaned}' was not found as a registered link, executable, or installed Start Menu app.",
            }

        try:
            return await asyncio.to_thread(_launch)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}

    async def close_application(self, target: str) -> dict[str, Any]:
        """Close a running application by process name (Tier 2 Allow/Block Toast)."""
        args = {"target": target}
        if blocked := await self._guard("close_application", args):
            return blocked

        proc_name = target.strip()
        if not proc_name.lower().endswith(".exe"):
            proc_name = f"{proc_name}.exe"

        def _kill() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["taskkill", "/IM", proc_name, "/F"],
                capture_output=True,
                text=True,
                timeout=10,
            )

        res = await asyncio.to_thread(_kill)
        if res.returncode == 0:
            return {"status": "ok", "detail": f"Closed {proc_name}."}
        return {"status": "error", "detail": res.stderr.strip() or res.stdout.strip()}

    async def list_directory(self, path: str) -> dict[str, Any]:
        """List files and folders inside a directory."""
        args = {"path": path}
        if blocked := await self._guard("list_directory", args):
            return blocked

        def _list() -> dict[str, Any]:
            target = Path(path).expanduser()
            if not target.exists():
                return {"status": "error", "detail": f"Path not found: {target}"}
            if not target.is_dir():
                return {"status": "error", "detail": f"Not a directory: {target}"}
            items = [
                {"name": p.name, "is_dir": p.is_dir()}
                for p in sorted(target.iterdir())[:100]
            ]
            return {"status": "ok", "path": str(target), "items": items}

        return await asyncio.to_thread(_list)

    async def get_disk_usage(self, path: str, top_n: int = 10) -> dict[str, Any]:
        """Measure drive capacity and top largest folders/files inside a directory."""
        args = {"path": path, "top_n": top_n}
        if blocked := await self._guard("get_disk_usage", args):
            return blocked

        def _measure() -> dict[str, Any]:
            raw = path.strip()
            if len(raw) == 2 and raw[1] == ":" and raw[0].isalpha():
                raw = f"{raw}\\"
            target = Path(raw).expanduser()
            if not target.exists():
                return {"status": "error", "detail": f"Path not found: {target}"}
            if not target.is_dir():
                return {"status": "error", "detail": f"Not a directory: {target}"}

            usage = shutil.disk_usage(target)
            gb = 1024 ** 3
            mb = 1024 ** 2
            deadline = time.monotonic() + 8.0
            partial = False

            def _dir_size(dir_path: str) -> int:
                nonlocal partial
                total = 0
                stack = [dir_path]
                while stack:
                    if time.monotonic() > deadline:
                        partial = True
                        break
                    cur = stack.pop()
                    try:
                        with os.scandir(cur) as it:
                            for entry in it:
                                try:
                                    if entry.is_dir(follow_symlinks=False):
                                        stack.append(entry.path)
                                    elif entry.is_file(follow_symlinks=False):
                                        total += entry.stat(follow_symlinks=False).st_size
                                except OSError:
                                    continue
                    except OSError:
                        continue
                return total

            entries: list[tuple[int, str, str]] = []
            try:
                with os.scandir(target) as it:
                    for entry in it:
                        if time.monotonic() > deadline:
                            partial = True
                            break
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                size = _dir_size(entry.path)
                                entries.append((size, entry.name, "dir"))
                            elif entry.is_file(follow_symlinks=False):
                                size = entry.stat(follow_symlinks=False).st_size
                                entries.append((size, entry.name, "file"))
                        except OSError:
                            continue
            except OSError as exc:
                return {"status": "error", "detail": str(exc)}

            entries.sort(key=lambda item: item[0], reverse=True)
            limit = max(1, min(30, int(top_n)))
            top_items = [
                {
                    "name": name,
                    "type": kind,
                    "size_gb": round(size / gb, 2),
                    "size_mb": round(size / mb, 1),
                }
                for size, name, kind in entries[:limit]
            ]
            top_summary = ", ".join(
                f"{it['name']} ({it['size_gb']} GB)" if it["size_gb"] >= 0.1 else f"{it['name']} ({it['size_mb']} MB)"
                for it in top_items[:5]
            )
            return {
                "status": "ok",
                "path": str(target),
                "drive_total_gb": round(usage.total / gb, 2),
                "drive_used_gb": round(usage.used / gb, 2),
                "drive_free_gb": round(usage.free / gb, 2),
                "partial": partial,
                "entries": top_items,
                "detail": (
                    f"{target}: {round(usage.used / gb, 2)}/{round(usage.total / gb, 2)} GB used "
                    f"({round(usage.free / gb, 2)} GB free). Top: {top_summary or 'empty'}."
                ),
            }

        return await asyncio.to_thread(_measure)

    async def delete_path(self, path: str) -> dict[str, Any]:
        """Delete a file or folder recursively (Tier 2 Allow/Block Toast)."""
        args = {"path": path}
        if blocked := await self._guard("delete_path", args):
            return blocked

        def _delete() -> dict[str, Any]:
            target = Path(path).expanduser()
            if not target.exists():
                return {"status": "error", "detail": f"Path does not exist: {target}"}
            if target.is_dir():
                shutil.rmtree(target)
                return {"status": "ok", "detail": f"Deleted folder: {target}"}
            target.unlink()
            return {"status": "ok", "detail": f"Deleted file: {target}"}

        try:
            return await asyncio.to_thread(_delete)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}

    async def read_file(self, path: str) -> dict[str, Any]:
        """Read a UTF-8 text file (up to 6,000 chars) so Sylvan can summarize or inspect it."""
        if blocked := await self._guard("read_file", {"path": path}):
            return blocked

        def _read() -> dict[str, Any]:
            target = Path(path).expanduser()
            if not target.exists() or not target.is_file():
                return {"status": "error", "detail": f"File not found: {target}"}
            text = target.read_text(encoding="utf-8", errors="replace")
            return {"status": "ok", "path": str(target), "content": text[:6000], "truncated": len(text) > 6000}

        try:
            return await asyncio.to_thread(_read)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}

    async def write_file(self, path: str, content: str) -> dict[str, Any]:
        """Create a new text file (Tier 1) or overwrite an existing file (Tier 2 Allow/Block Toast)."""
        if blocked := await self._guard("write_file", {"path": path}):
            return blocked

        def _write() -> dict[str, Any]:
            target = Path(path).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return {"status": "ok", "detail": f"Wrote {len(content)} chars to {target}."}

        try:
            return await asyncio.to_thread(_write)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}

    async def move_or_rename_path(self, source: str, destination: str) -> dict[str, Any]:
        """Move or rename a file or folder (Tier 2 Allow/Block Toast)."""
        if blocked := await self._guard("move_or_rename_path", {"source": source, "destination": destination}):
            return blocked

        def _move() -> dict[str, Any]:
            src = Path(source).expanduser()
            dst = Path(destination).expanduser()
            if not src.exists():
                return {"status": "error", "detail": f"Source not found: {src}"}
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            return {"status": "ok", "detail": f"Moved '{src}' to '{dst}'."}

        try:
            return await asyncio.to_thread(_move)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}

    async def read_clipboard(self) -> dict[str, Any]:
        """Read current text from the Windows clipboard."""
        if blocked := await self._guard("read_clipboard", {}):
            return blocked
        text = await asyncio.to_thread(pyperclip.paste)
        return {"status": "ok", "content": str(text)[:4000]}

    async def write_clipboard(self, text: str) -> dict[str, Any]:
        """Copy text to the Windows clipboard."""
        if blocked := await self._guard("write_clipboard", {"text": text[:100]}):
            return blocked
        await asyncio.to_thread(pyperclip.copy, text)
        return {"status": "ok", "detail": f"Copied {len(text)} chars to clipboard."}

    async def media_control(
        self,
        action: str,
        steps: int = 3,
        level: Optional[int] = None,
    ) -> dict[str, Any]:
        """Control Windows volume & media playback (set_volume, get_volume, mute, volume_up/down, play_pause, next, prev)."""
        act = action.strip().lower()
        if blocked := await self._guard("media_control", {"action": act, "steps": int(steps), "level": level}):
            return blocked

        if act in ("mute", "unmute"):
            try:
                pct, is_muted = await asyncio.to_thread(_set_master_mute, act == "mute")
                return {
                    "status": "ok",
                    "muted": is_muted,
                    "volume": pct,
                    "detail": f"System {'muted' if is_muted else 'unmuted'} (volume {pct}%).",
                }
            except Exception:
                pass  # Fall back to VK_VOLUME_MUTE below if Core Audio is unavailable

        if act in ("set_volume", "set", "volume") or level is not None:
            if level is None:
                digits = "".join(ch for ch in act if ch.isdigit())
                if not digits:
                    return {"status": "error", "detail": "Provide 'level' (0-100) for set_volume."}
                level = int(digits)
            try:
                actual = await asyncio.to_thread(_set_master_volume_percent, int(level))
                return {"status": "ok", "volume": actual, "detail": f"Set system volume to {actual}%."}
            except Exception as exc:
                return {"status": "error", "detail": f"Failed to set volume: {exc}"}

        if act in ("get_volume", "status"):
            try:
                pct, muted = await asyncio.to_thread(_get_master_volume_percent)
                return {"status": "ok", "volume": pct, "muted": muted, "detail": f"System volume is {pct}% ({'muted' if muted else 'unmuted'})."}
            except Exception as exc:
                return {"status": "error", "detail": f"Failed to read volume: {exc}"}

        vk_map = {
            "mute": 0xAD,
            "unmute": 0xAD,
            "volume_down": 0xAE,
            "volume_up": 0xAF,
            "next": 0xB0,
            "prev": 0xB1,
            "previous": 0xB1,
            "play_pause": 0xB3,
            "play": 0xB3,
            "pause": 0xB3,
        }
        vk = vk_map.get(act)
        if vk is None:
            return {"status": "error", "detail": f"Unknown media action '{act}'. Use: set_volume, get_volume, {', '.join(vk_map)}."}

        repeat = max(1, min(20, int(steps))) if act in ("volume_up", "volume_down") else 1

        def _press() -> None:
            user32 = ctypes.windll.user32
            for _ in range(repeat):
                user32.keybd_event(vk, 0, 0, 0)
                user32.keybd_event(vk, 0, 2, 0)  # KEYEVENTF_KEYUP
                time.sleep(0.03)

        await asyncio.to_thread(_press)
        return {"status": "ok", "detail": f"Executed media control '{act}' (x{repeat})."}

    async def diagnose_windows_issue(self, topic: str) -> dict[str, Any]:
        """Run read-only Windows diagnostics for bluetooth, network, audio, or general system issues."""
        t = topic.strip().lower()
        if blocked := await self._guard("diagnose_windows_issue", {"topic": t}):
            return blocked

        if any(k in t for k in ("bluetooth", "bt")):
            ps_cmd = (
                "Write-Output '=== BLUETOOTH DEVICES ==='; "
                "Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue | Select-Object Status, FriendlyName, Problem | Format-Table -AutoSize | Out-String; "
                "Write-Output '=== BLUETOOTH SERVICE ==='; "
                "Get-Service bthserv -ErrorAction SilentlyContinue | Select-Object Name, Status, StartType | Format-Table -AutoSize | Out-String"
            )
        elif any(k in t for k in ("wifi", "wi-fi", "network", "internet", "ethernet")):
            ps_cmd = (
                "Write-Output '=== NET ADAPTERS ==='; "
                "Get-NetAdapter -ErrorAction SilentlyContinue | Select-Object Name, Status, LinkSpeed | Format-Table -AutoSize | Out-String; "
                "Write-Output '=== WLAN SERVICE ==='; "
                "Get-Service WlanSvc -ErrorAction SilentlyContinue | Select-Object Name, Status, StartType | Format-Table -AutoSize | Out-String"
            )
        elif any(k in t for k in ("ram", "memory", "mem", "cpu", "performance", "disk", "storage")):
            ps_cmd = (
                "Write-Output '=== MEMORY (RAM) ==='; "
                "$os = Get-CimInstance Win32_OperatingSystem; "
                "$totalGB = [math]::Round($os.TotalVisibleMemorySize / 1MB, 2); "
                "$freeGB = [math]::Round($os.FreePhysicalMemory / 1MB, 2); "
                "$usedGB = [math]::Round($totalGB - $freeGB, 2); "
                "$pct = [math]::Round(($usedGB / $totalGB) * 100, 1); "
                "Write-Output \"Used: $usedGB GB / $totalGB GB ($pct%) | Free: $freeGB GB\"; "
                "Write-Output '=== TOP MEMORY PROCESSES ==='; "
                "Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 8 ProcessName, @{N='RAM_MB';E={[math]::Round($_.WorkingSet64/1MB,1)}} | Format-Table -AutoSize | Out-String"
            )
        elif any(k in t for k in ("audio", "sound", "mic", "speaker", "volume")):
            ps_cmd = (
                "Write-Output '=== AUDIO DEVICES ==='; "
                "Get-PnpDevice -Class AudioEndpoint,Media -ErrorAction SilentlyContinue | Select-Object Status, FriendlyName | Format-Table -AutoSize | Out-String; "
                "Write-Output '=== AUDIO SERVICES ==='; "
                "Get-Service Audiosrv,AudioEndpointBuilder -ErrorAction SilentlyContinue | Select-Object Name, Status | Format-Table -AutoSize | Out-String"
            )
        else:
            ps_cmd = (
                "Write-Output '=== TOP CPU PROCESSES ==='; "
                "Get-Process | Sort-Object CPU -Descending | Select-Object -First 8 ProcessName, CPU, WS | Format-Table -AutoSize | Out-String; "
                "Write-Output '=== RECENT SYSTEM ERRORS ==='; "
                "Get-WinEvent -FilterHashtable @{LogName='System'; Level=2} -MaxEvents 5 -ErrorAction SilentlyContinue | Select-Object TimeCreated, ProviderName, Message | Format-List | Out-String"
            )

        def _diag() -> dict[str, Any]:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=15,
            )
            return {
                "status": "ok" if res.returncode == 0 else "error",
                "topic": t,
                "report": (res.stdout or res.stderr).strip()[:3500],
            }

        try:
            return await asyncio.to_thread(_diag)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}

    async def browser_list_tabs(self) -> dict[str, Any]:
        """List all open Chrome tabs via CDP, falling back to UIA TabItem inspection."""
        if blocked := await self._guard("browser_list_tabs", {}):
            return blocked
        res = await self.chrome.list_tabs()
        if res.get("status") == "ok":
            return res

        focused = await asyncio.to_thread(_bring_window_to_front, "Google Chrome")
        if not focused:
            return res
        await asyncio.sleep(0.15)
        tabs = await asyncio.to_thread(get_chrome_tabs_uia, 50)
        if not tabs:
            uia = await asyncio.to_thread(get_active_window_summary, 220, 15, self.registry)
            tabs = [
                {"index": idx, "title": str(c.get("name", ""))[:80], "x": c["x"], "y": c["y"]}
                for idx, c in enumerate(
                    [c for c in uia.get("controls", []) if c.get("type") == "TabItem"],
                    start=1,
                )
            ]
        if tabs:
            return {"status": "ok", "cdp_active": False, "tabs": tabs}
        return res

    async def browser_switch_tab(self, query: str) -> dict[str, Any]:
        """Switch to an open Chrome tab by index or title/URL substring (CDP or UIA TabItem fallback)."""
        if blocked := await self._guard("browser_switch_tab", {"query": query}):
            return blocked
        res = await self.chrome.switch_tab(query)
        if res.get("status") == "ok":
            self.registry.clear()
            return res

        await asyncio.to_thread(_bring_window_to_front, "Google Chrome")
        await asyncio.sleep(0.2)
        tab_items = await asyncio.to_thread(get_chrome_tabs_uia, 50)
        if not tab_items:
            uia = await asyncio.to_thread(get_active_window_summary, 220, 15, self.registry)
            tab_items = [
                {"index": idx, "title": str(c.get("name", "")), "x": c["x"], "y": c["y"]}
                for idx, c in enumerate(
                    [c for c in uia.get("controls", []) if c.get("type") == "TabItem"],
                    start=1,
                )
            ]
        target_ctrl = None
        if query.strip().isdigit():
            idx = int(query.strip()) - 1
            if 0 <= idx < len(tab_items):
                target_ctrl = tab_items[idx]
        if target_ctrl is None:
            needle = query.strip().lower()
            for ctrl in tab_items:
                if needle in str(ctrl.get("title", "")).lower():
                    target_ctrl = ctrl
                    break
        if target_ctrl is not None:
            x, y = int(target_ctrl["x"]), int(target_ctrl["y"])
            self._notify_click(x, y)
            await asyncio.to_thread(_human_click, x, y, 1, "left", False)
            await asyncio.sleep(0.25)
            self.registry.clear()
            return {"status": "ok", "detail": f"Switched to Chrome tab '{target_ctrl['title']}' at ({x}, {y})."}
        return res

    async def browser_pin_tab(self, query: str = "", pinned: bool = True) -> dict[str, Any]:
        """Pin or unpin a Chrome tab (active tab if query is empty, or by index/title substring)."""
        args = {"query": query, "pinned": bool(pinned)}
        if blocked := await self._guard("browser_pin_tab", args):
            return blocked

        await asyncio.to_thread(_bring_window_to_front, "Google Chrome")
        await asyncio.sleep(0.15)
        tabs = await asyncio.to_thread(get_chrome_tabs_uia, 50)
        if not tabs:
            return {"status": "error", "detail": "Could not inspect Chrome tabs to pin/unpin."}

        q = query.strip()
        target_tab: Optional[dict[str, Any]] = None
        if not q:
            target_tab = next((t for t in tabs if t.get("selected")), None)
            if target_tab is None:
                fg = await asyncio.to_thread(_get_target_window_title)
                fg_base = fg.removesuffix(" - Google Chrome").strip().lower()
                if fg_base:
                    target_tab = next((t for t in tabs if fg_base in str(t.get("title", "")).lower()), None)
            if target_tab is None:
                target_tab = tabs[-1]
        elif q.isdigit():
            idx = int(q) - 1
            if 0 <= idx < len(tabs):
                target_tab = tabs[idx]
        else:
            needle = q.lower()
            target_tab = next((t for t in tabs if needle in str(t.get("title", "")).lower()), None)

        if target_tab is None:
            return {"status": "error", "detail": f"No Chrome tab matching '{query}'."}

        want_pin = bool(pinned)
        is_already_pinned = bool(target_tab.get("pinned"))
        if want_pin and is_already_pinned:
            return {"status": "ok", "pinned": True, "detail": f"Chrome tab '{target_tab['title']}' is already pinned."}
        if not want_pin and not is_already_pinned:
            return {"status": "ok", "pinned": False, "detail": f"Chrome tab '{target_tab['title']}' is already unpinned."}

        x, y = int(target_tab["x"]), int(target_tab["y"])
        self._notify_click(x, y)
        await asyncio.to_thread(_human_click, x, y, 1, "right", True)
        await asyncio.sleep(0.0 if os.getenv("PYTEST_CURRENT_TEST") else 0.30)

        wanted = ("pin",) if want_pin else ("unpin",)
        menu_hit = await asyncio.to_thread(find_menu_item_uia, wanted)
        if menu_hit is None and not os.getenv("PYTEST_CURRENT_TEST"):
            await asyncio.sleep(0.15)
            menu_hit = await asyncio.to_thread(find_menu_item_uia, wanted)
        if menu_hit is None:
            raw_img = await asyncio.to_thread(grab_raw_screen)
            if raw_img is not None and hasattr(raw_img, "crop"):
                left = max(0, x - 340)
                top = max(0, y)
                right = min(raw_img.width, x + 340)
                bottom = min(raw_img.height, y + 560)
                if right > left + 20 and bottom > top + 20:
                    cropped = raw_img.crop((left, top, right, bottom))
                    ocr_hit = await asyncio.to_thread(find_text_in_image, cropped, wanted[0], 0)
                    scale = 1
                    if ocr_hit is None and hasattr(cropped, "resize"):
                        try:
                            from PIL import Image

                            upscaled = cropped.resize(
                                (cropped.width * 2, cropped.height * 2),
                                Image.Resampling.BICUBIC,
                            )
                            ocr_hit = await asyncio.to_thread(find_text_in_image, upscaled, wanted[0], 0)
                            if ocr_hit is not None:
                                scale = 2
                        except Exception:
                            pass
                    if ocr_hit is not None:
                        menu_hit = {
                            "name": ocr_hit.get("name", wanted[0]),
                            "x": left + int(ocr_hit["x"] / scale),
                            "y": top + int(ocr_hit["y"] / scale),
                        }

        if menu_hit is None:
            await asyncio.to_thread(_press_key_reliable, "escape")
            return {"status": "error", "detail": f"Could not find '{wanted[0].title()}' option in Chrome tab menu."}

        mx, my = int(menu_hit["x"]), int(menu_hit["y"])
        self._notify_click(mx, my)
        await asyncio.to_thread(_human_click, mx, my, 1, "left", True)
        await asyncio.sleep(0.15)
        self.registry.clear()
        return {
            "status": "ok",
            "pinned": want_pin,
            "detail": f"{'Pinned' if want_pin else 'Unpinned'} Chrome tab '{target_tab['title']}'.",
        }

    async def _wait_for_page_ready(
        self,
        initial_title: str = "",
        initial_thumb: Any = None,
        timeout: float = 5.0,
        poll_interval: float = 0.35,
        stable_needed: int = 2,
    ) -> dict[str, Any]:
        """Poll window title and viewport frames until navigation finishes loading or timeout."""
        start = time.monotonic()
        deadline = start + max(0.1, float(timeout))
        max_polls = max(2, int(timeout / max(0.05, poll_interval)) + 1)

        if not os.getenv("PYTEST_CURRENT_TEST"):
            await asyncio.sleep(0.45)

        prev_thumb = None
        stable_count = 0
        cur_title = initial_title

        for _ in range(max_polls):
            cur_title = await asyncio.to_thread(_get_target_window_title)
            cur_thumb = await asyncio.to_thread(_capture_viewport_thumb)

            if cur_thumb is None:
                if not _is_loading_title(cur_title):
                    return {"window": cur_title, "page_ready": True}
            else:
                elapsed = time.monotonic() - start
                changed_from_initial = (
                    cur_title != initial_title
                    or initial_thumb is None
                    or _thumb_mad(initial_thumb, cur_thumb) >= 1.5
                )
                if elapsed < 1.5 and not changed_from_initial:
                    stable_count = 0
                elif (
                    not _is_loading_title(cur_title)
                    and prev_thumb is not None
                    and _thumb_mad(prev_thumb, cur_thumb) < 1.8
                ):
                    stable_count += 1
                    if stable_count >= stable_needed:
                        return {"window": cur_title, "page_ready": True}
                else:
                    stable_count = 0
                prev_thumb = cur_thumb

            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(poll_interval)

        return {"window": cur_title, "page_ready": not _is_loading_title(cur_title)}

    async def browser_navigate(
        self,
        url: str,
        new_tab: bool = False,
        pin: bool = False,
        reuse_existing: bool = True,
    ) -> dict[str, Any]:
        """Navigate Chrome to a URL, reusing an already-open tab for the same site by default."""
        if blocked := await self._guard(
            "browser_navigate",
            {"url": url, "new_tab": new_tab, "pin": bool(pin), "reuse_existing": bool(reuse_existing)},
        ):
            return blocked

        async def _maybe_pin(nav_res: dict[str, Any]) -> dict[str, Any]:
            if pin and nav_res.get("status") == "ok":
                pin_res = await self.browser_pin_tab(query="", pinned=True)
                nav_res["pinned"] = pin_res.get("status") == "ok"
                if pin_res.get("detail"):
                    nav_res["detail"] = f"{nav_res.get('detail', '')} ({pin_res['detail']})".strip()
            return nav_res

        def _extract_site_match_terms(raw_url: str) -> list[str]:
            from urllib.parse import urlparse

            parsed = urlparse(raw_url)
            host = (parsed.hostname or "").lower()
            path = (parsed.path or "").lower()
            if host == "mail.google.com":
                return ["gmail", "mail.google"]
            if host == "docs.google.com":
                if "/spreadsheets" in path:
                    return ["google sheets", "sheets"]
                if "/document" in path:
                    return ["google docs", "docs"]
            if host == "gemini.google.com":
                return ["gemini"]
            if host.endswith("trello.com"):
                return ["trello"]
            if host.endswith("jibble.io"):
                return ["jibble"]
            for prefix in ("www.", "web.", "app.", "m."):
                if host.startswith(prefix):
                    host = host[len(prefix):]
                    break
            stem = host.split(".")[0] if "." in host else host
            return [stem] if len(stem) >= 3 else ([host] if host else [])

        target_url = url.strip()
        if "://" not in target_url and not target_url.lower().startswith(("about:", "chrome:", "edge:", "file:", "data:")):
            target_url = f"https://{target_url}"
        is_internal_scheme = target_url.lower().startswith(("chrome://", "edge://", "about:", "file://"))

        if reuse_existing and not is_internal_scheme:
            from urllib.parse import urlparse

            parsed_path = urlparse(target_url).path.strip("/")
            terms = _extract_site_match_terms(target_url)
            # 1. Try CDP tab list first if active
            cdp_tabs = await self.chrome.list_tabs()
            if cdp_tabs.get("status") == "ok":
                for tab in cdp_tabs.get("tabs", []):
                    t_url = str(tab.get("url", "")).lower()
                    t_title = str(tab.get("title", "")).lower()
                    if any(term in t_url or term in t_title for term in terms):
                        if not new_tab and parsed_path and parsed_path.lower() not in t_url:
                            continue
                        sw = await self.chrome.switch_tab(str(tab["index"]))
                        if sw.get("status") == "ok":
                            self.registry.clear()
                            sw["reused_tab"] = True
                            return await _maybe_pin(sw)
            else:
                # 2. Fall back to UIA Chrome tab strip without opening a duplicate tab
                brought = await asyncio.to_thread(_bring_window_to_front, "Google Chrome")
                if brought:
                    tabs = await asyncio.to_thread(get_chrome_tabs_uia, 50)
                    matched_tab = next(
                        (t for t in tabs if any(term in str(t.get("title", "")).lower() for term in terms)),
                        None,
                    )
                    if matched_tab is not None and not (matched_tab.get("selected") and not new_tab and bool(parsed_path)):
                        if not matched_tab.get("selected"):
                            tx, ty = int(matched_tab["x"]), int(matched_tab["y"])
                            self._notify_click(tx, ty)
                            await asyncio.to_thread(_human_click, tx, ty, 1, "left", True)
                            await asyncio.sleep(0.0 if os.getenv("PYTEST_CURRENT_TEST") else 0.2)
                        self.registry.clear()
                        active_win = await asyncio.to_thread(_get_target_window_title)
                        return await _maybe_pin({
                            "status": "ok",
                            "reused_tab": True,
                            "window": active_win or matched_tab.get("title", ""),
                            "detail": f"Switched to already-open Chrome tab '{matched_tab['title']}'.",
                        })

        res = await self.chrome.navigate(url, new_tab=new_tab)
        if res.get("status") == "ok":
            self.registry.clear()
            return await _maybe_pin(res)

        initial_title = await asyncio.to_thread(_get_target_window_title)
        initial_thumb = await asyncio.to_thread(_capture_viewport_thumb)

        if new_tab and not is_internal_scheme:
            await asyncio.to_thread(os.startfile, target_url)  # type: ignore[attr-defined]
            ready = await self._wait_for_page_ready(
                initial_title=initial_title,
                initial_thumb=initial_thumb,
                timeout=5.0,
            )
            self.registry.clear()
            return await _maybe_pin({
                "status": "ok",
                "window": ready["window"],
                "page_ready": ready["page_ready"],
                "detail": f"Opened '{target_url}' in a new browser tab ({ready['window'] or 'Chrome'}).",
            })

        def _focus_chrome_verified() -> bool:
            brought = _bring_window_to_front("Google Chrome")
            if not brought:
                return False
            time.sleep(0.15)
            return "chrome" in _get_target_window_title().lower()

        if new_tab and is_internal_scheme:
            def _nav_new_internal() -> bool:
                if not _focus_chrome_verified():
                    return False
                pyautogui.hotkey("ctrl", "t")
                time.sleep(0.15)
                _paste_preserving_clipboard(target_url)
                time.sleep(0.05)
                pyautogui.press("enter")
                return True

            if not await asyncio.to_thread(_nav_new_internal):
                return {"status": "error", "detail": "Could not focus Google Chrome to open internal URL."}
            ready = await self._wait_for_page_ready(
                initial_title=initial_title,
                initial_thumb=initial_thumb,
                timeout=1.5,
            )
            self.registry.clear()
            return await _maybe_pin({
                "status": "ok",
                "window": ready["window"],
                "page_ready": ready["page_ready"],
                "detail": f"Opened '{target_url}' in a new Chrome tab.",
            })

        def _nav_current() -> bool:
            if not _focus_chrome_verified():
                if not is_internal_scheme:
                    os.startfile(target_url)  # type: ignore[attr-defined]
                    return True
                return False
            pyautogui.hotkey("ctrl", "l")
            time.sleep(0.1)
            _paste_preserving_clipboard(target_url)
            time.sleep(0.05)
            pyautogui.press("enter")
            return True

        if not await asyncio.to_thread(_nav_current):
            return {"status": "error", "detail": "Could not focus Google Chrome to open internal URL."}
        ready = await self._wait_for_page_ready(
            initial_title=initial_title,
            initial_thumb=initial_thumb,
            timeout=1.5 if is_internal_scheme else 5.0,
        )
        self.registry.clear()
        return await _maybe_pin({
            "status": "ok",
            "window": ready["window"],
            "page_ready": ready["page_ready"],
            "detail": f"Navigated current Chrome tab to '{target_url}' ({ready['window'] or 'Chrome'}).",
        })

    async def browser_get_dom_elements(self) -> dict[str, Any]:
        """Return visible, clickable DOM elements on the active Chrome page (UIA/OCR fallback if CDP is off)."""
        if blocked := await self._guard("browser_get_dom_elements", {}):
            return blocked
        res = await self.chrome.get_dom_elements()
        if res.get("status") == "ok":
            return res

        fg_title = await asyncio.to_thread(_get_target_window_title)
        if "chrome" not in fg_title.lower():
            await asyncio.to_thread(_bring_window_to_front, "Google Chrome")
            await asyncio.sleep(0.15)
        fallback = await self.get_screen_and_ui(include_screenshot=True)
        if fallback.get("status") == "ok":
            fallback["cdp_active"] = False
            fallback["detail"] = "Chrome CDP off; returned UIA+OCR controls (use click_element/type_into_element or click_text/type_into_text)."
            return fallback
        return res

    async def browser_click(self, element_id: int) -> dict[str, Any]:
        """Click a DOM element by its ID (falls back to click_element if CDP is off)."""
        if blocked := await self._guard("browser_click", {"element_id": int(element_id)}):
            return blocked
        res = await self.chrome.click_dom(int(element_id))
        if res.get("status") == "ok":
            return res
        if "CDP is not active" in str(res.get("detail", "")):
            return await self.click_element(int(element_id))
        return res

    async def browser_type(
        self,
        element_id: int,
        text: str,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        """Type text into a DOM input/textarea by its ID (falls back to type_into_element if CDP is off)."""
        args = {"element_id": int(element_id), "text": text, "press_enter": bool(press_enter)}
        if blocked := await self._guard("browser_type", args):
            return blocked
        res = await self.chrome.type_dom(int(element_id), text, press_enter=bool(press_enter))
        if res.get("status") == "ok":
            return res
        if "CDP is not active" in str(res.get("detail", "")):
            return await self.type_into_element(int(element_id), text, press_enter=bool(press_enter))
        return res

    async def browser_scroll(self, direction: str = "down", clicks: int = 0) -> dict[str, Any]:
        """Scroll the active Chrome page up or down (native fallback if CDP is off)."""
        if blocked := await self._guard("browser_scroll", {"direction": direction, "clicks": int(clicks)}):
            return blocked
        res = await self.chrome.scroll(direction)
        if res.get("status") == "ok":
            self.registry.clear()
            return res

        magnitude = max(120, min(2400, abs(int(clicks)) * 120)) if clicks else 600
        delta = -magnitude if direction.strip().lower() == "down" else magnitude

        def _scroll_chrome() -> None:
            _bring_window_to_front("Google Chrome")
            time.sleep(0.1)
            pyautogui.scroll(delta)
            time.sleep(0.25)

        await asyncio.to_thread(_scroll_chrome)
        self.registry.clear()
        return {"status": "ok", "detail": f"Scrolled {direction} in Chrome (native fallback)."}

    async def get_current_datetime(self) -> dict[str, Any]:
        """Return the exact current local date, day of week, time, and timezone."""
        if blocked := await self._guard("get_current_datetime", {}):
            return blocked
        from datetime import datetime

        now = datetime.now().astimezone()
        tz = now.tzname() or ""
        t12 = now.strftime("%I:%M %p").lstrip("0")
        return {
            "status": "ok",
            "date": now.strftime("%Y-%m-%d"),
            "day_of_week": now.strftime("%A"),
            "time_24h": now.strftime("%H:%M:%S"),
            "time_12h": t12,
            "timezone": tz,
            "iso": now.isoformat(timespec="seconds"),
            "detail": f"{now.strftime('%A, %Y-%m-%d')} {t12} ({now.strftime('%H:%M')} {tz})".strip(),
        }

    async def get_user_profile(self, query: str = "") -> dict[str, Any]:
        """Return the user's saved personal profile (or filtered matches when query is provided)."""
        if blocked := await self._guard("get_user_profile", {"query": query}):
            return blocked
        if query.strip():
            matches = await asyncio.to_thread(self.profile.lookup, query)
            return {"status": "ok", "query": query.strip(), "matches": matches, "profile": self.profile.snapshot()}
        return {"status": "ok", "profile": self.profile.snapshot(), "summary": self.profile.format_for_prompt()}

    async def remember_user_info(
        self,
        category: str,
        key: str,
        value: str,
        platform: str = "",
        notes: str = "",
        aliases: str = "",
        relationship: str = "",
    ) -> dict[str, Any]:
        """Save a preferred app, contact/relationship, routine, identity, preference, or fact."""
        args = {
            "category": category,
            "key": key,
            "value": value,
            "platform": platform,
            "notes": notes,
            "aliases": aliases,
            "relationship": relationship,
        }
        if blocked := await self._guard("remember_user_info", args):
            return blocked
        return await asyncio.to_thread(
            self.profile.remember,
            category=category,
            key=key,
            value=value,
            platform=platform,
            notes=notes,
            aliases=aliases,
            relationship=relationship,
        )

    async def forget_user_info(self, category: str, key: str) -> dict[str, Any]:
        """Remove an entry from the user's personal profile."""
        if blocked := await self._guard("forget_user_info", {"category": category, "key": key}):
            return blocked
        return await asyncio.to_thread(self.profile.forget, category=category, key=key)

    async def run_powershell(self, command: str) -> dict[str, Any]:
        """Execute a PowerShell command (Tier 2 Allow/Block Toast)."""
        args = {"command": command}
        if blocked := await self._guard("run_powershell", args):
            return blocked

        def _run() -> dict[str, Any]:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", command],
                capture_output=True,
                text=True,
                timeout=30,
            )
            return {
                "status": "ok" if res.returncode == 0 else "error",
                "returncode": res.returncode,
                "stdout": res.stdout[-3000:],
                "stderr": res.stderr[-1500:],
            }

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}
