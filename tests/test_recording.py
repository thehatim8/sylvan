"""Sylvan hides its window from screen capture unless the user wants to film it."""

from __future__ import annotations

import ctypes
import sys
from types import SimpleNamespace

import pytest

from sylvan.ui.hud import SylvanHUD


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
@pytest.mark.parametrize("value, hidden", [(None, True), ("false", True), ("true", False)])
def test_window_is_hidden_from_recordings_unless_filming(monkeypatch, value, hidden):
    calls = []
    fake = SimpleNamespace(user32=SimpleNamespace(SetWindowDisplayAffinity=lambda *a: calls.append(a)))
    monkeypatch.setattr(ctypes, "windll", fake)
    if value is None:
        monkeypatch.delenv("SYLVAN_SHOW_IN_RECORDINGS", raising=False)
    else:
        monkeypatch.setenv("SYLVAN_SHOW_IN_RECORDINGS", value)
    SylvanHUD._exclude_from_capture(SimpleNamespace(winId=lambda: 7))
    assert calls == ([(7, 0x11)] if hidden else [])
