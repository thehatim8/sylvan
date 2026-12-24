"""Push-to-talk: hold a key (or a modifier + key) to speak, release to send.

The shortcut uses pynput syntax, the same as SYLVAN_ACTIVATE_HOTKEY: "`", "<f8>", "<ctrl>+<space>".
Keys are matched by Windows virtual-key code, so Ctrl or Shift turning a character into a control code
does not break the match, and left/right modifiers count as the same key.

While the shortcut is held, its main key is swallowed so it is not typed into the focused app (holding
"`" would otherwise type a row of backticks). Modifiers are never swallowed, and the main key with
different modifiers passes through, so Shift+` still types "~". Injected input (Sylvan's own typing)
never triggers push-to-talk.
"""

from __future__ import annotations

import logging
import sys
import threading
from typing import Any, Callable, Optional

_LOG = logging.getLogger("sylvan.ptt")

DEFAULT_PTT_KEY = "`"

WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
LLKHF_INJECTED = 0x10

VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN = 0x10, 0x11, 0x12, 0x5B
MODIFIERS = frozenset({VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN})
_MOD_ALIASES = {0xA0: VK_SHIFT, 0xA1: VK_SHIFT, 0xA2: VK_CONTROL, 0xA3: VK_CONTROL,
                0xA4: VK_MENU, 0xA5: VK_MENU, 0x5C: VK_LWIN}
_MOD_NAMES = {"ctrl": VK_CONTROL, "control": VK_CONTROL, "shift": VK_SHIFT, "alt": VK_MENU,
              "cmd": VK_LWIN, "win": VK_LWIN, "windows": VK_LWIN}
_MOD_LABELS = {VK_CONTROL: "ctrl", VK_SHIFT: "shift", VK_MENU: "alt", VK_LWIN: "cmd"}
_MOD_ORDER = (VK_CONTROL, VK_SHIFT, VK_MENU, VK_LWIN)

# Named keys (pynput names) that are not modifiers.
_NAMED_VK = {
    "space": 0x20, "tab": 0x09, "enter": 0x0D, "backspace": 0x08, "esc": 0x1B, "caps_lock": 0x14,
    "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23, "page_up": 0x21, "page_down": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "pause": 0x13, "scroll_lock": 0x91,
    "print_screen": 0x2C, "menu": 0x5D, "num_lock": 0x90,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
}
_VK_NAMED = {vk: name for name, vk in _NAMED_VK.items()}
# US-layout fallbacks when VkKeyScan is unavailable.
_CHAR_VK_FALLBACK = {"`": 0xC0, "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC, ";": 0xBA,
                     "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF}


def normalize_vk(vk: int) -> int:
    return _MOD_ALIASES.get(int(vk), int(vk))


def _char_to_vk(ch: str) -> Optional[int]:
    if sys.platform == "win32":
        try:
            import ctypes

            res = ctypes.windll.user32.VkKeyScanW(ord(ch))
            if res != -1 and (res & 0xFF) != 0xFF:
                return res & 0xFF
        except Exception:
            pass
    if ch in _CHAR_VK_FALLBACK:
        return _CHAR_VK_FALLBACK[ch]
    if ch.isascii() and ch.isalnum():
        return ord(ch.upper())
    return None


def _vk_to_char(vk: int) -> Optional[str]:
    if sys.platform == "win32":
        try:
            import ctypes

            code = ctypes.windll.user32.MapVirtualKeyW(vk, 2) & 0x7FFF  # MAPVK_VK_TO_CHAR
            if code:
                return chr(code).lower()
        except Exception:
            pass
    for ch, v in _CHAR_VK_FALLBACK.items():
        if v == vk:
            return ch
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk).lower()
    return None


