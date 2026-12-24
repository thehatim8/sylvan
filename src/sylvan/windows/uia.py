"""Windows UI Automation (UIA) inspector with deep traversal and ElementRegistry."""

from __future__ import annotations

import ctypes
import difflib
import os
import re
import threading
from collections import deque
from typing import Any, Optional

INTERACTIVE_TYPES = frozenset({
    "ButtonControl",
    "EditControl",
    "DocumentControl",
    "MenuItemControl",
    "HyperlinkControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ComboBoxControl",
    "TabItemControl",
    "ListItemControl",
    "TreeItemControl",
    "SplitButtonControl",
    "DataItemControl",
    "SliderControl",
    "TextControl",
    "CustomControl",
})


class ElementRegistry:
    """Thread-safe cache mapping numbered UIA element IDs to screen coordinates."""

    _EDITABLE_TYPES = frozenset({"Edit", "Document", "ComboBox"})

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._elements: dict[int, dict[str, Any]] = {}
        self._window_title: str = ""

    def update(self, controls: list[dict[str, Any]], window_title: Optional[str] = None) -> None:
        with self._lock:
            self._elements = {int(c["id"]): dict(c) for c in controls if "id" in c}
            if window_title is not None:
                self._window_title = window_title

    def clear(self) -> None:
        """Invalidate cached coordinates after scroll or navigation."""
        with self._lock:
            self._elements.clear()
            self._window_title = ""

    def find_editable_by_aliases(
        self,
        aliases: tuple[str, ...],
        content_y: int = 0,
    ) -> Optional[dict[str, Any]]:
        """Find an editable control (Edit/ComboBox/Document) matching any alias in priority order."""
        with self._lock:
            values = [
                dict(item)
                for item in self._elements.values()
                if str(item.get("type", "")) in self._EDITABLE_TYPES
                and (content_y <= 0 or int(item.get("y", 0)) > content_y)
            ]
        if not values:
            return None
        for alias in aliases:
            needle = alias.strip().lower()
            if not needle:
                continue
            exact = [it for it in values if str(it.get("name", "")).strip().lower() == needle]
            if exact:
                return exact[0]
            whole_pat = re.compile(rf"\b{re.escape(needle)}\b")
            whole = [it for it in values if whole_pat.search(str(it.get("name", "")).strip().lower())]
            if whole:
                whole.sort(key=lambda it: len(str(it.get("name", ""))))
                return whole[0]
            if len(needle) >= 4:
                sub = [it for it in values if needle in str(it.get("name", "")).strip().lower()]
                if sub:
                    sub.sort(key=lambda it: len(str(it.get("name", ""))))
                    return sub[0]
        return None

    @property
    def window_title(self) -> str:
        with self._lock:
            return self._window_title

    def get(self, element_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            item = self._elements.get(int(element_id))
            return dict(item) if item is not None else None

    def find_by_text(
        self,
        query: str,
        prefer_editable: bool = False,
        prefer_content_y: int = 0,
    ) -> Optional[dict[str, Any]]:
        """Find the best-matching element by exact match or shortest substring match."""
        needle = query.strip().lower()
        if not needle:
            return None
        with self._lock:
            values = list(self._elements.values())

        if " " not in needle and len(needle) <= 5:
            prefix_pat = re.compile(rf"\b{re.escape(needle)}")
            matches = [item for item in values if prefix_pat.search(str(item.get("name", "")).lower())]
        else:
            matches = [item for item in values if needle in str(item.get("name", "")).lower()]
        if matches:
            whole_pat = re.compile(rf"\b{re.escape(needle)}\b")

            def _rank(item: dict[str, Any]) -> tuple[int, int, int, int, int]:
                name_lower = str(item.get("name", "")).strip().lower()
                is_editable = 0 if (prefer_editable and str(item.get("type", "")) in self._EDITABLE_TYPES) else 1
                in_toolbar = 1 if (prefer_content_y > 0 and int(item.get("y", 9999)) <= prefer_content_y) else 0
                is_exact = 0 if name_lower == needle else 1
                is_whole_word = 0 if whole_pat.search(name_lower) else 1
                return (in_toolbar, is_editable, is_exact, is_whole_word, len(name_lower))

            matches.sort(key=_rank)
            return dict(matches[0])

        n_norm = re.sub(r"[^a-z0-9]+", "", needle)
        if len(n_norm) >= 4:
            fuzzy: list[tuple[int, int, float, int, dict[str, Any]]] = []
            for item in values:
                name_lower = str(item.get("name", "")).strip().lower()
                c_norm = re.sub(r"[^a-z0-9]+", "", name_lower)
                if len(c_norm) < 3 or len(c_norm) > len(n_norm) + 8:
                    continue
                ratio = difflib.SequenceMatcher(None, n_norm, c_norm).ratio()
                if ratio >= 0.72:
                    is_editable = 0 if (prefer_editable and str(item.get("type", "")) in self._EDITABLE_TYPES) else 1
                    in_toolbar = 1 if (prefer_content_y > 0 and int(item.get("y", 9999)) <= prefer_content_y) else 0
                    fuzzy.append((in_toolbar, is_editable, -ratio, len(name_lower), item))
            if fuzzy:
                fuzzy.sort(key=lambda s: (s[0], s[1], s[2], s[3]))
                return dict(fuzzy[0][4])
        return None


ELEMENT_REGISTRY = ElementRegistry()


def _is_overlay_or_system_window(title: str, ex_style: int = 0) -> bool:
    """Return True if a window is an overlay/tool/system window that should not steal target focus."""
    cleaned = title.strip()
    if not cleaned:
        return True
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000
    if ex_style & (WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE):
        return True
    low = cleaned.lower()
    if low in {"program manager", "windows input experience", "sylvanhud", "sylvantoast", "sylvanclickoverlay"}:
        return True
    return any(
        marker in low
        for marker in (
            "[overlay]",
            "system vitals",
            "geforce overlay",
            "game bar",
            "rivatuner",
            "rtss",
            "amd software: overlay",
        )
    )


def _read_window_title(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


def _find_target_hwnd_excluding_self() -> int:
    """Return the active foreground window (or top non-overlay app window) that is NOT Sylvan."""
    user32 = ctypes.windll.user32
    my_pid = os.getpid()
    GWL_EXSTYLE = -20

    # Prefer the real foreground window if it is visible, not Sylvan, and not an overlay
    fg = user32.GetForegroundWindow()
    if fg and user32.IsWindowVisible(fg) and not user32.IsIconic(fg):
        fg_pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid))
        if fg_pid.value != my_pid:
            fg_ex = user32.GetWindowLongW(fg, GWL_EXSTYLE)
            fg_title = _read_window_title(fg)
            if not _is_overlay_or_system_window(fg_title, fg_ex):
                return int(fg)

    found: list[int] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == my_pid:
            return True
        title = _read_window_title(hwnd)
        if not _is_overlay_or_system_window(title, ex_style):
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    return found[0] if found else 0


