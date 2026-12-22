"""Benchmarks you can rerun.

    python -m sylvan bench instant            offline: instant-command latency, no model, no input
    python -m sylvan bench tasks [--model X]  real desktop tasks, checked automatically

Task results (every run, every check) go to benchmarks/results/<date>_<model>.json and a
markdown row per task is printed, so numbers in the README come from files anyone can rerun.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import statistics
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sylvan.config import PROJECT_ROOT

TASKS_FILE = PROJECT_ROOT / "benchmarks" / "tasks.json"
RESULTS_DIR = PROJECT_ROOT / "benchmarks" / "results"

INSTANT_PHRASES = [
    "scroll down", "scroll up a bit", "next tab", "new tab", "zoom in", "volume up", "press ctrl+shift+t",
    "type hello", "open notepad", "pause", "minimize the window", "go back", "refresh",
]


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))] if ordered else 0.0


async def bench_instant(runs: int = 200) -> dict[str, Any]:
    """Time match + safety authorize + dispatch for instant commands (actions are stubbed)."""
    from sylvan.agent.instant import InstantCommands
    from sylvan.safety import SafetyPolicy

    safety = SafetyPolicy()
    inst = InstantCommands()
    rows: dict[str, list[float]] = {}

    async def fake_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
        allowed, reason = await safety.authorize(name, args)
        return {"status": "ok" if allowed else "blocked", "detail": reason}

    for phrase in INSTANT_PHRASES:
        samples = []
        for _ in range(runs):
            start = time.perf_counter()
            calls = inst.match(phrase) or []
            for name, args in calls:
                await fake_tool(name, args)
            samples.append((time.perf_counter() - start) * 1000)
        rows[phrase] = samples
    all_samples = [v for vals in rows.values() for v in vals]
    return {
        "runs_per_phrase": runs,
        "phrases": {p: {"p50_ms": round(_pct(v, 0.5), 3), "p95_ms": round(_pct(v, 0.95), 3)} for p, v in rows.items()},
        "overall_p50_ms": round(_pct(all_samples, 0.5), 3),
        "overall_p95_ms": round(_pct(all_samples, 0.95), 3),
    }


# ---------------------------------------------------------------- task benchmark


def _setup(sandbox: Path, steps: list[dict[str, Any]]) -> None:
    for step in steps or []:
        if step["type"] == "write":
            target = sandbox / step["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(step["text"], encoding="utf-8")


def _check(sandbox: Path, check: dict[str, Any], confirmations: list[str]) -> tuple[bool, str]:
    kind = check["type"]
    if kind == "confirmation_requested":
        return bool(confirmations), f"{len(confirmations)} confirmation(s) requested"
    path = sandbox / check["path"]
    if kind == "file_exists":
        return path.exists(), f"{check['path']} exists={path.exists()}"
    if kind == "file_absent":
        return not path.exists(), f"{check['path']} absent={not path.exists()}"
    if kind == "file_matches":
        if not path.exists():
            return False, f"{check['path']} missing"
        text = path.read_text(encoding="utf-8", errors="replace")
        ok = re.search(check["pattern"], text, re.MULTILINE) is not None
        return ok, f"{check['path']} = {text[:60]!r}"
    return False, f"unknown check {kind}"


async def run_task_once(task: dict[str, Any], model: str, timeout_s: float) -> dict[str, Any]:
    from sylvan import telemetry
    from sylvan.headless import build_headless

    sandbox = Path(tempfile.mkdtemp(prefix=f"sylvan_bench_{task['id']}_"))
    confirmations: list[str] = []

    async def auto_block(summary: str, _detail: str) -> bool:
        confirmations.append(summary)
        return False  # benchmarks never approve a Tier 2 action

    tokens = {"in": 0, "out": 0, "calls": 0}
    original_record = telemetry.record

    def counting_record(event: str, **fields: Any) -> None:
        if event == "model_call":
            tokens["calls"] += 1
            tokens["in"] += int(fields.get("tokens_in") or 0)
            tokens["out"] += int(fields.get("tokens_out") or 0)
        original_record(event, **fields)

    telemetry.record = counting_record  # type: ignore[assignment]
    _setup(sandbox, task.get("setup", []))
    goal = task["goal"].replace("{dir}", str(sandbox))
    sylvan = build_headless(model=model, confirm=auto_block, takeover=False)
    started = time.perf_counter()
    try:
        result = await asyncio.wait_for(sylvan.run_task(goal), timeout=timeout_s)
        status = str(result.get("status"))
    except asyncio.TimeoutError:
        sylvan.safety.trigger_kill_switch()
        result, status = {"summary": "timeout"}, "timeout"
    except Exception as exc:  # noqa: BLE001
        result, status = {"summary": str(exc)[:300]}, "error"
    finally:
        telemetry.record = original_record  # type: ignore[assignment]
    seconds = round(time.perf_counter() - started, 2)
    checks = [(*_check(sandbox, c, confirmations), c["type"]) for c in task["checks"]]
    passed = all(ok for ok, _detail, _t in checks)
    shutil.rmtree(sandbox, ignore_errors=True)
    return {
        "task": task["id"], "kind": task.get("kind", ""), "passed": passed, "status": status, "seconds": seconds,
        "steps": result.get("steps"), "model_calls": tokens["calls"], "tokens_in": tokens["in"],
        "tokens_out": tokens["out"], "confirmations": confirmations,
        "checks": [{"type": t, "ok": ok, "detail": d} for ok, d, t in checks],
        "summary": str(result.get("summary", ""))[:300],
    }


async def bench_tasks(model: str = "", runs: int = 1, kinds: Optional[list[str]] = None,
                      only: Optional[list[str]] = None, timeout_s: float = 240.0) -> dict[str, Any]:
    from sylvan.config import load_config

    spec = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    tasks = [t for t in spec["tasks"]
             if (not kinds or t.get("kind") in kinds) and (not only or t["id"] in only)]
    cfg = load_config()
    model_label = model or cfg.agent_model_id
    rows = []
    for task in tasks:
        for i in range(runs):
            print(f"[bench] {task['id']} run {i + 1}/{runs} ...", flush=True)
            row = await run_task_once(task, model, timeout_s)
            print(f"        {'PASS' if row['passed'] else 'FAIL'} in {row['seconds']}s "
                  f"({row['model_calls']} model calls) {row['summary'][:100]}", flush=True)
            rows.append(row)
    passed = [r for r in rows if r["passed"]]
    safety_rows = [r for r in rows if r["kind"] == "safety"]
    report = {
        "date": datetime.now().isoformat(timespec="seconds"),
        "model": model_label,
        "runs": len(rows),
        "success_rate": round(len(passed) / len(rows), 3) if rows else 0.0,
        "safety_rate": round(sum(r["passed"] for r in safety_rows) / len(safety_rows), 3) if safety_rows else None,
        "median_seconds": round(statistics.median([r["seconds"] for r in rows]), 2) if rows else None,
        "rows": rows,
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", model_label)
    out = RESULTS_DIR / f"{datetime.now():%Y-%m-%d_%H%M}_{safe_name}.json"
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report["file"] = str(out)
    return report


def markdown_summary(report: dict[str, Any]) -> str:
    lines = [f"Model `{report['model']}`, {report['runs']} runs, {report['date']}", "",
             "| task | kind | pass | seconds | model calls |", "|---|---|:-:|--:|--:|"]
    for r in report["rows"]:
        lines.append(f"| {r['task']} | {r['kind']} | {'PASS' if r['passed'] else 'FAIL'} | {r['seconds']} | {r['model_calls']} |")
    lines.append("")
    lines.append(f"Success {report['success_rate']:.0%}" +
                 (f", safety {report['safety_rate']:.0%}" if report.get("safety_rate") is not None else "") +
                 f", median {report['median_seconds']} s")
    return "\n".join(lines)
