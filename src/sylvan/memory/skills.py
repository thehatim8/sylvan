"""Learned how-to skills: steps Sylvan figured out once (and verified) so it can repeat them without guessing.

Unlike ProceduralMemory (which stores tool-name sequences), a skill stores the human-readable method:
app + action -> numbered steps + how to check it worked. Skills are generic: emails, URLs, IDs and long
numbers are stripped before saving so one user's data never becomes part of a reusable recipe.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sylvan.config import PROJECT_ROOT

_STOP = frozenset({
    "a", "an", "and", "the", "to", "for", "of", "in", "on", "with", "me", "my", "is", "it", "this", "that",
    "please", "how", "do", "can", "you", "i", "into", "from", "app", "new",
})
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_URL_RE = re.compile(r"\bhttps?://\S+|\bwww\.\S+", re.IGNORECASE)
_LONG_ID_RE = re.compile(r"\b[\w-]*\d[\w-]{15,}\b|\b\d{6,}\b")


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _tokens(text: str) -> set[str]:
    """Lowercase word set with plural 's' dropped, so 'sheet' matches 'Google Sheets'."""
    return {_stem(w) for w in re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(w) > 1 and w not in _STOP}


def _norm(text: str) -> str:
    return " ".join(sorted(_tokens(text)))


def scrub(text: str) -> str:
    """Remove user-specific data so a saved skill stays a generic recipe."""
    out = _EMAIL_RE.sub("<email>", str(text or ""))
    out = _URL_RE.sub("<url>", out)
    out = _LONG_ID_RE.sub("<id>", out)
    return " ".join(out.split())


class SkillMemory:
    """JSON-backed store of verified how-to skills, keyed by (app, action)."""

    def __init__(self, path: Optional[Path] = None, max_skills: int = 200) -> None:
        if path is None:
            if os.getenv("PYTEST_CURRENT_TEST"):
                path = Path(tempfile.gettempdir()) / f"sylvan_test_skills_{os.getpid()}.json"
            else:
                path = PROJECT_ROOT / "data" / "skills.json"
        self.path = path
        self.max_skills = max(10, int(max_skills))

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

    @staticmethod
    def _key(app: str, action: str) -> str:
        return f"{_norm(app)}|{_norm(action)}"

    def save(self, app: str, action: str, steps: list[str], verify: str = "") -> dict[str, Any]:
        """Store (or refresh) a skill that was just shown to work."""
        app_c, action_c = scrub(app)[:60], scrub(action)[:120]
        clean_steps = [scrub(s)[:220] for s in (steps or []) if str(s).strip()][:15]
        if not app_c or not action_c or not clean_steps:
            raise ValueError("save_skill needs app, action and at least one step.")
        key = self._key(app_c, action_c)
        items = self._load()
        prev = next((it for it in items if it.get("key") == key), None)
        items = [it for it in items if it.get("key") != key]
        entry = {
            "key": key,
            "app": app_c,
            "action": action_c,
            "steps": clean_steps,
            "verify": scrub(verify)[:200],
            "worked_count": int(prev.get("worked_count", 0)) + 1 if prev else 1,
            "failed_count": int(prev.get("failed_count", 0)) if prev else 0,
            "last_failed": "",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        items.append(entry)
        self._save(items[-self.max_skills:])
        return entry

    def mark_failed(self, app: str, action: str) -> None:
        """A remembered skill did not work this time: keep it, but stop trusting it blindly."""
        key = self._key(app, action)
        items = self._load()
        for it in items:
            if it.get("key") == key:
                it["failed_count"] = int(it.get("failed_count", 0)) + 1
                it["last_failed"] = datetime.now().isoformat(timespec="seconds")
        self._save(items)

    def find(self, app: str, action: str) -> Optional[dict[str, Any]]:
        """Best stored skill for this app+action (token overlap), or None."""
        want_app, want_act = _tokens(app), _tokens(action)
        if not want_act:
            return None
        best, best_score = None, 0.0
        for it in self._load():
            if it.get("last_failed"):
                continue
            got_app, got_act = _tokens(it.get("app", "")), _tokens(it.get("action", ""))
            if want_app and got_app and not (want_app & got_app):
                continue
            score = len(want_act & got_act) / max(1, len(want_act | got_act))
            if score > best_score:
                best, best_score = it, score
        return best if best_score >= 0.5 else None

    def retrieve(self, text: str, limit: int = 3) -> list[dict[str, Any]]:
        """Skills relevant to a goal: both the app and part of the action must appear in it."""
        q = _tokens(text)
        if not q:
            return []
        scored: list[tuple[float, dict[str, Any]]] = []
        for it in self._load():
            app_t, act_t = _tokens(it.get("app", "")), _tokens(it.get("action", ""))
            if not act_t or (app_t and not (q & app_t)):
                continue
            score = len(q & act_t) / len(act_t)
            if score >= 0.5:
                scored.append((score, it))
        scored.sort(key=lambda p: p[0], reverse=True)
        return [it for _s, it in scored[: max(1, int(limit))]]

    @staticmethod
    def format_skill(it: dict[str, Any]) -> str:
        steps = "\n".join(f"   {i}. {s}" for i, s in enumerate(it.get("steps", []), 1))
        verify = f"\n   Check: {it['verify']}" if it.get("verify") else ""
        warn = " (failed last time—verify carefully)" if it.get("last_failed") else ""
        return f"- {it.get('app')}: {it.get('action')}{warn}\n{steps}{verify}"

    def format_for_prompt(self, text: str, limit: int = 3) -> str:
        matches = self.retrieve(text, limit=limit)
        if not matches:
            return ""
        return "SKILLS YOU LEARNED BEFORE (verified methods—use them, then still check the result):\n" + "\n".join(
            self.format_skill(it) for it in matches
        )
