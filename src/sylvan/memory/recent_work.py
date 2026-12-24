"""What Sylvan did lately: requests, results and the files it wrote. Kept across restarts.

Two uses. The models are told about it, so "improve it" is understood as the thing made a minute ago. And the file tools
use it to tell Sylvan's own files (safe to update in place) from the user's (never overwritten silently).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Optional

from sylvan.config import PROJECT_ROOT

DEFAULT_PATH = PROJECT_ROOT / "data" / "recent_work.json"
_MAX_TASKS = 40
_MAX_FILES = 40
_VERSIONS_KEPT = 5
_SHOWN_FOR_S = 24 * 3600.0


def _ago(seconds: float) -> str:
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 1:
        return "just now"
    return f"{minutes} min ago" if minutes < 90 else f"{minutes // 60} h ago"


def _key(path: Any) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json_atomic(path: Path, data: Any) -> None:
    """Replace ``path`` in one step: a crash half-way leaves the old file, never a broken one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class RecentWork:
    def __init__(self, path: Optional[Path] = None) -> None:
        # Tests keep it in memory unless they give a path.
        self.path = Path(path) if path is not None else (None if os.getenv("PYTEST_CURRENT_TEST") else DEFAULT_PATH)
        self._lock = threading.RLock()
        self.tasks: list[dict[str, Any]] = []
        self.files: dict[str, dict[str, Any]] = {}
        self.used: dict[str, int] = {}  # app or site -> number of requests it was opened for
        self.learned_until = 0.0  # messages up to here were already read for the profile
        self._used_now: set[str] = set()
        self._read_now: set[str] = set()  # files read for the current request
        self.request = ""  # the request being worked on
        self.request_id = 0.0
        if self.path is not None and self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self.tasks = [t for t in raw.get("tasks", []) if isinstance(t, dict)][-_MAX_TASKS:]
                self.files = {k: v for k, v in dict(raw.get("files", {})).items() if isinstance(v, dict)}
                self.used = {str(k): int(v) for k, v in dict(raw.get("used", {})).items()}
                self.learned_until = float(raw.get("learned_until") or 0.0)
            except (OSError, ValueError, AttributeError, TypeError):
                pass  # only a convenience log: start again

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            write_json_atomic(self.path, {"tasks": self.tasks, "files": self.files, "used": self.used,
                                          "learned_until": self.learned_until})
        except OSError:
            pass

    # ------------------------------------------------------------ requests

    def begin_request(self, text: str) -> None:
        with self._lock:
            # Always later than the last one: the Windows clock can read the same for 16 ms, and two requests sharing
            # an id would count as one.
            self.request, self.request_id = " ".join(str(text).split())[:400], max(time.time(), self.request_id + 1e-5)
            self._used_now.clear()
            self._read_now.clear()
            self.tasks.append({"t": self.request_id, "request": self.request, "result": ""})
            del self.tasks[:-_MAX_TASKS]
            self._save()

    def extend_request(self, text: str) -> None:
        """More words of the same spoken request arrived."""
        with self._lock:
            if self.tasks and self.tasks[-1]["t"] == self.request_id:
                self.request = " ".join(str(text).split())[:400]
                self.tasks[-1]["request"] = self.request
                self._save()

    def note_use(self, name: str) -> None:
        """An app or site was opened for this request (counted once per request)."""
        name = " ".join(name.lower().split())[:40]
        with self._lock:
            if name and self.request_id and name not in self._used_now:
                self._used_now.add(name)
                self.used[name] = self.used.get(name, 0) + 1
                for rare in sorted(self.used, key=lambda k: self.used[k])[:-60]:
                    self.used.pop(rare)

    def mark_learned(self, upto: float) -> None:
        with self._lock:
            self.learned_until = upto
            self._save()

    def clear(self) -> None:
        """Forget everything (the user deleted their profile). The files themselves stay."""
        with self._lock:
            self.tasks, self.files, self.used = [], {}, {}
            self.request, self.request_id = "", 0.0
            self._save()

    def finish_request(self, result: str) -> None:
        with self._lock:
            if self.tasks and self.tasks[-1]["t"] == self.request_id and result.strip():
                self.tasks[-1]["result"] = " ".join(result.split())[:300]
                self._save()

    def requests(self, before: float = 0.0, limit: int = 25) -> list[str]:
        """Earlier requests, oldest first."""
        with self._lock:
            return [t["request"] for t in self.tasks if t.get("request") and (not before or t["t"] < before)][-limit:]

    # ------------------------------------------------------------ files

    def note_file(self, path: Path) -> None:
        """Sylvan just wrote this file."""
        with self._lock:
            try:
                digest = _digest(path)
            except OSError:
                return
            old = self.files.pop(_key(path), {})
            self.files[_key(path)] = {
                "path": str(path), "hash": digest, "t": time.time(), "made_in": old.get("made_in") or self.request_id,
                "last_in": self.request_id, "for": self.request[:160] or old.get("for", ""),
            }
            for stale in list(self.files)[:-_MAX_FILES]:
                self.files.pop(stale)
            self._save()

    def state(self, path: Path) -> str:
        """"mine": Sylvan wrote it and nobody touched it since. "edited": changed since. "other": not Sylvan's."""
        with self._lock:
            entry = self.files.get(_key(path))
            if entry is None:
                return "other"
            try:
                return "mine" if _digest(path) == entry.get("hash") else "edited"
            except OSError:
                return "other"

    def note_read(self, path: Path) -> None:
        with self._lock:
            self._read_now.add(_key(path))

    def made_for_something_earlier(self, path: Path) -> str:
        """What this file was made for, if that was an earlier request and this request has not even read it."""
        with self._lock:
            entry = self.files.get(_key(path))
            if entry is None or entry.get("last_in") == self.request_id or _key(path) in self._read_now:
                return ""
            return str(entry.get("for") or "an earlier request")

    def earlier_version_of(self, path: Path) -> Optional[Path]:
        """A file from an EARLIER request that this new name looks like a version of (chart.html -> chart_detailed.html).

        Files made for the same request are separate on purpose, so they never count.
        """
        stem, new_key = re.sub(r"[^\w]+", "_", path.stem.lower()), _key(path)
        with self._lock:
            for key, entry in reversed(list(self.files.items())):
                old = Path(entry["path"])
                if key == new_key or entry.get("made_in") == self.request_id or time.time() - entry["t"] > _SHOWN_FOR_S:
                    continue
                if _key(old.parent) != _key(path.parent) or old.suffix.lower() != path.suffix.lower() or not old.exists():
                    continue
                other = re.sub(r"[^\w]+", "_", old.stem.lower())
                short, long = sorted((stem, other), key=len)
                if len(short) >= 3 and re.match(rf"{re.escape(short)}(?:_|\d|$)", long):
                    return old
        return None

    def keep_version(self, path: Path) -> None:
        """Copy the file aside before it is replaced, so an unwanted change can be undone."""
        folder = (self.path.parent if self.path is not None else path.parent / ".sylvan_versions") / "file_versions"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            tag = hashlib.sha256(_key(path).encode("utf-8")).hexdigest()[:8]
            stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1000000:06d}"
            shutil.copy2(path, folder / f"{path.stem}.{tag}.{stamp}{path.suffix}")
            for old in sorted(folder.glob(f"*.{tag}.*"), key=lambda p: p.stat().st_mtime)[:-_VERSIONS_KEPT]:
                old.unlink()
        except OSError:
            pass

    # ------------------------------------------------------------ for the models

    def describe(self, tasks: int = 6, files: int = 6) -> str:
        now = time.time()
        with self._lock:
            made = [f for f in reversed(list(self.files.values()))
                    if now - f["t"] < _SHOWN_FOR_S and Path(f["path"]).exists()][:files]
            past = [t for t in reversed(self.tasks) if t.get("request") and t["t"] != self.request_id and now - t["t"] < _SHOWN_FOR_S][:tasks]
        lines: list[str] = []
        if made:
            lines.append("FILES YOU MADE (newest first). To improve or change one, save to that SAME path: it is updated in "
                         "place. Do not make a new file unless the user asks for a separate one:")
            lines += [f"- {f['path']} ({_ago(now - f['t'])}" + (f", for: {f['for']}" if f.get("for") else "") + ")" for f in made]
        if past:
            lines.append("WHAT THE USER ASKED BEFORE (newest first; 'it', 'this' or 'that' in a new request usually means the newest):")
            lines += [f"- {_ago(now - t['t'])}: {t['request'][:200]}" + (f" -> {t['result'][:200]}" if t.get("result") else "")
                      for t in past]
        often = [f"{k} ({n}x)" for k, n in sorted(self.used.items(), key=lambda kv: -kv[1]) if n >= 3][:8]
        if often:
            lines.append("APPS AND SITES THE USER OPENS MOST: " + ", ".join(often))
        return "\n".join(lines)
