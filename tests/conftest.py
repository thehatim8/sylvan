import pytest


@pytest.fixture(autouse=True)
def _no_background_uia(monkeypatch):
    """Unit tests never drive real UI Automation; background tests opt in explicitly."""
    from sylvan.windows import background

    monkeypatch.setattr(background.STATE, "enabled", False)


@pytest.fixture(autouse=True)
def _fresh_search_pause(monkeypatch):
    """The Gemini-search quota pause is process-wide; never let one test's 429 leak into the next."""
    from sylvan.windows.actions import WindowsActions

    monkeypatch.setattr(WindowsActions, "_gemini_search_paused_until", 0.0)


@pytest.fixture(autouse=True)
def _no_real_api_keys(monkeypatch):
    """Tests never see the developer's real Gemini keys, so nothing can reach the live API by accident."""
    for name in ("GEMINI_API_KEY", "GEMINI_API_KEYS", "GOOGLE_API_KEY"):
        monkeypatch.setenv(name, "")

@pytest.fixture(autouse=True)
def _no_personal_model_settings(monkeypatch):
    """Tests must not depend on which provider is chosen in this PC's .env."""
    import sylvan.config  # noqa: F401 - loads .env first, so the settings below are really gone

    for name in ("PROVIDER", "MODEL", "AGENT_MODEL", "REASONING_MODEL", "ESCALATION_MODEL", "GROUNDING_MODEL"):
        monkeypatch.delenv(f"SYLVAN_{name}", raising=False)


@pytest.fixture(autouse=True)
def _no_personal_profile(monkeypatch, tmp_path, request):
    """Tests never read or change the real profile, and never start the background learner."""
    monkeypatch.setenv("SYLVAN_LEARN", "false")
    if request.node.name != "test_real_user_profile_loads_cleanly_with_all_details":  # reads it, changes nothing
        monkeypatch.setattr("sylvan.memory.profile.DEFAULT_PROFILE_PATH", tmp_path / "user_profile.json")


def pytest_configure(config):
    config.addinivalue_line("markers", "fakes_windows_api: the test replaces the Windows calls under these helpers itself")


@pytest.fixture(autouse=True)
def _hands_off_the_real_desktop(monkeypatch, request):
    """No test may press keys, click, or bring windows forward on this PC. A test that needs these fakes them itself."""
    if request.node.get_closest_marker("fakes_windows_api"):
        return
    import pyautogui

    import sylvan.windows.actions as actions_mod

    for name in ("hotkey", "press", "keyDown", "keyUp", "typewrite", "write", "click", "doubleClick", "rightClick",
                 "tripleClick", "moveTo", "moveRel", "dragTo", "scroll", "hscroll", "mouseDown", "mouseUp"):
        monkeypatch.setattr(pyautogui, name, lambda *_a, **_k: None)
    monkeypatch.setattr(actions_mod, "_bring_window_to_front", lambda *_a, **_k: None)
    monkeypatch.setattr(actions_mod, "get_chrome_address_bar_url", lambda *_a, **_k: "")
    monkeypatch.setattr(actions_mod, "get_chrome_tabs_uia", lambda *_a, **_k: [])
    monkeypatch.setattr(actions_mod.os, "startfile", lambda *_a, **_k: None, raising=False)
