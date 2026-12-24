"""Paste a whole formatted block at once: markdown -> HTML + plain text on the Windows clipboard, then Ctrl+V.

Rich editors (Google Docs, Word, Gmail, Outlook, Notion, ...) take the HTML and keep headings, bold, lists and links;
plain-text apps (Notepad, terminals, chat boxes) take the plain text. One paste instead of typing line by line.
"""

from __future__ import annotations

import ctypes
import html
import re
import os
import struct
import time
from ctypes import wintypes
from typing import Optional

# ---------------------------------------------------------------------------------------------------------------
# Minimal markdown -> HTML / plain text (headings, bold, italic, code, links, bullet & numbered lists, paragraphs)
# ---------------------------------------------------------------------------------------------------------------
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_RE = re.compile(r"^\s*[-*•]\s+(.*)$")
_NUMBERED_RE = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_CHECK_RE = re.compile(r"^\[( |x|X)\]\s+(.*)$")


def _inline_html(text: str) -> str:
    out = html.escape(text, quote=False)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', out)
    out = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: f"<b>{m.group(1) or m.group(2)}</b>", out)
    out = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", out)
    out = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"<i>\1</i>", out)
    return out


def _inline_plain(text: str) -> str:
    out = re.sub(r"`([^`]+)`", r"\1", text)
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", out)
    out = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), out)
    out = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", out)
    return out


def markdown_to_html(md: str) -> str:
    lines = str(md or "").replace("\r\n", "\n").split("\n")
    parts: list[str] = []
    list_tag: Optional[str] = None
    para: list[str] = []

    def flush_para() -> None:
        if para:
            parts.append("<p>" + "<br>".join(_inline_html(p) for p in para) + "</p>")
            para.clear()

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            parts.append(f"</{list_tag}>")
            list_tag = None

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            flush_para()
            close_list()
            continue
        h = _HEADING_RE.match(line)
        b = _BULLET_RE.match(line)
        n = _NUMBERED_RE.match(line)
        if h:
            flush_para()
            close_list()
            lvl = len(h.group(1))
            parts.append(f"<h{lvl}>{_inline_html(h.group(2))}</h{lvl}>")
        elif b or n:
            flush_para()
            tag = "ul" if b else "ol"
            if list_tag != tag:
                close_list()
                parts.append(f"<{tag}>")
                list_tag = tag
            item = (b or n).group(1)  # type: ignore[union-attr]
            c = _CHECK_RE.match(item)
            if c:
                item = ("☑ " if c.group(1).strip() else "☐ ") + c.group(2)
            parts.append(f"<li>{_inline_html(item)}</li>")
        else:
            close_list()
            para.append(line)
    flush_para()
    close_list()
    return "".join(parts)


def markdown_to_plain(md: str) -> str:
    out: list[str] = []
    for raw in str(md or "").replace("\r\n", "\n").split("\n"):
        h = _HEADING_RE.match(raw.rstrip())
        b = _BULLET_RE.match(raw)
        if h:
            out.append(_inline_plain(h.group(2)))
        elif b:
            item = b.group(1)
            c = _CHECK_RE.match(item)
            if c:
                item = ("☑ " if c.group(1).strip() else "☐ ") + c.group(2)
            out.append("• " + _inline_plain(item))
        else:
            out.append(_inline_plain(raw.rstrip()))
    return "\n".join(out).strip("\n")


def looks_like_markdown(text: str) -> bool:
    t = str(text or "")
    return bool(
        re.search(r"(?m)^(#{1,6}\s|\s*[-*•]\s|\s*\d+[.)]\s)", t)
        or re.search(r"\*\*.+?\*\*|\[[^\]]+\]\(https?://", t)
    )


def build_cf_html(fragment: str) -> bytes:
    """Wrap an HTML fragment in the Windows 'HTML Format' clipboard header (offsets are UTF-8 byte counts)."""
    header_tpl = "Version:0.9\r\nStartHTML:{:010d}\r\nEndHTML:{:010d}\r\nStartFragment:{:010d}\r\nEndFragment:{:010d}\r\n"
    prefix = '<html><head><meta charset="utf-8"></head><body><!--StartFragment-->'
    suffix = "<!--EndFragment--></body></html>"
    header_len = len(header_tpl.format(0, 0, 0, 0).encode("utf-8"))
    pre_b, frag_b, suf_b = prefix.encode("utf-8"), fragment.encode("utf-8"), suffix.encode("utf-8")
    start_html = header_len
    start_frag = start_html + len(pre_b)
    end_frag = start_frag + len(frag_b)
    end_html = end_frag + len(suf_b)
    header = header_tpl.format(start_html, end_html, start_frag, end_frag).encode("utf-8")
    return header + pre_b + frag_b + suf_b


# ---------------------------------------------------------------------------------------------------------------
# Win32 clipboard via ctypes (no pywin32 dependency)
# ---------------------------------------------------------------------------------------------------------------
_CF_UNICODETEXT = 13
_CF_HDROP = 15
_CF_DIB = 8
_GMEM_MOVEABLE = 0x0002


