"""Windows desktop automation tools guarded by Sylvan's SafetyPolicy."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import pyautogui
import pyperclip

from sylvan.browser.cdp import ChromeCDPController
from sylvan.browser.extension_bridge import BrowserExtensionBridge
from sylvan.config import PROJECT_ROOT, SylvanConfig
from sylvan.integrations.google_workspace import GoogleWorkspaceClient
from sylvan.memory.profile import UserProfile
from sylvan.memory.recent_work import RecentWork
from sylvan.memory.skills import SkillMemory
from sylvan.windows import background, rich_clipboard
from sylvan.safety import DRY_RUN_PREFIX, SafetyPolicy, ToastCallback, dry_run_result, is_send_click, is_shell_target
from sylvan.windows.ocr import extract_ocr_lines, extract_screen_text, find_text_in_image
from sylvan.windows.screen import (
    grab_rect,
    is_browser_title,
    window_picture_rect,
    ScreenCapture,
    encode_image_to_jpeg,
    get_active_window_title,
    get_primary_screen_rect,
    grab_raw_screen,
    is_sensitive_window,
)
from sylvan.windows.uia import (
    _find_target_hwnd_excluding_self,
    ELEMENT_REGISTRY,
    ElementRegistry,
    find_editable_controls_uia,
    find_menu_item_uia,
    page_title_of_tab,
    get_active_window_summary,
    get_chrome_address_bar_url,
    get_chrome_tabs_uia,
    get_focused_text_field,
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
    attachments = rich_clipboard.save_attachments()  # a copied file or picture must survive typing a caption or name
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
        if attachments:
            rich_clipboard.restore_attachments(attachments)
        elif old_clip is not None:
            try:
                pyperclip.copy(old_clip)
            except Exception:
                pass


def _normalize_mouse_button(button: str) -> str:
    b = str(button or "left").strip().lower()
    return b if b in ("left", "right", "middle") else "left"


def same_window_title(a: str, b: str) -> bool:
    """Whether two titles are the same window: invisible marks and a leading unread count "(3)" or clock do not count.

    Only at the start: "invoice (1).pdf" and "invoice (2).pdf" are different documents.
    """
    def _norm(title: str) -> str:
        text = "".join(ch for ch in str(title or "") if unicodedata.category(ch) != "Cf")
        text = re.sub(r"^\s*(?:\(\d+\+?\)|\d{1,3}:\d{2}(?::\d{2})?)(?=\s)", " ", text)
        return " ".join(text.split()).lower()

    return a == b or _norm(a) == _norm(b)


# When the last click was a right-click: a context menu is probably open, and the next click is meant for it.
_MENU_OPEN_S = 20.0
_last_right_click = [0.0]


def _human_click(
    x: int, y: int, clicks: int = 1, button: str = "left", pass_button_args: bool = True, background_ok: bool = True
) -> None:
    """Move cursor slightly, then perform a held mouseDown/mouseUp click for DirectX/Roblox/Electron compatibility."""
    btn = _normalize_mouse_button(button)
    _last_right_click[0] = time.monotonic() if btn == "right" else 0.0
    if not getattr(pyautogui.click, "__module__", "").startswith("pyautogui"):
        if pass_button_args:
            pyautogui.click(x=x, y=y, clicks=clicks, button=btn)
        else:
            pyautogui.click(x=x, y=y)
        return
    # Background mode: activate the control through UI Automation, pointer untouched.
    if background_ok and background.try_background_click(x, y, btn, clicks):
        return
    with background.PointerRestore():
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


_NOTEPAD_KEEP_EXTENSIONS = frozenset({
    ".txt", ".md", ".html", ".htm", ".css", ".js", ".json", ".csv", ".xml", ".svg",
    ".py", ".ini", ".log", ".yaml", ".yml", ".sql", ".ts",
})

_CONTEXT_KEYBOARD_TOOLS = frozenset({"type_text", "type_into_text", "type_into_element", "browser_type", "press_hotkey"})
_CONTEXT_CLICK_TOOLS = frozenset({"click_text", "click_visual", "click_element", "browser_click"})


def _process_and_title_for_hwnd(hwnd: int) -> tuple[str, str]:
    """Return (process exe name, window title) for a top-level window handle."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if not hwnd:
        return "", ""
    pid = ctypes.c_ulong(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    title = ""
    length = user32.GetWindowTextLengthW(hwnd)
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
    proc_name = ""
    if pid.value:
        hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if hproc:
            try:
                size = ctypes.c_ulong(1024)
                pbuf = ctypes.create_unicode_buffer(1024)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(size)):
                    proc_name = os.path.basename(pbuf.value).lower()
            finally:
                kernel32.CloseHandle(hproc)
    return proc_name, title


def _get_process_and_title_at_point(x: int, y: int) -> tuple[str, str]:
    """Return (process exe name, window title) of the top-level window under screen point (x, y)."""
    if sys.platform != "win32":
        return "", ""
    user32 = ctypes.windll.user32
    child = user32.WindowFromPoint(ctypes.wintypes.POINT(int(x), int(y)))
    if not child:
        return "", ""
    hwnd = user32.GetAncestor(child, 2) or child  # GA_ROOT
    return _process_and_title_for_hwnd(hwnd)


def _scroll_target_window(clicks: int) -> None:
    """Scroll under the cursor, unless the cursor is over Sylvan's own windows (HUD, toast, overlay):
    then scroll the centre of the window Sylvan acts on, so "scroll down" typed in the HUD scrolls the app."""
    if sys.platform != "win32":
        pyautogui.scroll(clicks)
        return
    user32 = ctypes.windll.user32
    pt = ctypes.wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    child = user32.WindowFromPoint(pt)
    hwnd = (user32.GetAncestor(child, 2) or child) if child else 0
    pid = ctypes.c_ulong(0)
    if hwnd:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not hwnd or pid.value != os.getpid():
        pyautogui.scroll(clicks)
        return
    from sylvan.windows.uia import _find_target_hwnd_excluding_self

    target = _find_target_hwnd_excluding_self()
    rect = ctypes.wintypes.RECT()
    if not target or not user32.GetWindowRect(target, ctypes.byref(rect)):
        pyautogui.scroll(clicks)
        return
    user32.SetForegroundWindow(target)
    time.sleep(0.08)
    cx, cy = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
    old = (pt.x, pt.y)
    pyautogui.moveTo(cx, cy)
    pyautogui.scroll(clicks)
    pyautogui.moveTo(*old)


def _get_target_process_and_title() -> tuple[str, str]:
    """Return (process exe name, window title) of the window Sylvan is acting on (skipping its own HUD)."""
    if sys.platform != "win32":
        return "", ""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hwnd = user32.GetForegroundWindow()
    pid = ctypes.c_ulong(0)
    if hwnd:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not hwnd or pid.value == os.getpid():
        from sylvan.windows.uia import _find_target_hwnd_excluding_self

        hwnd = _find_target_hwnd_excluding_self()
        pid = ctypes.c_ulong(0)
        if hwnd:
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return _process_and_title_for_hwnd(hwnd) if hwnd else ("", "")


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


_USERS_PATH_RE = re.compile(r"^([A-Za-z]):[\\/]+users[\\/]+([^\\/]+)(?:[\\/]+(.*))?$", re.IGNORECASE)


def fix_guessed_home_path(path: str) -> str:
    """Map C:\\Users\\<guessed name>\\... to the real home folder when that user folder doesn't exist.

    The model guesses the Windows user name from email handles (e.g. 'Hateem' for 'Hatim').
    """
    raw = str(path or "").strip()
    m = _USERS_PATH_RE.match(raw)
    if not m or m.group(2).lower() in {"public", "default", "all users", "default user"}:
        return path
    if Path(f"{m.group(1)}:/Users/{m.group(2)}").exists():
        return path
    rest = (m.group(3) or "").strip("\\/")
    return str(Path.home() / rest) if rest else str(Path.home())


def _rename_google_sheet_blocking(title: str) -> bool:
    """Rename the frontmost Google Sheet via File > Rename (Alt+/ menu search). True once the window title shows it."""
    want = title.strip().lower()

    def _title_ok() -> bool:
        return want in (_get_target_window_title() or "").lower()

    for _ in range(25):  # wait (up to ~5s) for the Sheets page itself, not just the tab, to be ready
        if "google sheets" in (_get_target_window_title() or "").lower():
            break
        time.sleep(0.2)
    for _attempt in range(2):
        _bring_window_to_front("Google Sheets")
        time.sleep(0.15)
        _press_key_reliable("escape")
        time.sleep(0.1)
        pyautogui.hotkey("alt", "/")  # Sheets "Search the menus"
        time.sleep(0.7)
        _paste_preserving_clipboard("Rename")
        time.sleep(0.9)
        _press_key_reliable("enter")  # File > Rename focuses the title box with its text selected
        time.sleep(0.6)
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.1)
        _paste_preserving_clipboard(title.strip())
        time.sleep(0.2)
        _press_key_reliable("enter")
        for _ in range(10):
            time.sleep(0.2)
            if _title_ok():
                return True
    return _title_ok()


_TITLE_SEPARATORS_RE = re.compile(r"\s+(?:-|\||\u2014|\u2013|\u00b7|\u2022)\s+")


def tab_title_matches_site(title: str, terms: list[str]) -> bool:
    """True when a Chrome tab title belongs to the site named by ``terms``.

    Only the site-name part of the title counts: the term must END the last " - " / " | " / " \u2022 " segment
    ("Board | Trello", "Photos on Unsplash") or BE the whole first segment ("Discord | #general",
    "Instagram \u2022 Direct"). "Report - Google Sheets" is Google Sheets, not google.com, and
    "Microsoft Teams" is not microsoft.com.
    """
    raw = page_title_of_tab(title).lower()
    raw = re.sub(r"^(?:\(\d+\+?\)|\d{1,3}:\d{2}(?::\d{2})?)[\s|]*", "", raw)  # "(3) WhatsApp", "0:04:30 | Jibble"
    if not raw:
        return False
    segments = [seg.strip() for seg in _TITLE_SEPARATORS_RE.split(raw)]
    last, first = segments[-1], segments[0]
    for term in terms:
        t = term.strip().lower()
        if t and (re.search(rf"(?:^|\s){re.escape(t)}$", last) or (len(segments) > 1 and first == t)):
            return True
    return False


def same_site(tab_url: str, target_url: str) -> bool:
    """Exact host match (ignoring www./m.), plus the same app on hosts that serve several (docs.google.com)."""
    from urllib.parse import urlparse

    def _norm(u: str) -> tuple[str, str]:
        parsed = urlparse(u if "://" in u else f"https://{u}")
        host = (parsed.hostname or "").lower()
        for prefix in ("www.", "m."):
            if host.startswith(prefix):
                host = host[len(prefix):]
        first = (parsed.path or "/").strip("/").split("/")[0].lower()
        return host, first

    tab_host, tab_first = _norm(tab_url)
    target_host, target_first = _norm(target_url)
    if not tab_host or tab_host != target_host:
        return False
    if target_host == "docs.google.com" and target_first and tab_first != target_first:
        return False
    return True


_BLANK_TAB_TITLES = frozenset({"", "new tab", "about:blank", "untitled"})
_BLANK_TAB_URLS = ("about:blank", "chrome://newtab", "chrome://new-tab-page", "edge://newtab")


