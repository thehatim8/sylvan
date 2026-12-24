"""Small, deterministic readings of the user's own words that tools must honour."""

from __future__ import annotations

import re
from typing import Any, Optional

# "draft" as an instruction, not as a noun ("send the draft to Ali" is a send request).
_DRAFT_VERB_RE = re.compile(
    r"(?<!\bthe )(?<!\bthis )(?<!\bthat )(?<!\bmy )(?<!\byour )(?<!\ba )\bdraft(?:s|ing)?\b|\bjust type\b|\bonly type\b",
    re.IGNORECASE,
)
_NO_SEND_RE = re.compile(r"\b(?:don'?t|do not|dont|without|not|never)\s+(?:send|sending|post|submit)\b", re.IGNORECASE)
_SEND_RE = re.compile(r"\b(?:send|post|submit)\b", re.IGNORECASE)

# Fields where Enter searches/navigates/confirms instead of sending a message.
# "s?earch": OCR often drops the first letter next to an icon ("earch Google Maps").
_NON_MESSAGE_FIELD_RE = re.compile(
    r"s?earch|find|filter|address|url|location|go to|jump|recipient|\bto\b|\bcc\b|\bbcc\b|subject|title|name|"
    r"password|code|passcode|pin",
    re.IGNORECASE,
)

# A field that starts out as a search box stays one ("Search or start a new chat"); otherwise these words mean a
# message box even when the label also contains "to" or "name" ("Type a message to Ali").
_SEARCH_LABEL_RE = re.compile(r"^\W*(?:s?earch|find|filter)", re.IGNORECASE)
_MESSAGE_LABEL_RE = re.compile(r"\bmessage\b|\breply\b|\bcomment\b|\bdm\b", re.IGNORECASE)
# Apps where Enter in a text box delivers it to another person.
_CHAT_WINDOW_RE = re.compile(
    r"whatsapp|instagram|messenger|telegram|discord|slack|\bsignal\b|microsoft teams|snapchat|skype|google chat|wechat|viber",
    re.IGNORECASE,
)
# Enter there makes a new line (mail) or talks to a machine (AI chats): nobody receives anything.
_NOT_A_PERSON_RE = re.compile(
    r"gmail|outlook|\bmail\b|\bbody\b|chatgpt|gemini|claude|copilot|perplexity|grok|deepseek|\bask\b|prompt", re.IGNORECASE
)

TYPING_TOOLS = frozenset({"type_text", "type_into_text", "type_into_element", "browser_type"})


def is_draft_only(user_text: str) -> bool:
    """True when the user asked for a draft and did not also ask to send it.

    'Draft a message for my wife' -> True; 'Draft an email to Ali and send it' -> False;
    'Send the draft to Ali' -> False.
    """
    text = str(user_text or "")
    if _NO_SEND_RE.search(text):
        return True
    return bool(_DRAFT_VERB_RE.search(text)) and not _SEND_RE.search(text)


def _field_label(name: str, args: dict[str, Any], registry: Any = None) -> str:
    if name == "type_into_text":
        return str(args.get("text_query", ""))
    if name == "browser_type" and (args.get("selector") or args.get("target")):
        return str(args.get("selector", "") or args.get("target", ""))
    if name in ("type_into_element", "browser_type") and registry is not None and args.get("element_id") is not None:
        try:
            item = registry.get(int(args.get("element_id", -1)))
        except Exception:
            item = None
        if item:
            return str(item.get("name") or "")
    return ""


def is_message_field(label: str) -> bool:
    """Unknown or message-like fields count as message boxes (Enter would send)."""
    if not label:
        return True
    if _SEARCH_LABEL_RE.search(label):
        return False
    return bool(_MESSAGE_LABEL_RE.search(label)) or not _NON_MESSAGE_FIELD_RE.search(label)


def enter_sends_to_person(label: str, window_title: str) -> bool:
    """True when Enter in this field very likely delivers the text to another person.

    Stricter than is_message_field (which errs towards 'yes' for drafts): this one decides whether to interrupt the user
    with a confirmation, so it needs a positive sign, either the field's label or a chat app's window.
    """
    label, window_title = str(label or ""), str(window_title or "")
    in_chat_app = bool(_CHAT_WINDOW_RE.search(window_title))
    if in_chat_app:
        return is_message_field(label)
    if _NOT_A_PERSON_RE.search(label) or _NOT_A_PERSON_RE.search(window_title):
        return False
    return is_message_field(label) and bool(_MESSAGE_LABEL_RE.search(label))


