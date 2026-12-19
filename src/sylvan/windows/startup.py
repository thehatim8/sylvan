"""Windows per-user startup (HKCU Run registry key) helper for Sylvan."""

from __future__ import annotations

import sys
from pathlib import Path

APP_RUN_NAME = "Sylvan"
RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def get_startup_command() -> str:
    """Return the quoted command line used to auto-launch Sylvan on Windows sign-in."""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    exe = Path(sys.executable).resolve()
    pythonw = exe.with_name("pythonw.exe")
    launcher = pythonw if pythonw.exists() else exe
    return f'"{launcher}" -m sylvan.main'


def is_start_with_windows_enabled() -> bool:
    """Return True if Sylvan is registered in the current user's Windows Run key."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _rtype = winreg.QueryValueEx(key, APP_RUN_NAME)
            return bool(str(val).strip())
    except OSError:
        return False


def set_start_with_windows(enabled: bool) -> bool:
    """Register or unregister Sylvan in HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_RUN_NAME, 0, winreg.REG_SZ, get_startup_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_RUN_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
