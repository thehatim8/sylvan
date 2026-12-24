"""Safety policy engine and Tier 0-2 gate for Sylvan."""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import ntpath
import re
import tempfile
import threading
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, Optional


class ActionTier(str, Enum):
    """Permission tiers defined in RULES.md."""

    TIER_0_READ = "tier_0_read"
    TIER_1_STANDARD = "tier_1_standard"
    TIER_2_TOAST_CONFIRM = "tier_2_toast_confirm"


@dataclass(frozen=True)
class SafetyDecision:
    """Result of classifying a requested tool invocation."""

    tier: ActionTier
    requires_toast: bool
    blocked_by_guardrail: bool
    summary: str
    detail: str
    # When set, one "Allow" covers later decisions with the same key until the next user request / Esc.
    remember_key: Optional[str] = None


DRY_RUN_PREFIX = "DRY RUN:"
# Planning/meta tools that change nothing on the PC themselves; their sub-actions are still simulated.
DRY_RUN_PASSTHROUGH = frozenset({"think_through", "execute_complex_task", "set_watch_screen", "get_recent_actions"})


def dry_run_result(reason: str) -> dict[str, Any]:
    return {
        "status": "dry_run",
        "detail": f"{reason}. Nothing was executed (dry run is on). Continue as if this step worked, "
                  "and finish by telling the user the steps you would take.",
    }


ToastCallback = Callable[[str, str], Awaitable[bool] | bool]

TIER_0_TOOLS = frozenset({
    "get_screen_and_ui",
    "read_screen_text",
    "think_through",
    "get_user_profile",
    "learn_how_to",
    "get_current_datetime",
    "get_recent_actions",
    "list_directory",
    "get_disk_usage",
    "list_running_apps",
    "wait_seconds",
    "browser_list_tabs",
    "browser_get_dom_elements",
    "read_file",
    "read_clipboard",
    "diagnose_windows_issue",
    "list_automated_tasks",
    "web_search",
    "browser_get_url",
    "browser_extract_links",
    "google_contacts_search",
})

TIER_1_TOOLS = frozenset({
    "make_folder",
    "move_cursor",
    "click_at",
    "click_normalized",
    "click_visual",
    "click_element",
    "click_text",
    "hover_element",
    "hover_text",
    "type_into_element",
    "type_into_text",
    "drag",
    "type_text",
    "write_text",
    "scroll",
    "open_application",
    "focus_window",
    "window_action",
    "write_clipboard",
    "take_screenshot",
    "copy_file",
    "media_control",
    "set_watch_screen",
    "remember_user_info",
    "forget_user_info",
    "browser_switch_tab",
    "browser_navigate",
    "browser_pin_tab",
    "browser_click",
    "browser_type",
    "browser_scroll",
    "start_automated_task",
    "stop_automated_task",
    "execute_complex_task",
    "fill_spreadsheet",
    "compose_gmail",
    "write_in_notepad",
    "google_sheets_create_and_share",
    "save_skill",
})

TIER_2_TOOLS = frozenset({
    "delete_path",
    "close_application",
    "run_powershell",
    "write_file",
    "move_or_rename_path",
    "google_gmail_send",
})

DESTRUCTIVE_HOTKEYS = frozenset({
    frozenset({"alt", "f4"}),
    frozenset({"shift", "delete"}),
    frozenset({"ctrl", "w"}),
    frozenset({"ctrl", "shift", "w"}),
    frozenset({"ctrl", "q"}),
    frozenset({"win", "l"}),
    frozenset({"win", "r"}),  # Run dialog = arbitrary command execution
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"ctrl", "shift", "delete"}),  # clear browsing data
    frozenset({"ctrl", "enter"}),  # sends mail in Gmail / Outlook / Teams
    frozenset({"alt", "s"}),  # Outlook send
})

