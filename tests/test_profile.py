"""Unit tests for Sylvan's v2 UserProfile schema, lossless merging, and lookup."""

from __future__ import annotations

from pathlib import Path

from sylvan.memory.profile import DEFAULT_PROFILE_PATH, UserProfile


def test_user_profile_non_destructive_contact_merging_and_aliases(tmp_path):
    prof = UserProfile(path=tmp_path / "profile.json")

    prof.remember(
        category="contact",
        key="wife",
        value="Mahii",
        relationship="wife",
        aliases="Maheen, gf",
        notes="Real name: Maheen",
    )
    prof.remember(
        category="contact",
        key="wife",
        value="mahii_madam",
        platform="Discord",
    )
    # Updating by alias ("Maheen") must merge into "wife" instead of creating a duplicate
    prof.remember(
        category="contact",
        key="Maheen",
        value="Mimi",
        platform="Instagram",
    )
    prof.remember(
        category="contact",
        key="wife",
        value="Ms Maheen",
        platform="WhatsApp",
        notes="Unlock Locked chats with 'mymimi'",
    )

    snap = prof.snapshot()
    assert list(snap["contacts"].keys()) == ["wife"]
    wife = snap["contacts"]["wife"]
    assert wife["name"] == "Mahii"
    assert wife["relationship"] == "wife"
    assert wife["handles"] == {
        "discord": "mahii_madam",
        "instagram": "Mimi",
        "whatsapp": "Ms Maheen",
    }
    assert "Maheen" in wife["aliases"]
    assert "Mimi" in wife["aliases"]
    assert "Ms Maheen" in wife["aliases"]
    assert "Real name: Maheen" in wife["notes"]
    assert "mymimi" in wife["notes"]


def test_user_profile_routines_identity_lookup_and_prompt_formatting(tmp_path):
    prof = UserProfile(path=tmp_path / "profile.json")

    prof.remember(category="identity", key="chrome_profile", value="Hateem")
    prof.remember(
        category="routine",
        key="open my workspace",
        value="https://web.jibble.io/dashboard, https://trello.com/b/ExAmpLe1/hateem",
        notes="Open in new tabs and pin",
    )
    prof.remember(category="contact", key="brother", value="sameer_x", platform="Discord", aliases="Sam")

    # Lookup by alias & routine keyword
    m_sam = prof.lookup("sam")
    assert "brother" in m_sam["contacts"]

    m_work = prof.lookup("trello")
    assert "open my workspace" in m_work["routines"]

    prompt = prof.format_for_prompt()
    assert "Identity: chrome_profile=Hateem" in prompt
    assert "Contacts:" in prompt
    assert "handles: discord=sameer_x" in prompt
    assert "Routines:" in prompt
    assert "'open my workspace'" in prompt

    # Forget routine and identity
    assert prof.forget("routine", "open my workspace")["status"] == "ok"
    assert prof.forget("identity", "chrome_profile")["status"] == "ok"
    assert prof.snapshot()["routines"] == {}
    assert prof.snapshot()["identity"] == {}


def test_real_user_profile_loads_cleanly_with_all_details():
    if not Path(DEFAULT_PROFILE_PATH).exists():
        return
    prof = UserProfile()
    snap = prof.snapshot()
    assert snap["contacts"]["wife"]["handles"]["discord"] == "mahii_madam"
    assert snap["contacts"]["wife"]["handles"]["instagram"] == "Mimi"
    assert snap["contacts"]["wife"]["handles"]["whatsapp"] == "Ms Maheen"
    assert "mymimi" in snap["contacts"]["wife"]["notes"]
    assert len(snap["routines"]["open my workspace"]["steps"]) == 5
    assert snap["identity"]["chrome_profile"] == "Hateem"
