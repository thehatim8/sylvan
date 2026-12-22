"""Local timing log: every model call and tool dispatch as one JSON line.

Written to ``logs/timings.jsonl`` next to Sylvan (nothing leaves the machine).
``python -m sylvan timings`` summarizes it. Set SYLVAN_TIMINGS=false to turn it off.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

_LOCK = threading.Lock()
_MAX_BYTES = 5 * 1024 * 1024


def _enabled() -> bool:
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("SYLVAN_TIMINGS_PATH"):
        return False
    return os.getenv("SYLVAN_TIMINGS", "true").strip().lower() != "false"


def log_path() -> Path:
    custom = os.getenv("SYLVAN_TIMINGS_PATH", "").strip()
    if custom:
        return Path(custom)
    from sylvan.config import PROJECT_ROOT

    return PROJECT_ROOT / "logs" / "timings.jsonl"


def record(event: str, **fields: Any) -> None:
    """Append one event; never raises."""
    if not _enabled():
        return
    row = {"t": round(time.time(), 3), "event": event, **fields}
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            if path.exists() and path.stat().st_size > _MAX_BYTES:
                path.replace(path.with_suffix(".old.jsonl"))
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


class Timer:
    """``with Timer("tool", name=...) as t:`` records elapsed ms (and t.fields extras) on exit."""

    def __init__(self, event: str, **fields: Any) -> None:
        self.event = event
        self.fields = dict(fields)
        self._start = 0.0

    def __enter__(self) -> "Timer":
        self._start = time.perf_counter()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.fields["ms"] = round((time.perf_counter() - self._start) * 1000, 1)
        if exc and exc[0] is not None:
            self.fields.setdefault("error", str(exc[1])[:200])
        record(self.event, **self.fields)


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[idx]


def summarize(path: Optional[Path] = None, last: int = 2000) -> str:
    """Return a plain-text p50/p95 table per event kind and name."""
    path = path or log_path()
    if not path.exists():
        return f"No timings yet ({path})."
    rows = path.read_text(encoding="utf-8", errors="replace").splitlines()[-last:]
    groups: dict[str, list[float]] = defaultdict(list)
    for line in rows:
        try:
            row = json.loads(line)
        except Exception:
            continue
        if "ms" not in row:
            continue
        label = row.get("event", "?")
        sub = row.get("name") or row.get("model") or row.get("kind")
        if sub:
            label += f":{sub}"
        groups[label].append(float(row["ms"]))
    if not groups:
        return "No timed events yet."
    lines = [f"{'event':44} {'n':>5} {'p50 ms':>9} {'p95 ms':>9}"]
    for label in sorted(groups, key=lambda k: -len(groups[k])):
        vals = groups[label]
        lines.append(f"{label[:44]:44} {len(vals):>5} {_pct(vals, 0.5):>9.1f} {_pct(vals, 0.95):>9.1f}")
    return "\n".join(lines)
