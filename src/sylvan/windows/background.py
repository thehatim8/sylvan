"""Background mode: act on apps without taking the user's mouse pointer.

When on (SYLVAN_BACKGROUND_MODE, default true), a left single click first tries UI Automation on
the control under the target point: Invoke (buttons, links, menu items), Toggle (check boxes),
SelectionItem (tabs, radio buttons, list/tree items) or ExpandCollapse (combo boxes). None of these
move the pointer, and they work on windows behind others. Anything else (double/right clicks,
canvases, games, controls without patterns) falls back to a real click, after which the pointer is
put straight back where the user left it.

Typing into a field can likewise use ValuePattern.SetValue, so no click is needed to focus it.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import os
import sys
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

_LOG = logging.getLogger("sylvan.background")

# Control types a click on which means "activate this control".
_INVOKE_TYPES = frozenset({
    "ButtonControl", "HyperlinkControl", "MenuItemControl", "SplitButtonControl", "TabItemControl",
    "ListItemControl", "TreeItemControl", "CheckBoxControl", "RadioButtonControl", "ComboBoxControl",
    "DataItemControl", "ImageControl", "TextControl",
})
# Stop walking up at containers: invoking these would act on far more than the click target.
_STOP_TYPES = frozenset({"WindowControl", "PaneControl", "DocumentControl", "GroupControl", "ToolBarControl",
                         "ListControl", "TreeControl", "TabControl", "MenuBarControl", "TableControl"})
_INVOKE_TIMEOUT_S = 1.5


@dataclass
class BackgroundState:
    enabled: bool = os.getenv("SYLVAN_BACKGROUND_MODE", "true").strip().lower() not in ("0", "false", "no")
    restore_pointer: bool = True


STATE = BackgroundState()


def _cursor_pos() -> Optional[tuple[int, int]]:
    if sys.platform != "win32":
        return None
    pt = ctypes.wintypes.POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return pt.x, pt.y
    return None


def _set_cursor(pos: Optional[tuple[int, int]]) -> None:
    if pos is not None and sys.platform == "win32":
        ctypes.windll.user32.SetCursorPos(int(pos[0]), int(pos[1]))


class _Gate:
    """Shared between a UIA worker and its caller: the caller cancels after a timeout, and the
    worker only acts if it gets in first, so a slow lookup can never act late after a fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.cancelled = False
        self.applied = False

    def begin_apply(self) -> bool:
        with self._lock:
            if self.cancelled:
                return False
            self.applied = True
            return True

    def cancel(self) -> bool:
        """Cancel; returns True if the worker had already started acting."""
        with self._lock:
            self.cancelled = True
            return self.applied


def _run_with_timeout(fn: Callable[["_Gate"], Any], timeout: float) -> tuple[bool, Any]:
    """Run a UIA call in its own COM thread. Invoke can block until a modal dialog it opened is
    closed, so a timeout after the action began counts as done; a timeout while still looking up
    the control cancels it, and the caller falls back to a real click."""
    box: dict[str, Any] = {}
    gate = _Gate()

    def _target() -> None:
        try:
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                box["value"] = fn(gate)
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        return (True, "timeout") if gate.cancel() else (False, None)
    if "error" in box:
        _LOG.debug("UIA action failed: %s", box["error"])
        return False, None
    return True, box.get("value")


def _rect_contains(rect: Any, x: int, y: int) -> bool:
    try:
        return rect.left <= x <= rect.right and rect.top <= y <= rect.bottom
    except Exception:
        return False


def _screen_area() -> int:
    if sys.platform != "win32":
        return 1920 * 1080
    user32 = ctypes.windll.user32
    return max(1, user32.GetSystemMetrics(78) * user32.GetSystemMetrics(79))  # virtual screen