def find_page_rect(hwnd: int, max_depth: int = 14) -> Optional[tuple[int, int, int, int]]:
    """Screen rect of the web page shown in a browser window (its largest document), or None."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    try:
        import uiautomation as auto

        rects: list[tuple[int, int, int, int]] = []

        def _walk(node: Any, depth: int) -> None:
            for child in node.GetChildren():
                if child.ControlTypeName == "DocumentControl":
                    r = child.BoundingRectangle
                    rects.append((int(r.left), int(r.top), int(r.right), int(r.bottom)))
                elif depth < max_depth:
                    _walk(child, depth + 1)

        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is not None:
                _walk(root, 0)
        area = lambda r: max(0, r[2] - r[0]) * max(0, r[3] - r[1])  # noqa: E731
        best = max(rects, key=area, default=None)
        return best if best is not None and area(best) > 40_000 else None
    except Exception:
        return None


def _is_meaningful_control(ctrl_type: str, name: str, node: Any) -> bool:
    if ctrl_type not in INTERACTIVE_TYPES:
        return False
    if ctrl_type in ("ButtonControl", "MenuItemControl"):
        low_name = name.strip().lower()
        if (
            low_name in {"minimize", "maximize", "restore", "restore down", "close", "system"}
            or low_name.startswith(("minimize ", "maximize ", "restore "))
            or low_name in {"close settings", "close window"}
        ):
            return False
    if ctrl_type == "DocumentControl":
        return True
    if ctrl_type in ("CustomControl", "TextControl"):
        return bool(name) and (
            bool(getattr(node, "IsKeyboardFocusable", False))
            or ctrl_type == "TextControl" and len(name) <= 60
        )
    return bool(name)


def is_pinned_label(name: str) -> bool:
    """Chrome says "Inbox - Pinned", sometimes with more behind it: "Inbox - Pinned - High memory usage - 120 MB"."""
    return bool(re.search(r"(?:^|\s-\s)pinned(?:\s-\s|$)", name.lower()))


# What Chrome adds behind a page's own title in its tab labels, in any combination.
_TAB_STATUS_RE = re.compile(
    r"\s-\s(?:pinned|audio playing|audio muted|muted|(?:high )?memory usage(?:\s-\s[\d.,]+\s*[kmgt]?b)?)$", re.IGNORECASE)


def page_title_of_tab(name: str) -> str:
    """The page's own title: "Inbox - Gmail - Pinned - Memory usage - 120 MB" is "Inbox - Gmail"."""
    title = str(name or "").strip()
    while (shorter := _TAB_STATUS_RE.sub("", title).strip()) != title:
        title = shorter
    return title


