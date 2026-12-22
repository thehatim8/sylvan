"""Background repeating/automated task manager for Sylvan."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from sylvan.safety import SafetyPolicy

ALLOWED_AUTOMATION_TOOLS = frozenset({
    "scroll",
    "browser_scroll",
    "click_at",
    "click_normalized",
    "click_visual",
    "click_text",
    "click_element",
    "press_hotkey",
    "media_control",
    "type_text",
    "type_into_text",
    "browser_navigate",
    "browser_switch_tab",
    "hover_text",
    "hover_element",
})


@dataclass
class AutomatedTask:
    """Represents a single repeating background automation."""

    task_id: str
    name: str
    tool_name: str
    tool_args: dict[str, Any]
    interval_seconds: float
    max_runs: int = 0
    runs_completed: int = 0
    running: bool = True
    async_task: Optional[asyncio.Task[None]] = field(default=None, repr=False)


class AutomationManager:
    """Runs safe, cancellable repeating Tier 1 actions on an interval."""

    def __init__(
        self,
        actions: Any,
        safety: SafetyPolicy,
        on_event: Optional[Callable[[str, str], None]] = None,
        min_interval: float = 0.5,
        max_tasks: int = 5,
    ) -> None:
        self.actions = actions
        self.safety = safety
        self.on_event = on_event
        self.min_interval = float(min_interval)
        self.max_tasks = int(max_tasks)
        self._tasks: dict[str, AutomatedTask] = {}

    def _emit(self, role: str, text: str) -> None:
        if self.on_event:
            try:
                self.on_event(role, text)
            except Exception:
                pass

    async def _loop_task(self, task: AutomatedTask, run_immediately: bool) -> None:
        try:
            if not run_immediately:
                await asyncio.sleep(task.interval_seconds)

            consecutive_errors = 0
            while task.running and not self.safety.is_killed():
                handler = getattr(self.actions, task.tool_name, None)
                if handler is None:
                    break

                try:
                    res = await handler(**task.tool_args)
                    consecutive_errors = 0
                    if isinstance(res, dict) and res.get("status") == "blocked":
                        self._emit("System", f"Automation '{task.name}' stopped (blocked).")
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    consecutive_errors += 1
                    self._emit("Error", f"Automation '{task.name}' step error: {exc}")
                    if consecutive_errors >= 3:
                        self._emit("System", f"Automation '{task.name}' auto-stopped after 3 consecutive errors.")
                        break

                task.runs_completed += 1
                if task.max_runs > 0 and task.runs_completed >= task.max_runs:
                    self._emit("System", f"Automation '{task.name}' finished ({task.runs_completed} runs).")
                    break

                await asyncio.sleep(task.interval_seconds)
        except asyncio.CancelledError:
            pass
        finally:
            task.running = False
            self._tasks.pop(task.task_id, None)

    def start_task(
        self,
        name: str,
        tool_name: str,
        tool_args: Optional[dict[str, Any]] = None,
        interval_seconds: float = 5.0,
        max_runs: int = 0,
        run_immediately: bool = True,
    ) -> dict[str, Any]:
        """Start a repeating background automation for an allowed Tier 1 tool."""
        tname = tool_name.strip()
        if tname not in ALLOWED_AUTOMATION_TOOLS:
            return {
                "status": "error",
                "detail": (
                    f"Tool '{tname}' is not allowed in automated tasks. "
                    f"Allowed tools: {', '.join(sorted(ALLOWED_AUTOMATION_TOOLS))}."
                ),
            }
        handler = getattr(self.actions, tname, None)
        if handler is None:
            return {"status": "error", "detail": f"Unknown action tool '{tname}'."}
        clean_args = dict(tool_args or {})
        sends_text = tname in ("type_text", "type_into_text") and bool(clean_args.get("press_enter"))
        sends_key = tname == "press_hotkey" and {str(k).lower() for k in clean_args.get("keys", [])} & {"enter", "return"}
        if sends_text or sends_key:
            # A timer that keeps typing + Enter spams the same message and types into whatever window is focused.
            return {
                "status": "error",
                "detail": (
                    "Repeating a fixed message is not allowed (it spams the person and types into whatever window is "
                    "in front). To keep a conversation going, use start_chat_responder(app, contact, ...), which reads "
                    "the chat and replies only to new messages."
                ),
            }
        try:
            sig = inspect.signature(handler)
        except (TypeError, ValueError):
            sig = None  # builtins/mocks without an introspectable signature
        try:
            if sig is not None:
                sig.bind(**clean_args)
        except TypeError as exc:
            valid_params = list(sig.parameters.keys()) if sig is not None else []
            return {
                "status": "error",
                "detail": f"Invalid arguments for '{tname}': {exc}. Valid parameters: {valid_params}.",
            }
        if len(self._tasks) >= self.max_tasks:
            return {
                "status": "error",
                "detail": f"Maximum of {self.max_tasks} active automated tasks reached. Stop one first.",
            }

        interval = max(self.min_interval, min(3600.0, float(interval_seconds)))
        runs = max(0, int(max_runs))
        task_id = uuid.uuid4().hex[:6]
        label = (name or tname).strip() or tname

        task = AutomatedTask(
            task_id=task_id,
            name=label,
            tool_name=tname,
            tool_args=clean_args,
            interval_seconds=interval,
            max_runs=runs,
        )
        self._tasks[task_id] = task
        task.async_task = asyncio.create_task(self._loop_task(task, run_immediately=run_immediately))

        self._emit("System", f"Started automation '{label}' every {interval:.1f}s (id: {task_id}).")
        return {
            "status": "ok",
            "task_id": task_id,
            "name": label,
            "interval_seconds": interval,
            "max_runs": runs,
            "detail": f"Started automated task '{label}' (id={task_id}) running '{tname}' every {interval:.1f}s.",
        }

    def start_runner(
        self,
        name: str,
        kind: str,
        runner: Callable[["AutomatedTask", Callable[[], bool]], Any],
        interval_seconds: float,
        detail: str = "",
    ) -> dict[str, Any]:
        """Run a custom background loop (e.g. a chat responder) that stop_automated_task / list / stop_all manage."""
        if len(self._tasks) >= self.max_tasks:
            return {"status": "error", "detail": f"Maximum of {self.max_tasks} active automated tasks reached. Stop one first."}
        task_id = uuid.uuid4().hex[:6]
        task = AutomatedTask(
            task_id=task_id,
            name=(name or kind).strip() or kind,
            tool_name=kind,
            tool_args={},
            interval_seconds=float(interval_seconds),
        )
        self._tasks[task_id] = task

        async def _wrapped() -> None:
            try:
                await runner(task, lambda: (not task.running) or self.safety.is_killed())
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                self._emit("Error", f"Automation '{task.name}' failed: {exc}")
            finally:
                task.running = False
                self._tasks.pop(task.task_id, None)

        task.async_task = asyncio.create_task(_wrapped())
        return {"status": "ok", "task_id": task_id, "name": task.name, "detail": detail or f"Started '{task.name}' (id={task_id})."}

    def list_tasks(self) -> list[dict[str, Any]]:
        """Return metadata for all currently running automated tasks."""
        return [
            {
                "task_id": t.task_id,
                "name": t.name,
                "tool_name": t.tool_name,
                "tool_args": dict(t.tool_args),
                "interval_seconds": t.interval_seconds,
                "runs_completed": t.runs_completed,
                "max_runs": t.max_runs,
            }
            for t in self._tasks.values()
        ]

    def stop_task(self, target: str = "all") -> dict[str, Any]:
        """Stop all automated tasks or those matching task_id / keyword."""
        needle = (target or "all").strip().lower()
        if not self._tasks:
            return {"status": "ok", "stopped": 0, "detail": "No active automated tasks running."}

        if not needle or needle == "all":
            count = self.stop_all()
            return {"status": "ok", "stopped": count, "detail": f"Stopped all {count} automated task(s)."}

        matched = [
            t for t in list(self._tasks.values())
            if needle == t.task_id.lower()
            or needle in t.name.lower()
            or needle in t.tool_name.lower()
        ]
        if not matched:
            return {"status": "error", "detail": f"No active automated task matching '{target}'."}

        for t in matched:
            t.running = False
            self._tasks.pop(t.task_id, None)
            if t.async_task is not None and not t.async_task.done():
                t.async_task.cancel()

        names = ", ".join(t.name for t in matched)
        self._emit("System", f"Stopped automation: {names}.")
        return {"status": "ok", "stopped": len(matched), "detail": f"Stopped automated task(s): {names}."}

    def stop_all(self) -> int:
        """Cancel all running automated tasks immediately."""
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for t in tasks:
            t.running = False
            if t.async_task is not None and not t.async_task.done():
                t.async_task.cancel()
        if tasks:
            self._emit("System", f"Stopped {len(tasks)} automated task(s).")
        return len(tasks)