def find_actionable(x: int, y: int) -> Optional[tuple[Any, str]]:
    """Return (control, pattern name) for the control a click at (x, y) would activate.

    Must run inside a UIA-initialized thread.
    """
    import uiautomation as auto

    ctrl = auto.ControlFromPoint(int(x), int(y))
    if ctrl is None or ctrl.ProcessId == os.getpid():
        return None
    max_area = _screen_area() * 0.25
    for _ in range(4):
        if ctrl is None:
            return None
        ctype = ctrl.ControlTypeName
        if ctype in _STOP_TYPES:
            return None
        rect = ctrl.BoundingRectangle
        area = max(0, rect.width()) * max(0, rect.height())
        if not _rect_contains(rect, x, y) or area > max_area:
            return None
        if ctype in _INVOKE_TYPES:
            for name, pid in (
                ("toggle", auto.PatternId.TogglePattern) if ctype in ("CheckBoxControl",) else ("", 0),
                ("select", auto.PatternId.SelectionItemPattern) if ctype in (
                    "TabItemControl", "RadioButtonControl", "ListItemControl", "TreeItemControl", "DataItemControl"
                ) else ("", 0),
                ("invoke", auto.PatternId.InvokePattern),
                ("expand", auto.PatternId.ExpandCollapsePattern) if ctype in ("ComboBoxControl", "MenuItemControl") else ("", 0),
            ):
                if not name:
                    continue
                try:
                    if ctrl.GetPattern(pid) is not None:
                        return ctrl, name
                except Exception:
                    continue
        ctrl = ctrl.GetParentControl()
    return None


def _apply(ctrl: Any, how: str) -> None:
    import uiautomation as auto

    if how == "invoke":
        ctrl.GetPattern(auto.PatternId.InvokePattern).Invoke()
    elif how == "toggle":
        ctrl.GetPattern(auto.PatternId.TogglePattern).Toggle()
    elif how == "select":
        ctrl.GetPattern(auto.PatternId.SelectionItemPattern).Select()
    elif how == "expand":
        pat = ctrl.GetPattern(auto.PatternId.ExpandCollapsePattern)
        state = int(getattr(pat, "ExpandCollapseState", 0) or 0)
        pat.Collapse() if state == 1 else pat.Expand()  # 1 = Expanded


def try_background_click(x: int, y: int, button: str = "left", clicks: int = 1) -> Optional[str]:
    """Activate the control at (x, y) through UI Automation. Returns a label if it did, else None."""
    if not STATE.enabled or sys.platform != "win32" or button != "left" or int(clicks) != 1:
        return None

    def _work(gate: _Gate) -> Optional[str]:
        found = find_actionable(x, y)
        if found is None:
            return None
        ctrl, how = found
        label = f"{how} {ctrl.ControlTypeName.replace('Control', '')} '{(ctrl.Name or '')[:60]}'"
        if not gate.begin_apply():
            return None
        _apply(ctrl, how)
        return label

    ok, value = _run_with_timeout(_work, _INVOKE_TIMEOUT_S)
    if not ok or value is None:
        return None
    label = "invoke (opened a dialog)" if value == "timeout" else str(value)
    _LOG.info("BACKGROUND_CLICK (%d,%d): %s", x, y, label)
    return label


def try_background_set_value(x: int, y: int, text: str, replace: bool) -> bool:
    """Type into the edit field at (x, y) via ValuePattern (single-line text only)."""
    if not STATE.enabled or sys.platform != "win32" or "\n" in text:
        return False

    def _work(gate: _Gate) -> bool:
        import uiautomation as auto

        ctrl = auto.ControlFromPoint(int(x), int(y))
        for _ in range(3):
            if ctrl is None or ctrl.ProcessId == os.getpid():
                return False
            if ctrl.ControlTypeName in ("EditControl", "ComboBoxControl"):
                pat = ctrl.GetPattern(auto.PatternId.ValuePattern)
                if pat is None or bool(getattr(pat, "IsReadOnly", True)):
                    return False
                current = "" if replace else str(getattr(pat, "Value", "") or "")
                if not replace and current and ctrl.GetPattern(auto.PatternId.TextPattern) is not None:
                    return False  # rich editors: appending via SetValue could lose formatting
                if not gate.begin_apply():
                    return False
                pat.SetValue(current + text)
                after = str(getattr(pat, "Value", "") or "")
                return after.endswith(text)
            if ctrl.ControlTypeName in _STOP_TYPES:
                return False
            ctrl = ctrl.GetParentControl()
        return False

    ok, value = _run_with_timeout(_work, _INVOKE_TIMEOUT_S)
    if ok and value in (True, "timeout"):
        _LOG.info("BACKGROUND_TYPE (%d,%d): %d chars via ValuePattern", x, y, len(text))
        return True
    return False


class PointerRestore:
    """``with PointerRestore():`` around a physical click puts the pointer back afterwards."""

    def __init__(self) -> None:
        self._pos: Optional[tuple[int, int]] = None

    def __enter__(self) -> "PointerRestore":
        if STATE.enabled and STATE.restore_pointer:
            self._pos = _cursor_pos()
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._pos is not None:
            _set_cursor(self._pos)
