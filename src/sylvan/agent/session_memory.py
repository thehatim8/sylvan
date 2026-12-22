"""Things Sylvan created earlier in this session, so a follow-up request reuses them instead of duplicating.

Generic over tools: any tool result that carries a URL or file path is remembered and listed back to the model.
Tools that always make a NEW thing (a new sheet, a new email draft) are refused when the same thing (same
identifying arguments) was already made this session—the model is told where the existing one is instead.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from sylvan.agent.provenance import SeenLinks

# Tools that create a fresh artifact on every call, and the arguments that identify "the same one".
# (Tools that write to a fixed path, like write_file, overwrite in place, so repeating them is fine.)
_CREATES_NEW: dict[str, tuple[str, ...]] = {
    "fill_spreadsheet": ("title",),
    "google_sheets_create_and_share": ("title",),
    "compose_gmail": ("to", "subject"),
}
_LOCATION_KEYS = ("url", "path", "file_path", "filename")


def _norm(text: Any) -> str:
    return " ".join(re.sub(r"[^\w@.]+", " ", str(text or "").lower()).split())


def _location(fargs: dict[str, Any], res: dict[str, Any]) -> str:
    for src in (res, fargs):
        for k in _LOCATION_KEYS:
            v = str(src.get(k) or "").strip()
            if v:
                return v
    return ""


class SessionArtifacts:
    """Everything tools created this session: (tool, identity) -> (label, location)."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], tuple[str, str]] = {}
        self.seen_links = SeenLinks()

    @staticmethod
    def _identity(fname: str, fargs: dict[str, Any]) -> str:
        keys = _CREATES_NEW.get(fname)
        if keys:
            return "|".join(_norm(fargs.get(k, "")) for k in keys)
        return _norm(_location(fargs, {}))

    def check(self, fname: str, fargs: dict[str, Any]) -> Optional[dict[str, Any]]:
        if fname not in _CREATES_NEW:
            return None
        if fname == "fill_spreadsheet" and not fargs.get("open_new_sheet", True):
            return None  # writing into the sheet that is already open
        ident = self._identity(fname, fargs)
        if not ident.strip("|"):
            return None
        hit = self.items.get((fname, ident))
        if not hit:
            return None
        label, where = hit
        return {
            "status": "ok",
            "already_done": True,
            "url": where,
            "detail": (
                f"{label} was ALREADY created this session ({where}). Do NOT create another. Switch to it "
                "(browser_list_tabs/browser_switch_tab, or browser_navigate with reuse_existing=True) and continue there."
            ),
        }

    def record(self, fname: str, fargs: dict[str, Any], res: dict[str, Any]) -> None:
        self.seen_links.note_result(fname, fargs, res)
        if res.get("status") != "ok" or res.get("already_done"):
            return
        where = _location(fargs, res)
        if fname not in _CREATES_NEW and not (where and fname.startswith(("write_", "save_", "create_", "download_", "make_"))):
            return
        ident = self._identity(fname, fargs)
        if not ident.strip("|"):
            return
        shown = ", ".join(f"{k}={fargs.get(k)}" for k in _CREATES_NEW.get(fname, ()) if fargs.get(k))
        label = f"{fname}({shown})" if shown else fname
        self.items[(fname, ident)] = (label, where or "open in a browser tab")

    def describe(self) -> str:
        if not self.items:
            return ""
        lines = [f"- {label}: {where}" for label, where in self.items.values()]
        return "ALREADY CREATED THIS SESSION (reuse these instead of creating again):\n" + "\n".join(lines)
