"""Procedural & episodic workflow memory for Sylvan's TaskOrchestrator."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sylvan.config import PROJECT_ROOT

_STOP_WORDS = frozenset({
    "a", "an", "and", "the", "to", "for", "of", "in", "on", "with", "me", "my",
    "is", "it", "this", "that", "as", "well", "please", "open", "create", "also",
})


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {w for w in words if len(w) > 1 and w not in _STOP_WORDS}


class ProceduralMemory:
    """Stores successful multi-step workflow playbooks and retrieves relevant ones."""

    def __init__(self, path: Optional[Path] = None, max_playbooks: int = 50) -> None:
        if path is None and os.getenv("PYTEST_CURRENT_TEST"):
            # Tests must never write fake goals into the user's real playbooks.
            path = Path(tempfile.gettempdir()) / f"sylvan_test_playbooks_{os.getpid()}.json"
        self.path = path or (PROJECT_ROOT / "data" / "playbooks.json")
        self.max_playbooks = max(5, int(max_playbooks))

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save(self, items: list[dict[str, Any]]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except Exception:
            pass

    def record_success(
        self,
        goal: str,
        milestones: list[str],
        tool_sequence: list[str],
        summary: str,
    ) -> None:
        """Record a completed multi-step workflow as a reusable playbook."""
        clean_goal = " ".join(goal.strip().split())
        if not clean_goal or len(tool_sequence) < 2:
            return
        items = self._load()
        norm = clean_goal.lower()
        items = [it for it in items if str(it.get("goal", "")).strip().lower() != norm]
        items.append({
            "goal": clean_goal[:240],
            "milestones": [str(m)[:100] for m in milestones[:10]],
            "tools": [str(t) for t in tool_sequence[:25]],
            "summary": str(summary).strip()[:240],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        if len(items) > self.max_playbooks:
            items = items[-self.max_playbooks :]
        self._save(items)

    def retrieve(self, goal: str, limit: int = 2) -> list[dict[str, Any]]:
        """Return the top matching playbooks for goal based on token overlap."""
        q_tokens = _tokenize(goal)
        if not q_tokens:
            return []
        scored: list[tuple[float, dict[str, Any]]] = []
        for item in self._load():
            cand_tokens = _tokenize(str(item.get("goal", "")))
            if not cand_tokens:
                continue
            union = q_tokens | cand_tokens
            score = len(q_tokens & cand_tokens) / len(union)
            if score > 0:
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _score, item in scored[: max(1, int(limit))]]

    def format_for_prompt(self, goal: str, limit: int = 2) -> str:
        """Format retrieved playbooks into a concise prompt section."""
        matches = self.retrieve(goal, limit=limit)
        if not matches:
            return ""
        lines = ["RELEVANT PAST WORKFLOWS (proven tool sequences):"]
        for m in matches:
            tools_str = " -> ".join(m.get("tools", []))
            lines.append(f"- Goal: {m.get('goal', '')}\n  Tools: {tools_str}")
        return "\n".join(lines)