def _tab_title(window_title: str) -> str:
    """The tab's own title: "(3) Inbox - Google Chrome" -> "inbox"."""
    text = re.sub(r"\s+-\s+Google Chrome.*$", "", str(window_title or "").strip(), flags=re.I)
    return re.sub(r"^\(\d+\)\s*", "", text).strip().lower()


def is_blank_tab(title: str, url: str) -> bool:
    """A new or empty tab: nothing is lost by loading a page in it."""
    if url:
        return url.strip().lower().startswith(_BLANK_TAB_URLS)
    return bool(title) and _tab_title(title) in _BLANK_TAB_TITLES


def same_address(shown: str, target: str) -> bool:
    """Whether the address bar already shows this page (Chrome hides "https://", "www." and the last "/")."""
    from urllib.parse import unquote

    def _norm(text: str) -> str:
        text = unquote(str(text or "").strip()).replace("\\", "/").lower()
        text = re.sub(r"^(?:https?://|file:/*)", "", text)
        return re.sub(r"^www\.", "", text).rstrip("/")

    return bool(_norm(shown)) and _norm(shown) == _norm(target)


def _wait_for_new_tab(before: str, timeout: float = 1.5) -> bool:
    """After Ctrl+T: True once Chrome's front tab is no longer the one that was there."""
    deadline = time.monotonic() + timeout
    while True:
        time.sleep(0.05)
        now = _get_target_window_title()
        if "chrome" in now.lower() and (_tab_title(now) != _tab_title(before) or is_blank_tab(now, "")):
            time.sleep(0.1)
            return True
        if time.monotonic() > deadline:
            return False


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


def _presses_plain_enter(tool_name: str, args: dict[str, Any]) -> bool:
    if tool_name == "press_hotkey":
        return [str(k).strip().lower() for k in args.get("keys", [])] in (["enter"], ["return"])
    return tool_name in _CONTEXT_KEYBOARD_TOOLS and bool(args.get("press_enter"))


def _search_unavailable(exc: Exception) -> bool:
    """Quota used up, or this key's project may not use search at all: asking again gives the same answer."""
    return any(t in str(exc).upper() for t in ("429", "RESOURCE_EXHAUSTED", "QUOTA", "403", "PERMISSION_DENIED"))


_TEXT_BOX_RE = re.compile(
    r"\b(?:type|write|add) (?:a|an|your|here|something)\b|\bask (?:anything|\w+)\b|\bmessage ?(?:\.\.|\u2026)"
    r"|\b(?:text|input|message|search|comment|reply|caption) ?(?:box|field|bar|input|area)\b|\] Edit '|\(Edit\)",
    re.IGNORECASE,
)


def _names_a_text_box(clicked: str) -> bool:
    return bool(_TEXT_BOX_RE.search(clicked)) and not re.search(r"\b(button|icon|send|tab|link|menu)\b", clicked, re.IGNORECASE)


