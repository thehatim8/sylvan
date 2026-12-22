"""Links must come from somewhere real.

Seen in a real run: Sylvan clicked "Copy link", never read the clipboard, and then sent a Google Slides link whose
document ID it had made up. A model can write a plausible ID as easily as a real one, so the check is mechanical: an ID
inside a link (a document ID, a video ID, a long number) may only be typed if that exact ID appeared in something Sylvan
actually read (a tool result, the clipboard, the address bar) or in the user's own words.

Readable links a person could write from memory (https://github.com, .../maps/dir/Lahore/Murree) carry no ID and pass.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional
from urllib.parse import unquote

_LINK_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'`]+|(?:[a-z0-9-]+\.)+[a-z]{2,}/[^\s<>\"'`]+", re.IGNORECASE)
_SPLIT_RE = re.compile(r"[^A-Za-z0-9_-]+")
_DATE_RE = re.compile(r"(?:19|20)\d{6}(?:T\d{4,6}Z?)?", re.IGNORECASE)

# Tool -> the arguments whose text ends up somewhere other people (or the user) will read it.
_WRITTEN_ARGS: dict[str, tuple[str, ...]] = {
    "type_text": ("text",),
    "type_into_text": ("text",),
    "type_into_element": ("text",),
    "browser_type": ("text",),
    "write_text": ("content",),
    "write_clipboard": ("text",),
    "write_in_notepad": ("content",),
    "compose_gmail": ("body", "subject"),
    "google_gmail_send": ("body", "subject"),
    "fill_spreadsheet": ("headers", "rows"),
    "google_sheets_create_and_share": ("headers", "rows"),
}

# Results written by a model (or echoing what a model asked for) prove nothing about whether a link is real.
_MODEL_WRITTEN_RESULTS = frozenset({"execute_complex_task", "think_through", "learn_how_to", "save_skill", "get_recent_actions"})
# Opening an invented address makes it show up in the address bar and in later results: that is an echo, not a source.
_OPENS_ADDRESS = frozenset({"browser_navigate", "open_application", "run_powershell"})
_MAX_IDS = 20000


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


def _is_id(token: str) -> bool:
    """A token nobody could have written from general knowledge."""
    digits = sum(ch.isdigit() for ch in token)
    if _DATE_RE.fullmatch(token):
        return False
    if digits >= 5:
        return True
    letters = [ch for ch in token if ch.isalpha()]
    mixed_case = any(ch.isupper() for ch in letters[1:]) and any(ch.islower() for ch in letters)
    return mixed_case and len(token) >= (8 if digits else 24)


def _ids(text: str) -> set[str]:
    return {t for t in _SPLIT_RE.split(unquote(text)) if _is_id(t)}


def links_in(text: str) -> list[str]:
    return [m.group(0).rstrip(".,;:!?)]}*") for m in _LINK_RE.finditer(text or "")]


class SeenLinks:
    """IDs that appeared in text Sylvan really read this session."""

    def __init__(self) -> None:
        self._ids: set[str] = set()
        self._guessed: set[str] = set()  # IDs the model itself opened without having read them

    def note_text(self, *texts: str) -> None:
        if len(self._ids) > _MAX_IDS:
            self._ids.clear()
        for text in texts:
            if text:
                self._ids |= _ids(str(text))
                self._guessed -= self._ids

    def note_result(self, tool: str, args: dict[str, Any], res: dict[str, Any]) -> None:
        if tool in _MODEL_WRITTEN_RESULTS or not isinstance(res, dict) or res.get("source") == "ocr":
            return  # OCR misreads single letters, and a 44-character ID with one wrong letter is a dead link
        if res.get("controls"):
            res = {**res, "controls": [c for c in res["controls"] if c.get("type") != "OcrText"]}
        if tool in _OPENS_ADDRESS:
            for text in _strings(args):
                self._guessed |= _ids(text) - self._ids
        if res.get("copied_link"):  # the page's own Copy button: proof even for an address that was opened as a guess
            self.note_text(str(res["copied_link"]))
        # A grounded search's summary is prose written by a model; its source list is not.
        payload = {"sources": res.get("sources")} if tool == "web_search" and not res.get("fallback") else res
        # Screen reads carry a list of Sylvan's own recent actions, which repeats what the model asked for.
        payload = {k: v for k, v in payload.items() if k != "recent_actions"}
        found: set[str] = set()
        for text in _strings(payload):
            found |= _ids(text)
        # "Navigated to <url>" only repeats what the model asked for.
        for text in _strings(args):
            found -= _ids(text)
        self._ids |= found - self._guessed

    def unseen_link(self, tool: str, args: dict[str, Any], trusted_text: str = "") -> Optional[str]:
        """The first link this call would write whose ID was never read anywhere, else None."""
        keys = _WRITTEN_ARGS.get(tool)
        if not keys:
            return None
        known = self._ids | _ids(trusted_text)
        for key in keys:
            for text in _strings(args.get(key)):
                for link in links_in(text):
                    if _ids(link) - known:
                        return link
        return None


def unseen_link_refusal(link: str) -> str:
    return (
        f"NOT typed: the link '{link[:160]}' contains an ID that no tool has returned, so it is a guess and probably "
        "goes nowhere. Get the real link first: switch to the page and call browser_get_url, or click its 'Copy link' "
        "button and call read_clipboard. Then type exactly what you read. If you can't get it, tell the user."
    )
