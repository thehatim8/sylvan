"""Sylvan without the HUD: shared setup for the CLI runner, the MCP server and benchmarks.

Confirmation for Tier 2 actions uses a native Windows message box (topmost, default-deny after
the toast timeout), so the Allow/Block rule from RULES.md holds with no Qt window.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from sylvan.config import SylvanConfig, load_config
from sylvan.safety import SafetyPolicy

_LOG = logging.getLogger("sylvan.headless")

_MB_YESNO = 0x04
_MB_ICONWARNING = 0x30
_MB_TOPMOST = 0x40000
_MB_SETFOREGROUND = 0x10000
_IDYES = 6


def message_box_confirm(summary: str, detail: str, timeout_s: int = 30) -> bool:
    """Blocking Allow/Block prompt. Timeout or any failure means Block."""
    if sys.platform != "win32" or os.getenv("PYTEST_CURRENT_TEST"):
        return False
    import ctypes

    if len(detail) > 2000:
        detail = f"{detail[:2000]}\n[+{len(detail) - 2000} more characters]"
    text = f"{summary}\n\n{detail}\n\nAllow Sylvan to do this? (Blocks automatically in {timeout_s}s)"
    flags = _MB_YESNO | _MB_ICONWARNING | _MB_TOPMOST | _MB_SETFOREGROUND
    try:
        fn = ctypes.windll.user32.MessageBoxTimeoutW  # undocumented but stable since XP
        fn.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
        result = fn(None, text, "Sylvan: confirm action", flags, 0, int(timeout_s * 1000))
    except Exception:
        return False
    return result == _IDYES


def async_confirm(timeout_s: int) -> Callable[[str, str], Any]:
    async def _confirm(summary: str, detail: str) -> bool:
        return await asyncio.to_thread(message_box_confirm, summary, detail, timeout_s)

    return _confirm


def start_kill_switch(safety: SafetyPolicy, on_kill: Optional[Callable[[], None]] = None) -> Any:
    """Ctrl+Alt+X stops everything, as in the HUD app. Returns the listener (or None)."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    try:
        from pynput import keyboard

        def _kill() -> None:
            safety.trigger_kill_switch()
            print("\n[Sylvan] Kill switch (Ctrl+Alt+X): stopping.", file=sys.stderr)
            if on_kill:
                on_kill()

        listener = keyboard.GlobalHotKeys({"<ctrl>+<alt>+x": _kill})
        listener.daemon = True
        listener.start()
        return listener
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("kill switch unavailable: %s", exc)
        return None


@dataclass
class HeadlessSylvan:
    config: SylvanConfig
    safety: SafetyPolicy
    actions: Any
    on_transcript: Callable[[str, str], None]

    def orchestrator(self) -> Any:
        from sylvan.agent.executor import TaskOrchestrator

        client = self.config.build_genai_client()
        self.actions.genai_client = client
        return TaskOrchestrator(
            config=self.config,
            safety=self.safety,
            actions=self.actions,
            genai_client_getter=lambda: client,
            on_status=lambda _s: None,
            on_transcript=self.on_transcript,
        )

    async def run_task(self, goal: str, context: str = "") -> dict[str, Any]:
        if not self.config.has_auth():
            return {"status": "error", "summary": self.config.auth_hint()}
        self.safety.reset_approvals()
        ctx = f"USER'S EXACT WORDS: {goal}\n{context}".strip()
        result = await self.orchestrator().run(goal, context=ctx)
        if self.safety.dry_run and isinstance(result, dict):
            # Models tend to narrate simulated steps as done; say plainly that nothing ran.
            result = {**result, "dry_run": True,
                      "summary": "DRY RUN (nothing was changed). Planned: " + str(result.get("summary", ""))}
        return result


def build_headless(
    *,
    model: str = "",
    dry_run: bool = False,
    confirm: Optional[Callable[[str, str], Any]] = None,
    on_transcript: Optional[Callable[[str, str], None]] = None,
    takeover: bool = True,
) -> HeadlessSylvan:
    from sylvan.windows.actions import WindowsActions

    config = load_config()
    if model:
        config = replace(config, model_id=model, agent_model_id=model, reasoning_model_id=model,
                         agent_escalation_model_id=model, grounding_model_id=model)
    config = replace(config, dry_run=dry_run or config.dry_run)
    safety = SafetyPolicy()
    safety.dry_run = config.dry_run
    from sylvan.windows import background
    from sylvan.windows.takeover import TakeoverMonitor

    background.STATE.enabled = config.background_mode
    if config.takeover and takeover:
        monitor = TakeoverMonitor(idle_s=config.takeover_idle_s, max_wait_s=config.takeover_max_wait_s)
        monitor.on_change = lambda paused: print(
            "[Sylvan] Paused: you have control." if paused else "[Sylvan] Resumed.", file=sys.stderr)
        if monitor.start():
            safety.takeover = monitor
    actions = WindowsActions(
        safety=safety,
        config=config,
        toast_callback=confirm if confirm is not None else async_confirm(config.toast_timeout_seconds),
    )
    return HeadlessSylvan(config=config, safety=safety, actions=actions,
                          on_transcript=on_transcript or (lambda _r, _t: None))