class DraftGuard:
    """For draft-only requests: never let Enter fire in a message box. Search boxes still get Enter."""

    def __init__(self) -> None:
        self.last_field_is_message = False
        self.last_field_label = ""
        self._entered = False  # Enter went through since the last field was identified

    def note_focus(self, field: Optional[dict[str, Any]]) -> None:
        """Use the real name of the field that has focus (from UI Automation) over the label it was found by."""
        name = str((field or {}).get("name") or "").strip()
        if name:
            self.last_field_label = name
            self.last_field_is_message = is_message_field(name)
            self._entered = False

    async def look_at_focus(self, name: str, args: dict[str, Any], draft_only: bool, actions: Any) -> None:
        """Before Enter goes to 'wherever focus is' in a draft-only request, check where that actually is.

        Enter in a chat app's search box opens the chat and moves focus into the message box, so the field typed into
        last says nothing about where the next Enter lands.
        """
        reader = getattr(actions, "_focused_text_field", None)
        if draft_only and reader is not None and name in ("type_text", "press_hotkey"):
            field = await reader()
            self.note_focus(field)
            if self._entered and not (field or {}).get("name"):
                self.last_field_is_message = True  # focus may have moved into a chat and can't be read: assume it did

    def apply(
        self, name: str, args: dict[str, Any], draft_only: bool, registry: Any = None
    ) -> tuple[dict[str, Any], Optional[str]]:
        """Return (possibly-updated args, refusal detail or None)."""
        if name in TYPING_TOOLS:
            label = _field_label(name, args, registry)
            # type_text has no target: it types wherever focus already is.
            if name == "type_text" and not label:
                message_box = self.last_field_is_message
            else:
                message_box = is_message_field(label)
            self.last_field_is_message = message_box
            self.last_field_label = label
            if draft_only and message_box and args.get("press_enter"):
                return {**args, "press_enter": False}, None
            self._entered = bool(args.get("press_enter"))
            return args, None
        if draft_only and name == "press_hotkey":
            keys = {str(k).strip().lower() for k in args.get("keys", [])}
            if keys & {"enter", "return"} and not self.last_field_is_message:
                self._entered = True
            elif keys & {"enter", "return"}:
                return args, (
                    "The user asked only for a DRAFT, so pressing Enter/Send in the message box is not allowed "
                    "(Enter sends in chat apps). Leave the text there and tell the user it is ready to review."
                )
        return args, None




# Tools that actually put page content in front of the model (a post-action screenshot taken the
# instant Enter is pressed shows a loading page, so it does not count).
READING_TOOLS = frozenset({"read_screen_text", "get_screen_and_ui", "browser_get_dom_elements", "browser_get_page_text",
                           "take_screenshot", "web_search"})
_SEARCH_FIELD_RE = re.compile(r"search|find|query|\bask\b|look ?up", re.IGNORECASE)
LEAVING_TOOLS = frozenset({"browser_navigate", "browser_switch_tab", "open_application", "focus_window"})


class UnreadResultsGuard:
    """Catch the agent leaving a search it just ran without reading the results.

    Seen in a real run: three Google searches typed and submitted, then straight on to a new tab each
    time, so nothing found was ever read and the later slides had nothing true to say. The first
    attempt to leave is refused with a reminder; a second attempt goes through (the agent may truly
    not need the results).
    """

    def __init__(self) -> None:
        self.pending: str = ""
        self._warned = False
        self._last_typed = ""

    def note(self, name: str, args: dict[str, Any], res: dict[str, Any], field_label: str = "") -> None:
        """Record a tool result. ``field_label`` is the name of the field typed into (from DraftGuard)."""
        is_search = bool(_SEARCH_FIELD_RE.search(field_label or ""))
        if res.get("status") != "ok":
            return
        if name in READING_TOOLS:
            self.pending, self._warned = "", False
            return
        if name in LEAVING_TOOLS:
            self.pending, self._warned = "", False
            return
        # type_text has no target of its own, so it never counts as a search (a title rename with Enter
        # right after a search must not look like another search).
        targeted = name in TYPING_TOOLS and name != "type_text"
        submitted = False
        if targeted and is_search and args.get("press_enter"):
            submitted = True
            self.pending = str(args.get("text", ""))[:80]
        elif name == "press_hotkey" and self._last_typed:
            keys = {str(k).strip().lower() for k in args.get("keys", [])}
            if keys & {"enter", "return"}:
                submitted = True
                self.pending = self._last_typed
        if name in TYPING_TOOLS:
            self._last_typed = str(args.get("text", ""))[:80] if (targeted and is_search) else ""
        elif name != "press_hotkey":
            self._last_typed = ""
        if submitted:
            self._warned = False

    def check(self, name: str) -> Optional[str]:
        """Refusal text when leaving an unread search for the first time, else None."""
        if name not in LEAVING_TOOLS or not self.pending or self._warned:
            return None
        self._warned = True
        return (
            f"You submitted a search ('{self.pending}') but never read the results. Read them now with "
            "read_screen_text (or get_screen_and_ui with a screenshot) and note the facts you need before leaving "
            "this page. If you truly do not need them, call this tool again."
        )


TYPED_TEXT_DESC = (
    "Exactly what should appear in the field. For a message/email/post: only the content meant for the recipient, "
    "never the user's instructions to you about it (e.g. not 'don't send it')."
)

_MD_LINK_RE = re.compile(r"^\s*\[([^\]]*)\]\(([^)\s]+)\)\s*$")


def unwrap_markdown_args(args: dict[str, Any]) -> dict[str, Any]:
    """Models sometimes pass '[label](https://x)' where a plain URL/target belongs. Unwrap it for every argument."""
    out = None
    for k, v in args.items():
        if isinstance(v, str):
            m = _MD_LINK_RE.match(v)
            if m:
                out = out if out is not None else dict(args)
                out[k] = m.group(2)
    return out if out is not None else args
