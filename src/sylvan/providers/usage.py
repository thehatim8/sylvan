"""Usage ledger for plan-backed providers (claude-code, chatgpt) and hard caps for claude-code.

Every call made through a subscription CLI is appended to ``logs/subscription_usage.jsonl`` with
its tokens (input, output, cache read/write) and the API-equivalent cost the CLI reports. Before
each claude-code call Sylvan checks two caps of its own, so a runaway task can never drain your plan (for ChatGPT
you set Sylvan's share in ChatGPT's own settings: https://chatgpt.com/settings/usage):

- SYLVAN_SUBSCRIPTION_MAX_CALLS_5H  (default 60): calls in any rolling 5 hours (plans reset on 5 h)
- SYLVAN_SUBSCRIPTION_MAX_CALLS_DAY (default 200): calls since local midnight

Set either to 0 to remove it. ``python -m sylvan usage`` prints the totals.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sylvan.providers import PlanUnavailable

_FIVE_HOURS = 5 * 3600


def ledger_path() -> Path:
    override = os.getenv("SYLVAN_USAGE_PATH", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / "logs" / "subscription_usage.jsonl"


def _enabled() -> bool:
    return bool(os.getenv("SYLVAN_USAGE_PATH", "").strip()) or not os.getenv("PYTEST_CURRENT_TEST")


def _cap(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default)).strip()))
    except ValueError:
        return default


def _rows(path: Optional[Path] = None, since: float = 0.0) -> list[dict[str, Any]]:
    path = path or ledger_path()
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if float(row.get("t", 0)) >= since:
            out.append(row)
    return out


def _midnight() -> float:
    now = datetime.now()
    return datetime(now.year, now.month, now.day).timestamp()


def check_budget(provider: str) -> None:
    """Raise RuntimeError if another call would pass Sylvan's own caps for this provider."""
    if not _enabled():
        return
    now = time.time()
    rows = [r for r in _rows(since=min(now - _FIVE_HOURS, _midnight())) if r.get("provider") == provider]
    cap_5h = _cap("SYLVAN_SUBSCRIPTION_MAX_CALLS_5H", 60)
    cap_day = _cap("SYLVAN_SUBSCRIPTION_MAX_CALLS_DAY", 200)
    in_5h = [r for r in rows if r["t"] >= now - _FIVE_HOURS]
    today = [r for r in rows if r["t"] >= _midnight()]
    if cap_5h and len(in_5h) >= cap_5h:
        wait_min = int((in_5h[0]["t"] + _FIVE_HOURS - now) / 60) + 1
        raise PlanUnavailable(
            provider, f"{provider}: Sylvan's own limit of {cap_5h} calls per 5 hours is reached, to protect your plan "
            f"(next slot in ~{wait_min} min). Raise SYLVAN_SUBSCRIPTION_MAX_CALLS_5H to allow more.")
    if cap_day and len(today) >= cap_day:
        raise PlanUnavailable(
            provider, f"{provider}: Sylvan's own daily limit of {cap_day} calls is reached, to protect your plan. "
            "Raise SYLVAN_SUBSCRIPTION_MAX_CALLS_DAY to allow more.")


def record(provider: str, model: str, usage: dict[str, Any], cost_usd: float, ms: float, ok: bool = True) -> None:
    if not _enabled():
        return
    row = {
        "t": round(time.time(), 3), "provider": provider, "model": model, "ok": ok, "ms": round(ms, 1),
        "in": int(usage.get("input_tokens") or 0),
        "out": int(usage.get("output_tokens") or 0),
        "cache_read": int(usage.get("cache_read_input_tokens") or 0),
        "cache_write": int(usage.get("cache_creation_input_tokens") or 0),
        "api_usd": round(float(cost_usd or 0.0), 5),
    }
    try:
        path = ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass


def summary(path: Optional[Path] = None) -> str:
    now = time.time()
    windows = (("last 5 hours", now - _FIVE_HOURS), ("today", _midnight()), ("last 7 days", now - 7 * 86400))
    rows = _rows(path, since=windows[-1][1])
    if not rows:
        return f"No subscription usage recorded yet ({path or ledger_path()})."
    lines = [f"{'window':<13}{'provider':<13}{'calls':>6}{'input':>10}{'output':>9}{'cache rd':>10}{'API-equiv $':>13}"]
    for label, since in windows:
        by_provider: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            if r["t"] >= since:
                by_provider.setdefault(r.get("provider", "?"), []).append(r)
        for prov, rs in sorted(by_provider.items()):
            lines.append(
                f"{label:<13}{prov:<13}{len(rs):>6}{sum(r['in'] for r in rs):>10}{sum(r['out'] for r in rs):>9}"
                f"{sum(r['cache_read'] for r in rs):>10}{sum(r['api_usd'] for r in rs):>13.2f}")
    lines.append(
        f"Caps: {_cap('SYLVAN_SUBSCRIPTION_MAX_CALLS_5H', 60) or 'none'} calls / 5 h, "
        f"{_cap('SYLVAN_SUBSCRIPTION_MAX_CALLS_DAY', 200) or 'none'} / day. "
        "API-equiv $ is what the same tokens would cost on the API; on a plan they count toward its limits instead. "
        "Your plan's exact remaining % is shown by `/usage` inside `claude`.")
    return "\n".join(lines)
