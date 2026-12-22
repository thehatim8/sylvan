"""Local JSON-backed personal user profile for Sylvan."""

from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Optional

from sylvan.config import PROJECT_ROOT
from sylvan.memory.recent_work import write_json_atomic

DEFAULT_PROFILE_PATH = PROJECT_ROOT / "data" / "user_profile.json"


def _empty_profile() -> dict[str, Any]:
    return {
        "identity": {},
        "preferred_apps": {},
        "contacts": {},
        "routines": {},
        "preferences": {},
        "facts": [],
    }


class UserProfile:
    """Thread-safe persistent store for preferred apps, contacts, preferences, and facts."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_PROFILE_PATH
        self._lock = threading.Lock()
        self._data: dict[str, Any] = _empty_profile()
        self._last_mtime: float = 0.0
        self.load()

    @staticmethod
    def _normalize_profile_dict(raw: dict[str, Any]) -> dict[str, Any]:
        base = _empty_profile()
        for k, v in raw.items():
            if k in ("identity", "preferred_apps", "contacts", "routines", "preferences") and isinstance(v, dict):
                base[k] = v
            elif k == "facts" and isinstance(v, list):
                base["facts"] = [str(f).strip() for f in v if str(f).strip()]
            elif k not in base:
                base[k] = v
        return base

    def _reload_if_changed_unlocked(self) -> None:
        if not self.path.exists():
            return
        try:
            mtime = self.path.stat().st_mtime
            if mtime != self._last_mtime:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = self._normalize_profile_dict(raw)
                    self._last_mtime = mtime
        except Exception:
            pass

    def load(self) -> dict[str, Any]:
        with self._lock:
            if self.path.exists():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        self._data = self._normalize_profile_dict(raw)
                        self._last_mtime = self.path.stat().st_mtime
                        return self._copy_unlocked()
                except Exception:
                    # Keep what is there: the next save would otherwise replace it with an almost empty profile.
                    try:
                        shutil.copy2(self.path, self.path.with_name(f"{self.path.stem}.unreadable-{int(time.time())}.json"))
                    except OSError:
                        pass
            self._data = _empty_profile()
            self._last_mtime = 0.0
            return self._copy_unlocked()

    def _copy_unlocked(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._data))

    def _save_unlocked(self) -> None:
        write_json_atomic(self.path, self._data)
        try:
            self._last_mtime = self.path.stat().st_mtime
        except OSError:
            pass

    def ensure_file(self) -> Path:
        """Ensure the editable profile JSON file exists on disk without overwriting existing data."""
        with self._lock:
            if not self.path.exists():
                self._save_unlocked()
            return self.path

    def save_raw_json(self, raw_text: str) -> dict[str, Any]:
        """Validate and persist user-edited JSON profile text."""
        try:
            parsed = json.loads(raw_text)
        except Exception as exc:
            return {"status": "error", "detail": f"Invalid JSON: {exc}"}
        if not isinstance(parsed, dict):
            return {"status": "error", "detail": "Profile JSON must be an object ({...})."}
        for dict_key in ("identity", "preferred_apps", "contacts", "routines", "preferences"):
            if dict_key in parsed and not isinstance(parsed[dict_key], dict):
                return {"status": "error", "detail": f"'{dict_key}' must be a JSON object."}
        if "facts" in parsed and not isinstance(parsed["facts"], list):
            return {"status": "error", "detail": "'facts' must be a JSON list."}

        with self._lock:
            self._data = self._normalize_profile_dict(parsed)
            self._save_unlocked()
        return {"status": "ok", "detail": f"Saved profile to {self.path}."}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._reload_if_changed_unlocked()
            return self._copy_unlocked()

    @staticmethod
    def _merge_aliases(existing_aliases: list[str], extra: list[str], primary_name: str = "") -> list[str]:
        seen = {primary_name.strip().lower()} if primary_name.strip() else set()
        merged: list[str] = []
        for raw in [*existing_aliases, *extra]:
            item = str(raw).strip()
            if not item:
                continue
            low = item.lower()
            if low not in seen:
                seen.add(low)
                merged.append(item)
        return merged

    @staticmethod
    def _merge_notes(old_notes: str, new_notes: str) -> str:
        old_clean = old_notes.strip()
        new_clean = new_notes.strip()
        if not new_clean:
            return old_clean
        if not old_clean:
            return new_clean
        if new_clean.lower() in old_clean.lower():
            return old_clean
        if old_clean.lower() in new_clean.lower():
            return new_clean
        return f"{old_clean}; {new_clean}"

    def _resolve_contact_key_unlocked(self, k: str) -> str:
        contacts = self._data["contacts"]
        if k in contacts:
            return k
        for ckey, info in contacts.items():
            if not isinstance(info, dict):
                continue
            if str(info.get("name", "")).strip().lower() == k:
                return ckey
            if str(info.get("relationship", "")).strip().lower() == k:
                return ckey
            if any(str(a).strip().lower() == k for a in info.get("aliases", []) or []):
                return ckey
        return k

    def remember(
        self,
        category: str,
        key: str,
        value: str,
        platform: str = "",
        notes: str = "",
        aliases: str = "",
        relationship: str = "",
    ) -> dict[str, Any]:
        """Store or update personal info non-destructively in the user's profile."""
        cat = category.strip().lower()
        k = key.strip().lower()
        v = value.strip()
        if not v and cat != "contact":
            return {"status": "error", "detail": "Value cannot be empty."}

        with self._lock:
            self._reload_if_changed_unlocked()
            if cat in ("contact", "contacts", "person"):
                if not k:
                    k = v.lower()
                resolved_key = self._resolve_contact_key_unlocked(k)
                existing = dict(self._data["contacts"].get(resolved_key, {}))
                handles = dict(existing.get("handles", {}) or {})
                plat_clean = platform.strip()
                plat_low = plat_clean.lower()

                if plat_clean and plat_low not in ("multiple", "all", "any"):
                    if v:
                        handles[plat_low] = v
                    if not existing.get("name") and v:
                        existing["name"] = v
                elif v:
                    existing["name"] = v

                if handles:
                    existing["handles"] = handles
                    existing["platform"] = ", ".join(handles.keys())
                elif plat_clean:
                    existing["platform"] = plat_clean

                if relationship.strip():
                    existing["relationship"] = relationship.strip()

                extra_aliases = [a.strip() for a in aliases.split(",") if a.strip()]
                if v and existing.get("name") and v.lower() != str(existing["name"]).strip().lower():
                    extra_aliases.append(v)
                if k != resolved_key:
                    extra_aliases.append(k)
                merged_aliases = self._merge_aliases(
                    list(existing.get("aliases", []) or []),
                    extra_aliases,
                    primary_name=str(existing.get("name", "")),
                )
                if merged_aliases:
                    existing["aliases"] = merged_aliases

                merged_notes = self._merge_notes(str(existing.get("notes", "")), notes)
                if merged_notes:
                    existing["notes"] = merged_notes

                self._data["contacts"][resolved_key] = existing
                self._save_unlocked()
                return {"status": "ok", "detail": f"Saved contact '{resolved_key}': {existing}."}

            if cat in ("routine", "routines", "workflow", "workflows"):
                if not k:
                    return {"status": "error", "detail": "Provide a routine trigger key (e.g. 'open my workspace')."}
                existing_r = dict(self._data["routines"].get(k, {}))
                existing_r["steps"] = v
                merged_r_notes = self._merge_notes(str(existing_r.get("notes", "")), notes)
                if merged_r_notes:
                    existing_r["notes"] = merged_r_notes
                self._data["routines"][k] = existing_r
                self._save_unlocked()
                return {"status": "ok", "detail": f"Saved routine '{k}': {existing_r}."}

            if cat in ("identity", "me", "user", "self"):
                if not k:
                    return {"status": "error", "detail": "Provide an identity key (e.g. 'name', 'email', 'working_hours')."}
                self._data["identity"][k] = v
                self._save_unlocked()
                return {"status": "ok", "detail": f"Saved identity '{k}' -> '{v}'."}

            if cat in ("preferred_app", "preferred_apps", "app"):
                if not k:
                    return {"status": "error", "detail": "Provide a key (e.g. 'email', 'instagram', 'music')."}
                self._data["preferred_apps"][k] = v
                self._save_unlocked()
                return {"status": "ok", "detail": f"Saved preferred app '{k}' -> '{v}'."}

            if cat in ("preference", "preferences", "pref"):
                if not k:
                    return {"status": "error", "detail": "Provide a preference key."}
                self._data["preferences"][k] = v
                self._save_unlocked()
                return {"status": "ok", "detail": f"Saved preference '{k}' -> '{v}'."}

            # Default: general fact
            fact_text = f"{key.strip()}: {v}" if key.strip() and key.strip().lower() not in v.lower() else v
            facts: list[str] = self._data["facts"]
            if not any(f.lower() == fact_text.lower() for f in facts):
                facts.append(fact_text)
            self._save_unlocked()
            return {"status": "ok", "detail": f"Saved fact: '{fact_text}'."}

    def lookup(self, query: str) -> dict[str, Any]:
        """Search contacts, routines, apps, identity, preferences, and facts by keyword/alias."""
        needle = query.strip().lower()
        data = self.snapshot()
        if not needle:
            return data

        matches: dict[str, Any] = {}
        for section in ("identity", "preferred_apps", "preferences"):
            sec_hits = {
                k: v for k, v in data.get(section, {}).items()
                if needle in k.lower() or needle in str(v).lower()
            }
            if sec_hits:
                matches[section] = sec_hits

        contact_hits: dict[str, Any] = {}
        for ckey, info in data.get("contacts", {}).items():
            blob = " ".join([
                ckey,
                str(info.get("name", "")),
                str(info.get("relationship", "")),
                str(info.get("platform", "")),
                str(info.get("notes", "")),
                " ".join(str(a) for a in info.get("aliases", []) or []),
                " ".join(f"{hk} {hv}" for hk, hv in (info.get("handles", {}) or {}).items()),
            ]).lower()
            if needle in blob:
                contact_hits[ckey] = info
        if contact_hits:
            matches["contacts"] = contact_hits

        routine_hits = {
            rk: rv for rk, rv in data.get("routines", {}).items()
            if needle in rk.lower() or needle in str(rv).lower()
        }
        if routine_hits:
            matches["routines"] = routine_hits

        fact_hits = [f for f in data.get("facts", []) if needle in f.lower()]
        if fact_hits:
            matches["facts"] = fact_hits

        return matches

    def forget(self, category: str, key: str) -> dict[str, Any]:
        """Remove an entry from the user profile."""
        cat = category.strip().lower()
        needle = key.strip().lower()
        if not needle:
            return {"status": "error", "detail": "Provide a key to forget."}

        with self._lock:
            self._reload_if_changed_unlocked()
            if cat in ("contact", "contacts", "person"):
                resolved = self._resolve_contact_key_unlocked(needle)
                removed = self._data["contacts"].pop(resolved, None)
            elif cat in ("routine", "routines", "workflow", "workflows"):
                removed = self._data["routines"].pop(needle, None)
            elif cat in ("identity", "me", "user", "self"):
                removed = self._data["identity"].pop(needle, None)
            elif cat in ("preferred_app", "preferred_apps", "app"):
                removed = self._data["preferred_apps"].pop(needle, None)
            elif cat in ("preference", "preferences", "pref"):
                removed = self._data["preferences"].pop(needle, None)
            else:
                before = len(self._data["facts"])
                self._data["facts"] = [f for f in self._data["facts"] if needle not in f.lower()]
                removed = before != len(self._data["facts"])

            if removed:
                self._save_unlocked()
                return {"status": "ok", "detail": f"Removed '{key}' from {cat}."}
            return {"status": "error", "detail": f"No entry matching '{key}' in {cat}."}

    def clear(self) -> None:
        with self._lock:
            self._data = _empty_profile()
            self._save_unlocked()

    def format_for_prompt(self) -> str:
        """Render a clean, scannable summary of the user profile for SYSTEM_PROMPT injection."""
        data = self.snapshot()
        lines: list[str] = []

        if data.get("identity"):
            ident = "; ".join(f"{k}={v}" for k, v in data["identity"].items())
            lines.append(f"- Identity: {ident}")

        if data.get("preferred_apps"):
            apps = "; ".join(f"{k}={v}" for k, v in data["preferred_apps"].items())
            lines.append(f"- Preferred apps: {apps}")

        if data.get("contacts"):
            lines.append("- Contacts:")
            for alias, info in data["contacts"].items():
                name = info.get("name", alias)
                rel = info.get("relationship", "")
                aliases = info.get("aliases", []) or []
                handles = info.get("handles", {}) or {}
                plat = info.get("platform", "")
                notes = info.get("notes", "")
                header = f"  * {alias}: {name}"
                if rel and rel.lower() != alias.lower():
                    header += f" ({rel})"
                if aliases:
                    header += f" [aka: {', '.join(str(a) for a in aliases)}]"
                meta: list[str] = []
                if handles:
                    meta.append("handles: " + ", ".join(f"{hk}={hv}" for hk, hv in handles.items()))
                elif plat:
                    meta.append(f"platform: {plat}")
                if notes:
                    meta.append(f"notes: {notes}")
                if meta:
                    header += " — " + " | ".join(meta)
                lines.append(header)

        if data.get("routines"):
            lines.append("- Routines:")
            for rkey, rinfo in data["routines"].items():
                if isinstance(rinfo, dict):
                    steps = rinfo.get("steps", "")
                    rnotes = rinfo.get("notes", "")
                    line = f"  * '{rkey}': {steps}"
                    if rnotes:
                        line += f" ({rnotes})"
                    lines.append(line)
                else:
                    lines.append(f"  * '{rkey}': {rinfo}")

        if data.get("preferences"):
            prefs = "; ".join(f"{k}={v}" for k, v in data["preferences"].items())
            lines.append(f"- Preferences: {prefs}")

        if data.get("facts"):
            lines.append("- Facts: " + "; ".join(data["facts"]))

        if not lines:
            return ""
        return "\n\nPERSONAL USER PROFILE (ALWAYS USE THIS CONTEXT):\n" + "\n".join(lines)