# Every spelling pyautogui / the model may use, mapped to one canonical name so
# aliases like 'control' or 'escape' cannot slip past DESTRUCTIVE_HOTKEYS.
_KEY_ALIASES = {
    "control": "ctrl", "ctl": "ctrl", "ctrlleft": "ctrl", "ctrlright": "ctrl",
    "lctrl": "ctrl", "rctrl": "ctrl",
    "shiftleft": "shift", "shiftright": "shift", "lshift": "shift", "rshift": "shift",
    "altleft": "alt", "altright": "alt", "lalt": "alt", "ralt": "alt", "option": "alt",
    "windows": "win", "winleft": "win", "winright": "win", "lwin": "win", "rwin": "win",
    "meta": "win", "super": "win", "cmd": "win", "command": "win", "start": "win",
    "escape": "esc", "return": "enter", "del": "delete",
}


def normalize_key(key: Any) -> str:
    """Return the canonical lowercase name for a keyboard key."""
    k = str(key).strip().lower()
    return _KEY_ALIASES.get(k, k)


# Programs that execute arbitrary commands/scripts. Launching or typing into them is Tier 2.
SHELL_PROGRAMS = frozenset({
    "powershell", "powershell_ise", "pwsh", "cmd", "wt", "windowsterminal", "conhost",
    "openconsole", "wsl", "bash", "sh", "mintty", "git-bash", "wscript", "cscript", "mshta",
    "regedit", "reg", "rundll32", "regsvr32", "msiexec", "schtasks", "certutil", "bitsadmin",
    "python", "pythonw", "py", "node", "taskschd", "gpedit", "mmc",
})

# Start-menu names for the same tools (open_application resolves these via Get-StartApps).
_SHELL_APP_NAMES = frozenset({
    "terminal", "windows terminal", "command prompt", "windows powershell", "powershell 7",
    "git bash", "ubuntu", "debian", "kali linux", "registry editor", "task scheduler",
    "group policy", "run", "developer command prompt", "developer powershell",
})

# Files that execute when opened (os.startfile) or auto-run.
EXECUTABLE_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".psd1", ".vbs", ".vbe", ".js", ".jse",
    ".wsf", ".wsh", ".hta", ".scr", ".msi", ".msp", ".lnk", ".url", ".reg", ".cpl", ".pif",
    ".jar", ".py", ".pyw", ".scf", ".inf", ".appref-ms", ".application", ".settingcontent-ms",
})

# Script/binary types that are risky to *create*; .js/.py are excluded because users
# legitimately ask for code files (opening them is still gated above).
_RISKY_WRITE_EXTENSIONS = EXECUTABLE_EXTENSIONS - frozenset({".js", ".py"})

# Locations where a newly written file runs automatically or alters the system.
_AUTORUN_PATH_MARKERS = (
    "\\start menu\\programs\\startup",
    "\\windows\\system32",
    "\\windows\\syswow64",
    ":\\windows\\",
    "\\program files",
    "\\.ssh\\",
    "\\windowspowershell\\",
    "\\powershell\\profile",
)

# Protocol handlers with a history of being abused for code execution.
_DANGEROUS_URI_SCHEMES = ("ms-msdt:", "search-ms:", "search:", "ms-officecmd:", "ms-appinstaller:", "file:")

# GUI clicks whose label means the click sends, publishes, pays, or destroys something.
_RISKY_CLICK_RE = re.compile(
    r"\b(send|send now|submit|post|publish|tweet|reply all|delete|delete forever|"
    r"delete permanently|remove|uninstall|pay|pay now|buy|buy now|purchase|place order|"
    r"checkout|check out|confirm|transfer|withdraw|unsubscribe|empty trash|empty recycle bin|"
    r"factory reset)\b"
)
_RISKY_CLICK_MAX_LABEL = 48

_LABELLED_CLICK_TOOLS = frozenset({"click_text", "click_visual", "click_element", "browser_click"})
_KEYBOARD_TOOLS = frozenset({"type_text", "write_text", "type_into_text", "type_into_element", "browser_type", "press_hotkey"})


def is_shell_target(process_name: str = "", window_title: str = "") -> bool:
    """True when the target window is a terminal/shell or the Win+R Run dialog."""
    proc = ntpath.basename(str(process_name or "")).strip().lower()
    if proc.endswith(".exe"):
        proc = proc[:-4]
    if proc and proc in SHELL_PROGRAMS:
        return True
    title = str(window_title or "").strip().lower()
    if title == "run":
        return True
    return any(
        marker in title
        for marker in ("windows powershell", "command prompt", "\\cmd.exe", "administrator: ", "pwsh")
    )


