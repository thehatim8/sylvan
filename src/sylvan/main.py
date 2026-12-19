"""Main entry point for Sylvan: wires PySide6 HUD, Toast, Hotkeys, and Gemini Live."""

from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import traceback
from dataclasses import replace
from typing import Optional

if sys.platform == "win32":
    os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.window=false")
    try:
        # Claim Per-Monitor V2 DPI awareness before pyautogui/pynput call legacy SetProcessDPIAware()
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass

import qasync
from pynput import keyboard
from PySide6.QtWidgets import QApplication

from sylvan.audio.stream import AudioEngine
from sylvan.config import load_config
from sylvan.live.client import SylvanLiveClient
from sylvan.safety import SafetyPolicy
from sylvan.ui.click_overlay import ClickRippleOverlay
from sylvan.ui.hud import ProfileEditorDialog, SettingsDialog, SylvanHUD
from sylvan.ui.toast import ApprovalToast
from sylvan.windows.actions import WindowsActions
from sylvan.windows.startup import is_start_with_windows_enabled, set_start_with_windows


class SylvanApp:
    """Coordinates HUD, Allow/Block toast, global hotkeys, and Gemini Live session."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.config = load_config()
        self.safety = SafetyPolicy()
        self.audio = AudioEngine(
            input_rate=self.config.audio_input_rate,
            output_rate=self.config.audio_output_rate,
            channels=self.config.audio_channels,
            chunk_frames=self.config.audio_chunk_frames,
        )
        self.toast = ApprovalToast()
        self.click_overlay = ClickRippleOverlay()

        self.actions = WindowsActions(
            safety=self.safety,
            config=self.config,
            toast_callback=self._request_toast_approval,
            on_click=lambda x, y: self.loop.call_soon_threadsafe(self.click_overlay.show_click, x, y),
        )
        self.live = SylvanLiveClient(
            config=self.config,
            safety=self.safety,
            audio=self.audio,
            actions=self.actions,
            on_status=self._on_status,
            on_transcript=self._on_transcript,
            on_watch_changed=self._on_watch_changed,
        )
        self.actions.on_screen_captured = self.live.queue_screen_frame

        self.hud = SylvanHUD(
            on_toggle_session=self.toggle_session,
            on_toggle_mute=self._on_toggle_mute,
            on_toggle_watch=self._on_toggle_watch,
            on_kill_switch=self.trigger_kill_switch,
            on_send_text=self._on_send_text,
            on_quit=self.quit,
            on_open_settings=self.open_settings,
            on_toggle_speaker_mute=self._on_toggle_speaker_mute,
            on_toggle_turbo=self._on_toggle_turbo,
        )
        self._load_persisted_settings()
        self._session_task: Optional[asyncio.Task[None]] = None
        self._hotkeys: Optional[keyboard.GlobalHotKeys] = None
        self._settings_dialog: Optional[SettingsDialog] = None

    def _load_persisted_settings(self) -> None:
        s = self.hud._settings
        voice = str(s.value("voice_name", self.config.voice_name) or self.config.voice_name)
        thinking = str(s.value("thinking_level", self.config.thinking_level) or self.config.thinking_level).upper()
        watch_raw = s.value("watch_screen", True)
        watch = str(watch_raw).lower() != "false" if not isinstance(watch_raw, bool) else watch_raw
        interval = float(s.value("watch_interval_seconds", self.config.watch_interval_seconds))
        speaker_raw = s.value("speaker_muted", False)
        speaker_muted = str(speaker_raw).lower() == "true" if not isinstance(speaker_raw, bool) else speaker_raw
        turbo_raw = s.value("turbo_mode", True)
        turbo = str(turbo_raw).lower() != "false" if not isinstance(turbo_raw, bool) else turbo_raw

        self.live.voice_name = voice
        self.live.thinking_level = thinking
        self.live.watch_screen = watch
        self.live.turbo_mode = turbo
        self.audio.set_speaker_muted(speaker_muted)
        self.hud.set_watching(watch)
        self.hud.set_speaker_muted(speaker_muted)
        self.hud.set_turbo(turbo)
        self.config = replace(
            self.config,
            voice_name=voice,
            thinking_level=thinking,
            watch_interval_seconds=interval,
            turbo_mode=turbo,
        )
        self.live.config = self.config
        if getattr(sys, "frozen", False) and s.value("start_with_windows", None) is None:
            if set_start_with_windows(True):
                s.setValue("start_with_windows", True)

    def open_settings(self) -> None:
        """Open the compact Settings window for voice preview/selection and preferences."""
        if self._settings_dialog is not None and self._settings_dialog.isVisible():
            self._settings_dialog.raise_()
            self._settings_dialog.activateWindow()
            return

        def _preview(voice: str, done_cb) -> None:
            async def _run() -> None:
                err: Optional[str] = None
                try:
                    await self.live.preview_voice(voice)
                except Exception as exc:
                    err = str(exc)
                done_cb(err)

            asyncio.create_task(_run())

        def _open_profile() -> None:
            import json
            import subprocess

            prof = self.actions.profile
            prof.ensure_file()
            initial = json.dumps(prof.snapshot(), indent=2, ensure_ascii=False)

            def _save_profile(raw_text: str) -> dict[str, object]:
                res = prof.save_raw_json(raw_text)
                if res.get("status") == "ok":
                    self.hud.set_transcript("System", "Saved personal user profile.")
                    if self._session_task is not None and not self._session_task.done():
                        asyncio.create_task(self._restart_session())
                return res

            def _open_notepad() -> None:
                try:
                    subprocess.Popen(["notepad.exe", str(prof.path)])
                except Exception:
                    pass

            editor = ProfileEditorDialog(
                profile_path=str(prof.path),
                initial_json=initial,
                on_save=_save_profile,
                on_open_external=_open_notepad,
                parent=self._settings_dialog,
            )
            editor.exec()

        def _clear_profile() -> None:
            self.actions.profile.clear()
            self.hud.set_transcript("System", "Deleted personal user profile.")
            if self._session_task is not None and not self._session_task.done():
                asyncio.create_task(self._restart_session())

        dlg = SettingsDialog(
            current_voice=self.live.voice_name,
            current_thinking=self.live.thinking_level,
            current_watch=self.live.watch_screen,
            current_watch_interval=self.config.watch_interval_seconds,
            current_corner=self.hud._corner,
            on_preview_voice=_preview,
            current_orb_style=self.hud._orb_style,
            current_start_with_windows=is_start_with_windows_enabled(),
            on_open_profile=_open_profile,
            on_clear_profile=_clear_profile,
        )
        self._settings_dialog = dlg
        dlg.accepted.connect(lambda: self._apply_settings(dlg.selected_settings()))
        dlg.show()
        dlg.raise_()

    def _apply_settings(self, values: dict[str, object]) -> None:
        voice = str(values["voice_name"])
        thinking = str(values["thinking_level"]).upper()
        watch = bool(values["watch_screen"])
        interval = float(values["watch_interval_seconds"])  # type: ignore[arg-type]
        corner = str(values["corner"])
        orb_style = str(values.get("orb_style", "enhanced"))
        start_with_windows = bool(values.get("start_with_windows", False))

        need_restart = (voice != self.live.voice_name) or (thinking != self.live.thinking_level)

        s = self.hud._settings
        s.setValue("voice_name", voice)
        s.setValue("thinking_level", thinking)
        s.setValue("watch_screen", watch)
        s.setValue("watch_interval_seconds", interval)
        s.setValue("start_with_windows", start_with_windows)
        set_start_with_windows(start_with_windows)

        self.live.voice_name = voice
        self.live.thinking_level = thinking
        self.live.watch_screen = watch
        self.hud.set_watching(watch)
        self.hud.set_corner(corner)
        self.hud.set_orb_style(orb_style)
        self.config = replace(self.config, voice_name=voice, thinking_level=thinking, watch_interval_seconds=interval)
        self.live.config = self.config
        self.hud.set_transcript("System", f"Saved settings (Voice: {voice}, Thinking: {thinking}).")

        if need_restart and self._session_task is not None and not self._session_task.done():
            asyncio.create_task(self._restart_session())

    async def _restart_session(self) -> None:
        if self._session_task is not None and not self._session_task.done():
            self.live.stop()
            try:
                await asyncio.wait_for(self._session_task, timeout=5.0)
            except Exception:
                pass
        self.toggle_session()

    async def _request_toast_approval(self, summary: str, detail: str) -> bool:
        return await self.toast.request_approval(
            summary=summary,
            detail=detail,
            timeout_seconds=self.config.toast_timeout_seconds,
        )

    def _on_status(self, status: str) -> None:
        self.hud.set_status(status)

    def _on_transcript(self, role: str, text: str) -> None:
        self.hud.set_transcript(role, text)

    def _on_toggle_mute(self, muted: bool) -> None:
        self.audio.muted = muted

    def _on_toggle_speaker_mute(self, muted: bool) -> None:
        self.audio.set_speaker_muted(muted)
        self.hud._settings.setValue("speaker_muted", muted)
        self.hud.set_transcript(
            "System",
            "Silent mode ON (no speech, instant actions)." if muted else "Voice mode ON.",
        )
        if self._session_task is not None and not self._session_task.done():
            asyncio.create_task(self._restart_session())

    def _on_toggle_turbo(self, enabled: bool) -> None:
        self.hud._settings.setValue("turbo_mode", enabled)
        self.live.turbo_mode = enabled
        self.config = replace(self.config, turbo_mode=enabled)
        self.live.config = self.config
        self.hud.set_transcript(
            "System",
            "Max Speed (Turbo) ON." if enabled else f"Dynamic mode ({self.live.thinking_level}).",
        )
        if self._session_task is not None and not self._session_task.done():
            asyncio.create_task(self._restart_session())

    def _on_toggle_watch(self, watching: bool) -> None:
        self.live.watch_screen = watching

    def _on_watch_changed(self, watching: bool) -> None:
        self.hud.set_watching(watching)

    def _on_send_text(self, text: str) -> None:
        if self._session_task is None or self._session_task.done():
            self.toggle_session(focus_if_muted=False)
        self.hud.set_transcript("You", text)
        asyncio.create_task(self.live.send_text(text))

    def activate_and_focus(self) -> None:
        """Activate Sylvan if idle (never idle an active session) and focus the chatbox."""
        if self._session_task is None or self._session_task.done():
            if not self.config.has_auth() or (not self.config.proxy_url and self.config.api_key == "your_api_key_here"):
                self.hud.set_transcript("System", "Set GEMINI_API_KEY or SYLVAN_PROXY_URL in .env first.")
                return
            self._session_task = asyncio.create_task(self._run_session())
        self.hud.focus_input()

    def toggle_session(self, focus_if_muted: bool = True) -> None:
        """Start or stop the active Gemini Live session."""
        if self._session_task is not None and not self._session_task.done():
            self.live.stop()
            return

        if not self.config.has_auth() or (not self.config.proxy_url and self.config.api_key == "your_api_key_here"):
            self.hud.set_transcript("System", "Set GEMINI_API_KEY or SYLVAN_PROXY_URL in .env first.")
            return

        self._session_task = asyncio.create_task(self._run_session())
        if focus_if_muted and self.audio.muted:
            self.hud.focus_input()

    async def _run_session(self) -> None:
        try:
            await self.live.run()
        except asyncio.CancelledError:
            self.hud.set_status("Idle")
        except Exception as exc:
            self.hud.set_status("Idle")
            self.hud.add_error(traceback.format_exc())
            self.hud.set_transcript("Error", str(exc))

    def trigger_kill_switch(self) -> None:
        """Emergency stop: abort tools, block pending toast, mute & close session."""
        self.safety.trigger_kill_switch()
        self.toast.force_block()
        self.live.automation.stop_all()
        self.live.stop()
        if self._session_task is not None and not self._session_task.done():
            self._session_task.cancel()
        self.hud.set_status("Idle")
        self.hud.set_transcript("System", "Emergency kill switch triggered.")

    def _on_escape_pressed(self) -> None:
        """Interrupt Sylvan's active turn when Esc is pressed while working."""
        if self.live.interrupt_current_turn():
            self.toast.force_block()

    def start_hotkeys(self) -> None:
        """Register global Ctrl+Space (activate & focus chat), Ctrl+Alt+X (kill), and Esc (interrupt) hotkeys."""
        self._hotkeys = keyboard.GlobalHotKeys({
            "<ctrl>+<space>": lambda: self.loop.call_soon_threadsafe(self.activate_and_focus),
            "<ctrl>+<alt>+x": lambda: self.loop.call_soon_threadsafe(self.trigger_kill_switch),
            "<esc>": lambda: self.loop.call_soon_threadsafe(self._on_escape_pressed),
        })
        self._hotkeys.start()

    def quit(self) -> None:
        """Cleanly shut down Sylvan."""
        self.trigger_kill_switch()
        if self._hotkeys is not None:
            self._hotkeys.stop()
        QApplication.quit()


def _acquire_single_instance_mutex() -> Optional[int]:
    """Ensure only one Sylvan HUD instance runs at a time on Windows."""
    if sys.platform != "win32":
        return 1
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, "Local\\SylvanDesktopAssistantSingleInstance")
    if not handle:
        return 1
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def main() -> int:
    """Launch the Sylvan desktop application."""
    _instance_mutex = _acquire_single_instance_mutex()
    if _instance_mutex is None:
        print("Sylvan is already running.", file=sys.stderr)
        return 0

    qt_app = QApplication(sys.argv)
    qt_app.setQuitOnLastWindowClosed(False)

    loop = qasync.QEventLoop(qt_app)
    asyncio.set_event_loop(loop)

    sylvan = SylvanApp(loop)
    sylvan.hud.show()
    sylvan.start_hotkeys()

    with loop:
        return loop.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