def parse_shortcut(spec: str) -> tuple[frozenset[int], int]:
    """Parse pynput syntax into (modifier vks, main key vk). Raises ValueError when unusable."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("empty shortcut")
    tokens = ["+"] if raw == "+" else [t for t in raw.split("+") if t != ""]
    if raw.endswith("++"):
        tokens.append("+")
    mods: set[int] = set()
    main: Optional[int] = None
    for tok in tokens:
        tok = tok.strip()
        if tok.startswith("<") and tok.endswith(">") and len(tok) > 2:
            name = tok[1:-1].strip().lower()
            if name in _MOD_NAMES:
                mods.add(_MOD_NAMES[name])
                continue
            vk = _NAMED_VK.get(name)
            if vk is None and name.isdigit():
                vk = int(name)  # pynput's <65> raw virtual-key syntax
        elif len(tok) == 1:
            vk = _char_to_vk(tok.lower())
        else:
            vk = None
        if vk is None:
            raise ValueError(f"unknown key '{tok}'")
        if main is not None:
            raise ValueError("use at most one non-modifier key, e.g. <ctrl>+<space>")
        main = vk
    if main is None:
        raise ValueError("add a non-modifier key, e.g. <ctrl>+<space>")
    if len(mods) + 1 > 3:
        raise ValueError("too many keys")
    return frozenset(mods), main


def format_shortcut(mods: frozenset[int] | set[int], main: int) -> str:
    """Build pynput syntax from vks: ({VK_CONTROL}, 0x20) -> '<ctrl>+<space>'."""
    parts = [f"<{_MOD_LABELS[m]}>" for m in _MOD_ORDER if m in mods]
    if main in _VK_NAMED:
        parts.append(f"<{_VK_NAMED[main]}>")
    else:
        ch = _vk_to_char(main)
        parts.append(ch if ch and ch != "+" else f"<{main}>")
    return "+".join(parts)


def shortcut_label(spec: str) -> str:
    """Human label: '<ctrl>+<space>' -> 'Ctrl+Space', '`' -> '`'."""
    out = []
    for tok in [t for t in str(spec or "").split("+") if t]:
        name = tok.strip().strip("<>")
        if name.lower() == "cmd":
            name = "Win"
        out.append(name.upper() if len(name) == 1 else name.replace("_", " ").title())
    return "+".join(out)


def same_shortcut(a: str, b: str) -> bool:
    try:
        return parse_shortcut(a) == parse_shortcut(b)
    except ValueError:
        return False


def _async_key_down(vk: int) -> bool:
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
    except Exception:
        return True


class PushToTalk:
    """Low-level keyboard hook that reports press/release of one shortcut."""

    def __init__(
        self,
        spec: str = DEFAULT_PTT_KEY,
        on_press: Optional[Callable[[], None]] = None,
        on_release: Optional[Callable[[], None]] = None,
        is_key_down: Callable[[int], bool] = _async_key_down,
    ) -> None:
        self.on_press = on_press
        self.on_release = on_release
        self.enabled = True
        # True while the Settings key recorder is listening: every key passes through untouched.
        self.capturing = False
        self._is_key_down = is_key_down
        self._lock = threading.Lock()
        self._down: set[int] = set()
        self._suppressed: set[int] = set()
        self.active = False
        self._listener: Any = None
        self.spec = DEFAULT_PTT_KEY
        self._mods: frozenset[int] = frozenset()
        self._main = 0
        self.set_spec(spec)

    # ------------------------------------------------------------ config

    def set_spec(self, spec: str) -> None:
        mods, main = parse_shortcut(spec)
        with self._lock:
            was_active = self.active
            self.spec, self._mods, self._main = str(spec).strip(), mods, main
            self._down.clear()
            self._suppressed.clear()
            self.active = False
        if was_active:
            self._fire(self.on_release)

    @property
    def label(self) -> str:
        return shortcut_label(self.spec)

    def owns_key(self, key: Any) -> bool:
        """True for a pynput key that belongs to the shortcut (so takeover does not treat it as you)."""
        if not self.enabled:
            return False
        vk = getattr(key, "vk", None)
        if vk is None:
            vk = getattr(getattr(key, "value", None), "vk", None)
        return vk is not None and normalize_vk(vk) in (self._mods | {self._main})

    # ------------------------------------------------------------ matching

    def handle(self, msg: int, vk: int, injected: bool = False) -> bool:
        """Process one keyboard event. Returns True when the event must be swallowed."""
        if injected:
            return False
        nvk = normalize_vk(vk)
        fire: Optional[Callable[[], None]] = None
        suppress = False
        with self._lock:
            if not self.enabled or self.capturing:
                self._down.discard(nvk)
                if self.active:
                    self.active = False
                    fire = self.on_release
                self._suppressed.discard(nvk)
            elif msg in (WM_KEYDOWN, WM_SYSKEYDOWN):
                self._down.add(nvk)
                # A modifier released while another window swallowed the key-up would stick: re-check.
                for m in [m for m in self._down if m in MODIFIERS and m != nvk]:
                    if not self._is_key_down(m):
                        self._down.discard(m)
                held_mods = {k for k in self._down if k in MODIFIERS}
                if not self.active and nvk == self._main and held_mods == set(self._mods):
                    self.active = True
                    fire = self.on_press
                if self.active and nvk == self._main:
                    self._suppressed.add(nvk)
                    suppress = True  # also swallows auto-repeat while held
            elif msg in (WM_KEYUP, WM_SYSKEYUP):
                self._down.discard(nvk)
                suppress = nvk in self._suppressed
                self._suppressed.discard(nvk)
                if self.active and (nvk == self._main or nvk in self._mods):
                    self.active = False
                    fire = self.on_release
        self._fire(fire)
        return suppress

    def _fire(self, cb: Optional[Callable[[], None]]) -> None:
        if cb is None:
            return
        try:
            cb()
        except Exception:  # noqa: BLE001 - a callback error must never break the keyboard hook
            _LOG.exception("push-to-talk callback failed")

    # ------------------------------------------------------------ hook

    def start(self) -> bool:
        if self._listener is not None or sys.platform != "win32":
            return self._listener is not None
        try:
            from pynput import keyboard

            def _filter(msg: int, data: Any) -> bool:
                if self.handle(msg, int(data.vkCode), bool(int(data.flags) & LLKHF_INJECTED)):
                    listener.suppress_event()  # raises inside pynput: the key never reaches apps
                return False  # no on_press callbacks needed

            listener = keyboard.Listener(win32_event_filter=_filter)
            listener.daemon = True
            listener.start()
            self._listener = listener
            return True
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("push-to-talk hook unavailable: %s", exc)
            return False

    def stop(self) -> None:
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None