# Send-type labels: one approval per app per user request is enough (Gmail "Send", then its
# "recipients don't have access" dialog "Send", then Ctrl+Enter are the same intent).
_SEND_CLICK_RE = re.compile(r"\b(send|send now|submit|post|publish|tweet|reply all)\b")
_SEND_HOTKEYS = frozenset({frozenset({"ctrl", "enter"}), frozenset({"alt", "s"})})


# Set while sending something the user already approved or typed as a direct command (see approved_sends).
_SENDS_APPROVED: contextvars.ContextVar[bool] = contextvars.ContextVar("sylvan_sends_approved", default=False)


@contextlib.contextmanager
def approved_sends() -> Iterator[None]:
    """Messages sent inside this block were already approved: a chat responder the user allowed, or 'press enter'."""
    token = _SENDS_APPROVED.set(True)
    try:
        yield
    finally:
        _SENDS_APPROVED.reset(token)


def is_send_click(tool_name: str, args: dict[str, Any]) -> bool:
    label = str(args.get("_target_label") or args.get("text_query") or args.get("target") or "")
    return tool_name in _LABELLED_CLICK_TOOLS and bool(_SEND_CLICK_RE.search(label.lower()))


def _shown_in_full(text: str, limit: int = 3000) -> str:
    """What the user approves must be what runs: never cut text without saying so."""
    return text if len(text) <= limit else f"{text[:limit]}\n[+{len(text) - limit} more characters]"


def _app_key(args: dict[str, Any]) -> str:
    proc = str(args.get("_target_process", "") or "").strip().lower()
    if proc:
        return proc
    win = str(args.get("_target_window", "") or "").strip().lower()
    return win.rsplit(" - ", 1)[-1] if win else "unknown-app"


def risky_click_label(label: str) -> bool:
    """True when a short button/link label means send/submit/pay/delete-type intent."""
    text = " ".join(str(label or "").lower().split())
    if not text or len(text) > _RISKY_CLICK_MAX_LABEL:
        return False
    return bool(_RISKY_CLICK_RE.search(text))


def _open_target_risk(target: str) -> Optional[str]:
    """Return a reason string if open_application(target) would run a shell/script/executable."""
    raw = str(target or "").strip().strip('"').strip("'")
    if not raw:
        return None
    low = raw.lower()
    if low.startswith(("http://", "https://", "ms-settings:")):
        return None
    for scheme in _DANGEROUS_URI_SCHEMES:
        if low.startswith(scheme):
            if scheme == "file:":
                ext = ntpath.splitext(low.split("?", 1)[0])[1]
                if ext in EXECUTABLE_EXTENSIONS:
                    return f"opens an executable file ({ext})"
                return None
            return f"uses the '{scheme}' protocol handler"
    # A real path (drive, UNC, relative, or backslashes) vs. a name/command line like "cmd /c ..." or "site.com/x".
    is_path = "\\" in low or bool(re.match(r"^([a-z]:/|\.{1,2}/|/)", low))
    if not is_path:
        if " ".join(low.split()) in _SHELL_APP_NAMES:
            return "launches a command shell / system tool"
        for token in re.split(r"[\s,;&|]+", low):
            tok = token[:-4] if token.endswith(".exe") else token
            if tok in SHELL_PROGRAMS:
                return "launches a command shell / script host"
    base = ntpath.basename(low.replace("/", "\\"))
    stem, ext = ntpath.splitext(base)
    if stem in SHELL_PROGRAMS:
        return "launches a command shell / script host"
    # Bare "notepad.exe" resolves via PATH and bare "site.com" is a domain, so .exe/.com only count as paths.
    if ext in EXECUTABLE_EXTENSIONS and (is_path or ext not in (".exe", ".com")):
        return f"runs an executable/script file ({ext})"
    return None


def _write_target_risk(path: str) -> Optional[str]:
    """Return a reason string if writing this new file could execute code or alter the system."""
    low = str(path or "").strip().lower().replace("/", "\\")
    if not low:
        return None
    ext = ntpath.splitext(low)[1]
    if ext in _RISKY_WRITE_EXTENSIONS:
        return f"creates an executable/script file ({ext})"
    if any(marker in low for marker in _AUTORUN_PATH_MARKERS):
        return "writes into a startup/system/credentials location"
    return None

