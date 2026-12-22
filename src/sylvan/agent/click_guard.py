"""Stops repeat clicks on a target that already produced no visible change (e.g. an already-open chat)."""

from __future__ import annotations

import re
from typing import Any, Optional

CLICK_TOOLS = frozenset({"click_at", "click_text", "click_element", "click_normalized", "click_visual"})

# Words the model adds around a target name ("the Ms Maheen chat item") that don't identify it.
_FILLER = re.compile(
    r"\b(the|a|an|button|icon|item|chat|chats|row|entry|list|link|tab|in|on|of|locked|contact|conversation|name)\b"
)


def _norm_label(text: str) -> str:
    low = str(text or "").lower().replace("'", "").replace('"', "")
    low = _FILLER.sub(" ", low)
    return " ".join(re.sub(r"[^\w@.+-]+", " ", low).split())


def click_label(name: str, args: dict[str, Any], registry: Any = None) -> str:
    """Best human-readable identity of what a click targets."""
    if name == "click_text":
        return str(args.get("text_query", ""))
    if name == "click_visual":
        return str(args.get("target", ""))
    if name == "click_element" and registry is not None:
        try:
            item = registry.get(int(args.get("element_id", -1)))
        except Exception:
            item = None
        if item:
            return str(item.get("name") or item.get("text") or "")
    return ""


def extract_click_xy(detail: str) -> Optional[tuple[int, int]]:
    """Pull the clicked '(x, y)' out of a click tool's detail text."""
    matches = re.findall(r"\((\d+),\s*(\d+)\)", str(detail or "").split(". Note:", 1)[0])
    if matches:
        return int(matches[-1][0]), int(matches[-1][1])
    return None


def result_unchanged(res: dict[str, Any]) -> bool:
    """True when a click tool reported that the screen did not visibly change."""
    if res.get("screen_changed") is False:
        return True
    detail = str(res.get("detail", "")).lower()
    return "barely changed" in detail or "did not visibly change" in detail


class NoChangeClickGuard:
    """Per-turn memory of clicks that changed nothing, matched by target name and by screen position."""

    MAX_NO_CHANGE = 2
    RADIUS_PX = 60

    def __init__(self) -> None:
        self._labels: dict[str, int] = {}
        self._points: list[tuple[int, int, str]] = []

    def reset(self) -> None:
        self._labels.clear()
        self._points.clear()

    def _label_count(self, label: str) -> tuple[int, str]:
        norm = _norm_label(label)
        if len(norm) < 3:
            return 0, ""
        best, shown = 0, ""
        for seen, count in self._labels.items():
            if seen == norm or seen in norm or norm in seen:
                if count > best:
                    best, shown = count, seen
        return best, shown

    def _point_count(self, xy: Optional[tuple[int, int]]) -> tuple[int, str]:
        if xy is None:
            return 0, ""
        hits = [lbl for px, py, lbl in self._points if abs(px - xy[0]) <= self.RADIUS_PX and abs(py - xy[1]) <= self.RADIUS_PX]
        return len(hits), (hits[-1] if hits else "")

    def check(self, name: str, args: dict[str, Any], label: str = "", xy: Optional[tuple[int, int]] = None) -> Optional[dict[str, Any]]:
        """Return a blocking result if this click repeats a target that already did nothing twice."""
        if name not in CLICK_TOOLS:
            return None
        by_label, shown_l = self._label_count(label)
        by_point, shown_p = self._point_count(xy)
        count = max(by_label, by_point)
        if count < self.MAX_NO_CHANGE:
            return None
        what = label or shown_l or shown_p or "this spot"
        return {
            "status": "error",
            "repeat_no_change": True,
            "detail": (
                f"Stopped: '{what}' was already clicked {count} times and the screen did not change. "
                "Do NOT click it again with any click tool. Call get_screen_and_ui(include_screenshot=True) and decide: "
                "if it is already open (its name is in the header), go to the next step; if it is not visible, "
                "search for it or ask the user."
            ),
        }

    def record(self, name: str, args: dict[str, Any], res: dict[str, Any], label: str = "") -> None:
        """Remember a click that produced no visible change."""
        if name not in CLICK_TOOLS or res.get("status") != "ok" or not result_unchanged(res):
            return
        norm = _norm_label(label)
        if len(norm) >= 3:
            self._labels[norm] = self._labels.get(norm, 0) + 1
        xy = None
        if name == "click_at" and "x" in args and "y" in args:
            xy = (int(args["x"]), int(args["y"]))
        else:
            xy = extract_click_xy(str(res.get("detail", "")))
        if xy is not None:
            self._points.append((xy[0], xy[1], label or norm))