def _foreground_pid() -> int:
    try:
        pid = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowThreadProcessId(ctypes.windll.user32.GetForegroundWindow(), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _clipboard_sequence() -> int:
    """Windows' counter of clipboard changes (reading it does not open the clipboard)."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return 0
    try:
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    except Exception:
        return 0


def _quote_field_text(text: str, limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _describe_focused_field(field: dict[str, Any]) -> str:
    """One sentence telling the agent where the text cursor is and what typing will do there."""
    label = str(field.get("name") or field.get("type") or "text field")
    value = str(field.get("value") or "")
    if not field.get("readable", True):
        return f"The text cursor is now in the field '{label}'."
    if field.get("multiline"):
        if not value.strip():
            return f"The text cursor is now in the empty editor '{label}'; typing goes there."
        return (
            f"The text cursor is now in the editor '{label}' ({len(value)} chars already there); typing inserts at "
            "the cursor."
        )
    if not value.strip():
        return f"The text cursor is now in the field '{label}' (no readable text in it); type_text types there."
    selected = str(field.get("selected") or "")
    if selected and selected.strip() == value.strip():
        return (
            f"The text cursor is now in the field '{label}' with all of its text \"{_quote_field_text(value)}\" "
            "selected: typing replaces it."
        )
    return (
        f"The text cursor is now INSIDE the field '{label}', which already contains \"{_quote_field_text(value)}\". "
        "Typing inserts at the cursor and does NOT replace that text: to replace it, use type_text(..., clear_first=true)."
    )


def _typed_into_middle(before: str, after: str, typed: str) -> bool:
    """True when `typed` landed strictly inside existing text, e.g. 'Untitled prMurree Day Tripesentation'."""
    before, typed = before.strip(), typed.strip()
    if not before or not typed or typed in before:
        return False
    idx = after.find(typed)
    if idx <= 0:
        return False
    head, tail = after[:idx], after[idx + len(typed):]
    return bool(head.strip()) and bool(tail.strip()) and (head + tail).strip() == before


def _select_current_line() -> None:
    """Select a single-line field's whole text: End, then Shift+Home.

    Sent with the extended-key flag: pyautogui sends Home/End as numpad keys, and with NumLock on Windows then
    drops the Shift, so the caret just jumps to the start and the text is inserted there instead of replaced.
    """
    if os.getenv("PYTEST_CURRENT_TEST"):
        _press_key_reliable("end")
        pyautogui.hotkey("shift", "home")
        return
    key = ctypes.windll.user32.keybd_event
    ext, up = 0x1, 0x2
    vk_shift, vk_home, vk_end = 0x10, 0x24, 0x23
    key(vk_end, 0, ext, 0)
    key(vk_end, 0, ext | up, 0)
    time.sleep(0.03)
    key(vk_shift, 0, 0, 0)
    time.sleep(0.02)
    key(vk_home, 0, ext, 0)
    key(vk_home, 0, ext | up, 0)
    time.sleep(0.02)
    key(vk_shift, 0, up, 0)
    time.sleep(0.03)


# Canvas editors (Google Slides/Docs) take keystrokes through a hidden field that always reads as empty, and password
# boxes read as dots. Reporting that as "Field now reads ''" told the agent its typing had failed when it had not.
_UNREADABLE_NOTE = " This field does not expose its text, so check the screenshot to see that it landed."


def _readback_is_blank(old_val: str, new_val: str, typed: str) -> bool:
    """True when the field's value says nothing about whether `typed` went in."""
    if not typed.strip() or typed.strip() in new_val:
        return False
    return new_val == old_val or not new_val.strip(" \t\r\n\u200b\ufeff\u2022\u25cf*")


def _press_enter_after_typing() -> None:
    time.sleep(0.05)
    _press_key_reliable("enter")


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
        self.extension_bridge = BrowserExtensionBridge(port=getattr(config, "extension_bridge_port", 9223))
        self.google_workspace = GoogleWorkspaceClient()
        self.profile = profile or UserProfile()
        self.skills = SkillMemory()
        self.work = RecentWork()
        self._held_write: Optional[tuple[float, str]] = None
        self.on_click = on_click
        self.genai_client = genai_client
        self._enable_visual_verify: bool = not bool(os.getenv("PYTEST_CURRENT_TEST"))
        self._last_dom_labels: dict[int, str] = {}
        # Offline tests run inside a terminal, so real foreground lookup would misclassify; tests inject their own.
        self.target_context_fn: Callable[[], tuple[str, str]] = (
            (lambda: ("", "")) if os.getenv("PYTEST_CURRENT_TEST") else _get_target_process_and_title
        )
        self.point_context_fn: Callable[[int, int], tuple[str, str]] = (
            (lambda _x, _y: ("", "")) if os.getenv("PYTEST_CURRENT_TEST") else _get_process_and_title_at_point
        )

    _clipboard_seq = 0

    async def _capture_before_thumb(self) -> Any:
        self._clipboard_seq = _clipboard_sequence()  # to tell whether this click copied something
        if not self._enable_visual_verify:
            return None
        try:
            return await asyncio.to_thread(_capture_viewport_thumb)
        except Exception:
            return None

    async def _verify_visual_change(self, before_thumb: Any, delay: float = 0.18) -> tuple[Optional[bool], Optional[float]]:
        if before_thumb is None or not self._enable_visual_verify:
            return None, None
        if not os.getenv("PYTEST_CURRENT_TEST"):
            await asyncio.sleep(delay)
        try:
            after_thumb = await asyncio.to_thread(_capture_viewport_thumb)
        except Exception:
            return None, None
        if after_thumb is None:
            return None, None
        delta = float(_thumb_mad(before_thumb, after_thumb))
        return delta >= 0.4, round(delta, 2)

    # Reading the focused field is one UIA call; never let a hung app stall a click or a keystroke on it.
    FOCUSED_FIELD_TIMEOUT_S = 1.5

    _focus_reader_warm: set[int] = set()  # processes whose accessibility tree has been asked for once

    async def _focused_text_field(self) -> Optional[dict[str, Any]]:
        """The text field that has keyboard focus (with its current text), or None."""
        try:
            field = await asyncio.wait_for(asyncio.to_thread(get_focused_text_field), self.FOCUSED_FIELD_TIMEOUT_S)
            if os.getenv("PYTEST_CURRENT_TEST"):
                return field
            pid = _foreground_pid()
            if field is None and pid not in WindowsActions._focus_reader_warm:
                # Chrome and WhatsApp each build their accessibility tree on the first query, which comes back empty.
                await asyncio.sleep(0.15)
                field = await asyncio.wait_for(asyncio.to_thread(get_focused_text_field), self.FOCUSED_FIELD_TIMEOUT_S)
            WindowsActions._focus_reader_warm.add(pid)
            return field
        except Exception:
            return None

    _NO_CHANGE_NOTE = (
        " Note: screen barely changed—the click may have missed, hit the wrong item, or the target was already open. "
        "Look at the screenshot before deciding; do not repeat the same click blindly."
    )

    async def _typed_outcome(self, detail: str, has_focus: bool) -> dict[str, Any]:
        """Typing result plus the real name of the field (it was found by its on-screen text, which OCR can misread)."""
        out: dict[str, Any] = {"status": "ok", "detail": detail}
        field = await self._focused_text_field() if has_focus else None
        if field is not None:
            out["focused_field"] = {"type": field.get("type"), "name": field.get("name"), "multiline": field.get("multiline")}
        return out

    async def _copied_link(self, clicked: str) -> str:
        """After clicking a 'Copy ...' control: the link it put on the clipboard, or ''.

        Only a link is ever returned, so clicking 'Copy password' never hands a secret to the model.
        """
        if not re.search(r"\bcopy\b", clicked, re.IGNORECASE):
            return ""
        before = self._clipboard_seq
        for _ in range(8):
            if _clipboard_sequence() != before:
                text = str(await asyncio.to_thread(pyperclip.paste) or "").strip()
                if re.fullmatch(r"https?://\S{4,2000}", text):
                    return text
            await asyncio.sleep(0.15)
        return ""

    async def _click_outcome(
        self,
        detail: str,
        changed: Optional[bool],
        delta: Optional[float],
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Build a click result, saying when the click put the text cursor into a field (and what the field holds).

        Clicking a title, a search box or a form field barely changes the pixels, so "screen barely changed" used to
        read as a miss, and the agent then typed into the middle of the existing text ("Untitled prMurree Day
        Tripesentation"). Reading the focused control tells it what actually happened.
        """
        out: dict[str, Any] = {"status": "ok", **(extra or {})}
        field = await self._focused_text_field()
        if field is not None:
            out["focused_field"] = {k: field.get(k) for k in ("type", "name", "value", "multiline")}
            out["focused_field"]["value"] = str(field.get("value", ""))[:300]
            detail += " " + _describe_focused_field(field)
            if changed is False:
                changed = True  # the caret landing in a field is the intended (tiny) change, not a miss
        elif changed is False and _names_a_text_box(detail.split(" at (", 1)[0]):
            # Only a thin caret appears, and some apps (WhatsApp) don't tell us which field has focus.
            changed = None
            detail += " A text box shows little change when clicked: go on and type or paste, then check it landed."
        elif changed is False:
            detail += self._NO_CHANGE_NOTE
        try:
            link = await self._copied_link(detail.split(" at (", 1)[0])
        except Exception:
            link = ""
        if link:
            out["copied_link"] = link
            detail = f"{detail.split(' Note: screen barely changed', 1)[0]} Copied to the clipboard: {link}"
            changed = True if changed is False else changed
        out["detail"] = detail
        if changed is not None:
            out["screen_changed"] = changed
            out["visual_delta"] = delta
        return out

    def _notify_click(self, x: int, y: int) -> None:
        if self.on_click is not None:
            try:
                self.on_click(int(x), int(y))
            except Exception:
                pass

    async def _guard_context(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Attach target window/process/label so the safety policy can judge Tier 1 calls in context."""
        ctx = dict(args)
        if tool_name in _CONTEXT_KEYBOARD_TOOLS or tool_name in _CONTEXT_CLICK_TOOLS:
            try:
                proc, title = await asyncio.to_thread(self.target_context_fn)
                ctx["_target_process"] = proc
                ctx["_target_window"] = title
            except Exception:
                pass
        if tool_name == "click_element":
            item = self.registry.get(int(args.get("element_id", -1)))
            if item:
                ctx["_target_label"] = str(item.get("name") or item.get("text") or "")
        elif tool_name == "browser_click":
            ctx["_target_label"] = self._last_dom_labels.get(int(args.get("element_id", -1)), "")
        if _presses_plain_enter(tool_name, args):
            await self._note_message_send(tool_name, args, ctx)
        if self._pasted[1] and self._pasted[0] == str(ctx.get("_target_process", "")):
            ctx["_attached"] = self._pasted[1]
        return ctx

    # (process, what) pasted with Ctrl+V and not sent yet, so the confirmation can name the attachment.
    _pasted: tuple[str, str] = ("", "")

    def _target_process(self) -> str:
        try:
            return str(self.target_context_fn()[0])
        except Exception:
            return ""

    async def _note_message_send(self, tool_name: str, args: dict[str, Any], ctx: dict[str, Any]) -> None:
        """Tell the safety policy when this Enter would deliver a message to a person (RULES.md: Tier 2)."""
        from sylvan.agent.intent import enter_sends_to_person  # lazy: the agent package imports this module

        if tool_name == "type_into_text":
            label = str(args.get("text_query", ""))
        elif tool_name in ("type_into_element", "browser_type"):
            eid = int(args.get("element_id", -1))
            label = self._last_dom_labels.get(eid, "") if tool_name == "browser_type" else ""
            label = label or str((self.registry.get(eid) or {}).get("name") or "")
        else:
            field = await self._focused_text_field()
            label = str((field or {}).get("name") or "")
            ctx["_target_text"] = str((field or {}).get("value") or "")
        ctx["_sends_to_person"] = enter_sends_to_person(label, str(ctx.get("_target_window", "")))

    async def _guard_click_point(self, tool_name: str, args: dict[str, Any], x: int, y: int) -> Optional[dict[str, Any]]:
        """Re-check a typing action at the exact point it will click to focus.

        The first _guard sees only the foreground window; clicking a field can focus a terminal that
        sits behind it. If the point lands in a shell (and the foreground check didn't already ask),
        ask the user before typing.
        """
        try:
            proc, title = await asyncio.to_thread(self.point_context_fn, int(x), int(y))
        except Exception:
            return None
        if not is_shell_target(proc, title):
            return None
        try:
            fg_proc, fg_title = await asyncio.to_thread(self.target_context_fn)
        except Exception:
            fg_proc, fg_title = "", ""
        if is_shell_target(fg_proc, fg_title):
            return None  # already confirmed by the foreground check
        allowed, reason = await self.safety.authorize(
            tool_name=tool_name,
            args={**args, "_target_process": proc, "_target_window": title},
            toast_callback=self.toast_callback,
        )
        if not allowed:
            if reason.startswith(DRY_RUN_PREFIX):
                return dry_run_result(reason)
            return {"status": "blocked", "detail": reason}
        return None

    async def _guard(self, tool_name: str, args: dict[str, Any]) -> Optional[dict[str, Any]]:
        try:
            ctx_args = await self._guard_context(tool_name, args)
        except Exception:
            ctx_args = args
        allowed, reason = await self.safety.authorize(
            tool_name=tool_name,
            args=ctx_args,
            toast_callback=self.toast_callback,
        )
        if not allowed:
            if reason.startswith(DRY_RUN_PREFIX):
                return dry_run_result(reason)
            return {"status": "blocked", "detail": reason}
        if ctx_args.get("_attached") and (ctx_args.get("_sends_to_person") or is_send_click(tool_name, ctx_args)):
            self._pasted = ("", "")  # going out now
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
            if self.extension_bridge.is_connected():
                ext_res = await self.extension_bridge.get_page_text(max_chars=limit)
                if ext_res.get("status") == "ok" and ext_res.get("text"):
                    return {
                        "status": "ok",
                        "source": "chrome_extension",
                        "window": ext_res.get("title") or fg_title,
                        "url": ext_res.get("url", ""),
                        "text": ext_res["text"],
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
            and not same_window_title(fg_title, self.registry.window_title)
            and "SylvanHUD" not in fg_title
        )
        # A menu just opened by a right-click is what the user means: "Pin" is its item, not "Downloads - pinned" elsewhere.
        menu_item = None
        if time.monotonic() - _last_right_click[0] < _MENU_OPEN_S:
            menu_item = await asyncio.to_thread(find_menu_item_uia, (text_query,))
        elem = None if stale_cache else self.registry.find_by_text(text_query, prefer_content_y=content_y)
        if menu_item is not None:
            elem = {"type": "MenuItem", **menu_item}
        interactive_uia = {"Button", "MenuItem", "TabItem", "Hyperlink", "CheckBox", "RadioButton", "ListItem"}
        has_interactive_content = menu_item is not None or (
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
                # Already safety-checked above for this label: don't ask the user a second time.
                return await self._click_visual_unguarded(
                    text_query, {"target": text_query, "button": args["button"], "clicks": args["clicks"]}
                )
            return {"status": "error", "detail": f"Could not find '{text_query}' on screen."}

        x, y = int(elem["x"]), int(elem["y"])
        if uipi_err := await asyncio.to_thread(_uipi_block_reason, x, y):
            return {"status": "error", "elevated_window": True, "detail": uipi_err}
        before_thumb = await self._capture_before_thumb()
        self._notify_click(x, y)
        await asyncio.to_thread(
            _human_click,
            x,
            y,
            args["clicks"],
            args["button"],
        )
        changed, delta = await self._verify_visual_change(before_thumb)
        detail = f"Clicked '{elem['name']}' ({elem['type']}) at ({x}, {y})."
        if text_query.strip().lower() not in str(elem.get("name", "")).lower():
            detail += f" (closest visible match for '{text_query}'—confirm it is the right item)"
        return await self._click_outcome(detail, changed, delta)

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
            and not same_window_title(fg_title, self.registry.window_title)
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
            and not same_window_title(fg_title, self.registry.window_title)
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
            and not same_window_title(fg_title, self.registry.window_title)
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
            if elem is None and is_browser and q_lower in ("search", "search box", "search bar", "google search"):
                deep_edits = await asyncio.to_thread(find_editable_controls_uia)
                elem = _match_editable_list(deep_edits, ("search", "query", "q"), content_y=content_y)
            if elem is None:
                raw_img = await asyncio.to_thread(grab_raw_screen)
                ocr_hit = await asyncio.to_thread(find_text_in_image, raw_img, text_query, content_y)
                if ocr_hit is not None:
                    is_footer_search = (
                        is_browser
                        and q_lower in ("search", "search box", "search bar", "google search")
                        and getattr(raw_img, "height", 0) > 0
                        and int(ocr_hit.get("y", 0)) > int(raw_img.height * 0.90)
                    )
                    if not is_footer_search:
                        elem = ocr_hit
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
        if blocked := await self._guard_click_point("type_into_text", args, x, y):
            return blocked

        def _focus_and_enter() -> None:
            self._notify_click(x, y)
            if not press_enter and not email_kind and background.try_background_set_value(x, y, text, bool(clear_first)):
                return False  # typed via UI Automation: no click, no focus change
            _human_click(x, y, pass_button_args=False, background_ok=False)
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
            return True

        has_focus = await asyncio.to_thread(_focus_and_enter)
        return await self._typed_outcome(
            f"Entered {len(text)} chars into '{elem['name']}' ({elem.get('type', 'Control')}) at ({x}, {y}).",
            has_focus and not press_enter,
        )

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
            and not same_window_title(fg_title, self.registry.window_title)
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
        before_thumb = await self._capture_before_thumb()
        self._notify_click(x, y)
        await asyncio.to_thread(
            _human_click,
            x,
            y,
            args["clicks"],
            args["button"],
        )
        changed, delta = await self._verify_visual_change(before_thumb)
        detail = f"Clicked [{element_id}] {elem['type']} '{elem['name']}' at ({x}, {y})."
        return await self._click_outcome(detail, changed, delta)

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
            and not same_window_title(fg_title, self.registry.window_title)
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
        if blocked := await self._guard_click_point("type_into_element", args, x, y):
            return blocked

        def _focus_and_enter() -> None:
            self._notify_click(x, y)
            if not press_enter and background.try_background_set_value(x, y, text, False):
                return False  # typed via UI Automation: no click, no focus change
            _human_click(x, y, pass_button_args=False, background_ok=False)
            time.sleep(0.16)
            if len(text) > 20 or "\n" in text or not text.isascii():
                _paste_preserving_clipboard(text)
            else:
                pyautogui.write(text, interval=0.015)
            if press_enter:
                time.sleep(0.05)
                _press_key_reliable("enter")
            return True

        has_focus = await asyncio.to_thread(_focus_and_enter)
        return await self._typed_outcome(
            f"Entered {len(text)} chars into [{element_id}] '{elem['name']}'.", has_focus and not press_enter
        )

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
        if not re.search(r"[A-Za-z]{3,}", re.sub(r"\b(point|x|y|box|coords?)\b", "", str(target or ""), flags=re.I)):
            return {
                "status": "error",
                "detail": (
                    "click_visual needs a DESCRIPTION of what to click (e.g. 'second mountain photo in the results "
                    "grid', 'Download button at top right'), not coordinates. Describe what you see."
                ),
            }
        args = {"target": target, "button": _normalize_mouse_button(button), "clicks": int(clicks)}
        if blocked := await self._guard("click_visual", args):
            return blocked
        return await self._click_visual_unguarded(target, args)

    async def _click_visual_unguarded(self, target: str, args: dict[str, Any]) -> dict[str, Any]:
        """click_visual after its safety check (also used by click_text's fallback, which already checked)."""
        button = args["button"]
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
        if active_client is None and (self.config.proxy_url or self.config.has_auth()):
            active_client = self.config.build_genai_client()
        finder = getattr(self.config, "grounding_model_id", "") or self.config.reasoning_model_id
        res = await locate_visual_target(
            image=raw_img,
            target=target,
            api_key=primary_key,
            model_id=finder,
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
                        model_id=finder,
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
        before_thumb = await self._capture_before_thumb()
        self._notify_click(x, y)
        await asyncio.to_thread(
            _human_click,
            x,
            y,
            args["clicks"],
            args["button"],
        )
        changed, delta = await self._verify_visual_change(before_thumb)
        detail = f"Clicked '{label}' (visual) at ({x}, {y})."
        return await self._click_outcome(detail, changed, delta, extra={"x": x, "y": y})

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

        def _enter_text(replace_all: bool, select_line: bool = False) -> None:
            if select_line:
                # Single-line field: End, Shift+Home selects exactly its text (Ctrl+A is ignored by some fields).
                _select_current_line()
            elif replace_all:
                pyautogui.hotkey("ctrl", "a")
                time.sleep(0.05)
                _press_key_reliable("backspace")
                time.sleep(0.05)
            if len(text) > 20 or "\n" in text or not text.isascii():
                _paste_preserving_clipboard(text)
            else:
                pyautogui.write(text, interval=0.015)

        def _do_type() -> None:
            fg = get_active_window_title()
            if "sylvanhud" in fg.lower() or "sylvantoast" in fg.lower():
                from sylvan.windows.uia import _find_target_hwnd_excluding_self

                hwnd = _find_target_hwnd_excluding_self()
                if hwnd:
                    ctypes.windll.user32.SetForegroundWindow(hwnd)
                    time.sleep(0.12)
            _enter_text(clear_first)

        before = None if clear_first else await self._focused_text_field()
        await asyncio.to_thread(_do_type)
        detail = f"Entered {len(text)} characters."
        out: dict[str, Any] = {"status": "ok"}
        # Check the field BEFORE Enter: Enter often commits and moves focus away (titles, search boxes).
        after = await self._focused_text_field() if before is not None or clear_first else None
        if (
            before is not None and after is not None
            and before.get("readable") and after.get("readable")
            and not before.get("multiline") and not after.get("multiline")
        ):
            old_val, new_val = str(before.get("value") or ""), str(after.get("value") or "")
            if _typed_into_middle(old_val, new_val, text):
                idx = new_val.find(text.strip())
                head, tail = new_val[:idx], new_val[idx + len(text.strip()):]
                if head[-1:].isalnum() and tail[:1].isalnum():
                    # Split a word in half: never what anyone wants. Replace the field's text with what was meant.
                    await asyncio.to_thread(_enter_text, False, True)
                    fixed = await self._focused_text_field()
                    new_val = str((fixed or {}).get("value") or "")
                    if fixed is not None and new_val.strip() == text.strip():
                        detail += (
                            f" The cursor was inside the existing text \"{_quote_field_text(old_val)}\", so the typing "
                            f"split a word; Sylvan replaced the field's text instead. Field now reads \"{_quote_field_text(new_val)}\"."
                        )
                        out["auto_replaced"] = True
                    else:
                        detail += (
                            f" WARNING: the cursor was inside the existing text \"{_quote_field_text(old_val)}\" and the "
                            f"typing split a word; fixing it did not work. Field now reads \"{_quote_field_text(new_val)}\". "
                            "Select the field's whole text yourself, then type again."
                        )
                else:
                    detail += (
                        f" WARNING: the text went into the MIDDLE of the existing text. Field now reads "
                        f"\"{_quote_field_text(new_val)}\". If you meant to replace it, call type_text(..., clear_first=true)."
                    )
            elif _readback_is_blank(old_val, new_val, text):
                detail += _UNREADABLE_NOTE
            else:
                detail += f" Field now reads \"{_quote_field_text(new_val)}\"."
            if not _readback_is_blank(old_val, new_val, text):
                out["field_value"] = new_val[:300]
        elif after is not None and after.get("readable") and not after.get("multiline"):
            new_val = str(after.get("value") or "")
            if clear_first and text.strip() and text.strip() in new_val and new_val.strip() != text.strip():
                # Ctrl+A didn't select everything, so old text survived the clear: select the line and retype.
                await asyncio.to_thread(_enter_text, False, True)
                fixed = await self._focused_text_field()
                if fixed is not None:
                    new_val = str(fixed.get("value") or "")
                if new_val.strip() != text.strip():
                    detail += " WARNING: clearing the field did not remove all of its old text."
            if _readback_is_blank("", new_val, text):
                detail += _UNREADABLE_NOTE
            else:
                out["field_value"] = new_val[:300]
                detail += f" Field now reads \"{_quote_field_text(new_val)}\"."
        if press_enter:
            await asyncio.to_thread(_press_enter_after_typing)
        out["detail"] = detail
        return out

    async def write_text(
        self,
        content: str,
        field: str = "",
        formatted: bool = True,
        clear_first: bool = False,
    ) -> dict[str, Any]:
        """Write a whole block (doc, email body, note, list) in ONE paste at the cursor or into `field`.

        Markdown (# headings, **bold**, *italic*, - bullets, 1. numbered, [text](url)) becomes real formatting in rich
        editors (Google Docs, Word, Gmail, Outlook, Notion); plain-text apps get clean text without the markdown marks.
        """

        args = {"content": content, "field": field, "formatted": bool(formatted), "clear_first": bool(clear_first)}
        if blocked := await self._guard("write_text", args):
            return blocked
        if not str(content or "").strip():
            return {"status": "error", "detail": "Nothing to write: content is empty."}
        if field.strip():
            clicked = await self.click_text(text_query=field)
            if clicked.get("status") != "ok":
                return {
                    "status": "error",
                    "detail": f"Couldn't find the field '{field}' to write into: {clicked.get('detail', '')}. "
                    "Click the spot first (click_text/click_visual), then call write_text without field.",
                }
            await asyncio.sleep(0.15)
        rich = bool(formatted) and rich_clipboard.looks_like_markdown(content)

        def _do_write() -> bool:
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
            try:
                _plain, used_html = rich_clipboard.paste_rich(content, rich=rich)
                return used_html
            except Exception:
                _paste_preserving_clipboard(rich_clipboard.markdown_to_plain(content) if rich else content)
                return False

        used_html = await asyncio.to_thread(_do_write)
        lines = len([ln for ln in str(content).splitlines() if ln.strip()])
        how = "with formatting (rich editors keep headings/bold/lists)" if used_html else "as plain text"
        return {
            "status": "ok",
            "detail": f"Pasted {len(content)} chars / {lines} lines in one go {how}. Check the screenshot that it landed in the right place.",
        }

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

        if args["keys"] == ["ctrl", "v"]:
            attached = rich_clipboard.describe_attachments(await asyncio.to_thread(rich_clipboard.save_attachments))
            if attached:
                self._pasted = (await asyncio.to_thread(self._target_process), attached)
        await asyncio.to_thread(_do_hotkey)
        return {"status": "ok", "detail": f"Pressed hotkey {'+'.join(args['keys'])}."}

    async def scroll(self, clicks: int) -> dict[str, Any]:
        """Scroll up (positive) or down (negative)."""
        args = {"clicks": int(clicks)}
        if blocked := await self._guard("scroll", args):
            return blocked
        await asyncio.to_thread(_scroll_target_window, args["clicks"])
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
            if low in ("sylvan chrome", "chrome debug", "debug chrome"):
                chrome_paths = [
                    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                ]
                exe = next((p for p in chrome_paths if Path(p).exists()), "chrome.exe")
                profile_dir = PROJECT_ROOT / "data" / "chrome_profile"
                profile_dir.mkdir(parents=True, exist_ok=True)
                subprocess.Popen([
                    exe,
                    "--remote-debugging-port=9222",
                    f"--user-data-dir={profile_dir}",
                ])
                time.sleep(1.5)
                return {"status": "ok", "detail": "Launched dedicated Sylvan Chrome with CDP on port 9222."}
            if low in ("chrome", "google chrome"):
                existing = _bring_window_to_front("Google Chrome")
                if existing:
                    return {"status": "ok", "detail": f"Focused already-open window '{existing}'."}
                chrome_paths = [
                    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                ]
                exe = next((p for p in chrome_paths if Path(p).exists()), "chrome.exe")
                # No --remote-debugging-port on the user's real profile: Chrome 136+ ignores it there, and
                # where it works it exposes every logged-in session on an unauthenticated local port.
                # DOM control on the normal profile goes through the Sylvan extension bridge instead;
                # CDP is only used with the isolated "sylvan chrome" profile above.
                subprocess.Popen([exe])
                time.sleep(1.5)
                return {"status": "ok", "detail": "Launched Chrome."}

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

    async def list_directory(self, path: str, newest_first: bool = False) -> dict[str, Any]:
        """List files and folders inside a directory (newest_first=True to find what just arrived, e.g. downloads)."""
        path = fix_guessed_home_path(path)
        args = {"path": path, "newest_first": bool(newest_first)}
        if blocked := await self._guard("list_directory", args):
            return blocked

        def _list() -> dict[str, Any]:
            target = Path(path).expanduser()
            if not target.exists():
                return {"status": "error", "detail": f"Path not found: {target}"}
            if not target.is_dir():
                return {"status": "error", "detail": f"Not a directory: {target}"}
            entries = list(target.iterdir())

            def _mtime(p: Path) -> float:
                try:
                    return p.stat().st_mtime
                except OSError:
                    return 0.0

            entries.sort(key=_mtime, reverse=True) if newest_first else entries.sort()
            now = time.time()
            items = []
            for p in entries[:100]:
                item: dict[str, Any] = {"name": p.name, "is_dir": p.is_dir()}
                try:
                    st = p.stat()
                    item["modified_ago_s"] = int(now - st.st_mtime)
                    if not item["is_dir"]:
                        item["size_kb"] = round(st.st_size / 1024, 1)
                except OSError:
                    pass
                if p.suffix.lower() in (".crdownload", ".part", ".tmp"):
                    item["still_downloading"] = True
                items.append(item)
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

    READ_FILE_CHARS = 24000

    async def read_file(self, path: str, offset: int = 0) -> dict[str, Any]:
        """Read a UTF-8 text file; long files come in parts (continue with ``offset=next_offset``)."""
        if blocked := await self._guard("read_file", {"path": path}):
            return blocked

        def _read() -> dict[str, Any]:
            target = Path(path).expanduser()
            if not target.exists() or not target.is_file():
                return {"status": "error", "detail": f"File not found: {target}"}
            text = target.read_text(encoding="utf-8", errors="replace")
            self.work.note_read(target)
            start = max(0, int(offset or 0))
            end = start + self.READ_FILE_CHARS
            out = {"status": "ok", "path": str(target), "content": text[start:end], "truncated": len(text) > end}
            if out["truncated"]:
                out["next_offset"] = end
                out["detail"] = f"Showing characters {start}-{end} of {len(text)}. Read the rest before rewriting this file."
            return out

        try:
            return await asyncio.to_thread(_read)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}

    # A held-back text can be saved under another name without the model writing it all again.
    SAME_CONTENT = "SAME_CONTENT"
    HELD_WRITE_S = 300.0

    def _held_or(self, content: str) -> tuple[Optional[str], bool]:
        """(text to save, was it held back before). SAME_CONTENT stands for the text just held back; None: it is gone."""
        if str(content).strip() != self.SAME_CONTENT:
            return content, False
        held, self._held_write = self._held_write, None
        return (held[1] if held and time.monotonic() - held[0] < self.HELD_WRITE_S else None), True

    def _hold_back(self, target: Path, content: str, separate_file: bool) -> Optional[dict[str, Any]]:
        """Ask first when it is unclear whether this is a new version of an earlier file or something else."""
        if target.exists():
            made_for = self.work.made_for_something_earlier(target)
            if not made_for:
                return None
            self._held_write = (time.monotonic(), content)
            return {
                "status": "error",
                "existing_path": str(target),
                "detail": (
                    f"NOT saved yet: '{target}' already exists; you made it for: \"{made_for}\". If this is an improved version of "
                    f"that same thing, repeat this call with content='{self.SAME_CONTENT}'. If it is something else, use another "
                    f"file name with content='{self.SAME_CONTENT}', so the earlier file is kept."
                ),
            }
        if separate_file:
            return None
        earlier = self.work.earlier_version_of(target)
        if earlier is None:
            return None
        self._held_write = (time.monotonic(), content)
        return {
            "status": "error",
            "existing_path": str(earlier),
            "detail": (
                f"NOT saved yet: you already made '{earlier}', and '{target.name}' looks like a new version of it. If the user "
                f"wants that file changed or improved, call this again with the path '{earlier}' and content='{self.SAME_CONTENT}'. "
                f"Only if they asked for a separate file, repeat this call with separate_file=true and content='{self.SAME_CONTENT}'."
            ),
        }

    _NOTHING_HELD = {"status": "error", "detail": "There is no held-back text to save any more. Send the full content."}

    async def write_file(self, path: str, content: str, separate_file: bool = False) -> dict[str, Any]:
        """Create a text file, or update one Sylvan made. Any other existing file asks first (Allow/Block toast)."""
        path = fix_guessed_home_path(path)
        target = Path(path).expanduser()
        text, decided = self._held_or(content)
        if text is None:
            return dict(self._NOTHING_HELD)
        mine = await asyncio.to_thread(self.work.state, target) == "mine"
        if blocked := await self._guard("write_file", {"path": path, "own_unchanged_file": mine}):
            return blocked
        if not decided and (mine or not target.exists()) and (held := self._hold_back(target, text, bool(separate_file))):
            return held

        def _write() -> dict[str, Any]:
            existed = target.exists()
            target.parent.mkdir(parents=True, exist_ok=True)
            if existed:
                self.work.keep_version(target)
            target.write_text(text, encoding="utf-8")
            self.work.note_file(target)
            return {"status": "ok", "path": str(target), "updated": existed,
                    "detail": f"{'Updated' if existed else 'Wrote'} {target} ({len(text)} chars)."}

        try:
            return await asyncio.to_thread(_write)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}

    async def move_or_rename_path(self, source: str, destination: str) -> dict[str, Any]:
        """Move or rename a file or folder (asks first when safety._move_risk finds a reason)."""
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

    async def make_folder(self, path: str) -> dict[str, Any]:
        """Create a folder (and any missing parent folders). Does nothing if it already exists."""
        path = fix_guessed_home_path(path)
        if blocked := await self._guard("make_folder", {"path": path}):
            return blocked
        try:
            target = Path(path).expanduser()
            existed = target.is_dir()
            await asyncio.to_thread(lambda: target.mkdir(parents=True, exist_ok=True))
        except Exception as exc:
            return {"status": "error", "detail": f"Couldn't create folder {path}: {exc}"}
        return {
            "status": "ok",
            "path": str(target),
            "detail": f"Folder {'already existed' if existed else 'created'}: {target}",
        }

    async def download_file(self, url: str, destination: str) -> dict[str, Any]:
        """Download a file from a direct URL to `destination` (a full file path, or a folder to keep the original name).

        If the destination has no extension, one is added from the server's content type (e.g. .jpg).
        """
        import mimetypes
        import urllib.parse
        import urllib.request

        destination = fix_guessed_home_path(destination)
        args = {"url": url, "destination": destination}
        if blocked := await self._guard("download_file", args):
            return blocked
        clean_url = str(url or "").strip()
        if not re.match(r"^https?://", clean_url, re.IGNORECASE):
            return {"status": "error", "detail": "download_file needs a direct http(s) URL."}

        def _download() -> dict[str, Any]:
            req = urllib.request.Request(
                clean_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                ctype = str(resp.headers.get("Content-Type", "")).split(";")[0].strip().lower()
                dest = Path(destination).expanduser()
                if dest.is_dir() or str(destination).endswith(("\\", "/")):
                    name = Path(urllib.parse.urlparse(resp.geturl()).path).name or "download"
                    dest = dest / name
                if ctype == "text/html" and dest.suffix.lower() not in (".html", ".htm"):
                    return {
                        "status": "error",
                        "detail": (
                            "That URL is a web PAGE, not the file itself. Get the file's direct address: right-click the "
                            "image/link on the page → 'Copy image address' or 'Copy link address', then read_clipboard."
                        ),
                    }
                if not dest.suffix:
                    ext = mimetypes.guess_extension(ctype) or ""
                    dest = dest.with_name(dest.name + {".jpe": ".jpg", ".jpeg": ".jpg"}.get(ext, ext))
                dest.parent.mkdir(parents=True, exist_ok=True)
                limit = 500 * 1024 * 1024
                size = 0
                tmp = dest.with_name(dest.name + ".part")
                with open(tmp, "wb") as fh:
                    while True:
                        chunk = resp.read(1024 * 256)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > limit:
                            fh.close()
                            tmp.unlink(missing_ok=True)
                            return {"status": "error", "detail": "File is larger than 500 MB; not downloaded."}
                        fh.write(chunk)
                tmp.replace(dest)
            return {
                "status": "ok",
                "path": str(dest),
                "content_type": ctype,
                "size_kb": round(size / 1024, 1),
                "detail": f"Downloaded {round(size / 1024)} KB ({ctype or 'unknown type'}) to {dest}",
            }

        try:
            return await asyncio.to_thread(_download)
        except Exception as exc:
            return {"status": "error", "detail": f"Download failed: {exc}"}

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

    async def take_screenshot(self, area: str = "window", filename: str = "") -> dict[str, Any]:
        """Save a PNG of the current page/window (or the whole screen) and copy it so Ctrl+V pastes it anywhere."""
        whole = str(area or "").strip().lower() in ("screen", "full", "desktop", "fullscreen")
        args = {"area": "screen" if whole else "window", "filename": str(filename or "")}
        if blocked := await self._guard("take_screenshot", args):
            return blocked
        title = await asyncio.to_thread(_get_target_window_title)
        if is_sensitive_window(title, self.config.privacy_blocklist):
            return {"status": "error", "detail": "Not taken: a privacy-blocked window is open."}

        def _work() -> Optional[tuple[Path, tuple[int, int]]]:
            rect = None
            if not whole:
                hwnd = _find_target_hwnd_excluding_self()
                rect = window_picture_rect(hwnd, title) if hwnd else None
                if rect is None and hwnd and is_browser_title(title):
                    time.sleep(0.4)  # Chrome's first accessibility read after a start can come back empty
                    rect = window_picture_rect(hwnd, title)
                if rect is None and is_browser_title(title):
                    return None
            image = grab_rect(rect) if rect else grab_raw_screen()
            stem = re.sub(r"[^\w\- ]+", "", Path(args["filename"]).stem).strip()[:60]
            folder = self.screenshot_dir
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{stem or 'Screenshot'} {datetime.now():%Y-%m-%d %H%M%S}.png"
            image.save(path)
            bmp = io.BytesIO()
            image.save(bmp, "BMP")
            rich_clipboard.set_clipboard_file(str(path), bmp.getvalue()[14:])  # a DIB is a BMP without its file header
            return path, image.size

        taken = await asyncio.to_thread(_work)
        if taken is None:
            return {"status": "error", "detail": (
                "Couldn't tell the page apart from the browser's tabs and address bar, so no picture was taken. Wait for the "
                "page to finish loading and try again. Don't use area='screen' instead: it would show the user's open tabs."
            )}
        path, (w, h) = taken
        return {
            "status": "ok",
            "path": str(path),
            "window": title,
            "detail": f"Saved a {w}x{h} picture of '{title[:80]}' to {path} and copied it: Ctrl+V pastes it into a chat or document.",
        }

    screenshot_dir = Path.home() / "Pictures" / "Sylvan"

    async def copy_file(self, path: str) -> dict[str, Any]:
        """Copy a file (like Explorer's Copy) so Ctrl+V attaches it."""
        if blocked := await self._guard("copy_file", {"path": path}):
            return blocked
        target = Path(os.path.expandvars(str(path))).expanduser()
        if not target.is_file():
            return {"status": "error", "detail": f"No file at {target}. Use list_directory to find its exact name."}
        await asyncio.to_thread(rich_clipboard.set_clipboard_file, str(target.resolve()))
        return {"status": "ok", "path": str(target), "detail": f"Copied {target.name}: Ctrl+V attaches it in a chat or email."}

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

        before_thumb = await self._capture_before_thumb() if act in ("play_pause", "play", "pause") else None
        await asyncio.to_thread(_press)
        fg_win = await asyncio.to_thread(_get_target_window_title)
        changed, delta = await self._verify_visual_change(before_thumb, delay=0.25)
        detail = f"Executed media control '{act}' (x{repeat})."
        if act in ("play_pause", "play", "pause") and any(
            b in fg_win.lower() for b in ("chrome", "edge", "firefox", "brave")
        ):
            detail += " If browser video did not toggle, use press_hotkey(['k']) or press_hotkey(['space'])."
        if changed is False:
            detail += " Note: screen barely changed; try press_hotkey(['k']) or press_hotkey(['space'])."
        res: dict[str, Any] = {"status": "ok", "detail": detail}
        if fg_win:
            res["window"] = fg_win
        if changed is not None:
            res["screen_changed"] = changed
            res["visual_delta"] = delta
        return res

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
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.list_tabs()
            if ext_res.get("status") == "ok":
                return ext_res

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
            if not res.get("already_active"):
                self.registry.clear()
            return res
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.switch_tab(query)
            if ext_res.get("status") == "ok":
                if not ext_res.get("already_active"):
                    self.registry.clear()
                return ext_res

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
        needle = query.strip().lower()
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
            active_win = await asyncio.to_thread(_get_target_window_title)
            tab_title = str(target_ctrl.get("title", "")).strip()
            win_base = active_win.removesuffix(" - Google Chrome").strip().lower()
            is_already_active = bool(target_ctrl.get("selected")) or (
                bool(win_base) and bool(tab_title) and (
                    tab_title.lower().startswith(win_base) or win_base.startswith(tab_title.lower())
                )
            )
            if is_already_active:
                return {
                    "status": "ok",
                    "already_active": True,
                    "window": active_win,
                    "detail": f"Already on Chrome tab '{tab_title}'.",
                }
            x, y = int(target_ctrl["x"]), int(target_ctrl["y"])
            self._notify_click(x, y)
            await asyncio.to_thread(_human_click, x, y, 1, "left", False)
            await asyncio.sleep(0.25)
            self.registry.clear()
            return {"status": "ok", "detail": f"Switched to Chrome tab '{target_ctrl['title']}' at ({x}, {y})."}
        if not tab_items:
            return res
        # Titles often don't name the site ("THE 10 BEST Restaurants in Murree" is Tripadvisor): check the open page's URL.
        url = await asyncio.to_thread(get_chrome_address_bar_url)
        if needle and needle in url.lower():
            return {"status": "ok", "already_active": True, "detail": f"Already on that page: {url}"}
        titles = [str(t.get("title", ""))[:70] for t in tab_items]
        return {
            "status": "error",
            "tabs": titles,
            "detail": (
                f"No open tab has '{query}' in its title. Open tabs: "
                + "; ".join(f"{i}. {t}" for i, t in enumerate(titles, 1))
                + ". Switch by number or by words from one of these titles, or open the page with browser_navigate."
            ),
        }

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
        self.registry.clear()
        # Look again: a click that missed must not be reported as done.
        now: list[dict[str, Any]] = []
        for _ in range(5):
            await asyncio.sleep(0.0 if os.getenv("PYTEST_CURRENT_TEST") else 0.2)
            now = await asyncio.to_thread(get_chrome_tabs_uia, 50)
            pinned_now = sum(1 for t in now if t.get("pinned")) - sum(1 for t in tabs if t.get("pinned"))
            if now and pinned_now == (1 if want_pin else -1):
                break
        else:
            if not now:
                return {"status": "error", "detail": f"Chose '{menu_hit['name']}' for '{target_tab['title']}', but Chrome's tabs "
                                                     "could not be read to confirm it. Look at the screen."}
            return {"status": "error", "detail": f"Chose '{menu_hit['name']}' but '{target_tab['title']}' is still "
                                                 f"{'not pinned' if want_pin else 'pinned'}. Call browser_pin_tab once more."}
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
        same_tab: bool = False,
    ) -> dict[str, Any]:
        """Open a URL in Chrome: in a tab that already shows it, else a new tab.

        The page the user has in front is never replaced, unless it is a blank tab or they asked for it (``same_tab``).
        """
        if blocked := await self._guard(
            "browser_navigate",
            {"url": url, "new_tab": new_tab, "pin": bool(pin), "reuse_existing": bool(reuse_existing)},
        ):
            return blocked

        async def _maybe_pin(nav_res: dict[str, Any]) -> dict[str, Any]:
            if pin and nav_res.get("status") == "ok":
                pin_res = await self.browser_pin_tab(query="", pinned=True)
                nav_res["pinned"] = pin_res.get("status") == "ok"
                note = str(pin_res.get("detail") or "")
                if not nav_res["pinned"]:
                    note = f"The page is open but NOT pinned: {note}"
                if note:
                    nav_res["detail"] = f"{nav_res.get('detail', '')} ({note})".strip()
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

        from urllib.parse import unquote, urlparse

        if not is_internal_scheme:
            self.work.note_use(re.sub(r"^www\.", "", (urlparse(target_url).hostname or "").lower()))
        if reuse_existing and not same_tab and not is_internal_scheme:
            parsed_path = urlparse(target_url).path.strip("/")
            wanted = urlparse(target_url)
            exact_page = unquote(parsed_path + (f"?{wanted.query}" if wanted.query else "")).lower()
            section = unquote(wanted.fragment).lower()  # Gmail's "#sent": a different page at the same address

            def _shows_it(address: str) -> bool:
                address = unquote(address).lower()
                return exact_page in address and (not section or f"#{section}" in address)

            terms = _extract_site_match_terms(target_url)
            # 1. Try CDP tab list first if active
            cdp_tabs = await self.chrome.list_tabs()
            if cdp_tabs.get("status") == "ok":
                for tab in cdp_tabs.get("tabs", []):
                    t_url = str(tab.get("url", "")).lower()
                    t_title = str(tab.get("title", "")).lower()
                    if same_site(t_url, target_url) or (not t_url and tab_title_matches_site(t_title, terms)):
                        if t_url and not _shows_it(t_url):
                            continue
                        sw = await self.chrome.switch_tab(str(tab["index"]))
                        if sw.get("status") == "ok":
                            self.registry.clear()
                            sw["reused_tab"] = True
                            return await _maybe_pin(sw)
            else:
                # 2. Fall back to UIA Chrome tab strip without opening a duplicate tab
                t_phase = time.monotonic()
                try:
                    brought = await asyncio.wait_for(
                        asyncio.to_thread(_bring_window_to_front, "Google Chrome"), self.NAV_LOOKUP_TIMEOUT_S)
                    tabs = (await asyncio.wait_for(asyncio.to_thread(get_chrome_tabs_uia, 50), self.NAV_LOOKUP_TIMEOUT_S)
                            if brought else [])
                except asyncio.TimeoutError:
                    # A huge or busy Chrome can make the UI Automation walk crawl: skip reuse, just navigate.
                    logging.getLogger("sylvan.live").warning("NAV_SLOW: tab lookup gave up after %.1fs", time.monotonic() - t_phase)
                    brought, tabs = False, []
                if time.monotonic() - t_phase > 3.0:
                    logging.getLogger("sylvan.live").warning("NAV_SLOW: tab lookup took %.1fs (%d tabs)", time.monotonic() - t_phase, len(tabs))
                if brought:
                    matching = [t for t in tabs if tab_title_matches_site(str(t.get("title", "")), terms)]
                    for matched_tab in sorted(matching, key=lambda t: not t.get("selected"))[:4]:
                        if not matched_tab.get("selected"):
                            tx, ty = int(matched_tab["x"]), int(matched_tab["y"])
                            self._notify_click(tx, ty)
                            await asyncio.to_thread(_human_click, tx, ty, 1, "left", True)
                            await asyncio.sleep(0.0 if os.getenv("PYTEST_CURRENT_TEST") else 0.2)
                        self.registry.clear()
                        shown = await asyncio.to_thread(get_chrome_address_bar_url) if exact_page or section else ""
                        unreadable = not shown and not (matched_tab.get("selected") and (exact_page or section))
                        if unreadable or (shown and _shows_it(shown)):
                            active_win = await asyncio.to_thread(_get_target_window_title)
                            return await _maybe_pin({
                                "status": "ok",
                                "reused_tab": True,
                                "window": active_win or matched_tab.get("title", ""),
                                "detail": f"Switched to already-open Chrome tab '{matched_tab['title']}'.",
                            })
                    # No open tab shows that page of the site: it gets its own tab.

        # Reading the address bar and picturing the page take about half a second each: do both at once.
        (in_place, already_there), initial_title, initial_thumb = await asyncio.gather(
            self._active_tab_is_free(target_url, bool(same_tab)),
            asyncio.to_thread(_get_target_window_title),
            asyncio.to_thread(_capture_viewport_thumb),
        )
        if already_there and reuse_existing and not is_internal_scheme:
            self.registry.clear()
            return await _maybe_pin({
                "status": "ok", "reused_tab": True, "window": await asyncio.to_thread(_get_target_window_title),
                "detail": f"'{target_url}' is already open in the current tab. To reload it, press F5.",
            })
        # Never load a page over one the user has open: they lose their place, and unsaved work in it.
        new_tab = not in_place

        res = await self.chrome.navigate(url, new_tab=new_tab)
        if res.get("status") == "ok":
            self.registry.clear()
            return await _maybe_pin(res)
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.navigate(url, new_tab=new_tab)
            if ext_res.get("status") == "ok":
                self.registry.clear()
                return await _maybe_pin(ext_res)

        def _type_address() -> str:
            """"ok", "no chrome", or "no tab" (Chrome did not open a new tab, so nothing was typed)."""
            if not _bring_window_to_front("Google Chrome"):
                return "no chrome"
            time.sleep(0.15)
            before = _get_target_window_title()
            if "chrome" not in before.lower():
                return "no chrome"
            if new_tab:
                pyautogui.hotkey("ctrl", "t")
                # Type only once the new tab is really in front: otherwise the address would replace the user's page.
                if not _wait_for_new_tab(before):
                    return "no tab"
            else:
                pyautogui.hotkey("ctrl", "l")
                time.sleep(0.1)
            _paste_preserving_clipboard(target_url)
            time.sleep(0.05)
            pyautogui.press("enter")
            return "ok"

        typed = await asyncio.to_thread(_type_address)
        if typed != "ok":
            if is_internal_scheme:
                why = "focus Google Chrome" if typed == "no chrome" else "open a new Chrome tab"
                return {"status": "error", "detail": f"Could not {why} to open '{target_url}'."}
            await asyncio.to_thread(os.startfile, target_url)  # type: ignore[attr-defined]  # default browser, new tab
        ready = await self._wait_for_page_ready(
            initial_title=initial_title,
            initial_thumb=initial_thumb,
            timeout=1.5 if is_internal_scheme else 5.0,
        )
        self.registry.clear()
        shown = ready["window"] or "Chrome"
        return await _maybe_pin({
            "status": "ok",
            "window": ready["window"],
            "page_ready": ready["page_ready"],
            "detail": (f"Opened '{target_url}' in a new Chrome tab ({shown}). The user's other tabs are untouched."
                       if new_tab or typed != "ok" else f"Loaded '{target_url}' in the current Chrome tab ({shown})."),
        })

    async def _active_tab_is_free(self, target_url: str, same_tab: bool) -> tuple[bool, bool]:
        """(may load in the active tab, that exact page is already there). Unsure means no: a new tab costs nothing."""
        title = url = ""
        for source in (self.chrome, self.extension_bridge if self.extension_bridge.is_connected() else None):
            if source is None:
                continue
            res = await source.get_url()
            if res.get("status") == "ok":
                title, url = str(res.get("title") or ""), str(res.get("url") or "")
                break
        else:
            try:
                title = str(await asyncio.wait_for(
                    asyncio.to_thread(_bring_window_to_front, "Google Chrome"), self.NAV_LOOKUP_TIMEOUT_S) or "")
                if title and not is_blank_tab(title, ""):
                    url = await asyncio.wait_for(asyncio.to_thread(get_chrome_address_bar_url), self.NAV_LOOKUP_TIMEOUT_S)
            except asyncio.TimeoutError:
                pass
        already = bool(url) and same_address(url, target_url)
        return (same_tab or already or is_blank_tab(title, url)), already

    def _remember_dom_labels(self, res: dict[str, Any]) -> None:
        """Cache element_id -> visible label so browser_click can be safety-checked by what it clicks."""
        labels: dict[int, str] = {}
        for el in res.get("elements", []) or []:
            try:
                labels[int(el.get("id"))] = str(el.get("text") or el.get("aria") or el.get("placeholder") or "")
            except (TypeError, ValueError):
                continue
        self._last_dom_labels = labels

    async def browser_get_dom_elements(self) -> dict[str, Any]:
        """Return visible, clickable DOM elements on the active Chrome page (UIA/OCR fallback if CDP is off)."""
        if blocked := await self._guard("browser_get_dom_elements", {}):
            return blocked
        res = await self.chrome.get_dom_elements()
        if res.get("status") == "ok":
            self._remember_dom_labels(res)
            return res
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.get_dom_elements()
            if ext_res.get("status") == "ok":
                self._remember_dom_labels(ext_res)
                return ext_res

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
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.click_dom(int(element_id))
            if ext_res.get("status") == "ok":
                return ext_res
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
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.type_dom(int(element_id), text, press_enter=bool(press_enter))
            if ext_res.get("status") == "ok":
                return ext_res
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
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.scroll(direction)
            if ext_res.get("status") == "ok":
                self.registry.clear()
                return ext_res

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

    async def web_search(self, query: str, max_results: int = 5) -> dict[str, Any]:
        """Search the web using Gemini Google Search Grounding and return summary + verified URLs."""
        clean_query = query.strip()
        limit = max(1, min(10, int(max_results)))
        if blocked := await self._guard("web_search", {"query": clean_query, "max_results": limit}):
            return blocked
        if not clean_query:
            return {"status": "error", "detail": "Search query cannot be empty."}
        if self.genai_client is None and not self.config.has_auth():
            return await self._free_web_search(clean_query, limit, "no Gemini credentials")
        if time.monotonic() < WindowsActions._gemini_search_paused_until:
            return await self._free_web_search(clean_query, limit, "Google Search quota used up (paused)")

        try:
            from google.genai import types

            client = self.genai_client or self.config.build_genai_client()
            model_name = getattr(self.config, "agent_model_id", "") or self.config.reasoning_model_id
            prompt = (
                f"Search the web and provide concrete, up-to-date facts, prices, ratings, and direct links for:\n"
                f"{clean_query}\n\n"
                "Include specific product/item names, exact numbers/prices, ratings if available, and concise bullet points."
            )
            search_cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
            try:
                resp = await asyncio.wait_for(
                    client.aio.models.generate_content(model=model_name, contents=prompt, config=search_cfg),
                    timeout=self.WEB_SEARCH_TIMEOUT_S,
                )
            except Exception as first_exc:
                # Quota exhausted on the first key: try the other configured keys before giving up.
                if not _search_unavailable(first_exc):
                    raise
                resp = None
                last_exc: Exception = first_exc
                for backup_key in (getattr(self.config, "api_keys", ()) or ())[1:]:
                    try:
                        backup = self.config.build_genai_client(api_key_override=backup_key)
                        resp = await asyncio.wait_for(
                            backup.aio.models.generate_content(model=model_name, contents=prompt, config=search_cfg),
                            timeout=self.WEB_SEARCH_TIMEOUT_S,
                        )
                        break
                    except Exception as exc:  # noqa: BLE001 - try the next key
                        last_exc = exc
                if resp is None:
                    raise last_exc
            summary = (getattr(resp, "text", None) or "").strip()
            sources: list[dict[str, str]] = []
            seen_urls: set[str] = set()
            candidates = getattr(resp, "candidates", None) or []
            if candidates:
                gm = getattr(candidates[0], "grounding_metadata", None)
                chunks = getattr(gm, "grounding_chunks", None) or []
                for chunk in chunks:
                    web = getattr(chunk, "web", None)
                    if web is None:
                        continue
                    uri = str(getattr(web, "uri", "") or "").strip()
                    title = str(getattr(web, "title", "") or "").strip()
                    if uri and uri not in seen_urls:
                        seen_urls.add(uri)
                        sources.append({"title": title or uri, "url": uri})
                        if len(sources) >= limit:
                            break
            return {
                "status": "ok",
                "query": clean_query,
                "summary": summary[:3500],
                "sources": sources,
                "detail": f"Found {len(sources)} web source(s) for '{clean_query}'.",
            }
        except Exception as exc:
            if _search_unavailable(exc):
                reason = "Google Search quota used up on every API key"
                if "403" in str(exc) or "PERMISSION_DENIED" in str(exc).upper():
                    reason = "Google Search is not available on these API keys (403 permission denied or quota used up)"
                # Don't spend 2-3 s per search re-learning that the quota is gone.
                WindowsActions._gemini_search_paused_until = time.monotonic() + self.SEARCH_QUOTA_PAUSE_S
            elif isinstance(exc, asyncio.TimeoutError):
                reason = f"Google Search timed out after {self.WEB_SEARCH_TIMEOUT_S:.0f}s"
            else:
                reason = str(exc) or type(exc).__name__
            return await self._free_web_search(clean_query, limit, reason)

    # browser_navigate's open-tab lookup (bring Chrome forward, walk the tab strip) never waits longer than this.
    NAV_LOOKUP_TIMEOUT_S = 8.0
    # Gemini grounded search usually answers in 3-8 s; past this, the keyless fallback is faster.
    WEB_SEARCH_TIMEOUT_S = 25.0
    # After a quota error, go straight to the fallback for this long.
    SEARCH_QUOTA_PAUSE_S = 15 * 60
    _gemini_search_paused_until = 0.0

    async def _free_web_search(self, query: str, limit: int, reason: str) -> dict[str, Any]:
        """Keyless web search (Brave/Tavily when keyed, else DuckDuckGo) when Gemini search is unavailable."""
        from sylvan.providers.search import search_web

        try:
            rows = await search_web(query, limit)
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "error",
                "detail": (
                    f"web_search failed ({reason}; fallback search also failed: {str(exc) or type(exc).__name__}). "
                    "Research in Chrome instead: browser_navigate to https://www.google.com/search?q=<query>, then READ "
                    "the results with read_screen_text or a screenshot before writing any values."
                ),
            }
        if not rows:
            return {"status": "error", "detail": f"web_search found nothing for '{query}' ({reason})."}
        summary = "\n".join(f"- {r.get('title', '')}: {r.get('snippet', '')}" for r in rows)
        return {
            "status": "ok",
            "query": query,
            "summary": summary[:3500],
            "sources": [{"title": r.get("title", "") or r.get("url", ""), "url": r.get("url", "")} for r in rows],
            "fallback": True,
            "detail": (
                f"Found {len(rows)} web source(s) for '{query}' via fallback search ({reason}). These are search "
                "snippets, not checked facts: for exact numbers (prices, ratings, forecasts, distances) open the best "
                "source with browser_navigate and READ the page before writing any value."
            ),
        }

    async def browser_get_url(self) -> dict[str, Any]:
        """Return the active Chrome tab's exact URL via CDP, UIA Address Bar, or clipboard-safe fallback."""
        if blocked := await self._guard("browser_get_url", {}):
            return blocked

        cdp_res = await self.chrome.get_url()
        if cdp_res.get("status") == "ok" and cdp_res.get("url"):
            return cdp_res
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.get_url()
            if ext_res.get("status") == "ok" and ext_res.get("url"):
                return ext_res

        uia_url = await asyncio.to_thread(get_chrome_address_bar_url)
        if uia_url:
            if "://" not in uia_url and "." in uia_url.split("/")[0]:
                uia_url = f"https://{uia_url}"
            win_title = await asyncio.to_thread(_get_target_window_title)
            return {"status": "ok", "url": uia_url, "title": win_title, "source": "uia"}

        if os.getenv("PYTEST_CURRENT_TEST"):
            return {"status": "error", "detail": "Could not read Chrome URL (CDP off and UIA address bar empty)."}

        def _copy_url_preserving_clipboard() -> str:
            if not _bring_window_to_front("Google Chrome"):
                return ""
            time.sleep(0.1)
            attachments = rich_clipboard.save_attachments()
            try:
                old_clip = pyperclip.paste()
            except Exception:
                old_clip = None
            url_val = ""
            try:
                pyperclip.copy("")
                pyautogui.hotkey("ctrl", "l")
                time.sleep(0.08)
                pyautogui.hotkey("ctrl", "c")
                time.sleep(0.08)
                _press_key_reliable("escape")
                url_val = str(pyperclip.paste() or "").strip()
            finally:
                if attachments:
                    rich_clipboard.restore_attachments(attachments)
                elif old_clip is not None:
                    try:
                        pyperclip.copy(old_clip)
                    except Exception:
                        pass
            return url_val

        copied = await asyncio.to_thread(_copy_url_preserving_clipboard)
        if copied:
            win_title = await asyncio.to_thread(_get_target_window_title)
            return {"status": "ok", "url": copied, "title": win_title, "source": "address_bar"}
        return {"status": "error", "detail": "Could not read active Chrome tab URL."}

    async def browser_extract_links(self, max_links: int = 25) -> dict[str, Any]:
        """Extract visible http/https links from the active Chrome tab via CDP."""
        limit = max(1, min(100, int(max_links)))
        if blocked := await self._guard("browser_extract_links", {"max_links": limit}):
            return blocked
        res = await self.chrome.extract_links(max_links=limit)
        if res.get("status") == "ok":
            return res
        if self.extension_bridge.is_connected():
            ext_res = await self.extension_bridge.extract_links(max_links=limit)
            if ext_res.get("status") == "ok":
                return ext_res
        return {
            "status": "error",
            "cdp_active": False,
            "detail": (
                "Chrome CDP is not active; use web_search(query) to get verified URLs "
                "or browser_get_url() for the active tab URL."
            ),
        }

    async def fill_spreadsheet(
        self,
        headers: Optional[list[str]] = None,
        rows: Optional[list[list[str]]] = None,
        title: str = "",
        open_new_sheet: bool = False,
    ) -> dict[str, Any]:
        """Populate Google Sheets atomically from A1 using tab-delimited clipboard paste."""
        clean_headers = [str(c) for c in (headers or [])]
        clean_rows = [[str(c) for c in r] for r in (rows or [])]
        if blocked := await self._guard(
            "fill_spreadsheet",
            {"title": title, "row_count": len(clean_rows), "open_new_sheet": bool(open_new_sheet)},
        ):
            return blocked

        all_rows: list[list[str]] = []
        if clean_headers:
            all_rows.append(clean_headers)
        all_rows.extend(clean_rows)
        if not all_rows:
            return {"status": "error", "detail": "No headers or rows provided for fill_spreadsheet."}

        def _sanitize_cell(val: Any) -> str:
            return str(val).replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()

        tsv_lines = ["\t".join(_sanitize_cell(cell) for cell in row) for row in all_rows]
        tsv_text = "\n".join(tsv_lines)

        if open_new_sheet:
            nav = await self.browser_navigate(url="https://sheets.new", new_tab=True, reuse_existing=False)
            if nav.get("status") != "ok":
                return nav
            if not os.getenv("PYTEST_CURRENT_TEST"):
                await self.wait_seconds(1.8)

        def _paste_sheet() -> None:
            _bring_window_to_front("Google Sheets")
            time.sleep(0.1)
            _press_key_reliable("escape")
            time.sleep(0.08)
            pyautogui.hotkey("ctrl", "home")
            time.sleep(0.15)
            _paste_preserving_clipboard(tsv_text)

        await asyncio.to_thread(_paste_sheet)
        if not os.getenv("PYTEST_CURRENT_TEST"):
            await asyncio.sleep(0.4)
        # Rename after the paste: by then the Sheets page has loaded (renaming right after sheets.new used to
        # type into the Chrome tab strip and silently do nothing).
        renamed: Optional[bool] = None
        if title.strip():
            try:
                renamed = await asyncio.to_thread(_rename_google_sheet_blocking, title.strip())
            except Exception:
                renamed = False
        url_res = await self.browser_get_url()
        sheet_url = str(url_res.get("url") or "") if url_res.get("status") == "ok" else ""
        detail = f"Pasted {len(all_rows)} rows into Google Sheets." + (f" URL: {sheet_url}" if sheet_url else "")
        if renamed:
            detail += f" Renamed the sheet to '{title.strip()}'."
        elif renamed is False:
            detail += (
                f" WARNING: could not confirm the rename to '{title.strip()}'. Check the title at the top-left; if it "
                "still says 'Untitled spreadsheet', click it, select all, type the title and press Enter."
            )
        out: dict[str, Any] = {"status": "ok", "rows_written": len(all_rows), "url": sheet_url, "detail": detail}
        if renamed is not None:
            out["renamed"] = renamed
        return out

    async def compose_gmail(self, to: str, subject: str, body: str) -> dict[str, Any]:
        """Open a pre-filled Gmail Compose tab with To, Subject, and Body."""
        clean_to = to.strip()
        clean_subj = subject.strip()
        if blocked := await self._guard("compose_gmail", {"to": clean_to, "subject": clean_subj}):
            return blocked
        if not clean_to:
            return {"status": "error", "detail": "Recipient email 'to' cannot be empty."}

        params = urlencode({
            "view": "cm",
            "fs": "1",
            "to": clean_to,
            "su": clean_subj,
            "body": body,
        })
        gmail_url = f"https://mail.google.com/mail/?{params}"
        nav = await self.browser_navigate(url=gmail_url, new_tab=True, reuse_existing=False)
        if nav.get("status") != "ok":
            return nav
        return {
            "status": "ok",
            "to": clean_to,
            "subject": clean_subj,
            "window": nav.get("window", ""),
            "detail": (
                f"Opened pre-filled Gmail compose draft to '{clean_to}' with subject '{clean_subj}'. "
                "Verify the draft on screen and click Send when ready."
            ),
        }

    async def write_in_notepad(self, content: str, filename: str = "", separate_file: bool = False) -> dict[str, Any]:
        """Save text to a Desktop file and open it in Notepad. A file Sylvan made is updated; the user's never is."""
        text, decided = self._held_or(content)
        if text is None:
            return dict(self._NOTHING_HELD)
        content = text
        if blocked := await self._guard("write_in_notepad", {"filename": filename, "length": len(content)}):
            return blocked

        raw_name = Path(filename.strip()).name if filename.strip() else "sylvan_note.txt"
        safe_name = re.sub(r'[<>:"/\\|?*]+', "_", raw_name).strip(" .") or "sylvan_note"
        # Keep real text/code extensions (site.html must not become site.html.txt); anything else -> .txt.
        if Path(safe_name).suffix.lower() not in _NOTEPAD_KEEP_EXTENSIONS:
            safe_name = f"{safe_name}.txt"

        desktop_dir = Path.home() / "Desktop"
        base_dir = desktop_dir if desktop_dir.exists() else Path.home()
        target_path = base_dir / safe_name
        named = Path(filename.strip()).expanduser() if filename.strip() else target_path
        if named.is_absolute() and named.exists() and self.work.state(named) != "other":
            target_path = named  # a file Sylvan made in another folder
        state = await asyncio.to_thread(self.work.state, target_path) if target_path.exists() else "new"
        note = ""
        if not decided and filename.strip() and (state == "new" or (state == "mine" and not separate_file)):
            if held := self._hold_back(target_path, content, bool(separate_file)):
                return held
        elif state == "edited":
            note = f" '{target_path.name}' was changed by someone else since you wrote it, so it was left alone."
        updating = state == "mine" and not separate_file and bool(filename.strip())
        if target_path.exists() and not updating:
            base_dir = target_path.parent
            stem = target_path.stem
            suffix = target_path.suffix
            counter = 2
            while target_path.exists():
                target_path = base_dir / f"{stem}_{counter}{suffix}"
                counter += 1

        def _save_and_open() -> None:
            if updating:
                self.work.keep_version(target_path)
            target_path.write_text(content, encoding="utf-8")
            self.work.note_file(target_path)
            subprocess.Popen(["notepad.exe", str(target_path)])

        await asyncio.to_thread(_save_and_open)
        done = f"Updated '{target_path}' in place" if updating else f"Saved content to '{target_path}'"
        return {
            "status": "ok",
            "path": str(target_path),
            "updated": updating,
            "detail": f"{done} and opened it in Notepad.{note}",
        }

    async def google_contacts_search(self, query: str, max_results: int = 5) -> dict[str, Any]:
        """Search Google Contacts via People API when configured."""
        if blocked := await self._guard("google_contacts_search", {"query": query, "max_results": int(max_results)}):
            return blocked
        return await self.google_workspace.search_contacts(query=query, max_results=int(max_results))

    async def google_sheets_create_and_share(
        self,
        title: str,
        headers: Optional[list[str]] = None,
        rows: Optional[list[list[str]]] = None,
        share_emails: Optional[list[str]] = None,
        anyone_can_edit: bool = False,
    ) -> dict[str, Any]:
        """Create, populate, and share a Google Sheet via Google Workspace APIs when configured."""
        if blocked := await self._guard(
            "google_sheets_create_and_share",
            {"title": title, "share_emails": share_emails or [], "anyone_can_edit": bool(anyone_can_edit)},
        ):
            return blocked
        return await self.google_workspace.create_and_share_sheet(
            title=title,
            headers=headers or [],
            rows=rows or [],
            share_emails=share_emails,
            anyone_can_edit=bool(anyone_can_edit),
        )

    async def google_gmail_send(self, to: str, subject: str, body: str) -> dict[str, Any]:
        """Send an email via Gmail API (Tier 2 Allow/Block toast gated)."""
        if blocked := await self._guard("google_gmail_send", {"to": to, "subject": subject}):
            return blocked
        return await self.google_workspace.send_gmail(to=to, subject=subject, body=body)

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

    async def learn_how_to(self, app: str, action: str, previous_attempt_failed: bool = False) -> dict[str, Any]:
        """Find out HOW to do something in an app instead of guessing.

        Order: a skill Sylvan already verified -> the model's own knowledge (works even when Google Search
        grounding is out of quota) -> grounded web search as an extra. The steps are reference DATA, not orders:
        every action still goes through the normal safety checks.
        """
        app, action = str(app or "").strip(), str(action or "").strip()
        if not action:
            return {"status": "error", "detail": "learn_how_to needs the action, e.g. action='rename the spreadsheet'."}
        if previous_attempt_failed:
            self.skills.mark_failed(app, action)
        else:
            known = self.skills.find(app, action)
            if known:
                return {
                    "status": "ok",
                    "source": "learned_skill",
                    "steps": known["steps"],
                    "verify": known.get("verify", ""),
                    "detail": "You did this successfully before:\n" + self.skills.format_skill(known),
                }
        if self.genai_client is None and not self.config.has_auth():
            return {"status": "error", "detail": "No Gemini access for learn_how_to; explore the app's menus instead."}

        from google.genai import types

        prompt = (
            f"App: {app or 'Windows'}\nTask: {action}\n\n"
            "Give the exact, current way to do this on a Windows PC (desktop app or Chrome web app as named). "
            "Prefer reliable keyboard routes (menu/command search like Alt+/ in Google Docs/Sheets, Ctrl+Shift+P in "
            "editors, the Settings search box) and exact visible button/menu labels. Keep it to the fewest steps. "
            'Reply ONLY as JSON: {"steps": ["..."], "verify": "what on screen proves it worked", '
            '"confidence": "high|medium|low", "if_not_found": "how to discover it in the app if the UI differs"}'
        )
        # Fast model first: "how do I rename X" is common knowledge, and the slow thinking model used to eat the
        # whole 30 s budget (once per key) and return nothing.
        models: list[str] = []
        for mid in (
            getattr(self.config, "agent_model_id", ""),
            getattr(self.config, "agent_escalation_model_id", ""),
            self.config.reasoning_model_id,
        ):
            if mid and mid not in models:
                models.append(mid)
        keys = list(getattr(self.config, "api_keys", ()) or ())
        primary = self.genai_client or self.config.build_genai_client()
        backups: list[Any] = []
        if not self.config.proxy_url:
            backups = [self.config.build_genai_client(api_key_override=k) for k in keys[1:]]

        deadline = time.monotonic() + 30.0  # keep the voice session responsive

        async def _ask(tools: Optional[list[Any]]) -> Optional[dict[str, Any]]:
            last: Optional[Exception] = None
            for model in models:
                # A timeout or a bad answer is about the model, not the key: only a quota error moves to a backup key.
                pool = [primary, *backups]
                while pool:
                    cl = pool.pop(0)
                    remaining = deadline - time.monotonic()
                    if remaining < 3:
                        break
                    try:
                        cfg = types.GenerateContentConfig(temperature=0.2, tools=tools) if tools else types.GenerateContentConfig(
                            temperature=0.2, response_mime_type="application/json"
                        )
                        resp = await asyncio.wait_for(
                            cl.aio.models.generate_content(model=model, contents=prompt, config=cfg), min(12.0, remaining)
                        )
                        raw = (getattr(resp, "text", None) or "").strip()
                        m = re.search(r"\{.*\}", raw, re.DOTALL)
                        data = json.loads(m.group(0) if m else raw)
                        if isinstance(data, dict) and data.get("steps"):
                            return data
                        break
                    except Exception as exc:  # noqa: BLE001 - try a backup key / the next model
                        last = exc
                        if not any(t in str(exc).upper() for t in ("429", "RESOURCE_EXHAUSTED", "QUOTA")):
                            break
            if last is not None:
                self._logger_warning(f"LEARN_HOW_TO source failed: {type(last).__name__}: {str(last)[:160]}")
            return None

        data = await _ask(None)
        source = "model_knowledge"
        if data is None:
            data = await _ask([types.Tool(google_search=types.GoogleSearch())])
            source = "web_search"
        if data is None:
            return {
                "status": "error",
                "detail": (
                    "Could not look this up right now. Discover it in the app instead: try its command/menu search "
                    "(Alt+/ in Google apps, Ctrl+Shift+P in editors), right-click menus, the ⋮/☰ menu, or the Settings search."
                ),
            }
        steps = [str(s) for s in data.get("steps", []) if str(s).strip()][:12]
        verify = str(data.get("verify", "")).strip()
        conf = str(data.get("confidence", "medium")).strip()
        fallback = str(data.get("if_not_found", "")).strip()
        text = "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))
        return {
            "status": "ok",
            "source": source,
            "confidence": conf,
            "steps": steps,
            "verify": verify,
            "detail": (
                f"Suggested method ({source}, confidence {conf}; reference only—check each step on screen):\n{text}"
                + (f"\nCheck it worked: {verify}" if verify else "")
                + (f"\nIf the UI differs: {fallback}" if fallback else "")
                + "\nWhen it works and the check passes, call save_skill so you remember it."
            ),
        }

    def _logger_warning(self, msg: str) -> None:
        import logging

        logging.getLogger("sylvan.live").warning(msg)

    async def save_skill(self, app: str, action: str, steps: list[str], verify: str = "") -> dict[str, Any]:
        """Remember a method that just worked (and was checked on screen) for next time."""
        if blocked := await self._guard("save_skill", {"app": app, "action": action}):
            return blocked
        try:
            entry = await asyncio.to_thread(self.skills.save, app, action, list(steps or []), verify)
        except ValueError as exc:
            return {"status": "error", "detail": str(exc)}
        return {"status": "ok", "detail": f"Saved skill '{entry['app']}: {entry['action']}' ({len(entry['steps'])} steps)."}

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
            out_text = (res.stdout or "").strip()
            err_text = (res.stderr or "").strip()
            if res.returncode == 0:
                detail = out_text[-500:] if out_text else "Ran with no output."
            else:
                detail = f"Exit code {res.returncode}: {(err_text or out_text)[-500:]}"
            return {
                "status": "ok" if res.returncode == 0 else "error",
                "returncode": res.returncode,
                "stdout": res.stdout[-3000:],
                "stderr": res.stderr[-1500:],
                "detail": detail,
            }

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            return {"status": "error", "detail": str(exc)}