def _is_fresh_download(path: str, max_age_s: float = 900.0) -> bool:
    """True for a file that arrived in the user's Downloads folder in the last 15 minutes."""
    import time as _time

    try:
        p = Path(str(path or "")).expanduser()
        downloads = (Path.home() / "Downloads").resolve()
        return (
            p.is_file()
            and p.resolve().parent == downloads
            and (_time.time() - p.stat().st_mtime) <= max_age_s
        )
    except Exception:
        return False


def _move_risk(source: str, destination: str, project_root: Path) -> Optional[str]:
    """Why a move/rename needs the user's OK, or None when moving it back would fully undo it."""
    try:
        raw_src, raw_dst = Path(source).expanduser(), Path(destination).expanduser()
        if not (raw_src.is_absolute() and raw_dst.is_absolute()):
            return "uses an incomplete path"
        if raw_src.is_symlink():
            return "moves a link"
        src, dst = raw_src.resolve(), raw_dst.resolve()
        if not src.exists():
            return "names a source that was not found"
        # Moving onto an existing folder puts the source inside it.
        final = dst / src.name if dst.is_dir() and dst != src else dst
        if final.exists() and final != src:
            return "would overwrite something that already exists"
        if src.drive.lower() != final.drive.lower() or src.drive.startswith("\\\\"):
            return "moves it to or from another drive"
        home, temp = Path.home().resolve(), Path(tempfile.gettempdir()).resolve()
        if src.is_dir():
            if src.parent in (home, src) or any(src == p or src in p.parents for p in (home, temp, project_root)):
                return "moves a main folder that apps rely on"
        for path in (src, final):
            low = str(path).lower()
            if ntpath.splitext(low)[1] in EXECUTABLE_EXTENSIONS:
                return "involves a program or script file"
            if any(marker in low + "\\" for marker in _AUTORUN_PATH_MARKERS):
                return "involves a startup, system or credentials location"
            if any(part.startswith(".") for part in path.parts):
                return "involves a hidden settings file or folder"
            if temp not in path.parents and "appdata" in low.split("\\"):
                return "involves app data"
            if "\\programdata\\" in low:
                return "involves app data"
    except (OSError, ValueError, RuntimeError):
        return "could not be checked"
    return None


PROTECTED_SELF_FILES = ("safety.py", "rules.md")


