"""Safety policy engine and Tier 0-2 gate for Sylvan."""

from __future__ import annotations

import inspect
import threading
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional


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


ToastCallback = Callable[[str, str], Awaitable[bool] | bool]

TIER_0_TOOLS = frozenset({
    "get_screen_and_ui",
    "read_screen_text",
    "think_through",
    "get_user_profile",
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
})

TIER_1_TOOLS = frozenset({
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
    "scroll",
    "open_application",
    "focus_window",
    "window_action",
    "write_clipboard",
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
})

TIER_2_TOOLS = frozenset({
    "delete_path",
    "close_application",
    "run_powershell",
    "write_file",
    "move_or_rename_path",
})

DESTRUCTIVE_HOTKEYS = frozenset({
    frozenset({"alt", "f4"}),
    frozenset({"shift", "delete"}),
    frozenset({"ctrl", "w"}),
    frozenset({"win", "l"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"ctrl", "alt", "del"}),
})

PROTECTED_SELF_FILES = ("safety.py", "rules.md")


class SafetyPolicy:
    """Evaluates tool calls against Sylvan's rulebook and kill switch."""

    def __init__(self, project_root: Optional[Path] = None) -> None:
        self.kill_switch_event = threading.Event()
        self.project_root = (project_root or Path(__file__).resolve().parents[2]).resolve()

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
            keys = [str(k).strip().lower() for k in args.get("keys", [])]
            key_set = frozenset(keys)
            combo_label = "+".join(keys) if keys else "unknown"
            if key_set in DESTRUCTIVE_HOTKEYS:
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=True,
                    blocked_by_guardrail=False,
                    summary=f"Press destructive hotkey: {combo_label}",
                    detail=f"Sylvan wants to press [{combo_label}].",
                )
            return SafetyDecision(
                tier=ActionTier.TIER_1_STANDARD,
                requires_toast=False,
                blocked_by_guardrail=False,
                summary=f"Press hotkey: {combo_label}",
                detail=f"Keys: {combo_label}",
            )

        if tool_name in TIER_1_TOOLS:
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
            if Path(target).expanduser().exists():
                return SafetyDecision(
                    tier=ActionTier.TIER_2_TOAST_CONFIRM,
                    requires_toast=True,
                    blocked_by_guardrail=False,
                    summary="Overwrite Existing File",
                    detail=f"Sylvan wants to overwrite:\n{target}",
                )
            return SafetyDecision(
                tier=ActionTier.TIER_1_STANDARD,
                requires_toast=False,
                blocked_by_guardrail=False,
                summary="Create File",
                detail=f"Create new file: {target}",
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
            return SafetyDecision(
                tier=ActionTier.TIER_2_TOAST_CONFIRM,
                requires_toast=True,
                blocked_by_guardrail=False,
                summary="Move / Rename File or Folder",
                detail=f"From: {src}\nTo: {dst}",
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

        if not decision.requires_toast:
            return True, "Allowed"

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

        return True, "Allowed by user"