def get_chrome_tabs_uia(max_tabs: int = 50) -> list[dict[str, Any]]:
    """Fast targeted UIA scan of Chrome's tab strip (skips DocumentControl web content)."""
    try:
        import uiautomation as auto
    except ImportError:
        return []
    try:
        user32 = ctypes.windll.user32
        v_left = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        v_top = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        v_w = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
        v_h = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
        if v_w <= 0 or v_h <= 0:
            v_left, v_top = 0, 0
            v_w = user32.GetSystemMetrics(0) or 1920
            v_h = user32.GetSystemMetrics(1) or 1080
        v_right = v_left + v_w
        v_bottom = v_top + v_h
        with auto.UIAutomationInitializerInThread():
            hwnd = _find_target_hwnd_excluding_self()
            fg = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
            if not fg:
                return []
            tabs: list[dict[str, Any]] = []
            queue: deque[tuple[Any, int]] = deque([(fg, 0)])
            while queue and len(tabs) < max_tabs:
                node, depth = queue.popleft()
                if depth > 12:
                    continue
                ctrl_type = getattr(node, "ControlTypeName", "")
                if ctrl_type == "DocumentControl":
                    continue  # Never descend into webpage DOM when listing browser tabs
                if ctrl_type == "TabItemControl":
                    name = (getattr(node, "Name", "") or "").strip()
                    rect = getattr(node, "BoundingRectangle", None)
                    if name and rect and rect.width() > 0 and rect.height() > 0:
                        cx = int(rect.left + max(10, min(rect.width() * 0.4, rect.width() - 10)))
                        cy = int((rect.top + rect.bottom) / 2)
                        if v_left <= cx < v_right and v_top <= cy < v_bottom:
                            low_name = name.lower()
                            is_pinned = is_pinned_label(low_name)
                            is_selected = False
                            try:
                                pat = node.GetSelectionItemPattern()
                                if pat is not None:
                                    is_selected = bool(getattr(pat, "IsSelected", False))
                            except Exception:
                                pass
                            tabs.append({
                                "index": len(tabs) + 1,
                                "title": page_title_of_tab(name)[:120],
                                "x": cx,
                                "y": cy,
                                "selected": is_selected,
                                "pinned": is_pinned,
                            })
                    continue
                try:
                    for child in node.GetChildren():
                        queue.append((child, depth + 1))
                except Exception:
                    continue
            return tabs
    except Exception:
        return []


def get_chrome_address_bar_url() -> str:
    """Read Chrome's UIA Address Bar URL without touching the clipboard or pressing hotkeys."""
    try:
        import uiautomation as auto
    except ImportError:
        return ""
    try:
        with auto.UIAutomationInitializerInThread():
            hwnd = _find_target_hwnd_excluding_self()
            fg = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
            if not fg:
                return ""
            queue: deque[tuple[Any, int]] = deque([(fg, 0)])
            while queue:
                node, depth = queue.popleft()
                if depth > 12:
                    continue
                ctrl_type = getattr(node, "ControlTypeName", "")
                if ctrl_type == "DocumentControl":
                    continue
                if ctrl_type == "EditControl":
                    name = (getattr(node, "Name", "") or "").strip().lower()
                    val = ""
                    try:
                        pat = node.GetValuePattern()
                        if pat is not None:
                            val = str(getattr(pat, "Value", "") or "").strip()
                    except Exception:
                        pass
                    if "address and search bar" in name or (
                        val and (val.startswith(("http://", "https://")) or "." in val.split("/")[0])
                    ):
                        return val
                try:
                    for child in node.GetChildren():
                        queue.append((child, depth + 1))
                except Exception:
                    continue
            return ""
    except Exception:
        return ""


