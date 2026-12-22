"""Offline tests for Sylvan's SafetyPolicy (Tier 0-2, Allow/Block, kill switch)."""

from pathlib import Path
import pytest

from sylvan.safety import ActionTier, SafetyPolicy


def test_tier_classification():
    policy = SafetyPolicy()

    assert policy.classify("get_screen_and_ui").tier == ActionTier.TIER_0_READ
    assert policy.classify("diagnose_windows_issue", {"topic": "bluetooth"}).tier == ActionTier.TIER_0_READ
    assert policy.classify("wait_seconds", {"seconds": 1}).tier == ActionTier.TIER_0_READ
    assert policy.classify("browser_list_tabs").tier == ActionTier.TIER_0_READ
    assert policy.classify("browser_get_dom_elements").tier == ActionTier.TIER_0_READ
    assert policy.classify("web_search", {"query": "laptops"}).tier == ActionTier.TIER_0_READ
    assert policy.classify("browser_get_url").tier == ActionTier.TIER_0_READ
    assert policy.classify("browser_extract_links").tier == ActionTier.TIER_0_READ
    assert policy.classify("execute_complex_task", {"goal": "multi-app"}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("fill_spreadsheet", {"headers": [], "rows": []}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("compose_gmail", {"to": "a@b.com", "subject": "hi", "body": "yo"}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("write_in_notepad", {"content": "hello"}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("click_at", {"x": 10, "y": 20}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("browser_click", {"element_id": 1}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("browser_type", {"element_id": 2, "text": "hi"}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("click_element", {"element_id": 1}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("type_into_element", {"element_id": 2, "text": "hi"}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("focus_window", {"title_substring": "Notepad"}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("open_application", {"target": "notepad"}).tier == ActionTier.TIER_1_STANDARD
    assert policy.classify("press_hotkey", {"keys": ["ctrl", "c"]}).tier == ActionTier.TIER_1_STANDARD

    del_decision = policy.classify("delete_path", {"path": "C:\\temp\\foo.txt"})
    assert del_decision.tier == ActionTier.TIER_2_TOAST_CONFIRM
    assert del_decision.requires_toast is True

    close_decision = policy.classify("close_application", {"target": "notepad"})
    assert close_decision.tier == ActionTier.TIER_2_TOAST_CONFIRM
    assert close_decision.requires_toast is True

    ps_decision = policy.classify("run_powershell", {"command": "Get-Process"})
    assert ps_decision.tier == ActionTier.TIER_2_TOAST_CONFIRM
    assert ps_decision.requires_toast is True

    alt_f4 = policy.classify("press_hotkey", {"keys": ["Alt", "F4"]})
    assert alt_f4.tier == ActionTier.TIER_2_TOAST_CONFIRM
    assert alt_f4.requires_toast is True


def test_self_protection_blocks_sylvan_rules_and_safety():
    root = Path("d:/Coding/Sylvan")
    policy = SafetyPolicy(project_root=root)

    res = policy.classify("delete_path", {"path": str(root / "RULES.md")})
    assert res.blocked_by_guardrail is True
    assert res.requires_toast is False

    res2 = policy.classify("delete_path", {"path": str(root / "src/sylvan/safety.py")})
    assert res2.blocked_by_guardrail is True


@pytest.mark.asyncio
async def test_authorize_toast_allow_and_block():
    policy = SafetyPolicy()

    allowed, _ = await policy.authorize(
        "delete_path",
        {"path": "C:\\temp\\test.txt"},
        toast_callback=lambda s, d: True,
    )
    assert allowed is True

    blocked, reason = await policy.authorize(
        "delete_path",
        {"path": "C:\\temp\\test.txt"},
        toast_callback=lambda s, d: False,
    )
    assert blocked is False
    assert "Blocked by user" in reason


@pytest.mark.asyncio
async def test_kill_switch_blocks_everything():
    policy = SafetyPolicy()
    policy.trigger_kill_switch()

    allowed, reason = await policy.authorize("get_screen_and_ui", {})
    assert allowed is False
    assert "kill switch" in reason.lower()
