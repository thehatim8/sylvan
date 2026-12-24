"""Main entry point for Sylvan: wires PySide6 HUD, Toast, Hotkeys, and Gemini Live."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import sys
import threading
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
from sylvan.config import load_config, provider_role_updates, save_env_values
from sylvan.live.client import SylvanLiveClient
from sylvan.providers import routing
from sylvan.safety import SafetyPolicy
from sylvan.ui.click_overlay import ClickRippleOverlay
from sylvan.ui.hud import ProfileEditorDialog, SettingsDialog, SylvanHUD
from sylvan.ui.toast import ApprovalToast
from sylvan.windows import background
from sylvan.windows.actions import WindowsActions
from sylvan.windows.takeover import TakeoverMonitor
from sylvan.windows.push_to_talk import DEFAULT_PTT_KEY, PushToTalk, parse_shortcut, same_shortcut, shortcut_label
from sylvan.windows.startup import is_start_with_windows_enabled, set_start_with_windows


class SylvanApp:
    """Coordinates HUD, Allow/Block toast, global hotkeys, and Gemini Live session."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.config = load_config()
        self.safety = SafetyPolicy()
        self.safety.dry_run = self.config.dry_run
        background.STATE.enabled = self.config.background_mode
        self.takeover = TakeoverMonitor(idle_s=self.config.takeover_idle_s, max_wait_s=self.config.takeover_max_wait_s)
        self.takeover.enabled = self.config.takeover
        self.takeover.on_change = self._on_takeover
        self.safety.takeover = self.takeover
        self._ptt_notice = ""
        try:
            parse_shortcut(self.config.ptt_key)
        except ValueError as exc:
            self._ptt_notice = f"Invalid SYLVAN_PTT_KEY '{self.config.ptt_key}' ({exc}); using {DEFAULT_PTT_KEY}."
            self.config = replace(self.config, ptt_key=DEFAULT_PTT_KEY)
        self.ptt = PushToTalk(
            self.config.ptt_key,
            on_press=lambda: self.loop.call_soon_threadsafe(self._on_ptt_press),
            on_release=lambda: self.loop.call_soon_threadsafe(self._on_ptt_release),
        )
        self.ptt.enabled = self.config.push_to_talk
        self.takeover.ignore_key = self.ptt.owns_key
        self.audio = AudioEngine(
            input_rate=self.config.audio_input_rate,
            output_rate=self.config.audio_output_rate,
            channels=self.config.audio_channels,
            chunk_frames=self.config.audio_chunk_frames,
        )
        self.toast = ApprovalToast()
        routing.on_plan_unavailable = self._on_plan_unavailable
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
        if s.value("silent_default_v2", None) is None:
            s.setValue("speaker_muted", True)
            s.setValue("silent_default_v2", True)
        speaker_raw = s.value("speaker_muted", True)
        speaker_muted = str(speaker_raw).lower() != "false" if not isinstance(speaker_raw, bool) else speaker_raw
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
        # Start-with-Windows is opt-in only (Settings), never switched on silently at first launch.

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
            self.actions.work.clear()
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
            current_provider=os.getenv("SYLVAN_PROVIDER", "").strip() or os.getenv("SYLVAN_AGENT_MODEL", "").strip(),
            current_dry_run=self.safety.dry_run,
            current_instant=self.config.instant_commands,
            current_background=self.config.background_mode,
            current_takeover=self.config.takeover,
            current_learn=self.config.learn_profile,
            current_push_to_talk=self.config.push_to_talk,
            current_ptt_key=self.config.ptt_key,
            current_activate_hotkey=self.config.activate_hotkey,
            current_speech_languages=", ".join(self.config.speech_languages),
            on_capture_key=self._set_ptt_capturing,
        )
        self._settings_dialog = dlg
        dlg.accepted.connect(lambda: self._apply_settings(dlg.selected_settings()))
        dlg.finished.connect(lambda _r: self._set_ptt_capturing(False))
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
        old_voice_input = (self.config.push_to_talk, self.config.ptt_key, self.config.speech_languages)
        need_restart = self._apply_provider_settings(values) or need_restart
        new_voice_input = (self.config.push_to_talk, self.config.ptt_key, self.config.speech_languages)
        if new_voice_input != old_voice_input:
            # Push-to-talk turns off server-side turn detection, and the language hints are part of
            # the session setup, so both need a fresh session.
            need_restart = need_restart or old_voice_input[0::2] != new_voice_input[0::2]
            self._register_hotkeys()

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

    def _apply_provider_settings(self, values: dict[str, object]) -> bool:
        """Persist provider / key / dry run / instant to .env and reload config. True if models changed."""
        provider = dict(values.get("provider") or {})  # type: ignore[arg-type]
        dry_run = bool(values.get("dry_run", self.safety.dry_run))
        instant = bool(values.get("instant_commands", self.config.instant_commands))
        updates: dict[str, str] = {
            "SYLVAN_DRY_RUN": "true" if dry_run else "false",
            "SYLVAN_INSTANT_COMMANDS": "true" if instant else "false",
            "SYLVAN_BACKGROUND_MODE": "true" if values.get("background_mode", self.config.background_mode) else "false",
            "SYLVAN_TAKEOVER": "true" if values.get("takeover", self.config.takeover) else "false",
            "SYLVAN_LEARN": "true" if values.get("learn_profile", self.config.learn_profile) else "false",
            "SYLVAN_PUSH_TO_TALK": "true" if values.get("push_to_talk", self.config.push_to_talk) else "false",
            "SYLVAN_PTT_KEY": str(values.get("ptt_key") or self.config.ptt_key),
            "SYLVAN_SPEECH_LANGUAGES": str(values.get("speech_languages", ",".join(self.config.speech_languages))),
        }
        new_spec = str(provider.get("spec", ""))
        role_updates = provider_role_updates(provider)
        updates.update(role_updates)
        if provider.get("key") and provider.get("key_env"):
            updates[str(provider["key_env"])] = str(provider["key"])
        if provider.get("base_url"):
            updates["SYLVAN_COMPAT_BASE_URL"] = str(provider["base_url"])
        models_changed = bool(role_updates) or bool(provider.get("key")) or bool(provider.get("base_url"))
        try:
            save_env_values(updates)
        except Exception as exc:  # noqa: BLE001
            self.hud.set_transcript("System", f"Could not save provider settings: {exc}")
            return False
        fresh = load_config()
        self.config = replace(
            fresh,
            voice_name=self.config.voice_name,
            thinking_level=self.config.thinking_level,
            watch_interval_seconds=self.config.watch_interval_seconds,
            turbo_mode=self.config.turbo_mode,
        )
        self.safety.dry_run = self.config.dry_run
        background.STATE.enabled = self.config.background_mode
        self.takeover.enabled = self.config.takeover
        self._apply_voice_input_config()
        self.live.config = self.config
        self.live.orchestrator.config = self.config
        self.actions.config = self.config
        if models_changed:
            self.live._genai_client = None
            self.actions.genai_client = None
            routing.reset_plan_state()
            WindowsActions._gemini_search_paused_until = 0.0  # the new provider may have its own web search
            label = new_spec or "Gemini"
            ready = "" if self.config.has_auth() else " (no key yet: " + self.config.auth_hint() + ")"
            self.hud.set_transcript("System", f"AI provider: {label}{ready}")
        if dry_run:
            self.hud.set_transcript("System", "Dry run is ON: Sylvan shows what it would do and changes nothing.")
        return models_changed

    def _on_plan_unavailable(self, vendor: str, reason: str) -> None:
        name = {"chatgpt": "ChatGPT plan", "claude-code": "Claude plan"}.get(vendor, vendor)
        self.loop.call_soon_threadsafe(
            self.hud.set_transcript, "System", f"{name} not available, using Gemini for now. {reason}")

    async def _restart_session(self) -> None:
        if self._session_task is not None and not self._session_task.done():
            self.live.stop("restart after settings change")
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

    def _apply_voice_input_config(self) -> None:
        """Push the push-to-talk / language settings from self.config into the live objects."""
        try:
            self.ptt.set_spec(self.config.ptt_key)
        except ValueError as exc:
            self.hud.set_transcript("System", f"Invalid push-to-talk key '{self.config.ptt_key}' ({exc}); keeping {self.ptt.label}.")
            self.config = replace(self.config, ptt_key=self.ptt.spec)
        self.ptt.enabled = self.config.push_to_talk
        self.live.push_to_talk = self.config.push_to_talk
        if not self.config.push_to_talk:
            self.live.ptt_release()
            self.audio.ptt_open = False

    def _set_ptt_capturing(self, on: bool) -> None:
        """Settings is recording a new shortcut: let every key through, trigger nothing."""
        self.ptt.capturing = bool(on)

    def _on_ptt_press(self) -> None:
        """Push-to-talk key down: start the session if needed, then open the mic."""
        if self._session_task is None or self._session_task.done():
            if not self.config.has_auth():
                self.hud.set_transcript("System", self.config.auth_hint())
                return
            self._session_task = asyncio.create_task(self._run_session())
            self.hud.set_transcript("System", f"Connecting... keep holding {self.ptt.label} and speak.")
        self.live.ptt_press()

    def _on_ptt_release(self) -> None:
        self.live.ptt_release()

    def _on_takeover(self, paused: bool) -> None:
        """You moved the mouse or typed while Sylvan was acting: it waits until you stop."""
        if paused:
            self.hud.set_status("Paused")
            self.hud.set_transcript("System", "Paused: you have control. Sylvan continues when you stop using the mouse/keyboard.")
        else:
            self.hud.set_status("Acting")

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
            if not self.config.has_auth():
                self.hud.set_transcript("System", self.config.auth_hint())
                return
            self._session_task = asyncio.create_task(self._run_session())
        self.hud.focus_input()

    def toggle_session(self, focus_if_muted: bool = True) -> None:
        """Start or stop the active Gemini Live session."""
        if self._session_task is not None and not self._session_task.done():
            self.live.stop("stop/start toggle (hotkey or button)")
            return

        if not self.config.has_auth():
            self.hud.set_transcript("System", self.config.auth_hint())
            return

        self._session_task = asyncio.create_task(self._run_session())
        if focus_if_muted and self.audio.muted:
            self.hud.focus_input()

    async def _run_session(self) -> None:
        try:
            await self.actions.extension_bridge.start()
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
        self.live.stop("kill switch")
        if self._session_task is not None and not self._session_task.done():
            self._session_task.cancel()
        self.hud.set_status("Idle")
        self.hud.set_transcript("System", "Emergency kill switch triggered.")

    def _on_escape_pressed(self) -> None:
        """Interrupt Sylvan's active turn when Esc is pressed while working."""
        if self.live.interrupt_current_turn():
            self.toast.force_block()

    def start_hotkeys(self) -> None:
        """Register global activate hotkey (default Ctrl+Space), Ctrl+Alt+X (kill), and Esc (interrupt)."""
        self.takeover.start()
        try:
            keyboard.HotKey.parse(self.config.activate_hotkey)
        except Exception:
            self.hud.set_transcript("System", f"Invalid SYLVAN_ACTIVATE_HOTKEY '{self.config.activate_hotkey}'; using Ctrl+Space.")
            self.config = replace(self.config, activate_hotkey="<ctrl>+<space>")
            self.live.config = self.config
        if self._ptt_notice:
            self.hud.set_transcript("System", self._ptt_notice)
        self.ptt.start()
        self._register_hotkeys()

    def _register_hotkeys(self) -> None:
        """(Re)bind the activate, kill and Esc hotkeys; push-to-talk has its own hook."""
        if self._hotkeys is not None:
            try:
                self._hotkeys.stop()
            except Exception:
                pass
        bindings = {
            "<ctrl>+<alt>+x": lambda: self.loop.call_soon_threadsafe(self.trigger_kill_switch),
            "<esc>": lambda: self.loop.call_soon_threadsafe(self._on_escape_pressed),
        }
        activate_label = shortcut_label(self.config.activate_hotkey)
        if self.config.push_to_talk and same_shortcut(self.config.activate_hotkey, self.config.ptt_key):
            # Same keys for both: push-to-talk wins (it also starts the session); the chat
            # shortcut is off until SYLVAN_ACTIVATE_HOTKEY is changed.
            activate_label = ""
            self.hud.set_transcript(
                "System",
                f"{self.ptt.label} is your push-to-talk key, so it no longer opens the chat box. "
                "Pick another push-to-talk key in Settings, or set SYLVAN_ACTIVATE_HOTKEY.",
            )
        else:
            bindings[self.config.activate_hotkey] = lambda: self.loop.call_soon_threadsafe(self.activate_and_focus)
        self._hotkeys = keyboard.GlobalHotKeys(bindings)
        self._hotkeys.start()
        self.hud.set_activate_hotkey_label(
            self.config.activate_hotkey if activate_label else "",
            ptt_label=self.ptt.label if self.config.push_to_talk else "",
        )

    def quit(self) -> None:
        """Cleanly shut down Sylvan."""
        self.trigger_kill_switch()
        try:
            asyncio.create_task(self.actions.extension_bridge.stop())
        except Exception:
            pass
        if self._hotkeys is not None:
            self._hotkeys.stop()
        self.ptt.stop()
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


EXIT_GRACE_S = 4.0


def _exit_within(seconds: float, code: int = 0) -> None:
    """End the process after ``seconds`` if the normal shutdown has not done so by then.

    Closing the event loop waits, with no limit, for every cancelled network operation to report back. When one never does,
    Sylvan stays alive without a window and, being the only copy allowed, stops the next one from starting.
    """
    def _force() -> None:
        logging.getLogger("sylvan.live").warning("EXIT_FORCED: still closing after %.0fs; ending the process", seconds)
        logging.shutdown()
        os._exit(code)

    timer = threading.Timer(seconds, _force)
    timer.daemon = True  # never keeps a finished process alive
    timer.start()


def main() -> int:
    """Launch the Sylvan desktop application."""
    from sylvan.net import prefer_ipv4

    prefer_ipv4()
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
        try:
            return loop.run_forever()
        finally:
            sylvan.hud._settings.sync()
            _exit_within(EXIT_GRACE_S)


if __name__ == "__main__":
    raise SystemExit(main())