def menu_item_rank(name: str, targets: tuple[str, ...]) -> Optional[int]:
    """0 = the item itself ("Copy", "Copy\tCtrl+C"), 1 = only starts with it ("Copy as path"), None = something else."""
    low = name.replace("&", "").strip().lower()
    if any(low == t or low.startswith(f"{t}\t") for t in targets):
        return 0
    return 1 if any(low.startswith(f"{t} ") for t in targets) else None


def find_menu_item_uia(labels: tuple[str, ...]) -> Optional[dict[str, Any]]:
    """Locate a visible context-menu item matching any label in labels via UIA."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    try:
        import uiautomation as auto
    except ImportError:
        return None
    targets = tuple(lbl.strip().lower() for lbl in labels if lbl.strip())
    if not targets:
        return None
    try:
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            if not root:
                return None
            queue: deque[tuple[Any, int]] = deque()
            try:
                fg = auto.GetForegroundControl()
                if fg:
                    queue.append((fg, 0))
            except Exception:
                pass
            try:
                focused = auto.GetFocusedControl()
                if focused:
                    parent = focused.GetParentControl()
                    if parent and getattr(parent, "ControlTypeName", "") in ("MenuControl", "PaneControl"):
                        queue.append((parent, 0))
                    queue.append((focused, 0))
            except Exception:
                pass
            try:
                top_children = list(root.GetChildren())
                # Prioritize MenuControl and Chrome popup PaneControls before general WindowControls
                def _priority(ctrl: Any) -> int:
                    ct = getattr(ctrl, "ControlTypeName", "")
                    cname = getattr(ctrl, "ClassName", "") or ""
                    if ct == "MenuControl":
                        return 0
                    if ct == "PaneControl" and (cname.startswith("Chrome_WidgetWin") or not getattr(ctrl, "Name", "")):
                        return 1
                    if ct == "PaneControl":
                        return 2
                    return 3

                top_children.sort(key=_priority)
                for child in top_children:
                    ctype = getattr(child, "ControlTypeName", "")
                    if ctype in ("MenuControl", "PaneControl", "WindowControl"):
                        queue.append((child, 0))
            except Exception:
                return None

            visited_count = 0
            close: Optional[dict[str, Any]] = None  # "Copy as path" when asked for "Copy": only if there is no "Copy"
            while queue and visited_count < 600:
                node, depth = queue.popleft()
                visited_count += 1
                if depth > 8:
                    continue
                ctype = getattr(node, "ControlTypeName", "")
                if ctype == "DocumentControl":
                    continue
                if ctype == "MenuItemControl":
                    name = (getattr(node, "Name", "") or "").strip()
                    rank = menu_item_rank(name, targets)
                    if rank == 0 or (rank == 1 and close is None):
                        rect = getattr(node, "BoundingRectangle", None)
                        if rect and rect.width() > 0 and rect.height() > 0:
                            hit = {
                                "name": name,
                                "x": int((rect.left + rect.right) / 2),
                                "y": int((rect.top + rect.bottom) / 2),
                            }
                            if rank == 0:
                                return hit
                            close = hit
                try:
                    for child in node.GetChildren():
                        queue.append((child, depth + 1))
                except Exception:
                    continue
            return close
    except Exception:
        return None


_EDITABLE_TYPES = ("EditControl", "ComboBoxControl", "DocumentControl")


def get_focused_text_field() -> Optional[dict[str, Any]]:
    """Return the control that has keyboard focus when it is a text field, with its current text.

    {"type", "name", "value", "readable", "multiline"}; None when focus is not in a text field. One UIA call (no tree
    walk), so it is cheap enough to run after every click and every typed string.
    """
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    try:
        import uiautomation as auto
    except ImportError:
        return None
    try:
        with auto.UIAutomationInitializerInThread():
            node = auto.GetFocusedControl()
            if not node:
                return None
            ctrl_type = getattr(node, "ControlTypeName", "") or ""
            value: Optional[str] = None
            read_only = False
            try:
                pat = node.GetPattern(auto.PatternId.ValuePattern)
                if pat is not None:
                    value = str(getattr(pat, "Value", "") or "")
                    read_only = bool(getattr(pat, "IsReadOnly", False))
            except Exception:
                pat = None
            if ctrl_type not in _EDITABLE_TYPES and value is None:
                return None
            if read_only or (ctrl_type == "DocumentControl" and value is None):
                # A whole web page / read-only document has focus, not a field the user can type into.
                return None
            selected = ""
            try:
                tp = node.GetPattern(auto.PatternId.TextPattern)
            except Exception:
                tp = None
            if tp is not None:
                if value is None:
                    try:
                        value = str(tp.DocumentRange.GetText(2000) or "")
                    except Exception:
                        value = None
                try:
                    sel = tp.GetSelection() or []
                    selected = str(sel[0].GetText(2000) or "") if sel else ""
                except Exception:
                    selected = ""
            return {
                "type": ctrl_type.replace("Control", ""),
                "name": (getattr(node, "Name", "") or "").strip()[:80],
                "value": value if value is not None else "",
                "readable": value is not None,
                "selected": selected,
                "multiline": ctrl_type == "DocumentControl" or "\n" in (value or ""),
            }
    except Exception:
        return None


def find_editable_controls_uia(max_controls: int = 40, max_depth: int = 28) -> list[dict[str, Any]]:
    """Targeted deep UIA scan for Edit/ComboBox/focusable Document controls (for Gmail/web forms)."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return []
    try:
        import uiautomation as auto
    except ImportError:
        return []
    try:
        user32 = ctypes.windll.user32
        v_left = user32.GetSystemMetrics(76)
        v_top = user32.GetSystemMetrics(77)
        v_w = user32.GetSystemMetrics(78)
        v_h = user32.GetSystemMetrics(79)
        if v_w <= 0 or v_h <= 0:
            v_left, v_top = 0, 0
            v_w = user32.GetSystemMetrics(0) or 1920
            v_h = user32.GetSystemMetrics(1) or 1080
        v_right = v_left + v_w
        v_bottom = v_top + v_h
        with auto.UIAutomationInitializerInThread():
            hwnd = _find_target_hwnd_excluding_self()
            fg = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
            if not fg:
                return []
            results: list[dict[str, Any]] = []
            seen: set[tuple[int, int, str]] = set()
            queue: deque[tuple[Any, int]] = deque([(fg, 0)])
            while queue and len(results) < max_controls:
                node, depth = queue.popleft()
                if depth > max_depth:
                    continue
                ctrl_type = getattr(node, "ControlTypeName", "")
                if ctrl_type in ("DataItemControl", "TabItemControl"):
                    continue
                name = (getattr(node, "Name", "") or "").strip()
                is_edit = ctrl_type in ("EditControl", "ComboBoxControl") or (
                    ctrl_type == "DocumentControl"
                    and bool(getattr(node, "IsKeyboardFocusable", False))
                    and bool(name)
                )
                if depth > 0 and is_edit:
                    rect = getattr(node, "BoundingRectangle", None)
                    if rect and rect.width() > 0 and rect.height() > 0:
                        cx = int((rect.left + rect.right) / 2)
                        cy = int((rect.top + rect.bottom) / 2)
                        if v_left <= cx < v_right and v_top <= cy < v_bottom:
                            label = name[:80] if name else ctrl_type.replace("Control", "")
                            key = (cx, cy, label)
                            if key not in seen:
                                seen.add(key)
                                results.append({
                                    "id": len(results) + 1,
                                    "type": ctrl_type.replace("Control", ""),
                                    "name": label,
                                    "x": cx,
                                    "y": cy,
                                    "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                                })
                if depth < max_depth:
                    try:
                        for child in node.GetChildren():
                            queue.append((child, depth + 1))
                    except Exception:
                        continue
            return results
    except Exception:
        return []


def get_chrome_address_bar_url() -> str:
    """Read Chrome's UIA Address Bar URL without touching the clipboard or pressing hotkeys."""
    try:
        import uiautomation as auto
    except ImportError:
        return ""
    try:
        with auto.UIAutomationInitializerInThread():
            hwnd = _find_target_hwnd_excluding_self()
            fg = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
            if not fg:
                return ""
            queue: deque[tuple[Any, int]] = deque([(fg, 0)])
            while queue:
                node, depth = queue.popleft()
                if depth > 12:
                    continue
                ctrl_type = getattr(node, "ControlTypeName", "")
                if ctrl_type == "DocumentControl":
                    continue
                if ctrl_type == "EditControl":
                    name = (getattr(node, "Name", "") or "").strip().lower()
                    val = ""
                    try:
                        pat = node.GetValuePattern()
                        if pat is not None:
                            val = str(getattr(pat, "Value", "") or "").strip()
                    except Exception:
                        pass
                    if "address and search bar" in name or (
                        val and (val.startswith(("http://", "https://")) or "." in val.split("/")[0])
                    ):
                        return val
                try:
                    for child in node.GetChildren():
                        queue.append((child, depth + 1))
                except Exception:
                    continue
            return ""
    except Exception:
        return ""


def get_active_window_summary(
    max_controls: int = 100,
    max_depth: int = 15,
    registry: Optional[ElementRegistry] = None,
) -> dict[str, Any]:
    """Inspect the top target window (skipping Sylvan's own HUD) and return controls."""
    target_registry = registry or ELEMENT_REGISTRY
    try:
        import uiautomation as auto
    except ImportError as exc:
        return {"status": "error", "detail": f"uiautomation not installed: {exc}", "controls": []}

    try:
        user32 = ctypes.windll.user32
        v_left = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        v_top = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        v_w = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
        v_h = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
        if v_w <= 0 or v_h <= 0:
            v_left, v_top = 0, 0
            v_w = user32.GetSystemMetrics(0) or 1920
            v_h = user32.GetSystemMetrics(1) or 1080
        v_right = v_left + v_w
        v_bottom = v_top + v_h
        with auto.UIAutomationInitializerInThread():
            hwnd = _find_target_hwnd_excluding_self()
            fg = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
            if not fg:
                target_registry.update([])
                return {"status": "ok", "window": "", "controls": []}

            window_name = fg.Name or ""
            controls: list[dict[str, Any]] = []
            seen_coords: set[tuple[int, int, str]] = set()
            queue: deque[tuple[Any, int]] = deque([(fg, 0)])
            data_item_count = 0

            while queue and len(controls) < max_controls:
                node, depth = queue.popleft()
                if depth > max_depth:
                    continue

                ctrl_type = getattr(node, "ControlTypeName", "")
                name = (getattr(node, "Name", "") or "").strip()

                # Cap huge table/process lists (e.g. Task Manager) so nav tabs & buttons are never crowded out
                if ctrl_type == "DataItemControl":
                    data_item_count += 1
                    if data_item_count > 15:
                        continue

                if depth > 0 and _is_meaningful_control(ctrl_type, name, node):
                    rect = getattr(node, "BoundingRectangle", None)
                    if rect and rect.width() > 0 and rect.height() > 0:
                        cx = int((rect.left + rect.right) / 2)
                        cy = int((rect.top + rect.bottom) / 2)
                        if v_left <= cx < v_right and v_top <= cy < v_bottom:
                            label = name[:80] if name else ctrl_type.replace("Control", "")
                            dedup_key = (cx, cy, label)
                            if dedup_key not in seen_coords:
                                seen_coords.add(dedup_key)
                                item: dict[str, Any] = {
                                    "id": len(controls) + 1,
                                    "type": ctrl_type.replace("Control", ""),
                                    "name": label,
                                    "x": cx,
                                    "y": cy,
                                    "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                                }
                                if ctrl_type in ("CheckBoxControl", "ButtonControl", "RadioButtonControl"):
                                    try:
                                        pat = node.GetTogglePattern()
                                        if pat is not None:
                                            ts = getattr(pat, "ToggleState", None)
                                            if ts == 1:
                                                item["state"] = "ON"
                                            elif ts == 0:
                                                item["state"] = "OFF"
                                            elif ts == 2:
                                                item["state"] = "INDETERMINATE"
                                    except Exception:
                                        pass
                                controls.append(item)

                if depth < max_depth:
                    try:
                        for child in node.GetChildren():
                            queue.append((child, depth + 1))
                    except Exception:
                        continue

            target_registry.update(controls, window_title=window_name)
            return {
                "status": "ok",
                "window": window_name,
                "controls": controls,
            }
    except Exception as exc:
        return {"status": "error", "detail": str(exc), "controls": []}
