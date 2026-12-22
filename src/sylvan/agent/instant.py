"""Instant commands: short, unambiguous requests that run locally with no model call.

"scroll down", "next tab", "volume up", "press ctrl+shift+t", "type hello", "open notepad",
"again" ... are parsed here into ordinary tool calls. They still go through the same dispatch,
safety tiers, dry run and kill switch as model-issued calls; only the model round trip is skipped.

Anything that is not an exact match (extra words, a question, a second clause) returns None and
goes to the model as before, so this never guesses.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

Call = tuple[str, dict[str, Any]]

_POLITE = re.compile(
    r"^(?:(?:hey |ok(?:ay)? )?sylvan[,!.]?\s+)?(?:(?:please|pls|can you|could you|would you)\s+)*", re.I
)
_TRAILING = re.compile(r"(?:\s+(?:please|pls|now|thanks|thank you))*[\s.!?]*$", re.I)

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "a bit": 2, "a little": 2, "a little bit": 2, "slightly": 2, "a lot": 15, "way": 15, "much": 10,
}

# phrase -> hotkey. Only keys that are harmless or already gated by the safety tiers.
_HOTKEYS: dict[str, list[str]] = {
    "next tab": ["ctrl", "tab"],
    "previous tab": ["ctrl", "shift", "tab"],
    "prev tab": ["ctrl", "shift", "tab"],
    "last tab": ["ctrl", "9"],
    "first tab": ["ctrl", "1"],
    "new tab": ["ctrl", "t"],
    "open a new tab": ["ctrl", "t"],
    "reopen closed tab": ["ctrl", "shift", "t"],
    "reopen the closed tab": ["ctrl", "shift", "t"],
    "reopen last tab": ["ctrl", "shift", "t"],
    "new window": ["ctrl", "n"],
    "refresh": ["f5"],
    "reload": ["f5"],
    "refresh the page": ["f5"],
    "reload the page": ["f5"],
    "hard refresh": ["ctrl", "f5"],
    "go back": ["alt", "left"],
    "back": ["alt", "left"],
    "go forward": ["alt", "right"],
    "forward": ["alt", "right"],
    "zoom in": ["ctrl", "="],
    "zoom out": ["ctrl", "-"],
    "reset zoom": ["ctrl", "0"],
    "actual size": ["ctrl", "0"],
    "copy": ["ctrl", "c"],
    "copy that": ["ctrl", "c"],
    "paste": ["ctrl", "v"],
    "paste it": ["ctrl", "v"],
    "cut": ["ctrl", "x"],
    "undo": ["ctrl", "z"],
    "undo that": ["ctrl", "z"],
    "redo": ["ctrl", "y"],
    "select all": ["ctrl", "a"],
    "save": ["ctrl", "s"],
    "save it": ["ctrl", "s"],
    "save the file": ["ctrl", "s"],
    "find": ["ctrl", "f"],
    "find on page": ["ctrl", "f"],
    "open find": ["ctrl", "f"],
    "go to the top": ["ctrl", "home"],
    "scroll to the top": ["ctrl", "home"],
    "go to top": ["ctrl", "home"],
    "scroll to top": ["ctrl", "home"],
    "go to the bottom": ["ctrl", "end"],
    "scroll to the bottom": ["ctrl", "end"],
    "go to bottom": ["ctrl", "end"],
    "scroll to bottom": ["ctrl", "end"],
    "page down": ["pagedown"],
    "page up": ["pageup"],
    "show desktop": ["win", "d"],
    "show the desktop": ["win", "d"],
    "task view": ["win", "tab"],
    "switch window": ["alt", "tab"],
    "switch windows": ["alt", "tab"],
    "switch app": ["alt", "tab"],
    "open settings": ["win", "i"],
    "open file explorer": ["win", "e"],
    "open explorer": ["win", "e"],
    "take a screenshot": ["win", "shift", "s"],
    "snip": ["win", "shift", "s"],
    "open emoji": ["win", "."],
    "emoji picker": ["win", "."],
    "full screen": ["f11"],
    "fullscreen": ["f11"],
    "escape": ["esc"],
    "press escape": ["esc"],
    "enter": ["enter"],
    "press enter": ["enter"],
    "lock the screen": ["win", "l"],
    "lock my pc": ["win", "l"],
    "lock the pc": ["win", "l"],
}

_MEDIA: dict[str, dict[str, Any]] = {
    "pause": {"action": "play_pause"},
    "play": {"action": "play_pause"},
    "resume": {"action": "play_pause"},
    "pause the music": {"action": "play_pause"},
    "play the music": {"action": "play_pause"},
    "pause music": {"action": "play_pause"},
    "play music": {"action": "play_pause"},
    "play pause": {"action": "play_pause"},
    "next song": {"action": "next"},
    "next track": {"action": "next"},
    "skip": {"action": "next"},
    "skip song": {"action": "next"},
    "skip this song": {"action": "next"},
    "previous song": {"action": "prev"},
    "previous track": {"action": "prev"},
    "last song": {"action": "prev"},
    "mute": {"action": "mute"},
    "mute the sound": {"action": "mute"},
    "mute audio": {"action": "mute"},
    "unmute": {"action": "unmute"},
    "unmute the sound": {"action": "unmute"},
    "volume up": {"action": "volume_up"},
    "turn it up": {"action": "volume_up"},
    "turn the volume up": {"action": "volume_up"},
    "louder": {"action": "volume_up"},
    "volume down": {"action": "volume_down"},
    "turn it down": {"action": "volume_down"},
    "turn the volume down": {"action": "volume_down"},
    "quieter": {"action": "volume_down"},
    "softer": {"action": "volume_down"},
}

_WINDOW: dict[str, str] = {
    "minimize": "minimize",
    "minimize this": "minimize",
    "minimize the window": "minimize",
    "minimize window": "minimize",
    "maximize": "maximize",
    "maximize this": "maximize",
    "maximize the window": "maximize",
    "maximize window": "maximize",
    "restore the window": "restore",
    "restore window": "restore",
}

_KEY_ALIASES = {
    "control": "ctrl", "cmd": "win", "command": "win", "windows": "win", "super": "win", "option": "alt",
    "return": "enter", "escape": "esc", "del": "delete", "plus": "=", "minus": "-", "space bar": "space",
    "spacebar": "space", "page down": "pagedown", "page up": "pageup", "arrow up": "up", "arrow down": "down",
    "arrow left": "left", "arrow right": "right", "up arrow": "up", "down arrow": "down",
    "left arrow": "left", "right arrow": "right",
}
_VALID_KEY = re.compile(r"^(?:ctrl|shift|alt|win|enter|esc|tab|space|backspace|delete|insert|home|end|pageup|"
                        r"pagedown|up|down|left|right|capslock|printscreen|f(?:[1-9]|1[0-2])|[a-z0-9]|[-=\[\];',./`\\])$")

# Words that mean the request is really a task or a question, not a command.
_TASK_HINTS = re.compile(r"\b(and then|then|after that|and|if|when|why|what|how|which|who|where)\b", re.I)


def _clean(text: str) -> str:
    t = " ".join((text or "").strip().split())
    t = _POLITE.sub("", t)
    t = _TRAILING.sub("", t)
    return t.strip().strip(",").strip()


def _parse_amount(raw: str) -> Optional[int]:
    raw = (raw or "").strip().lower()
    if not raw:
        return None
    if raw.isdigit():
        return max(1, min(50, int(raw)))
    return _NUMBER_WORDS.get(raw)


def _parse_keys(raw: str) -> Optional[list[str]]:
    text = raw.strip().lower()
    for alias, key in sorted(_KEY_ALIASES.items(), key=lambda kv: -len(kv[0])):
        text = re.sub(rf"\b{re.escape(alias)}\b", key, text)
    pieces = [p for p in re.split(r"\s*\+\s*|\s+", text) if p]
    if not pieces or len(pieces) > 4:
        return None
    if not all(_VALID_KEY.match(p) for p in pieces):
        return None
    return pieces


@dataclass
class InstantCommands:
    """Stateful matcher (remembers the last scroll for "again" / "a little more")."""

    repeat_window_s: float = 15.0
    _last_scroll: Optional[int] = None
    _last_scroll_at: float = 0.0
    _history: list[str] = field(default_factory=list)

    def match(self, text: str) -> Optional[list[Call]]:
        cmd = _clean(text)
        low = cmd.lower()
        if not low or len(low) > 80:
            return None

        # type "..." keeps the user's exact text (quoted, or a short plain phrase)
        m = re.match(r'^(?:type|write)\s+(?:out\s+)?(["“”\'])(.+)\1$', cmd, re.I | re.S)
        if m:
            return [("type_text", {"text": m.group(2)})]
        m = re.match(r"^(?:type|write)\s+(?!.*\b(?:an?|the|some|my|email|message|letter|essay|code)\b)(.{1,40})$", cmd, re.I)
        if m and not _TASK_HINTS.search(m.group(1)):
            return [("type_text", {"text": m.group(1)})]

        if _TASK_HINTS.search(low) and not low.startswith("press "):
            return None

        m = re.match(r"^(?:press|hit|tap)\s+(?:the\s+)?(.+?)(?:\s+key)?$", low)
        if m:
            keys = _parse_keys(m.group(1))
            if keys:
                return [("press_hotkey", {"keys": keys})]
            return None

        if low in _HOTKEYS:
            return [("press_hotkey", {"keys": list(_HOTKEYS[low])})]
        if low in _MEDIA:
            return [("media_control", dict(_MEDIA[low]))]
        if low in _WINDOW:
            return [("window_action", {"action": _WINDOW[low]})]

        m = re.match(r"^(?:set\s+(?:the\s+)?)?volume\s+(?:to\s+)?(\d{1,3})\s*(?:%|percent)?$", low)
        if m:
            return [("media_control", {"action": "set_volume", "level": max(0, min(100, int(m.group(1))))})]

        m = re.match(r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(.+?))?(?:\s+(?:clicks?|times|lines|more))?$", low)
        if m:
            amount = _parse_amount(m.group(2) or "") if m.group(2) else 5
            if amount is None:
                return None
            clicks = amount if m.group(1) == "up" else -amount
            self._remember_scroll(clicks)
            return [("scroll", {"clicks": clicks})]
        if low in ("scroll", "scroll more", "keep scrolling"):
            clicks = self._last_scroll if self._recent_scroll() else -5
            self._remember_scroll(clicks)
            return [("scroll", {"clicks": clicks})]
        if low in ("again", "do it again", "more", "once more", "one more time") and self._recent_scroll():
            return [("scroll", {"clicks": self._last_scroll})]
        if low in ("a little more", "a bit more", "little more", "bit more") and self._recent_scroll():
            half = int(self._last_scroll / 2) or (1 if self._last_scroll > 0 else -1)
            self._last_scroll_at = time.monotonic()
            return [("scroll", {"clicks": half})]

        m = re.match(r"^(?:open|launch|start|run)\s+(?:the\s+|up\s+)?(.+?)(?:\s+app)?$", cmd, re.I)
        if m:
            target = m.group(1).strip()
            if 0 < len(target) <= 40 and not re.search(r"\b(a|an|my|new|some|file|folder|document|email)\b", target, re.I):
                return [("open_application", {"target": target})]
        return None

    def _recent_scroll(self) -> bool:
        return self._last_scroll is not None and (time.monotonic() - self._last_scroll_at) <= self.repeat_window_s

    def _remember_scroll(self, clicks: int) -> None:
        self._last_scroll = clicks
        self._last_scroll_at = time.monotonic()


def describe(calls: list[Call]) -> str:
    """Short human label for the transcript, e.g. 'press ctrl+t'."""
    out = []
    for name, args in calls:
        if name == "press_hotkey":
            out.append("press " + "+".join(args.get("keys", [])))
        elif name == "scroll":
            clicks = int(args.get("clicks", 0))
            out.append(f"scroll {'up' if clicks > 0 else 'down'} {abs(clicks)}")
        elif name == "type_text":
            out.append(f'type "{str(args.get("text", ""))[:40]}"')
        elif name == "open_application":
            out.append(f"open {args.get('target', '')}")
        elif name == "media_control":
            extra = f" {args['level']}%" if "level" in args else ""
            out.append(f"{args.get('action', '')}{extra}".replace("_", " "))
        elif name == "window_action":
            out.append(str(args.get("action", "")))
        else:
            out.append(name)
    return ", ".join(out)
