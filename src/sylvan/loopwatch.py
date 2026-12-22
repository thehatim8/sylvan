"""Event-loop stall watchdog.

When something blocks Sylvan's asyncio loop, every websocket ping stalls too and Gemini Live drops the
session ("keepalive ping timeout", 1011). This watchdog runs in its own thread, notices when the loop
has not ticked for BLOCK_S seconds, and logs the loop thread's current stack once per stall, so the log
names the exact code that blocked it.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
import traceback

BLOCK_S = 3.0
_TICK_S = 0.5

_started = False
_last_tick = 0.0
_loop_thread_id = 0


async def _heartbeat() -> None:
    global _last_tick
    while True:
        _last_tick = time.monotonic()
        await asyncio.sleep(_TICK_S)


def _watch(logger: logging.Logger) -> None:
    reported = False
    while True:
        time.sleep(_TICK_S)
        stalled = time.monotonic() - _last_tick
        if stalled < BLOCK_S:
            if reported:
                logger.warning("LOOP_BLOCKED_END: the loop was blocked for about %.1fs", stalled + _TICK_S)
            reported = False
            continue
        if reported:
            continue
        reported = True
        frame = sys._current_frames().get(_loop_thread_id)
        stack = "".join(traceback.format_stack(frame, limit=12)) if frame is not None else "(no frame)"
        logger.warning("LOOP_BLOCKED: event loop has not run for %.1fs; it is executing:\n%s", stalled, stack)


def start_loop_watchdog(logger: logging.Logger | None = None) -> bool:
    """Start the heartbeat on the running loop and the watcher thread (once per process)."""
    global _started, _last_tick, _loop_thread_id
    if _started:
        return False
    loop = asyncio.get_running_loop()
    _started = True
    _last_tick = time.monotonic()
    _loop_thread_id = threading.get_ident()
    loop.create_task(_heartbeat())
    threading.Thread(target=_watch, args=(logger or logging.getLogger("sylvan.live"),),
                     name="sylvan-loop-watchdog", daemon=True).start()
    return True