class SafetyPolicy:
    """Evaluates tool calls against Sylvan's rulebook and kill switch."""

    def __init__(self, project_root: Optional[Path] = None) -> None:
        self.kill_switch_event = threading.Event()
        self.project_root = (project_root or Path(__file__).resolve().parents[2]).resolve()
        self._remembered_approvals: set[str] = set()
        # Dry run: every non-read action is simulated (authorize returns False with a DRY_RUN_PREFIX reason).
        self.dry_run: bool = False
        # Optional TakeoverMonitor: real mouse/keyboard use pauses every non-read action.
        self.takeover: Any = None

    def reset_approvals(self) -> None:
        """Forget remembered Allows. Called on every new user request and on Esc."""
        self._remembered_approvals.clear()

    def trigger_kill_switch(self) -> None:
        """Activate the global emergency kill switch."""
        self.kill_switch_event.set()

    def reset_kill_switch(self) -> None:
        """Clear the kill switch before starting a new session."""
        self.kill_switch_event.clear()

    def is_killed(self) -> bool:
        """Return True if the emergency kill switch is active."""
        return self.kill_switch_event.is_set()

    def _is_protected_self_target(self, raw_path: str) -> bool:
        if not raw_path:
            return False
        lowered = raw_path.strip().lower()
        for name in PROTECTED_SELF_FILES:
            if lowered.endswith(name):
                try:
                    resolved = Path(raw_path).resolve()
                    if self.project_root in resolved.parents or resolved.parent == self.project_root:
                        return True
                except OSError:
                    return True
        return False

    @staticmethod
    def _tier1_escalation(tool_name: str, args: dict[str, Any]) -> Optional[SafetyDecision]:
        """Promote an otherwise Tier 1 call to Tier 2 when its target makes it dangerous.

        Tier 1 tools can be chained into the same effects as Tier 2 tools (launch a shell
        and type into it, click "Send", share publicly). These checks close those paths.
        Window/process/label context is injected by WindowsActions._guard as
        `_target_process`, `_target_window` and `_target_label`.
        """

        def _toast(summary: str, detail: str) -> SafetyDecision:
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary=summary,
                detail=detail,
            )

        if tool_name == "open_application":
            target = str(args.get("target", ""))
            risk = _open_target_risk(target)
            if risk:
                return _toast("Launch Program / Script", f"Sylvan wants to open something that {risk}:\n{target}")

        if tool_name in _KEYBOARD_TOOLS and is_shell_target(
            str(args.get("_target_process", "")), str(args.get("_target_window", ""))
        ):
            shown = str(args.get("text", "") or args.get("content", "")) or "+".join(normalize_key(k) for k in args.get("keys", []))
            win = str(args.get("_target_window", "") or args.get("_target_process", "") or "terminal")
            return _toast("Type Into Terminal", f"Sylvan wants to type into '{win}':\n{_shown_in_full(shown)}")

        attached = str(args.get("_attached", "") or "")
        attached_line = f"\n\nAttached: {attached}" if attached else ""
        if args.get("_sends_to_person") and not _SENDS_APPROVED.get():
            text = str(args.get("text", "") or args.get("_target_text", "")).strip()
            win = str(args.get("_target_window", "") or "the open chat")
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary="Send Message",
                detail=f"Sylvan is about to send this in '{win}'. Check that the right chat is open:\n\n{_shown_in_full(text) or '(the text already in the box)'}{attached_line}",
                # Never remembered: WhatsApp and Instagram titles don't name the chat, so "same window, same text" can
                # still be a different person.
            )

        if tool_name in _LABELLED_CLICK_TOOLS:
            label = str(
                args.get("_target_label")
                or args.get("text_query")
                or args.get("target")
                or ""
            )
            label_ext = ntpath.splitext(label.strip().lower())[1]
            if label_ext in EXECUTABLE_EXTENSIONS and " " not in label_ext:
                return _toast("Open Program / Script File", f"Sylvan wants to click the file '{label.strip()}', which may run it.")
            if risky_click_label(label):
                win = str(args.get("_target_window", "")).strip()
                where = f" in '{win}'" if win else ""
                low = " ".join(label.lower().split())
                send_only = bool(_SEND_CLICK_RE.search(low)) and not re.search(
                    r"\b(delete|remove|uninstall|pay|buy|purchase|order|checkout|check out|transfer|withdraw|"
                    r"unsubscribe|empty|reset)\b",
                    low,
                )
                if send_only:
                    return SafetyDecision(
                        tier=ActionTier.TIER_2_TOAST_CONFIRM,
                        requires_toast=True,
                        blocked_by_guardrail=False,
                        summary="Send / Submit Click",
                        detail=f"Sylvan wants to click '{label.strip()}'{where}.\n(Allow covers sending in this app for the rest of this request.)" if not attached
                        else f"Sylvan wants to click '{label.strip()}'{where}.{attached_line}",
                        remember_key=None if attached else f"send|{_app_key(args)}",
                    )
                return _toast("Send / Submit / Delete Click", f"Sylvan wants to click '{label.strip()}'{where}.")

        if tool_name == "google_sheets_create_and_share":
            emails = [str(e) for e in (args.get("share_emails") or []) if str(e).strip()]
            if args.get("anyone_can_edit"):
                return _toast(
                    "Share Sheet Publicly",
                    f"Sylvan wants to make '{args.get('title', '')}' editable by ANYONE with the link.",
                )
            if emails:
                return _toast(
                    "Share Google Sheet",
                    f"Sylvan wants to give edit access to '{args.get('title', '')}' to:\n" + ", ".join(emails),
                )

        return None

    def classify(self, tool_name: str, args: Optional[dict[str, Any]] = None) -> SafetyDecision:
        """Classify a tool call into Tier 0, Tier 1, or Tier 2 (Allow/Block toast)."""
        args = args or {}

        if tool_name in TIER_0_TOOLS:
            return SafetyDecision(
                tier=ActionTier.TIER_0_READ,
                requires_toast=False,
                blocked_by_guardrail=False,
                summary=f"Read: {tool_name}",
                detail=str(args),
            )

        if tool_name == "press_hotkey":
            keys = [normalize_key(k) for k in args.get("keys", [])]
            key_set = frozenset(keys)
            combo_label = "+".join(keys) if keys else "unknown"
            if key_set in DESTRUCTIVE_HOTKEYS:
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=True,
                    blocked_by_guardrail=False,
                    summary=f"Press destructive hotkey: {combo_label}",
                    detail=f"Sylvan wants to press [{combo_label}].",
                    remember_key=f"send|{_app_key(args)}" if key_set in _SEND_HOTKEYS else None,
                )
            escalated = self._tier1_escalation(tool_name, args)
            if escalated is not None:
                return escalated
            return SafetyDecision(
                tier=ActionTier.TIER_1_STANDARD,
                requires_toast=False,
                blocked_by_guardrail=False,
                summary=f"Press hotkey: {combo_label}",
                detail=f"Keys: {combo_label}",
            )

        if tool_name in TIER_1_TOOLS:
            escalated = self._tier1_escalation(tool_name, args)
            if escalated is not None:
                return escalated
            return SafetyDecision(
                tier=ActionTier.TIER_1_STANDARD,
                requires_toast=False,
                blocked_by_guardrail=False,
                summary=f"Desktop action: {tool_name}",
                detail=str(args),
            )

        if tool_name == "delete_path":
            target = str(args.get("path", ""))
            if self._is_protected_self_target(target):
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=False,
                    blocked_by_guardrail=True,
                    summary="Blocked self-modification",
                    detail=f"Refusing to delete protected Sylvan file: {target}",
                )
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary="Delete File / Folder",
                detail=f"Sylvan wants to permanently delete:\n{target}",
            )

        if tool_name == "write_file":
            target = str(args.get("path", ""))
            if self._is_protected_self_target(target):
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=False,
                    blocked_by_guardrail=True,
                    summary="Blocked self-modification",
                    detail=f"Refusing to modify protected Sylvan file: {target}",
                )
            # Updating a file Sylvan wrote and nobody changed since loses nothing (the old version is kept as well).
            if Path(target).expanduser().exists() and args.get("own_unchanged_file") is not True:
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=True,
                    blocked_by_guardrail=False,
                    summary="Overwrite Existing File",
                    detail=f"Sylvan wants to overwrite:\n{target}",
                )
            write_risk = _write_target_risk(target)
            if write_risk:
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=True,
                    blocked_by_guardrail=False,
                    summary="Create Risky File",
                    detail=f"Sylvan wants to create a file that {write_risk}:\n{target}",
                )
            return SafetyDecision(
                tier=ActionTier.TIER_1_STANDARD,
                requires_toast=False,
                blocked_by_guardrail=False,
                summary="Create File",
                detail=f"Create new file: {target}",
            )

        if tool_name == "download_file":
            dest = str(args.get("destination", ""))
            url_path = str(args.get("url", "")).split("?", 1)[0]
            risk = _write_target_risk(dest) or _write_target_risk(url_path)
            if self._is_protected_self_target(dest):
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM, requires_toast=False, blocked_by_guardrail=True,
                    summary="Blocked self-modification", detail=f"Refusing to write protected Sylvan file: {dest}",
                )
            if risk or (dest and Path(dest).expanduser().is_file()):
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=True,
                    blocked_by_guardrail=False,
                    summary="Download File",
                    detail=f"Sylvan wants to download a file that {risk or 'would overwrite an existing file'}:\n{args.get('url', '')}\n-> {dest}",
                )
            return SafetyDecision(
                tier=ActionTier.TIER_1_STANDARD, requires_toast=False, blocked_by_guardrail=False,
                summary="Download File", detail=f"Download {args.get('url', '')} -> {dest}",
            )

        if tool_name == "move_or_rename_path":
            src = str(args.get("source", ""))
            dst = str(args.get("destination", ""))
            if self._is_protected_self_target(src) or self._is_protected_self_target(dst):
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=False,
                    blocked_by_guardrail=True,
                    summary="Blocked self-modification",
                    detail="Refusing to move protected Sylvan files.",
                )
            if _is_fresh_download(src) and dst and not Path(dst).expanduser().exists() and not _write_target_risk(dst):
                # A file that just landed in Downloads, filed away under a new name: nothing is lost or overwritten.
                return SafetyDecision(
                    tier=ActionTier.TIER_1_STANDARD, requires_toast=False, blocked_by_guardrail=False,
                    summary="File Download", detail=f"From: {src}\nTo: {dst}",
                )
            risk = _move_risk(src, dst, self.project_root)
            if risk is None:
                return SafetyDecision(
                    tier=ActionTier.TIER_1_STANDARD, requires_toast=False, blocked_by_guardrail=False,
                    summary="Move / Rename File or Folder", detail=f"From: {src}\nTo: {dst}",
                )
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary="Move / Rename File or Folder",
                detail=f"This {risk}.\nFrom: {src}\nTo: {dst}",
            )

        if tool_name == "close_application":
            target = str(args.get("target", ""))
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary="Close Application",
                detail=f"Sylvan wants to close:\n{target}",
            )

        if tool_name == "start_chat_responder":
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary="Auto-Reply in Chat",
                detail=(
                    f"Sylvan will keep replying to {args.get('contact', '?')} in {args.get('app', 'the chat')} "
                    f"(checks every {float(args.get('interval_seconds', 10)):.0f}s, max {args.get('max_replies', 20)} replies, "
                    f"{float(args.get('max_minutes', 30)):.0f} min). Say 'stop' to end it."
                ),
            )

        if tool_name == "google_gmail_send":
            to = str(args.get("to", ""))
            subject = str(args.get("subject", ""))
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary="Send Email via Gmail",
                detail=f"To: {to}\nSubject: {subject}",
            )

        if tool_name == "run_powershell":
            cmd = str(args.get("command", ""))
            if any(p in cmd.lower() for p in ("safety.py", "rules.md")) and any(
                op in cmd.lower() for op in ("remove-item", "rm ", "del ", "set-content", "out-file")
            ):
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=False,
                    blocked_by_guardrail=True,
                    summary="Blocked self-modification",
                    detail="Refusing PowerShell command targeting protected Sylvan files.",
                )
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary="Run PowerShell Command",
                detail=cmd,
            )

        # Unknown tools default to Tier 2 toast confirmation for safety
        return SafetyDecision(
            tier=ActionTier.TIER_2_TOAST_CONFIRM,
            requires_toast=True,
            blocked_by_guardrail=False,
            summary=f"Confirm Action: {tool_name}",
            detail=str(args),
        )

    async def authorize(
        self,
        tool_name: str,
        args: Optional[dict[str, Any]] = None,
        toast_callback: Optional[ToastCallback] = None,
    ) -> tuple[bool, str]:
        """Authorize a tool call, prompting the user via toast if Tier 2."""
        if self.is_killed():
            return False, "Blocked: Emergency kill switch is active."

        decision = self.classify(tool_name, args)
        if decision.blocked_by_guardrail:
            return False, decision.detail

        if self.dry_run and decision.tier != ActionTier.TIER_0_READ and tool_name not in DRY_RUN_PASSTHROUGH:
            return False, f"{DRY_RUN_PREFIX} would {decision.summary}"

        if (
            self.takeover is not None
            and decision.tier != ActionTier.TIER_0_READ
            and tool_name not in DRY_RUN_PASSTHROUGH
        ):
            go_on, why = await self.takeover.wait_until_idle(self.is_killed)
            if not go_on:
                return False, why

        if not decision.requires_toast:
            return True, "Allowed"

        if decision.remember_key and decision.remember_key in self._remembered_approvals:
            return True, "Allowed (already approved for this request)"

        if toast_callback is None:
            return False, "Blocked: No confirmation UI available for Tier 2 action."

        result = toast_callback(decision.summary, decision.detail)
        if inspect.isawaitable(result):
            allowed = await result
        else:
            allowed = bool(result)

        if self.is_killed():
            return False, "Blocked: Emergency kill switch triggered during confirmation."

        if not allowed:
            return False, f"Blocked by user via toast notification ({decision.summary})."

        if decision.remember_key:
            self._remembered_approvals.add(decision.remember_key)
        return True, "Allowed by user"
