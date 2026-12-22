"""write_text: one paste for a whole formatted block, instead of typing line by line."""

from __future__ import annotations

import re

import pytest

from sylvan.config import SylvanConfig
from sylvan.safety import ActionTier, SafetyPolicy
from sylvan.windows import rich_clipboard as rc
from sylvan.windows.actions import WindowsActions

MD = "# Weekend Plan\n\nSaturday:\n\n1. Run\n2. **Groceries** & milk\n- [x] Laundry\n- See [map](https://maps.google.com)"


def test_markdown_to_html_keeps_structure():
    h = rc.markdown_to_html(MD)
    assert h.startswith("<h1>Weekend Plan</h1><p>Saturday:</p><ol><li>Run</li><li><b>Groceries</b> &amp; milk</li></ol>")
    assert "<ul><li>☑ Laundry</li>" in h and '<a href="https://maps.google.com">map</a>' in h


def test_markdown_to_plain_has_no_markdown_marks():
    p = rc.markdown_to_plain(MD)
    assert "#" not in p and "**" not in p and "[x]" not in p
    assert "Weekend Plan" in p and "2. Groceries & milk" in p and "• ☑ Laundry" in p and "map (https://maps.google.com)" in p


def test_cf_html_offsets_point_at_fragment():
    frag = "<b>ünïcødé ✓</b>"
    data = rc.build_cf_html(frag)
    text = data.decode("utf-8")
    s = int(re.search(r"StartFragment:(\d+)", text).group(1))
    e = int(re.search(r"EndFragment:(\d+)", text).group(1))
    assert data[s:e].decode("utf-8") == frag
    assert data[int(re.search(r"StartHTML:(\d+)", text).group(1)):].startswith(b"<html>")


def test_plain_sentences_are_not_treated_as_markdown():
    assert not rc.looks_like_markdown("Hey, see you at 5pm. Bring snacks!")
    assert rc.looks_like_markdown("- milk\n- eggs")


@pytest.mark.asyncio
async def test_write_text_pastes_once(monkeypatch):
    actions = WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))
    calls = []
    monkeypatch.setattr(rc, "paste_rich", lambda content, rich=True: (calls.append((content, rich)) or ("", rich)))
    monkeypatch.setattr("sylvan.windows.actions.get_active_window_title", lambda: "Untitled document - Google Docs")
    res = await actions.write_text(MD)
    assert res["status"] == "ok" and "one go" in res["detail"] and "formatting" in res["detail"]
    assert calls == [(MD, True)]
    res2 = await actions.write_text("just one sentence.", formatted=True)
    assert calls[-1] == ("just one sentence.", False) and "plain text" in res2["detail"]


def test_write_text_is_tier1_but_escalates_in_terminals():
    pol = SafetyPolicy()
    assert pol.classify("write_text", {"content": "hi"}).tier == ActionTier.TIER_1_STANDARD
    d = pol.classify("write_text", {"content": "rm -rf /", "_target_process": "powershell.exe", "_target_window": "Windows PowerShell"})
    assert d.tier != ActionTier.TIER_1_STANDARD
