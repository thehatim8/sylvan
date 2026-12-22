"""General file abilities: folders, downloads, finding fresh downloads, and stopping when the user blocks."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sylvan.audio.stream import AudioEngine
from sylvan.config import SylvanConfig
from sylvan.live.client import SylvanLiveClient
from sylvan.safety import ActionTier, SafetyPolicy
from sylvan.windows.actions import WindowsActions


def _actions():
    return WindowsActions(safety=SafetyPolicy(), config=SylvanConfig(api_key="dummy"))


class _Resp(io.BytesIO):
    def __init__(self, data: bytes, ctype: str, url: str = "https://x.test/photo"):
        super().__init__(data)
        self.headers = {"Content-Type": ctype}
        self._url = url

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.mark.asyncio
async def test_make_folder_and_download_adds_extension(tmp_path, monkeypatch):
    a = _actions()
    res = await a.make_folder(str(tmp_path / "Mountain Wallpapers"))
    assert res["status"] == "ok" and (tmp_path / "Mountain Wallpapers").is_dir()
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=60: _Resp(b"\xff\xd8jpegdata", "image/jpeg"))
    res = await a.download_file("https://images.example.com/photo?id=1", str(tmp_path / "Mountain Wallpapers" / "mountain-1"))
    assert res["status"] == "ok" and res["path"].endswith("mountain-1.jpg")
    assert Path(res["path"]).read_bytes() == b"\xff\xd8jpegdata"


@pytest.mark.asyncio
async def test_download_refuses_web_page_urls(tmp_path, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=60: _Resp(b"<html>", "text/html; charset=utf-8"))
    res = await _actions().download_file("https://site.example/photos/abc", str(tmp_path / "pic"))
    assert res["status"] == "error" and "Copy image address" in res["detail"]
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_list_directory_newest_first(tmp_path):
    old, new = tmp_path / "old.jpg", tmp_path / "new.jpg.crdownload"
    old.write_bytes(b"1")
    new.write_bytes(b"2")
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    res = await _actions().list_directory(str(tmp_path), newest_first=True)
    assert [i["name"] for i in res["items"]] == ["new.jpg.crdownload", "old.jpg"]
    assert res["items"][0].get("still_downloading") and res["items"][1]["modified_ago_s"] >= 3500


def test_download_and_move_safety_tiers(tmp_path, monkeypatch):
    pol = SafetyPolicy()
    assert pol.classify("download_file", {"url": "https://x/p.jpg", "destination": str(tmp_path / "a.jpg")}).tier == ActionTier.TIER_1_STANDARD
    assert pol.classify("download_file", {"url": "https://x/setup.exe", "destination": str(tmp_path / "setup.exe")}).tier == ActionTier.TIER_2_TOAST_CONFIRM
    assert pol.classify("make_folder", {"path": str(tmp_path / "f")}).tier == ActionTier.TIER_1_STANDARD
    # A file that just landed in Downloads can be filed away without a prompt; anything else still asks.
    home = tmp_path / "home"
    (home / "Downloads").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    fresh = home / "Downloads" / "photo.jpg"
    fresh.write_bytes(b"x")
    dst = str(tmp_path / "Walls" / "mountain-1.jpg")
    assert pol.classify("move_or_rename_path", {"source": str(fresh), "destination": dst}).tier == ActionTier.TIER_1_STANDARD


def test_only_risky_moves_ask(tmp_path, monkeypatch):
    home = tmp_path / "home"
    docs, other = home / "Documents", home / "Pictures"
    for d in (docs / "sub", other / "taken", home / "AppData" / "Roaming" / "App", docs / ".git"):
        d.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "temp"))
    monkeypatch.setattr("sylvan.safety._AUTORUN_PATH_MARKERS", ("\\startup\\",))
    for f in (docs / "a.txt", docs / "tool.ps1", docs / ".env", other / "a.txt", other / "b.txt"):
        f.write_text("x")
    pol = SafetyPolicy(project_root=docs / "sub" / "proj")

    def asks(src, dst):
        d = pol.classify("move_or_rename_path", {"source": str(src), "destination": str(dst)})
        assert d.requires_toast == (d.tier == ActionTier.TIER_2_TOAST_CONFIRM)
        return d.requires_toast

    # The test folder itself sits in AppData\\Temp, so app-data checks are exercised separately below.
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path.anchor))
    assert not asks(docs / "a.txt", docs / "final.txt")  # rename
    assert not asks(docs / "a.txt", docs / "new" / "a.txt")  # into a folder that does not exist yet
    assert not asks(docs / "a.txt", docs / "A.txt")  # change of case only
    assert not asks(docs / "a.txt", other / "taken")  # onto a folder = into it
    assert not asks(other / "taken", docs / "taken")  # an ordinary folder

    assert asks(docs / "a.txt", other / "b.txt")  # overwrites a file
    assert asks(docs / "a.txt", other)  # Pictures already has an a.txt
    assert asks(docs / "a.txt", docs / "a.bat")  # becomes a script
    assert asks(docs / "tool.ps1", docs / "tool.txt")  # hides a script
    assert asks(docs / "a.txt", docs / "sub" / ".." / "startup" / "a.txt")  # autorun, reached through ..
    assert asks(docs / ".env", docs / "env.txt")
    assert asks(docs / "a.txt", docs / ".git" / "a.txt")
    assert asks(docs, other / "Documents")  # a main user folder
    assert asks(docs / "sub", other / "sub")  # holds Sylvan itself
    assert asks(docs / "a.txt", "\\\\server\\share\\a.txt")  # leaves this PC
    assert asks("a.txt", docs / "z.txt") and asks(docs / "missing.txt", docs / "z.txt")

    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "temp"))
    assert asks(home / "AppData" / "Roaming" / "App", docs / "App")


@pytest.mark.asyncio
async def test_click_visual_needs_a_description_not_coordinates():
    a = _actions()
    for target in ('{"point": [284, 280]}', "[500, 500]", "x=10 y=20"):
        res = await a.click_visual(target=target)
        assert res["status"] == "error" and "DESCRIPTION" in res["detail"]


@pytest.mark.asyncio
async def test_after_user_blocks_live_stops_acting_until_next_request(monkeypatch):
    client = SylvanLiveClient(config=SylvanConfig(api_key="dummy"), safety=SafetyPolicy(), audio=AudioEngine(), actions=_actions())

    async def _inner(name, args):
        return {"status": "blocked", "detail": "Blocked by user"} if name == "press_hotkey" else {"status": "ok"}

    monkeypatch.setattr(client, "_dispatch_tool_inner", _inner)
    blocked = await client._dispatch_tool("press_hotkey", {"keys": ["win", "r"]})
    assert blocked["status"] == "blocked" and "ask the user" in blocked["detail"]
    assert (await client._dispatch_tool("click_visual", {"target": "photo"}))["status"] == "error"
    assert (await client._dispatch_tool("get_screen_and_ui", {}))["status"] == "ok"  # looking is still fine
    client._note_user_request("ok try another way")
    assert (await client._dispatch_tool("click_visual", {"target": "photo"}))["status"] == "ok"


def test_task_agent_has_file_tools():
    from sylvan.agent.executor import _build_orchestrator_tools

    names = {d.name for d in _build_orchestrator_tools()[0].function_declarations}
    assert {"make_folder", "download_file", "list_directory", "move_or_rename_path", "run_powershell"} <= names