def _win32():
    u = ctypes.WinDLL("user32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    u.OpenClipboard.argtypes = [wintypes.HWND]
    u.OpenClipboard.restype = wintypes.BOOL
    u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u.SetClipboardData.restype = wintypes.HANDLE
    u.GetClipboardData.argtypes = [wintypes.UINT]
    u.GetClipboardData.restype = wintypes.HANDLE
    u.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    u.RegisterClipboardFormatW.restype = wintypes.UINT
    u.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k.GlobalAlloc.restype = wintypes.HGLOBAL
    k.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k.GlobalSize.argtypes = [wintypes.HGLOBAL]
    k.GlobalSize.restype = ctypes.c_size_t
    return u, k


def _open(u) -> None:
    for _ in range(20):
        if u.OpenClipboard(None):
            return
        time.sleep(0.03)
    raise OSError("clipboard is busy")


def _alloc(k, data: bytes):
    h = k.GlobalAlloc(_GMEM_MOVEABLE, len(data))
    if not h:
        raise MemoryError("GlobalAlloc failed")
    p = k.GlobalLock(h)
    ctypes.memmove(p, data, len(data))
    k.GlobalUnlock(h)
    return h


def set_clipboard(plain: str, html_fragment: Optional[str] = None) -> None:
    u, k = _win32()
    _open(u)
    try:
        u.EmptyClipboard()
        u.SetClipboardData(_CF_UNICODETEXT, _alloc(k, (plain + "\0").encode("utf-16-le")))
        if html_fragment is not None:
            fmt = u.RegisterClipboardFormatW("HTML Format")
            u.SetClipboardData(fmt, _alloc(k, build_cf_html(html_fragment) + b"\0"))
    finally:
        u.CloseClipboard()


def set_clipboard_file(path: str, image_dib: Optional[bytes] = None) -> None:
    """Put a file on the clipboard, as Explorer's Copy does; `image_dib` adds the picture itself for editors."""
    # DROPFILES: offset of the list (20), drop point x/y, non-client flag, wide-character flag; then the paths.
    drop = struct.pack("<IiiII", 20, 0, 0, 0, 1) + (path + "\0\0").encode("utf-16-le")
    u, k = _win32()
    _open(u)
    try:
        u.EmptyClipboard()
        u.SetClipboardData(_CF_HDROP, _alloc(k, drop))
        if image_dib is not None:
            u.SetClipboardData(_CF_DIB, _alloc(k, image_dib))
    finally:
        u.CloseClipboard()


def save_attachments() -> list[tuple[int, bytes]]:
    """Copied files/pictures on the clipboard (with any text beside them), to put back after borrowing it. [] if none."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return []
    try:
        u, k = _win32()
        if not any(u.IsClipboardFormatAvailable(f) for f in (_CF_HDROP, _CF_DIB)):
            return []
        saved: list[tuple[int, bytes]] = []
        _open(u)
        try:
            # Only the formats an app really put there: Windows derives CF_DIB and CF_DIBV5 from each other.
            for fmt in (_CF_HDROP, _CF_DIB, _CF_UNICODETEXT, u.RegisterClipboardFormatW("HTML Format")):
                handle = u.GetClipboardData(fmt) if u.IsClipboardFormatAvailable(fmt) else None
                pointer = k.GlobalLock(handle) if handle else None
                if pointer:
                    try:
                        saved.append((fmt, ctypes.string_at(pointer, k.GlobalSize(handle))))
                    finally:
                        k.GlobalUnlock(handle)
        finally:
            u.CloseClipboard()
        return saved
    except Exception:
        return []


def restore_attachments(saved: list[tuple[int, bytes]]) -> None:
    u, k = _win32()
    _open(u)
    try:
        u.EmptyClipboard()
        for fmt, data in saved:
            u.SetClipboardData(fmt, _alloc(k, data))
    finally:
        u.CloseClipboard()


def describe_attachments(saved: list[tuple[int, bytes]]) -> str:
    """What Ctrl+V would attach: the file names, 'a copied picture', or ''."""
    for fmt, data in saved:
        if fmt == _CF_HDROP and len(data) > 20:
            offset, wide = struct.unpack_from("<I", data)[0], struct.unpack_from("<I", data, 16)[0]
            paths = data[offset:].decode("utf-16-le" if wide else "mbcs", "replace").split("\0\0", 1)[0].split("\0")
            return ", ".join(p.rsplit("\\", 1)[-1] for p in paths if p)
    return "a copied picture" if any(fmt == _CF_DIB for fmt, _ in saved) else ""


def get_clipboard(html_format: bool = False) -> Optional[str]:
    u, k = _win32()
    fmt = u.RegisterClipboardFormatW("HTML Format") if html_format else _CF_UNICODETEXT
    if not u.IsClipboardFormatAvailable(fmt):
        return None
    _open(u)
    try:
        h = u.GetClipboardData(fmt)
        if not h:
            return None
        p = k.GlobalLock(h)
        try:
            size = k.GlobalSize(h)
            raw = ctypes.string_at(p, size)
        finally:
            k.GlobalUnlock(h)
    finally:
        u.CloseClipboard()
    if html_format:
        return raw.split(b"\0", 1)[0].decode("utf-8", "replace")
    return raw.decode("utf-16-le", "replace").split("\0", 1)[0]


def paste_rich(markdown_text: str, rich: bool = True) -> tuple[str, bool]:
    """Put the block on the clipboard (HTML + plain), press Ctrl+V, restore the user's text clipboard.

    Returns (plain_text, used_html).
    """
    import pyautogui

    plain = markdown_to_plain(markdown_text) if rich else str(markdown_text)
    frag = markdown_to_html(markdown_text) if rich else None
    attachments = save_attachments()
    old: Optional[str] = None
    try:
        old = get_clipboard()
    except Exception:
        old = None
    set_clipboard(plain, frag)
    time.sleep(0.06)
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.35)  # let the app read the clipboard before restoring
    if attachments:
        restore_attachments(attachments)
    elif old is not None:
        try:
            set_clipboard(old)
        except Exception:
            pass
    return plain, frag is not None
