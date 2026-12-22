"""User takeover: touching the mouse or keyboard pauses Sylvan; it resumes once you stop.

Low-level hooks see every input event with an "injected" flag. Sylvan's own clicks and keys are
injected (SendInput), so only physical input counts as the user taking over. Keys typed into
Sylvan's own windows (the HUD chat box) and tiny mouse jitter are ignored.

The safety gate (SafetyPolicy.authorize) calls :meth:`TakeoverMonitor.wait_until_idle` before
every non-read action, so a takeover pauses the next step whichever path issued it: the voice
model, the TaskOrchestrator, an instant command or an MCP client.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import sys
import threading
import time
from typing import Any, Callable, Optional

_LOG = logging.getLogger("sylvan.takeover")


def _foreground_is_self() -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    pid = ctypes.c_ulong(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value == os.getpid()


class TakeoverMonitor:
    def __init__(self, idle_s: float = 1.2, max_wait_s: float = 120.0, jitter_px: float = 8.0) -> None:
        self.idle_s = idle_s
        self.max_wait_s = max_wait_s
        self.jitter_px = jitter_px
        self.enabled = True
        self.last_user_input = 0.0
        self._last_pos: Optional[tuple[int, int]] = None
        self._moved = 0.0
        self._listeners: list[Any] = []
        self._lock = threading.Lock()
        # (paused: bool) -> None; called on the event loop when a pause starts / ends.
        self.on_change: Optional[Callable[[bool], None]] = None
        # Keys that never count as you taking control (set to the push-to-talk matcher).
        self.ignore_key: Optional[Callable[[Any], bool]] = None

    # ------------------------------------------------------------ input hooks

    def note_user_input(self) -> None:
        self.last_user_input = time.monotonic()

    def _on_move(self, x: int, y: int, injected: bool = False) -> None:
        if injected:
            self._last_pos = (x, y)
            return
        with self._lock:
            if self._last_pos is not None:
                self._moved += math.hypot(x - self._last_pos[0], y - self._last_pos[1])
            self._last_pos = (x, y)
            if self._moved >= self.jitter_px:
                self._moved = 0.0
                self.note_user_input()

    def _on_click(self, _x: int, _y: int, _button: Any, pressed: bool, injected: bool = False) -> None:
        if pressed and not injected and not _foreground_is_self():
            self.note_user_input()

    def _on_scroll(self, _x: int, _y: int, _dx: int, _dy: int, injected: bool = False) -> None:
        if not injected:
            self.note_user_input()

    def _on_key(self, _key: Any, injected: bool = False) -> None:
        ignore = self.ignore_key
        if ignore is not None and ignore(_key):
            return  # the push-to-talk key means "I'm talking", not "I'm taking the mouse"
        if not injected and not _foreground_is_self():
            self.note_user_input()

    def start(self) -> bool:
        if self._listeners or os.getenv("PYTEST_CURRENT_TEST"):
            return bool(self._listeners)
        try:
            from pynput import keyboard, mouse

            m = mouse.Listener(on_move=self._on_move, on_click=self._on_click, on_scroll=self._on_scroll)
            k = keyboard.Listener(on_press=self._on_key)
            m.daemon = k.daemon = True
            m.start()
            k.start()
            self._listeners = [m, k]
            return True
        except Exception as exc:  # noqa: BLE001 - takeover is a convenience, never fatal
            _LOG.warning("takeover monitor unavailable: %s", exc)
            return False

    def stop(self) -> None:
        for listener in self._listeners:
            try:
                listener.stop()
            except Exception:
                pass
        self._listeners = []

    # ------------------------------------------------------------ gate

    def user_active(self) -> bool:
        return self.enabled and (time.monotonic() - self.last_user_input) < self.idle_s

    async def wait_until_idle(self, is_killed: Callable[[], bool]) -> tuple[bool, str]:
        """Wait while the user is using the mouse/keyboard. (True, "") to proceed, else (False, reason)."""
        if not self.user_active():
            return True, ""
        started = time.monotonic()
        self._notify(True)
        try:
            while self.user_active():
                if is_killed():
                    return False, "Blocked: Emergency kill switch is active."
                if time.monotonic() - started >= self.max_wait_s:
                    return False, ("TAKEOVER: the user has been using the mouse/keyboard, so Sylvan paused. "
                                   "Stop and ask the user whether to continue.")
                await asyncio.sleep(0.1)
        finally:
            self._notify(False)
            _LOG.info("TAKEOVER_WAIT: paused %.1fs while the user used the mouse/keyboard", time.monotonic() - started)
        return True, ""

    def _notify(self, paused: bool) -> None:
        if self.on_change is not None:
            try:
                self.on_change(paused)
            except Exception:
                pass
