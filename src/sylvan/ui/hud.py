"""Modern draggable corner-orb HUD with corner-aware hover expansion."""

from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSettings, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QConicalGradient,
    QCursor,
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from sylvan.config import AVAILABLE_VOICES, parse_language_codes
from sylvan.windows.push_to_talk import (
    MODIFIERS as _PTT_MODIFIERS,
    VK_CONTROL as _VK_CONTROL,
    VK_LWIN as _VK_LWIN,
    VK_MENU as _VK_MENU,
    VK_SHIFT as _VK_SHIFT,
    format_shortcut,
    normalize_vk,
    parse_shortcut,
    same_shortcut,
    shortcut_label,
)

CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")
ORB_STYLES = (
    ("armillary", "Orrery (Gilded Tourbillon)"),
    ("ferrofluid", "Ferrofluid (Liquid Metal)"),
    ("companion", "Sylvan Face (100+ Expressions)"),
    ("tesseract", "Hyper-Crystal (4D Tesseract)"),
    ("enhanced", "Enhanced (Liquid Aurora)"),
    ("classic", "Classic (Low-End / Battery)"),
)
VALID_ORB_STYLES = ("armillary", "ferrofluid", "companion", "tesseract", "enhanced", "classic")
THINKING_LEVELS = (
    ("DYNAMIC", "Dynamic (Auto)"),
    ("MINIMAL", "Minimal (Fastest)"),
    ("LOW", "Low (Balanced)"),
    ("MEDIUM", "Medium"),
    ("HIGH", "High (Deep)"),
)


def _make_tray_icon(color_hex: str = "#22c55e") -> QIcon:
    pix = QPixmap(32, 32)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(color_hex))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(4, 4, 24, 24)
    painter.end()
    return QIcon(pix)


def _make_settings_icon(color_hex: str = "#cbd5e1") -> QIcon:
    """Draw a crisp 32x32 vector sliders icon (no blurry Unicode gear glyph)."""
    pix = QPixmap(32, 32)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    color = QColor(color_hex)
    pen = QPen(color, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(color)
    for y, knob_x in ((8, 11), (16, 21), (24, 13)):
        p.drawLine(5, y, 27, y)
        p.drawEllipse(QPointF(knob_x, y), 3.0, 3.0)
    p.end()
    return QIcon(pix)


_TESS_VERTS: tuple[tuple[float, float, float, float], ...] = tuple(
    (x, y, z, w)
    for x in (-1.0, 1.0)
    for y in (-1.0, 1.0)
    for z in (-1.0, 1.0)
    for w in (-1.0, 1.0)
)
_TESS_EDGES: tuple[tuple[int, int], ...] = tuple(
    (i, j)
    for i in range(16)
    for j in range(i + 1, 16)
    if sum(1 for a, b in zip(_TESS_VERTS[i], _TESS_VERTS[j]) if a != b) == 1
)


class _OrbWidget(QWidget):
    """56x56 animated orb supporting Hyper-Crystal (4D Tesseract), Enhanced (Aurora), and Classic styles."""

    _PALETTES: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
        "Idle": ((56, 189, 248), (129, 140, 248), (165, 243, 252)),
        "Connecting...": ((251, 191, 36), (249, 115, 22), (254, 240, 138)),
        "Listening": ((16, 185, 129), (6, 182, 212), (167, 243, 208)),
        "Thinking...": ((99, 102, 241), (168, 85, 247), (199, 210, 254)),
        "Speaking": ((14, 165, 233), (99, 102, 241), (186, 230, 253)),
        "Acting": ((192, 132, 252), (244, 63, 94), (245, 208, 254)),
    }

    def __init__(self, parent: Optional[QWidget] = None, style: str = "ferrofluid") -> None:
        super().__init__(parent)
        self.setFixedSize(56, 56)
        self.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))
        self._status = "Idle"
        self._style = style if style in VALID_ORB_STYLES else "ferrofluid"
        self._hovered = False
        self._turbo = True
        self._turbo_blend = 1.0
        self._t = 0.0
        self._orbit_phase = 0.0
        self._orb_angles = [0.0, 2.094395, 4.188790]
        self._think_blend = 0.0
        self._act_blend = 0.0
        self._speak_blend = 0.0
        self._orb_trails: list[list[tuple[float, float]]] = [[], [], []]
        self._last_tick_t = time.monotonic()
        self._spin = 0.0
        self._c1 = [56.0, 189.0, 248.0]
        self._c2 = [129.0, 140.0, 248.0]
        self._c3 = [165.0, 243.0, 252.0]
        self._energy = 0.30
        self._expr_eyes = "normal"
        self._expr_mouth = "smile"
        self._expr_prop = "none"
        self._gaze_x = 0.0
        self._gaze_y = 0.0
        self._target_gaze_x = 0.0
        self._target_gaze_y = 0.0
        self._blink = 0.0
        self._blink_phase = -1.0
        self._next_blink_t = time.monotonic() + 2.8
        self._next_mood_t = time.monotonic() + 3.2
        self._mood_idx = 0
        self._activity_mood_until = 0.0
        self._anim_timer = QTimer(self)
        self._anim_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._anim_timer.setInterval(50 if self._style == "classic" else 16)
        self._anim_timer.timeout.connect(self._tick)
        self._anim_timer.start()

    def set_style(self, style: str) -> None:
        self._style = style if style in VALID_ORB_STYLES else "ferrofluid"
        self._anim_timer.setInterval(50 if self._style == "classic" else 16)
        self.update()

    def set_turbo(self, enabled: bool) -> None:
        self._turbo = bool(enabled)
        self.update()

    def set_status(self, status: str) -> None:
        if status != self._status:
            self._status = status
            if time.monotonic() >= self._activity_mood_until:
                self._pick_state_expression(force=True)
        self.update()

    def set_activity_hint(self, role: str, text: str) -> None:
        """React to specific tools, errors, or events with distinct face expressions."""
        low = text.lower()
        rlow = role.lower()
        combo: Optional[tuple[str, str, str, float, float]] = None
        if rlow == "error" or any(k in low for k in ("blocked", "failed", "error")):
            combo = ("dizzy", "wavy", "sweat", 0.0, 0.25)
        elif "media_control" in low or "volume" in low or "spotify" in low:
            combo = ("happy_arc", "open_happy", "music", 0.0, -0.2)
        elif any(k in low for k in ("browser_", "read_screen_text", "get_screen_and_ui")):
            combo = ("curious", "o_small", "sparkle", 0.8, -0.3)
        elif "type_text" in low or "type_into_" in low:
            combo = ("focused", "cat_w", "bolt", 0.0, 0.5)
        elif "click_" in low:
            combo = ("wink_right", "smirk", "bolt", 0.6, 0.2)
        elif "hover_" in low:
            combo = ("skeptical", "smirk", "none", -0.8, 0.0)
        elif "scroll" in low:
            combo = ("normal", "o_small", "none", 0.0, 0.9)
        elif "open_application" in low or "focus_window" in low:
            combo = ("star", "open_happy", "sparkle", 0.0, -0.3)
        elif "start_automated_task" in low or "started automation" in low:
            combo = ("cool_shades", "smirk", "bolt", 0.0, 0.0)
        elif "remember_user_info" in low:
            combo = ("heart", "open_happy", "sparkle", 0.0, -0.2)
        elif "diagnose_windows_issue" in low or "think_through" in low:
            combo = ("curious", "wavy", "question", -0.7, -0.5)
        elif any(k in low for k in ("delete_path", "close_application", "kill")):
            combo = ("surprised", "surprised_o", "sweat", 0.0, 0.0)

        if combo is not None:
            self._expr_eyes, self._expr_mouth, self._expr_prop, self._target_gaze_x, self._target_gaze_y = combo
            self._activity_mood_until = time.monotonic() + 2.6
            self.update()

    _STATE_MOODS: dict[str, tuple[tuple[str, str, str, float, float], ...]] = {
        "Idle": (
            ("normal", "smile", "none", 0.0, 0.0),
        ),
        "Connecting...": (
            ("curious", "o_small", "sparkle", 0.0, -0.25),
        ),
        "Listening": (
            ("sparkle", "smile", "none", 0.0, 0.0),
        ),
        "Thinking...": (
            ("curious", "wavy", "question", 0.65, -0.45),
        ),
        "Speaking": (
            ("happy_arc", "open_happy", "none", 0.0, -0.1),
        ),
        "Acting": (
            ("focused", "smirk", "bolt", 0.45, 0.15),
        ),
    }

    def _pick_state_expression(self, force: bool = False) -> None:
        pool = self._STATE_MOODS.get(self._status, self._STATE_MOODS["Idle"])
        if force:
            self._mood_idx = 0
        else:
            self._mood_idx = (self._mood_idx + 1) % len(pool)
        eyes, mouth, prop, gx, gy = pool[self._mood_idx % len(pool)]
        self._expr_eyes = eyes
        self._expr_mouth = mouth
        self._expr_prop = prop
        self._target_gaze_x = gx
        self._target_gaze_y = gy

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)

    def _tick(self) -> None:
        if self._style == "classic":
            speed = {
                "Idle": 0.06,
                "Connecting...": 0.24,
                "Listening": 0.18,
                "Thinking...": 0.30,
                "Speaking": 0.40,
                "Acting": 0.45,
            }.get(self._status, 0.15)
            self._t = (self._t + speed) % (2.0 * math.pi)
            self.update()
            return

        speed_map = {
            "Idle": (0.026, 0.32),
            "Connecting...": (0.095, 0.78),
            "Listening": (0.065, 0.72),
            "Thinking...": (0.115, 0.90),
            "Speaking": (0.145, 1.00),
            "Acting": (0.165, 1.00),
        }
        base_speed, target_energy = speed_map.get(self._status, (0.06, 0.65))
        if self._hovered:
            base_speed *= 1.3
            target_energy = min(1.0, target_energy + 0.18)

        now = time.monotonic()
        dt_scale = max(0.25, min(3.0, (now - self._last_tick_t) / 0.016))
        self._last_tick_t = now

        self._t = (self._t + base_speed * dt_scale) % (200.0 * math.pi)
        orbit_rate = {
            "Idle": 0.018,
            "Connecting...": 0.055,
            "Listening": 0.036,
            "Thinking...": 0.052,
            "Speaking": 0.048,
            "Acting": 0.088,
        }.get(self._status, 0.036)
        if self._hovered:
            orbit_rate *= 1.25
        self._orbit_phase = (self._orbit_phase + orbit_rate * dt_scale) % (200.0 * math.pi)

        # Smoothly blend state pose weights so switching states never teleports the 3 orbiting orbs
        blend_k = 1.0 - (0.88 ** dt_scale)
        self._think_blend += ((1.0 if self._status == "Thinking..." else 0.0) - self._think_blend) * blend_k
        self._act_blend += ((1.0 if self._status == "Acting" else 0.0) - self._act_blend) * blend_k
        self._speak_blend += ((1.0 if self._status == "Speaking" else 0.0) - self._speak_blend) * blend_k

        # Integrate each orbiting orb's own angle continuously (no discontinuous phase multipliers)
        base_rates = (1.0, 1.20, 1.40)
        think_rates = (1.0, 1.28, 1.56)
        act_rates = (1.25, -1.47, 1.69)
        speak_rates = (1.10, 1.28, 1.46)
        norm_w = max(0.0, 1.0 - self._think_blend - self._act_blend - self._speak_blend)
        for d_idx in range(3):
            w_rate = (
                norm_w * base_rates[d_idx]
                + self._think_blend * think_rates[d_idx]
                + self._act_blend * act_rates[d_idx]
                + self._speak_blend * speak_rates[d_idx]
            )
            self._orb_angles[d_idx] = (
                self._orb_angles[d_idx] + orbit_rate * w_rate * dt_scale
            ) % (2.0 * math.pi)

        self._spin = (self._spin + base_speed * 32.0 * dt_scale) % 360.0
        self._energy += (target_energy - self._energy) * (1.0 - (0.90 ** dt_scale))
        turbo_target = 1.0 if self._turbo else 0.0
        self._turbo_blend += (turbo_target - self._turbo_blend) * (1.0 - (0.86 ** dt_scale))

        # Record continuous trail history for the 3 orbiting orbs
        if self._style in ("ferrofluid", "armillary"):
            base_r = 16.0 + 1.3 * self._energy + (1.0 if self._hovered else 0.0)
            for d_idx in range(3):
                ox, oy, _, _ = self._orbit_orb_pose(d_idx, base_r, self._energy)
                trail = self._orb_trails[d_idx]
                trail.append((ox, oy))
                if len(trail) > 7:
                    del trail[:-7]

        t1, t2, t3 = self._PALETTES.get(self._status, self._PALETTES["Listening"])
        color_k = 1.0 - (0.88 ** dt_scale)
        for cur, tgt in ((self._c1, t1), (self._c2, t2), (self._c3, t3)):
            for i in range(3):
                cur[i] += (tgt[i] - cur[i]) * color_k

        # Companion face blink, gaze smoothing, and periodic mood micro-expressions
        self._gaze_x += (self._target_gaze_x - self._gaze_x) * 0.14
        self._gaze_y += (self._target_gaze_y - self._gaze_y) * 0.14
        if self._blink_phase >= 0.0:
            self._blink_phase += 0.14
            if self._blink_phase >= 1.0:
                self._blink_phase = -1.0
                self._blink = 0.0
                self._next_blink_t = now + (2.4 if self._status != "Idle" else 3.8)
            else:
                self._blink = math.sin(self._blink_phase * math.pi)
        elif now >= self._next_blink_t and self._expr_eyes not in ("happy_arc", "cool_shades", "dizzy"):
            self._blink_phase = 0.0

        if self._activity_mood_until > 0.0 and now >= self._activity_mood_until:
            self._activity_mood_until = 0.0
            self._pick_state_expression(force=True)

        self.update()

    def _paint_classic(self, painter: QPainter) -> None:
        """Lightweight classic orb (20 fps) for low-end laptops / battery saving."""
        color_map = {
            "Idle": QColor("#94a3b8"),
            "Connecting...": QColor("#fbbf24"),
            "Listening": QColor("#34d399"),
            "Thinking...": QColor("#818cf8"),
            "Speaking": QColor("#38bdf8"),
            "Acting": QColor("#c084fc"),
        }
        accent = color_map.get(self._status, QColor("#34d399"))
        pulse = (math.sin(self._t) + 1.0) / 2.0
        center = QPointF(28.0, 28.0)

        if self._status != "Idle":
            glow = QRadialGradient(center, 25.0)
            glow.setColorAt(0.25, QColor(accent.red(), accent.green(), accent.blue(), int(70 + 75 * pulse)))
            glow.setColorAt(1.0, QColor(0, 0, 0, 0))
            painter.setBrush(glow)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(center, 25.0, 25.0)

        shell = QRadialGradient(QPointF(22.0, 20.0), 22.0)
        shell.setColorAt(0.0, QColor(38, 43, 56, 245))
        shell.setColorAt(1.0, QColor(14, 16, 22, 248))
        painter.setBrush(shell)
        painter.setPen(QPen(QColor(255, 255, 255, 38), 1.2))
        painter.drawEllipse(center, 18.0, 18.0)

        if self._status != "Idle":
            ring_r = 10.0 + 5.5 * pulse
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), int(200 - 130 * pulse)), 1.8))
            painter.drawEllipse(center, ring_r, ring_r)

        core_r = 5.5 + (2.0 * pulse if self._status in ("Speaking", "Listening", "Acting", "Thinking...") else 0.0)
        core_grad = QRadialGradient(center, core_r + 1.5)
        core_grad.setColorAt(0.0, QColor(255, 255, 255, 240))
        core_grad.setColorAt(0.45, accent)
        core_grad.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 160))
        painter.setBrush(core_grad)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(center, core_r, core_r)

    def _paint_tesseract(self, p: QPainter) -> None:
        """Hyper-Crystal 4D Tesseract: floating wireframe hypercube with depth-sorted glow & diamond core."""
        cx, cy = 28.0, 28.0
        center = QPointF(cx, cy)
        e = self._energy
        pulse = (math.sin(self._t * 1.6) + 1.0) / 2.0

        c1 = QColor(int(self._c1[0]), int(self._c1[1]), int(self._c1[2]))
        c2 = QColor(int(self._c2[0]), int(self._c2[1]), int(self._c2[2]))
        c3 = QColor(int(self._c3[0]), int(self._c3[1]), int(self._c3[2]))

        # Subtle dark contrast halo + state-colored ambient glow (no circular sphere shell)
        halo = QRadialGradient(center, 27.0)
        halo.setColorAt(0.0, QColor(8, 11, 20, 165))
        halo.setColorAt(0.55, QColor(c1.red(), c1.green(), c1.blue(), int(40 + 65 * e)))
        halo.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setBrush(halo)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(center, 27.0, 27.0)

        # 4D rotation angles across XW, YZ, ZW, XY planes
        a_xw = self._t * 0.78
        a_yz = self._t * 0.54
        a_zw = self._t * 0.42 + 0.6
        a_xy = self._t * 0.28

        cxw, sxw = math.cos(a_xw), math.sin(a_xw)
        cyz, syz = math.cos(a_yz), math.sin(a_yz)
        czw, szw = math.cos(a_zw), math.sin(a_zw)
        cxy, sxy = math.cos(a_xy), math.sin(a_xy)

        scale = 26.5 + 2.2 * e + (1.5 if self._hovered else 0.0)
        d4, d3 = 2.65, 3.2

        projected: list[tuple[float, float, float]] = []
        for vx, vy, vz, vw in _TESS_VERTS:
            # Rotate XW
            x1 = vx * cxw - vw * sxw
            w1 = vx * sxw + vw * cxw
            # Rotate YZ
            y1 = vy * cyz - vz * syz
            z1 = vy * syz + vz * cyz
            # Rotate ZW
            z2 = z1 * czw - w1 * szw
            w2 = z1 * szw + w1 * czw
            # Rotate XY
            x2 = x1 * cxy - y1 * sxy
            y2 = x1 * sxy + y1 * cxy

            # 4D -> 3D -> 2D perspective projection
            s4 = 1.0 / (d4 - w2)
            x3, y3, z3 = x2 * s4, y2 * s4, z2 * s4
            s3 = 1.0 / (d3 - z3)
            px = cx + x3 * s3 * scale * 2.1
            py = cy + y3 * s3 * scale * 2.1
            depth = (w2 + z2) * 0.5  # range ~[-1.4, 1.4]
            projected.append((px, py, depth))

        # Depth-sort edges back-to-front
        edge_list: list[tuple[float, int, int]] = []
        for i, j in _TESS_EDGES:
            avg_d = (projected[i][2] + projected[j][2]) * 0.5
            edge_list.append((avg_d, i, j))
        edge_list.sort(key=lambda item: item[0])

        for avg_d, i, j in edge_list:
            t_depth = max(0.0, min(1.0, (avg_d + 1.1) / 2.2))
            if t_depth < 0.45:
                col = QColor(c2.red(), c2.green(), c2.blue(), int(70 + 85 * t_depth))
                width = 0.9
            elif t_depth < 0.78:
                col = QColor(c1.red(), c1.green(), c1.blue(), int(135 + 85 * t_depth))
                width = 1.35
            else:
                col = QColor(
                    min(255, int(c3.red() * 0.75 + 64)),
                    min(255, int(c3.green() * 0.75 + 64)),
                    min(255, int(c3.blue() * 0.75 + 64)),
                    int(200 + 50 * t_depth),
                )
                width = 1.85
                # Faint outer bloom for frontmost hyper-edges
                p.setPen(QPen(QColor(c3.red(), c3.green(), c3.blue(), 48), 3.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(projected[i][0], projected[i][1]), QPointF(projected[j][0], projected[j][1]))

            p.setPen(QPen(col, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(projected[i][0], projected[i][1]), QPointF(projected[j][0], projected[j][1]))

        # Inner rotating faceted 4-point diamond core
        star_r_outer = 4.6 + 2.6 * e * (0.65 + 0.35 * pulse)
        star_r_inner = star_r_outer * 0.38
        star_rot = self._t * 0.65
        star_path = QPainterPath()
        for k in range(8):
            ang = star_rot + k * (math.pi / 4.0)
            rr = star_r_outer if k % 2 == 0 else star_r_inner
            pt = QPointF(cx + math.cos(ang) * rr, cy + math.sin(ang) * rr)
            if k == 0:
                star_path.moveTo(pt)
            else:
                star_path.lineTo(pt)
        star_path.closeSubpath()

        core_grad = QRadialGradient(center, star_r_outer)
        core_grad.setColorAt(0.0, QColor(255, 255, 255, int(220 + 35 * e)))
        core_grad.setColorAt(0.55, QColor(c3.red(), c3.green(), c3.blue(), int(185 + 60 * e)))
        core_grad.setColorAt(1.0, QColor(c1.red(), c1.green(), c1.blue(), 90))
        p.setBrush(core_grad)
        p.setPen(QPen(QColor(255, 255, 255, 160), 0.7))
        p.drawPath(star_path)

        # Glowing pinpoint vertex sparks
        p.setPen(Qt.PenStyle.NoPen)
        for px, py, depth in projected:
            t_depth = max(0.0, min(1.0, (depth + 1.1) / 2.2))
            vr = 1.0 + 1.2 * t_depth
            va = int(110 + 140 * t_depth)
            p.setBrush(QColor(255, 255, 255, va) if t_depth > 0.72 else QColor(c3.red(), c3.green(), c3.blue(), va))
            p.drawEllipse(QPointF(px, py), vr, vr)

    def _paint_companion(self, p: QPainter) -> None:
        """Sylvan Face: minimalist OLED companion squircle with 100+ combinatoric expressions."""
        cx, cy = 28.0, 28.0
        center = QPointF(cx, cy)
        e = self._energy
        bob = math.sin(self._t * 2.2) * (1.1 if self._status != "Idle" else 0.5)

        c1 = QColor(int(self._c1[0]), int(self._c1[1]), int(self._c1[2]))
        c2 = QColor(int(self._c2[0]), int(self._c2[1]), int(self._c2[2]))
        c3 = QColor(int(self._c3[0]), int(self._c3[1]), int(self._c3[2]))

        eyes = self._expr_eyes
        mouth = self._expr_mouth
        prop = self._expr_prop
        if self._hovered and self._status == "Idle":
            eyes, mouth, prop = "happy_arc", "smile", "none"

        # 1. Soft ambient state glow
        aura = QRadialGradient(center, 27.5)
        aura.setColorAt(0.45, QColor(c1.red(), c1.green(), c1.blue(), int(55 + 85 * e)))
        aura.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setBrush(aura)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(center, 27.5, 27.5)

        # 2. Glossy OLED squircle visor
        visor = QRectF(cx - 21.5, cy - 21.5 + bob * 0.4, 43.0, 43.0)
        bg = QLinearGradient(visor.topLeft(), visor.bottomRight())
        bg.setColorAt(0.0, QColor(20, 26, 42, 252))
        bg.setColorAt(1.0, QColor(8, 10, 17, 254))
        p.setBrush(bg)
        rim = QConicalGradient(center, self._spin)
        rim.setColorAt(0.0, QColor(c3.red(), c3.green(), c3.blue(), 220 if self._hovered else 165))
        rim.setColorAt(0.5, QColor(c1.red(), c1.green(), c1.blue(), 190))
        rim.setColorAt(1.0, QColor(c3.red(), c3.green(), c3.blue(), 220 if self._hovered else 165))
        p.setPen(QPen(QBrush(rim), 1.6))
        p.drawRoundedRect(visor, 14.5, 14.5)

        # Subtle top glass reflection
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 22))
        p.drawRoundedRect(QRectF(visor.left() + 5, visor.top() + 3, visor.width() - 10, 10.0), 5.0, 5.0)

        gx = self._gaze_x * 2.4
        gy = self._gaze_y * 1.9 + bob * 0.5
        eye_y = cy - 3.0 + gy
        lx = cx - 7.8 + gx
        rx = cx + 7.8 + gx
        eye_col = QColor(
            min(255, int(c3.red() * 0.7 + 75)),
            min(255, int(c3.green() * 0.7 + 75)),
            min(255, int(c3.blue() * 0.7 + 75)),
            250,
        )
        blink_scale = max(0.08, 1.0 - 0.92 * self._blink)

        # 3. Subtle OLED eye glow halo (no blush)
        def _draw_eye(ex: float, ey: float, is_left: bool) -> None:
            if eyes not in ("dizzy", "sleepy", "cool_shades"):
                eglow = QRadialGradient(QPointF(ex, ey), 8.0)
                eglow.setColorAt(0.0, QColor(eye_col.red(), eye_col.green(), eye_col.blue(), 45))
                eglow.setColorAt(1.0, QColor(0, 0, 0, 0))
                p.setBrush(eglow)
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(ex, ey), 8.0, 8.0)

            if eyes == "happy_arc" or (eyes == "wink_left" and is_left) or (eyes == "wink_right" and not is_left):
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(eye_col, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                arc_r = QRectF(ex - 4.2, ey - 2.4, 8.4, 5.6)
                p.drawArc(arc_r, 15 * 16, 150 * 16)
                return
            if eyes == "star":
                star = QPainterPath()
                for k in range(8):
                    ang = self._t * 0.5 + k * (math.pi / 4.0)
                    rr = 4.6 if k % 2 == 0 else 1.8
                    pt = QPointF(ex + math.cos(ang) * rr, ey + math.sin(ang) * rr)
                    star.moveTo(pt) if k == 0 else star.lineTo(pt)
                star.closeSubpath()
                p.setBrush(QColor(253, 224, 71, 245))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawPath(star)
                return
            if eyes == "heart":
                h = QPainterPath()
                h.moveTo(ex, ey + 3.6)
                h.cubicTo(ex - 5.2, ey + 0.2, ex - 4.2, ey - 4.2, ex, ey - 1.5)
                h.cubicTo(ex + 4.2, ey - 4.2, ex + 5.2, ey + 0.2, ex, ey + 3.6)
                p.setBrush(QColor(244, 114, 182, 245))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawPath(h)
                return
            if eyes == "dizzy":
                p.setPen(QPen(QColor(252, 165, 165, 240), 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(ex - 3.0, ey - 3.0), QPointF(ex + 3.0, ey + 3.0))
                p.drawLine(QPointF(ex + 3.0, ey - 3.0), QPointF(ex - 3.0, ey + 3.0))
                return
            if eyes == "surprised":
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(eye_col, 1.9))
                p.drawEllipse(QPointF(ex, ey), 4.0, 4.4 * blink_scale)
                p.setBrush(eye_col)
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(ex, ey), 1.4, 1.4)
                return
            if eyes == "sleepy":
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(eye_col, 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(ex - 3.6, ey + 0.5), QPointF(ex + 3.6, ey + 0.5))
                return
            if eyes == "focused":
                p.setBrush(eye_col)
                p.setPen(Qt.PenStyle.NoPen)
                slant = 1.6 if is_left else -1.6
                poly = QPainterPath()
                poly.moveTo(ex - 3.8, ey - 2.4 - slant * 0.4)
                poly.lineTo(ex + 3.8, ey - 2.4 + slant * 0.4)
                poly.lineTo(ex + 3.4, ey + 2.8 * blink_scale)
                poly.lineTo(ex - 3.4, ey + 2.8 * blink_scale)
                poly.closeSubpath()
                p.drawPath(poly)
                return
            if eyes == "skeptical":
                p.setBrush(eye_col)
                p.setPen(Qt.PenStyle.NoPen)
                eh = (2.2 if is_left else 4.0) * blink_scale
                p.drawRoundedRect(QRectF(ex - 3.4, ey - eh, 6.8, eh * 2.0), 2.5, 2.5)
                return

            # Default / curious / sparkle rounded glowing pill eyes
            ew = 4.2 if not (eyes == "curious" and not is_left) else 3.1
            eh = (5.4 if not (eyes == "curious" and not is_left) else 3.8) * blink_scale
            p.setBrush(eye_col)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(ex - ew, ey - eh, ew * 2, eh * 2), ew, ew)
            if blink_scale > 0.45:
                p.setBrush(QColor(255, 255, 255, 235))
                p.drawEllipse(QPointF(ex - ew * 0.34, ey - eh * 0.40), 1.45, 1.45)
                p.setBrush(QColor(255, 255, 255, 175 if eyes == "sparkle" else 110))
                p.drawEllipse(QPointF(ex + ew * 0.34, ey + eh * 0.36), 0.9, 0.9)

        if eyes == "cool_shades":
            p.setBrush(QColor(15, 23, 42, 245))
            p.setPen(QPen(c3, 1.4))
            p.drawRoundedRect(QRectF(lx - 5.2, eye_y - 3.8, 10.4, 7.0), 2.5, 2.5)
            p.drawRoundedRect(QRectF(rx - 5.2, eye_y - 3.8, 10.4, 7.0), 2.5, 2.5)
            p.drawLine(QPointF(lx + 5.2, eye_y - 1.0), QPointF(rx - 5.2, eye_y - 1.0))
            p.setPen(QPen(QColor(255, 255, 255, 160), 1.1))
            p.drawLine(QPointF(lx - 3.0, eye_y - 2.0), QPointF(lx + 0.5, eye_y + 1.5))
            p.drawLine(QPointF(rx - 3.0, eye_y - 2.0), QPointF(rx + 0.5, eye_y + 1.5))
        else:
            _draw_eye(lx, eye_y, True)
            _draw_eye(rx, eye_y, False)

        # 5. Expressive Mouth (lip-syncs dynamically when Speaking)
        mx = cx + gx * 0.5
        my = cy + 8.5 + gy * 0.45
        p.setPen(QPen(eye_col, 1.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)

        active_mouth = mouth
        if self._status == "Speaking":
            open_amt = (math.sin(self._t * 1.9) + 1.0) * 0.5
            depth = 1.8 + open_amt * 2.8
            mpath = QPainterPath()
            mpath.moveTo(mx - 4.6, my - 0.8)
            mpath.quadTo(mx, my + depth, mx + 4.6, my - 0.8)
            mpath.quadTo(mx, my + depth * 0.25, mx - 4.6, my - 0.8)
            p.setBrush(QColor(eye_col.red(), eye_col.green(), eye_col.blue(), int(40 + 45 * open_amt)))
            p.drawPath(mpath)
        elif active_mouth == "open_happy":
            mpath = QPainterPath()
            mpath.moveTo(mx - 4.8, my - 1.0)
            mpath.quadTo(mx, my + 4.8, mx + 4.8, my - 1.0)
            mpath.closeSubpath()
            p.setBrush(QColor(eye_col.red(), eye_col.green(), eye_col.blue(), 65))
            p.drawPath(mpath)
        elif active_mouth == "cat_w":
            mpath = QPainterPath()
            mpath.moveTo(mx - 5.0, my - 0.5)
            mpath.quadTo(mx - 2.5, my + 3.0, mx, my + 0.2)
            mpath.quadTo(mx + 2.5, my + 3.0, mx + 5.0, my - 0.5)
            p.drawPath(mpath)
        elif active_mouth in ("o_small", "surprised_o", "whistle", "yawn"):
            r_x = 2.6 if active_mouth == "o_small" else (3.2 if active_mouth in ("surprised_o", "yawn") else 1.7)
            r_y = 2.2 if active_mouth == "o_small" else (3.5 if active_mouth in ("surprised_o", "yawn") else 1.7)
            p.setBrush(QColor(eye_col.red(), eye_col.green(), eye_col.blue(), 55) if active_mouth in ("surprised_o", "yawn") else Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(mx, my + 0.5), r_x, r_y)
        elif active_mouth == "wavy":
            mpath = QPainterPath()
            mpath.moveTo(mx - 5.0, my + 0.5)
            mpath.quadTo(mx - 2.5, my - 2.0, mx, my + 0.5)
            mpath.quadTo(mx + 2.5, my + 3.0, mx + 5.0, my + 0.5)
            p.drawPath(mpath)
        elif active_mouth == "smirk":
            mpath = QPainterPath()
            mpath.moveTo(mx - 3.8, my + 0.8)
            mpath.quadTo(mx + 1.2, my + 1.8, mx + 4.5, my - 1.5)
            p.drawPath(mpath)
        elif active_mouth == "line_focused":
            p.drawLine(QPointF(mx - 4.0, my + 0.5), QPointF(mx + 4.0, my + 0.5))
        else:
            mpath = QPainterPath()
            mpath.moveTo(mx - 4.6, my - 0.6)
            mpath.quadTo(mx, my + 3.4, mx + 4.6, my - 0.6)
            p.drawPath(mpath)

        # 6. Floating Micro-Props (music, question, bolt, zzz, sweat, sparkle)
        if prop in ("music", "question", "bolt", "zzz", "sweat", "sparkle"):
            px, py = cx + 17.5, cy - 17.5 + math.sin(self._t * 3.0) * 1.5
            glyph = {
                "music": "♪",
                "question": "?",
                "bolt": "",
                "zzz": "z",
                "sweat": "•",
                "sparkle": "✦",
            }[prop]
            g_col = {
                "music": QColor(103, 232, 249, 245),
                "question": QColor(196, 181, 253, 245),
                "bolt": QColor(253, 224, 71, 245),
                "zzz": QColor(148, 163, 184, 220),
                "sweat": QColor(96, 165, 250, 240),
                "sparkle": QColor(253, 224, 71, 245),
            }[prop]
            f = p.font()
            f.setPixelSize(11)
            f.setBold(True)
            p.setFont(f)
            p.setPen(g_col)
            if prop == "bolt":
                bolt = QPainterPath()
                for i, (bx, by) in enumerate(((1.5, -6.0), (-3.5, 0.8), (-0.2, 0.8), (-1.5, 6.0), (3.5, -0.8), (0.2, -0.8))):
                    (bolt.moveTo if i == 0 else bolt.lineTo)(QPointF(px + bx, py + by))
                bolt.closeSubpath()
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(g_col)
                p.drawPath(bolt)
            else:
                p.drawText(QRectF(px - 6, py - 6, 12, 12), Qt.AlignmentFlag.AlignCenter, glyph)

    @staticmethod
    def _lerp_color(a: QColor, b: QColor, t: float) -> QColor:
        t = max(0.0, min(1.0, t))
        return QColor(
            int(a.red() + (b.red() - a.red()) * t),
            int(a.green() + (b.green() - a.green()) * t),
            int(a.blue() + (b.blue() - a.blue()) * t),
            int(a.alpha() + (b.alpha() - a.alpha()) * t),
        )

    def _orbit_orb_pose(
        self, d_idx: int, base_r: float, e: float
    ) -> tuple[float, float, float, float]:
        """Return smoothly blended (ox, oy, z, size_scale) using continuous per-orb angles."""
        ang = self._orb_angles[d_idx]
        phase = self._orbit_phase
        tb = self._think_blend
        ab = self._act_blend
        sb = self._speak_blend
        nb = max(0.0, 1.0 - tb - ab - sb)

        # Normal / Idle / Listening / Connecting pose
        amp_n = 1.6 if self._status != "Idle" else 0.9
        dist_n = min(23.2, base_r + 3.4 + amp_n * math.sin(phase * 1.6 + d_idx))
        lx_n = math.cos(ang) * dist_n
        ly_n = math.sin(ang) * dist_n * 0.82
        tilt_n = 0.22 * (d_idx - 1)
        cn, sn = math.cos(tilt_n), math.sin(tilt_n)
        ox_n, oy_n = lx_n * cn - ly_n * sn, lx_n * sn + ly_n * cn
        z_n = math.sin(ang)
        sz_n = 0.86 + 0.22 * z_n

        # Thinking pose: 3D atomic / gyroscopic weave across 3 tilted planes
        rx_t = min(23.2, base_r + 5.2 + 0.9 * math.sin(phase * 1.4 + d_idx))
        ry_t = 9.2 + 1.4 * math.cos(phase * 0.9 + d_idx)
        lx_t = math.cos(ang) * rx_t
        ly_t = math.sin(ang) * ry_t
        tilt_t = d_idx * (math.pi / 3.0) + phase * 0.08
        ct, st = math.cos(tilt_t), math.sin(tilt_t)
        ox_t, oy_t = lx_t * ct - ly_t * st, lx_t * st + ly_t * ct
        z_t = math.sin(ang)
        sz_t = 0.88 + 0.28 * z_t

        # Acting pose: high-energy slingshot vortex with sharp radial bursts
        burst = abs(math.sin(phase * 2.4 + d_idx * 1.05))
        dist_a = min(23.6, base_r + 2.4 + 4.4 * burst)
        squash_a = 0.86 + 0.14 * math.sin(phase * 1.8 + d_idx)
        ox_a = math.cos(ang) * dist_a
        oy_a = math.sin(ang) * dist_a * squash_a
        z_a = math.sin(ang + 0.35 * d_idx)
        sz_a = 0.95 + 0.32 * burst + 0.14 * z_a

        # Speaking pose: rhythmic voice-reactive elliptical bounce
        bounce = math.sin(phase * 3.1 + d_idx * 2.0944)
        dist_s = min(23.4, base_r + 3.6 + 2.2 * bounce)
        ox_s = math.cos(ang) * dist_s
        oy_s = math.sin(ang) * dist_s * 0.84
        z_s = math.sin(ang)
        sz_s = 0.92 + 0.22 * z_s + 0.12 * abs(bounce)

        w_sum = max(1e-6, nb + tb + ab + sb)
        ox = (nb * ox_n + tb * ox_t + ab * ox_a + sb * ox_s) / w_sum
        oy = (nb * oy_n + tb * oy_t + ab * oy_a + sb * oy_s) / w_sum
        z = (nb * z_n + tb * z_t + ab * z_a + sb * z_s) / w_sum
        size_scale = (nb * sz_n + tb * sz_t + ab * sz_a + sb * sz_s) / w_sum
        return ox, oy, z, size_scale

    def _paint_orbit_orbs(
        self,
        p: QPainter,
        cx: float,
        cy: float,
        base_r: float,
        e: float,
        c1: QColor,
        c3: QColor,
        front: bool,
    ) -> None:
        """Draw the 3 orbiting satellite orbs (split into back/front passes for 3D depth)."""
        tb = self._turbo_blend
        # Yellowish-gold palette when Turbo is ON; state palette when Turbo is OFF
        turbo_core = QColor(255, 250, 205, 255)
        turbo_mid = QColor(253, 224, 71, 250)   # warm electric yellow (#fde047)
        turbo_edge = QColor(245, 158, 11, 235)  # amber gold (#f59e0b)

        core_col = self._lerp_color(QColor(255, 255, 255, 240), turbo_core, tb)
        mid_col = self._lerp_color(c3, turbo_mid, tb)
        edge_col = self._lerp_color(c1, turbo_edge, tb)

        is_idle = self._status == "Idle" and not self._hovered
        vis_alpha = 0.58 if is_idle else 1.0
        max_trail = 6 if self._act_blend > 0.3 else (5 if self._think_blend > 0.3 else 3)

        p.setPen(Qt.PenStyle.NoPen)
        for d_idx in range(3):
            ox, oy, z, size_scale = self._orbit_orb_pose(d_idx, base_r, e)
            if (z >= 0.0) != front:
                continue

            depth_alpha = vis_alpha * (0.72 + 0.28 * max(-1.0, min(1.0, z)))
            dx = cx + ox
            dy = cy + oy
            dr = (1.7 + 0.65 * e) * size_scale
            if is_idle:
                dr *= 0.85

            # Tapered comet / motion trail from actual continuous recent positions
            trail = self._orb_trails[d_idx]
            if len(trail) > 1:
                pts = trail[-(max_trail + 1):-1]
                n_pts = len(pts)
                for i, (tx_off, ty_off) in enumerate(pts):
                    frac = (i + 1) / (n_pts + 1)
                    t_alpha = int((125 if self._act_blend > 0.3 else 95) * (frac ** 1.7) * depth_alpha)
                    tr = max(0.55, dr * (0.32 + 0.52 * frac))
                    p.setBrush(QColor(mid_col.red(), mid_col.green(), mid_col.blue(), t_alpha))
                    p.drawEllipse(QPointF(cx + tx_off, cy + ty_off), tr, tr)

            # Soft outer glow halo around the orbiting orb
            halo_r = dr * 2.25
            halo_alpha = int((105 if tb > 0.5 else 82) * depth_alpha)
            hg = QRadialGradient(QPointF(dx, dy), halo_r)
            hg.setColorAt(0.0, QColor(mid_col.red(), mid_col.green(), mid_col.blue(), halo_alpha))
            hg.setColorAt(0.55, QColor(edge_col.red(), edge_col.green(), edge_col.blue(), halo_alpha // 3))
            hg.setColorAt(1.0, QColor(edge_col.red(), edge_col.green(), edge_col.blue(), 0))
            p.setBrush(hg)
            p.drawEllipse(QPointF(dx, dy), halo_r, halo_r)

            # Glossy orb body
            dg = QRadialGradient(QPointF(dx - dr * 0.28, dy - dr * 0.28), dr * 1.25)
            dg.setColorAt(0.0, QColor(core_col.red(), core_col.green(), core_col.blue(), int(245 * depth_alpha)))
            dg.setColorAt(0.52, QColor(mid_col.red(), mid_col.green(), mid_col.blue(), int(240 * depth_alpha)))
            dg.setColorAt(1.0, QColor(edge_col.red(), edge_col.green(), edge_col.blue(), int(220 * depth_alpha)))
            p.setBrush(dg)
            p.drawEllipse(QPointF(dx, dy), dr, dr)

    def _paint_ferrofluid(self, p: QPainter) -> None:
        """Ferrofluid: living liquid-metal mercury silhouette reacting to magnetic spikes & state."""
        cx, cy = 28.0, 28.0
        center = QPointF(cx, cy)
        e = self._energy

        c1 = QColor(int(self._c1[0]), int(self._c1[1]), int(self._c1[2]))
        c2 = QColor(int(self._c2[0]), int(self._c2[1]), int(self._c2[2]))
        c3 = QColor(int(self._c3[0]), int(self._c3[1]), int(self._c3[2]))

        # 1. Magnetic aura glow
        aura = QRadialGradient(center, 27.5)
        aura.setColorAt(0.35, QColor(c1.red(), c1.green(), c1.blue(), int(55 + 95 * e)))
        aura.setColorAt(0.75, QColor(c2.red(), c2.green(), c2.blue(), int(25 + 45 * e)))
        aura.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setBrush(aura)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(center, 27.5, 27.5)

        # 2. Morphing 64-point polar ferrofluid contour
        base_r = 16.0 + 1.3 * e + (1.0 if self._hovered else 0.0)
        spike_amp = 0.6 + 3.2 * e + (0.7 if self._hovered else 0.0)
        if self._status == "Acting":
            spike_amp += 0.65 * abs(math.sin(self._t * 2.2))

        # Back pass of the 3 orbiting satellite orbs (pass behind the main orb for 3D depth)
        self._paint_orbit_orbs(p, cx, cy, base_r, e, c1, c3, front=False)

        # Subtle state-specific orbital ring behind/around the sphere
        if self._status == "Thinking...":
            ring_col = self._lerp_color(c3, QColor(253, 224, 71), self._turbo_blend * 0.55)
            p.save()
            p.translate(center)
            for r_idx in range(3):
                p.save()
                p.rotate(r_idx * 60.0 + math.degrees(self._orbit_phase * 0.08))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(ring_col.red(), ring_col.green(), ring_col.blue(), 42), 0.75))
                p.drawEllipse(QPointF(0.0, 0.0), base_r + 5.1, 9.6)
                p.restore()
            p.restore()
        elif self._status == "Acting":
            arc_col = self._lerp_color(c3, QColor(253, 224, 71), self._turbo_blend * 0.7)
            arc_rect = QRectF(cx - (base_r + 4.4), cy - (base_r + 4.4), (base_r + 4.4) * 2, (base_r + 4.4) * 2)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(arc_col.red(), arc_col.green(), arc_col.blue(), 120), 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(arc_rect, int(self._spin * 1.8 * 16), 55 * 16)
            p.drawArc(arc_rect, int((self._spin * 1.8 + 180) * 16), 55 * 16)

        steps = 64
        blob = QPainterPath()
        for i in range(steps):
            ang = (i / steps) * (2.0 * math.pi)
            h1 = math.sin(ang * 3.0 + self._t * 1.1) * 0.42
            h2 = math.sin(ang * 5.0 - self._t * 1.7) * 0.34
            h3 = math.cos(ang * 7.0 + self._t * 2.3) * 0.24
            r = base_r + spike_amp * (h1 + h2 + h3)
            pt = QPointF(cx + math.cos(ang) * r, cy + math.sin(ang) * r)
            if i == 0:
                blob.moveTo(pt)
            else:
                blob.lineTo(pt)
        blob.closeSubpath()

        # 3. Liquid-mercury metallic gradient fill + Fresnel rim
        metal = QRadialGradient(QPointF(cx - 5.0, cy - 6.0), base_r * 1.5)
        metal.setColorAt(0.0, QColor(34, 42, 64, 254))
        metal.setColorAt(0.55, QColor(12, 16, 28, 255))
        metal.setColorAt(0.88, QColor(c1.red() // 2 + 15, c1.green() // 2 + 15, c1.blue() // 2 + 25, 255))
        metal.setColorAt(1.0, QColor(c3.red(), c3.green(), c3.blue(), 240))

        rim = QConicalGradient(center, self._spin)
        rim.setColorAt(0.0, QColor(c3.red(), c3.green(), c3.blue(), 235))
        rim.setColorAt(0.45, QColor(c1.red(), c1.green(), c1.blue(), 165))
        rim.setColorAt(0.75, QColor(c2.red(), c2.green(), c2.blue(), 195))
        rim.setColorAt(1.0, QColor(c3.red(), c3.green(), c3.blue(), 235))

        p.setBrush(metal)
        p.setPen(QPen(QBrush(rim), 1.5))
        p.drawPath(blob)

        # 4. Clipped inner breathing core + liquid chrome specular highlights
        p.save()
        p.setClipPath(blob)
        p.setPen(Qt.PenStyle.NoPen)

        pulse = (math.sin(self._t * 1.8) + 1.0) * 0.5
        core_r = 6.2 + 3.4 * e * (0.65 + 0.35 * pulse)
        inner_core = QRadialGradient(center, core_r)
        inner_core.setColorAt(0.0, QColor(c3.red(), c3.green(), c3.blue(), int(55 + 65 * e)))
        inner_core.setColorAt(0.55, QColor(c1.red(), c1.green(), c1.blue(), int(28 + 38 * e)))
        inner_core.setColorAt(1.0, QColor(c2.red(), c2.green(), c2.blue(), 0))
        p.setBrush(inner_core)
        p.drawEllipse(center, core_r, core_r)

        spec = QRadialGradient(QPointF(cx - 5.5, cy - 6.5), 11.0)
        spec.setColorAt(0.0, QColor(255, 255, 255, 200 if self._hovered else 160))
        spec.setColorAt(0.5, QColor(c3.red(), c3.green(), c3.blue(), 68))
        spec.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(spec)
        p.drawEllipse(QPointF(cx - 5.0, cy - 6.0), 10.5, 6.2)

        bounce = QRadialGradient(QPointF(cx + 7.0, cy + 7.5), 9.0)
        bounce.setColorAt(0.0, QColor(c2.red(), c2.green(), c2.blue(), int(95 + 75 * e)))
        bounce.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setBrush(bounce)
        p.drawEllipse(QPointF(cx + 7.0, cy + 7.5), 9.0, 6.0)
        p.restore()

        # 5. Front pass of the 3 orbiting satellite orbs (pass in front of the main orb)
        self._paint_orbit_orbs(p, cx, cy, base_r, e, c1, c3, front=True)

    def _paint_armillary(self, p: QPainter) -> None:
        """Orrery (Gilded Tourbillon): haute-horlogerie sapphire chamber, gimbal rings, faceted diamond & 3 jewel satellites."""
        cx, cy = 28.0, 28.0
        center = QPointF(cx, cy)
        e = self._energy
        tb = self._turbo_blend
        pulse = (math.sin(self._t * 1.65) + 1.0) * 0.5

        c1 = QColor(int(self._c1[0]), int(self._c1[1]), int(self._c1[2]))
        c2 = QColor(int(self._c2[0]), int(self._c2[1]), int(self._c2[2]))
        c3 = QColor(int(self._c3[0]), int(self._c3[1]), int(self._c3[2]))

        # Champagne gold in normal mode, molten electric yellow-gold in Turbo mode
        gold_hi = self._lerp_color(QColor(248, 228, 178), QColor(255, 246, 176), tb)
        gold_mid = self._lerp_color(QColor(208, 168, 92), QColor(250, 204, 21), tb)
        gold_deep = self._lerp_color(QColor(118, 86, 38), QColor(180, 110, 16), tb)

        # 1. Soft atmospheric champagne + state aura
        aura = QRadialGradient(center, 27.2)
        aura.setColorAt(0.32, QColor(c1.red(), c1.green(), c1.blue(), int(42 + 78 * e)))
        aura.setColorAt(0.66, QColor(gold_mid.red(), gold_mid.green(), gold_mid.blue(), int(22 + 34 * tb + 18 * e)))
        aura.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setBrush(aura)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(center, 27.2, 27.2)

        base_r = 16.0 + 1.1 * e + (0.8 if self._hovered else 0.0)
        # Back pass of the 3 orbiting jewel satellites
        self._paint_orbit_orbs(p, cx, cy, base_r, e, c1, c3, front=False)

        # 2. Outer machined chronograph ring with brushed conical sheen
        bezel_r = 18.6 + (0.5 if self._hovered else 0.0)
        bezel_rect = QRectF(cx - bezel_r, cy - bezel_r, bezel_r * 2.0, bezel_r * 2.0)
        bezel_grad = QConicalGradient(center, -self._spin * 0.55)
        bezel_grad.setColorAt(0.0, QColor(gold_hi.red(), gold_hi.green(), gold_hi.blue(), 245))
        bezel_grad.setColorAt(0.22, QColor(gold_deep.red(), gold_deep.green(), gold_deep.blue(), 220))
        bezel_grad.setColorAt(0.50, QColor(gold_hi.red(), gold_hi.green(), gold_hi.blue(), 235))
        bezel_grad.setColorAt(0.78, QColor(gold_deep.red(), gold_deep.green(), gold_deep.blue(), 210))
        bezel_grad.setColorAt(1.0, QColor(gold_hi.red(), gold_hi.green(), gold_hi.blue(), 245))

        # Deep smoked-sapphire / obsidian interior
        chamber_r = bezel_r - 1.5
        chamber = QRadialGradient(QPointF(cx - 4.5, cy - 5.5), chamber_r * 1.45)
        chamber.setColorAt(0.0, QColor(28, 34, 52, 250))
        chamber.setColorAt(0.52, QColor(11, 14, 24, 254))
        chamber.setColorAt(0.88, QColor(6, 7, 13, 255))
        chamber.setColorAt(1.0, QColor(18, 16, 22, 255))
        p.setBrush(chamber)
        p.setPen(QPen(QBrush(bezel_grad), 1.9))
        p.drawEllipse(bezel_rect)

        # Crisp inner pinstripe chapter ring
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(gold_hi.red(), gold_hi.green(), gold_hi.blue(), 88), 0.7))
        p.drawEllipse(center, chamber_r - 1.6, chamber_r - 1.6)

        # 3. 12 razor-sharp horology dial indices (cardinal ticks longer & brighter)
        tick_spin = self._t * (0.18 if self._status != "Acting" else 0.75)
        for i in range(12):
            ang = tick_spin + i * (math.pi / 6.0)
            is_cardinal = (i % 3 == 0)
            r_out = chamber_r - 0.5
            r_in = r_out - (3.0 if is_cardinal else 1.7)
            alpha = 215 if is_cardinal else int(115 + 55 * pulse)
            tick_col = gold_hi if is_cardinal else gold_mid
            p.setPen(QPen(QColor(tick_col.red(), tick_col.green(), tick_col.blue(), alpha), 1.15 if is_cardinal else 0.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(
                QPointF(cx + math.cos(ang) * r_in, cy + math.sin(ang) * r_in),
                QPointF(cx + math.cos(ang) * r_out, cy + math.sin(ang) * r_out),
            )

        # 4. Internal state nebula breath inside the sapphire chamber
        p.save()
        clip = QPainterPath()
        clip.addEllipse(QRectF(cx - chamber_r, cy - chamber_r, chamber_r * 2.0, chamber_r * 2.0))
        p.setClipPath(clip)

        nebula_r = 9.5 + 3.2 * e * (0.7 + 0.3 * pulse)
        nebula = QRadialGradient(center, nebula_r)
        nebula.setColorAt(0.0, QColor(c3.red(), c3.green(), c3.blue(), int(95 + 85 * e)))
        nebula.setColorAt(0.55, QColor(c1.red(), c1.green(), c1.blue(), int(48 + 52 * e)))
        nebula.setColorAt(1.0, QColor(c2.red(), c2.green(), c2.blue(), 0))
        p.setBrush(nebula)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(center, nebula_r, nebula_r)

        # 5. Back halves of two interlocking 3D gimbal rings
        g_speed = 1.0 + 0.9 * self._think_blend + 1.8 * self._act_blend
        gimbal_specs = (
            (13.2, 6.2 + 1.6 * self._think_blend, 28.0 + self._spin * 0.65 * g_speed, gold_hi, 1.15),
            (11.4, 5.2 + 1.2 * self._act_blend, -46.0 - self._spin * 0.85 * g_speed, c3, 1.0),
        )
        for rx, ry, rot_deg, gcol, gw in gimbal_specs:
            p.save()
            p.translate(center)
            p.rotate(rot_deg)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(gcol.red(), gcol.green(), gcol.blue(), 95), gw))
            p.drawArc(QRectF(-rx, -ry, rx * 2.0, ry * 2.0), 180 * 16, 180 * 16)
            p.restore()

        # 6. Central precision cut-diamond solitaire (real 8-facet directional sheen)
        diam_r = 5.4 + 1.6 * e * (0.65 + 0.35 * pulse)
        diam_rot = self._t * (0.45 if self._status != "Acting" else 1.35)
        light_x, light_y = -0.65, -0.76  # upper-left studio key light
        for f_idx in range(8):
            a0 = diam_rot + f_idx * (math.pi / 4.0)
            a1 = a0 + (math.pi / 4.0)
            mid = (a0 + a1) * 0.5
            ndotl = max(0.0, math.cos(mid) * light_x + math.sin(mid) * light_y)
            # Crisp alternating facet contrast like a real cut gemstone
            facet_base = self._lerp_color(c1, QColor(255, 255, 255), 0.25 + 0.72 * ndotl)
            if f_idx % 2 == 1:
                facet_base = self._lerp_color(facet_base, c3, 0.45)
            facet_base.setAlpha(235 if self._status != "Idle" else 205)

            tri = QPainterPath()
            tri.moveTo(center)
            tri.lineTo(QPointF(cx + math.cos(a0) * diam_r, cy + math.sin(a0) * diam_r))
            tri.lineTo(QPointF(cx + math.cos(a1) * diam_r, cy + math.sin(a1) * diam_r))
            tri.closeSubpath()
            p.setBrush(facet_base)
            p.setPen(QPen(QColor(255, 255, 255, 110), 0.4))
            p.drawPath(tri)

        # Bright center crown glint
        crown_r = diam_r * 0.42
        crown = QPainterPath()
        for k in range(8):
            ang = diam_rot + k * (math.pi / 4.0) + (math.pi / 8.0)
            pt = QPointF(cx + math.cos(ang) * crown_r, cy + math.sin(ang) * crown_r)
            crown.moveTo(pt) if k == 0 else crown.lineTo(pt)
        crown.closeSubpath()
        p.setBrush(QColor(255, 255, 255, int(195 + 55 * pulse)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawPath(crown)

        # 7. Front halves of the two interlocking 3D gimbal rings (passing over the diamond)
        for rx, ry, rot_deg, gcol, gw in gimbal_specs:
            p.save()
            p.translate(center)
            p.rotate(rot_deg)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(gcol.red(), gcol.green(), gcol.blue(), 225), gw))
            p.drawArc(QRectF(-rx, -ry, rx * 2.0, ry * 2.0), 0, 180 * 16)
            p.restore()

        # 8. Domed sapphire crystal top-left reflection crescent
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 92 if self._hovered else 68), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(QRectF(cx - chamber_r + 2.6, cy - chamber_r + 2.6, (chamber_r - 2.6) * 2.0, (chamber_r - 2.6) * 2.0), 108 * 16, 62 * 16)
        p.restore()

        # 9. Front pass of the 3 orbiting jewel satellites
        self._paint_orbit_orbs(p, cx, cy, base_r, e, c1, c3, front=True)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._style == "armillary":
            self._paint_armillary(p)
            return
        if self._style == "classic":
            self._paint_classic(p)
            return
        if self._style == "ferrofluid":
            self._paint_ferrofluid(p)
            return
        if self._style == "companion":
            self._paint_companion(p)
            return
        if self._style == "tesseract":
            self._paint_tesseract(p)
            return

        cx, cy = 28.0, 28.0
        center = QPointF(cx, cy)
        sphere_r = 19.5
        e = self._energy
        pulse = (math.sin(self._t * 1.4) + 1.0) / 2.0
        pulse2 = (math.sin(self._t * 2.5 + 1.2) + 1.0) / 2.0

        c1 = QColor(int(self._c1[0]), int(self._c1[1]), int(self._c1[2]))
        c2 = QColor(int(self._c2[0]), int(self._c2[1]), int(self._c2[2]))
        c3 = QColor(int(self._c3[0]), int(self._c3[1]), int(self._c3[2]))

        # 1. Soft multi-hue ambient outer bloom
        aura_r = 26.5 + 1.2 * pulse * e
        aura = QRadialGradient(center, aura_r)
        aura.setColorAt(0.38, QColor(c1.red(), c1.green(), c1.blue(), int(55 + 95 * e * (0.65 + 0.35 * pulse))))
        aura.setColorAt(0.70, QColor(c2.red(), c2.green(), c2.blue(), int(28 + 50 * e * pulse2)))
        aura.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setBrush(aura)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(center, aura_r, aura_r)

        # 2. Clipped 3D obsidian glass sphere interior
        sphere_rect = QRectF(cx - sphere_r, cy - sphere_r, sphere_r * 2, sphere_r * 2)
        clip = QPainterPath()
        clip.addEllipse(sphere_rect)

        p.save()
        p.setClipPath(clip)

        # Deep concave obsidian-indigo glass backdrop
        base = QRadialGradient(QPointF(cx - 5.5, cy - 6.5), sphere_r * 1.55)
        base.setColorAt(0.0, QColor(24, 30, 50, 252))
        base.setColorAt(0.58, QColor(10, 13, 24, 254))
        base.setColorAt(1.0, QColor(4, 6, 12, 255))
        p.setBrush(base)
        p.drawEllipse(sphere_rect)

        # Soft internal plasma nebula blobs
        orbit = 4.6 + 3.8 * e
        blobs = (
            (cx + math.cos(self._t * 1.15) * orbit, cy + math.sin(self._t * 1.55) * orbit, 15.0 + 2.5 * pulse, c1, int(145 + 75 * e)),
            (cx + math.cos(-self._t * 0.95 + 2.1) * (orbit * 1.1), cy + math.sin(-self._t * 1.35 + 2.1) * (orbit * 0.9), 14.0 + 2.2 * pulse2, c2, int(130 + 80 * e)),
        )
        for bx, by, br, bc, alpha in blobs:
            bg = QRadialGradient(QPointF(bx, by), br)
            bg.setColorAt(0.0, QColor(bc.red(), bc.green(), bc.blue(), alpha))
            bg.setColorAt(0.55, QColor(bc.red(), bc.green(), bc.blue(), alpha // 3))
            bg.setColorAt(1.0, QColor(bc.red(), bc.green(), bc.blue(), 0))
            p.setBrush(bg)
            p.drawEllipse(QPointF(bx, by), br, br)

        # Flowing luminous aurora silk ribbons (Siri/AI wave feel)
        for ribbon_i, (r_col, freq, amp, phase_off, width) in enumerate((
            (c1, 0.20, 4.2 + 3.2 * e, 0.0, 2.8),
            (c2, 0.25, 3.6 + 3.8 * e, 2.1, 2.2),
            (c3, 0.30, 2.8 + 2.6 * e, 4.2, 1.5),
        )):
            path = QPainterPath()
            steps = 20
            for s in range(steps + 1):
                u = s / steps
                px = (cx - sphere_r) + u * (sphere_r * 2)
                env = math.sin(u * math.pi)
                py = cy + math.sin(u * 5.2 + self._t * (1.8 + 0.4 * ribbon_i) + phase_off) * amp * env
                if s == 0:
                    path.moveTo(px, py)
                else:
                    path.lineTo(px, py)
            grad = QLinearGradient(cx - sphere_r, cy, cx + sphere_r, cy)
            grad.setColorAt(0.0, QColor(r_col.red(), r_col.green(), r_col.blue(), 20))
            grad.setColorAt(0.5, QColor(r_col.red(), r_col.green(), r_col.blue(), int(170 + 75 * e)))
            grad.setColorAt(1.0, QColor(c3.red(), c3.green(), c3.blue(), 35))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QBrush(grad), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPath(path)

        # Bright luminous heart glow
        core_r = 4.0 + 3.2 * e * (0.6 + 0.4 * pulse)
        core = QRadialGradient(center, core_r * 1.9)
        core.setColorAt(0.0, QColor(255, 255, 255, int(195 + 55 * e)))
        core.setColorAt(0.40, QColor(c3.red(), c3.green(), c3.blue(), int(150 + 85 * e)))
        core.setColorAt(1.0, QColor(c1.red(), c1.green(), c1.blue(), 0))
        p.setBrush(core)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(center, core_r * 1.9, core_r * 1.9)

        # Tiny orbiting starlight glints inside the glass
        for g_idx in range(3):
            ang = self._t * (1.3 + 0.35 * g_idx) + g_idx * 2.094
            rad = 8.0 + 4.5 * math.sin(self._t * 0.8 + g_idx)
            gx = cx + math.cos(ang) * rad
            gy = cy + math.sin(ang) * rad * 0.72
            ga = int((110 + 120 * ((math.sin(self._t * 3.0 + g_idx * 1.7) + 1.0) / 2.0)) * e)
            p.setBrush(QColor(255, 255, 255, ga))
            p.drawEllipse(QPointF(gx, gy), 1.25, 1.25)

        # Bottom-right internal caustic bounce light
        caustic = QRadialGradient(QPointF(cx + 8.0, cy + 9.0), 10.0)
        caustic.setColorAt(0.0, QColor(c2.red(), c2.green(), c2.blue(), int(70 + 60 * e)))
        caustic.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setBrush(caustic)
        p.drawEllipse(QPointF(cx + 8.0, cy + 9.0), 10.0, 7.0)

        # Top-left glossy glass lens reflection crescent
        spec = QRadialGradient(QPointF(cx - 6.5, cy - 9.5), 11.5)
        spec.setColorAt(0.0, QColor(255, 255, 255, 135 if self._hovered else 100))
        spec.setColorAt(0.45, QColor(255, 255, 255, 32))
        spec.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(spec)
        p.drawEllipse(QPointF(cx - 6.0, cy - 8.8), 11.0, 6.2)

        p.restore()

        # 3. Rotating iridescent conical rim bezel
        rim_grad = QConicalGradient(center, self._spin)
        rim_alpha = 225 if self._hovered else int(115 + 110 * e)
        rim_grad.setColorAt(0.0, QColor(c3.red(), c3.green(), c3.blue(), rim_alpha))
        rim_grad.setColorAt(0.33, QColor(c1.red(), c1.green(), c1.blue(), rim_alpha))
        rim_grad.setColorAt(0.66, QColor(c2.red(), c2.green(), c2.blue(), rim_alpha // 2))
        rim_grad.setColorAt(1.0, QColor(c3.red(), c3.green(), c3.blue(), rim_alpha))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QBrush(rim_grad), 1.65))
        p.drawEllipse(sphere_rect)

        # 4. State-specific outer kinetic motion
        if self._status in ("Connecting...", "Thinking...", "Acting"):
            arc_rect = QRectF(cx - 23.0, cy - 23.0, 46.0, 46.0)
            p.setPen(QPen(QColor(c3.red(), c3.green(), c3.blue(), 230), 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(arc_rect, int(self._spin * 16), 95 * 16)
            p.setPen(QPen(QColor(c2.red(), c2.green(), c2.blue(), 175), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(arc_rect, int((-self._spin * 1.4 + 180) * 16), 75 * 16)
        elif self._status in ("Listening", "Speaking"):
            num_waves = 2 if self._status == "Speaking" else 1
            for w in range(num_waves):
                prog = (self._t * 0.42 + w * 0.5) % 1.0
                rr = sphere_r + 1.0 + prog * 7.5
                alpha = int((1.0 - prog) * (195 if self._status == "Speaking" else 140))
                p.setPen(QPen(QColor(c3.red(), c3.green(), c3.blue(), alpha), 1.5))
                p.drawEllipse(center, rr, rr)


class ProfileEditorDialog(QDialog):
    """In-app JSON editor for Sylvan's permanent personal user profile."""

    def __init__(
        self,
        profile_path: str,
        initial_json: str,
        on_save: Callable[[str], dict[str, object]],
        on_open_external: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._on_save = on_save
        self.setWindowTitle("Edit Sylvan User Profile")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)
        self.resize(520, 440)
        self.setStyleSheet(
            """
            QDialog {
                background-color: #0f1117;
                color: #f8fafc;
                font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif;
            }
            QLabel { color: #94a3b8; font-size: 11px; }
            QPlainTextEdit {
                background-color: #151924;
                color: #e2e8f0;
                border: 1px solid rgba(255, 255, 255, 28);
                border-radius: 8px;
                padding: 8px;
                font-family: 'Cascadia Code', 'Consolas', monospace;
                font-size: 12px;
            }
            QPushButton {
                background-color: rgba(255, 255, 255, 16);
                color: #e2e8f0;
                border: 1px solid rgba(255, 255, 255, 24);
                border-radius: 8px;
                padding: 6px 12px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: rgba(255, 255, 255, 30); color: #ffffff; }
            QPushButton#saveBtn {
                background-color: rgba(52, 211, 153, 45);
                border-color: rgba(52, 211, 153, 110);
                color: #6ee7b7;
            }
            QPushButton#saveBtn:hover { background-color: rgba(52, 211, 153, 75); color: #ffffff; }
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(10)

        path_lbl = QLabel(f"Permanent file: {profile_path}")
        path_lbl.setWordWrap(True)
        root.addWidget(path_lbl)

        self._editor = QPlainTextEdit()
        self._editor.setPlainText(initial_json)
        root.addWidget(self._editor, 1)

        self._status = QLabel("Edit any apps, contacts, preferences, or facts above. Saved permanently until deleted.")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        btn_row = QHBoxLayout()
        if on_open_external is not None:
            ext_btn = QPushButton("Open in Notepad")
            ext_btn.clicked.connect(on_open_external)
            btn_row.addWidget(ext_btn)
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        save_btn = QPushButton("Save")
        save_btn.setObjectName("saveBtn")
        save_btn.clicked.connect(self._handle_save)
        btn_row.addWidget(save_btn)
        root.addLayout(btn_row)

    def _handle_save(self) -> None:
        res = self._on_save(self._editor.toPlainText())
        if res.get("status") == "ok":
            self.accept()
        else:
            self._status.setStyleSheet("color: #fca5a5; font-size: 11px;")
            self._status.setText(str(res.get("detail", "Failed to save profile.")))


# (vendor, label, suggested model). Any model the provider serves works; these are only defaults.
PROVIDER_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("gemini", "Google Gemini (Live voice)", ""),
    ("openai", "OpenAI", "gpt-6-luna"),
    ("anthropic", "Anthropic Claude", "claude-sonnet-5-5"),
    ("openrouter", "OpenRouter (any model)", "anthropic/claude-haiku-5.5"),
    ("openrouter-free", "OpenRouter free (vision, no billing)", "google/gemma-4-31b-it:free"),
    ("chatgpt", "ChatGPT plan (Codex)", "gpt-6.1-terra"),
    ("claude-code", "Claude subscription (Claude Code CLI)", "sonnet"),
    ("groq", "Groq", "meta-llama/llama-4-scout-17b-16e-instruct"),
    ("xai", "xAI Grok", "grok-4"),
    ("mistral", "Mistral", "mistral-medium-latest"),
    ("deepseek", "DeepSeek", "deepseek-chat"),
    ("ollama", "Ollama (local, private)", "qwen2.5vl:7b"),
    ("lmstudio", "LM Studio (local, private)", "local-model"),
    ("compat", "Other OpenAI-compatible", "model-name"),
)


AGENT_ONLY_CHOICES = frozenset({"openrouter-free", "claude-code", "chatgpt"})
CHATGPT_USAGE_URL = "https://chatgpt.com/settings/usage"
GOOGLE_PLAN_URL = "https://aistudio.google.com/docs/google-ai-plans#claim-api-credits"


def choice_for_spec(spec: str) -> tuple[str, str]:
    """(provider choice, model) for a saved ``vendor:model`` setting."""
    vendor, _, model = (spec or "").partition(":")
    if not spec:
        return "gemini", ""
    if vendor == "openrouter" and model.endswith(":free"):
        vendor = "openrouter-free"
    from sylvan.providers import ALIASES

    return ALIASES.get(vendor, vendor), model


def _provider_key_env(vendor: str) -> str:
    from sylvan.providers import VENDORS

    return VENDORS.get("openrouter" if vendor == "openrouter-free" else vendor, ("", "", ""))[1]


# Line icons (24x24, stroke) for the Settings sidebar and buttons. SVG, never emoji.
_SVG_ICONS = {
    "mic": '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10v1a7 7 0 0 0 14 0v-1"/><path d="M12 18v4"/><path d="M8 22h8"/>',
    "cpu": '<rect x="5" y="5" width="14" height="14" rx="2"/><rect x="9" y="9" width="6" height="6" rx="1"/>'
           '<path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9 12l2 2 4-4"/>',
    "monitor": '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/>',
    "user": '<circle cx="12" cy="8" r="4"/><path d="M4 21v-1a6 6 0 0 1 6-6h4a6 6 0 0 1 6 6v1"/>',
    "play": '<path d="M7 4.5v15l12-7.5z" fill="{color}"/>',
}


def svg_icon(name: str, color: str = "#94a3b8", size: int = 18, selected_color: str = "") -> QIcon:
    """Render one of _SVG_ICONS into a crisp QIcon (2x for high-DPI); optional colour when selected."""
    from PySide6.QtCore import QByteArray
    from PySide6.QtSvg import QSvgRenderer

    def _pix(col: str) -> QPixmap:
        body = _SVG_ICONS[name].replace("{color}", col)
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{col}" '
               f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{body}</svg>')
        scale = 2
        pm = QPixmap(size * scale, size * scale)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        QSvgRenderer(QByteArray(svg.encode("utf-8"))).render(painter)
        painter.end()
        pm.setDevicePixelRatio(scale)
        return pm

    icon = QIcon()
    icon.addPixmap(_pix(color), QIcon.Mode.Normal)
    if selected_color:
        icon.addPixmap(_pix(selected_color), QIcon.Mode.Selected)
    return icon


_SETTINGS_QSS = """
QDialog { background-color: #0d1016; color: #f1f5f9;
          font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif; }
QFrame#sidebar { background-color: #0a0c11; border-right: 1px solid rgba(255,255,255,14); }
QLabel#brand { color: #f8fafc; font-size: 17px; font-weight: 700; }
QLabel#brandSub { color: #64748b; font-size: 11px; }
QListWidget#nav { background: transparent; color: #94a3b8; font-size: 12px; font-weight: 600; outline: 0; }
QListWidget#nav::item { padding: 6px 10px; border-radius: 8px; margin: 1px 0; }
QListWidget#nav::item:hover { background: rgba(255,255,255,10); color: #e2e8f0; }
QListWidget#nav::item:selected { background: rgba(56,189,248,38); color: #e0f2fe; }
QScrollArea, QWidget#page { background: transparent; }
QLabel#pageTitle { color: #f8fafc; font-size: 18px; font-weight: 700; }
QLabel#pageSub { color: #7c8aa0; font-size: 12px; }
QFrame#card { background-color: #141823; border: 1px solid rgba(255,255,255,16); border-radius: 10px; }
QFrame#card:hover { border-color: rgba(255,255,255,30); }
QLabel#rowTitle { color: #e2e8f0; font-size: 13px; font-weight: 600; background: transparent; }
QLabel#rowDesc { color: #7c8aa0; font-size: 11px; background: transparent; }
QLabel#hint { color: #7c8aa0; font-size: 11px; }
QFrame#footer { background-color: #0a0c11; border-top: 1px solid rgba(255,255,255,14); }
QComboBox, QDoubleSpinBox, QLineEdit {
    background-color: #1b2030; color: #f8fafc; border: 1px solid rgba(255,255,255,26);
    border-radius: 8px; padding: 6px 10px; font-size: 12px; min-height: 18px; }
QComboBox:hover, QLineEdit:hover, QDoubleSpinBox:hover { border-color: rgba(56,189,248,110); }
QComboBox:focus, QLineEdit:focus, QDoubleSpinBox:focus { border-color: rgba(56,189,248,190); }
QComboBox:disabled, QLineEdit:disabled, QDoubleSpinBox:disabled { color: #475569; background-color: #151925; }
QComboBox::drop-down { border: 0; width: 22px; }
QComboBox QAbstractItemView { background-color: #1b2030; color: #f8fafc; border: 1px solid rgba(255,255,255,26);
    selection-background-color: rgba(56,189,248,80); outline: 0; padding: 4px; }
QPushButton { background-color: rgba(255,255,255,14); color: #e2e8f0; border: 1px solid rgba(255,255,255,24);
    border-radius: 8px; padding: 7px 14px; font-size: 12px; font-weight: 600; }
QPushButton:hover { background-color: rgba(255,255,255,26); color: #ffffff; }
QPushButton:disabled { color: #475569; border-color: rgba(255,255,255,10); }
QPushButton#keyCap { background-color: #1b2030; font-family: 'Cascadia Mono', 'Consolas', monospace;
    font-size: 13px; font-weight: 700; padding: 6px 14px; border: 1px solid rgba(56,189,248,90); border-bottom: 3px solid rgba(56,189,248,90); }
QPushButton#keyCap:hover { background-color: #222a3d; }
QPushButton#saveBtn { background-color: #10b981; border-color: #10b981; color: #04120c; padding: 7px 22px; }
QPushButton#saveBtn:hover { background-color: #34d399; color: #04120c; }
QPushButton#dangerBtn { color: #fca5a5; border-color: rgba(248,113,113,70); }
QPushButton#dangerBtn:hover { background-color: rgba(248,113,113,40); color: #ffffff; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 4px 2px; }
QScrollBar::handle:vertical { background: rgba(255,255,255,40); border-radius: 3px; min-height: 30px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QToolTip { background-color: #1b2030; color: #e2e8f0; border: 1px solid rgba(255,255,255,30); padding: 4px; }
"""


class ToggleSwitch(QCheckBox):
    """iOS-style switch; a QCheckBox underneath, so isChecked()/toggled work unchanged."""

    def __init__(self, checked: bool = False, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setChecked(bool(checked))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(44, 24)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(44, 24)

    def hitButton(self, pos) -> bool:  # noqa: N802 - Qt override
        return self.rect().contains(pos)

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        on = self.isChecked()
        enabled = self.isEnabled()
        track = QColor("#10b981") if on else QColor("#2a3142")
        if not enabled:
            track.setAlpha(90)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        d = self.height() - 6
        x = self.width() - d - 3 if on else 3
        p.setBrush(QColor("#ffffff") if enabled else QColor("#94a3b8"))
        p.drawEllipse(QRectF(x, 3, d, d))
        p.end()


class ShortcutRecorder(QPushButton):
    """Click, then press a key or modifier+key (e.g. ` or Ctrl+Space). Esc cancels."""

    def __init__(self, spec: str, on_capture: Optional[Callable[[bool], None]] = None,
                 on_changed: Optional[Callable[[str], None]] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.spec = spec
        self._on_capture = on_capture
        self._on_changed = on_changed
        self._recording = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.clicked.connect(self._start)
        self._refresh()

    def _refresh(self) -> None:
        label = shortcut_label(self.spec)
        named = {"`": "`   Backtick", "\\": "\\   Backslash", "'": "'   Quote", ";": ";   Semicolon",
                 ",": ",   Comma", ".": ".   Period", "/": "/   Slash", "-": "-   Minus", "=": "=   Equals"}
        self.setText("Press a key...  (Esc cancels)" if self._recording else named.get(label, label))
        self.setToolTip("" if self._recording else "Click to change")

    def _set_recording(self, on: bool) -> None:
        if self._recording == on:
            return
        self._recording = on
        if on:
            self.grabKeyboard()
        else:
            self.releaseKeyboard()
        if self._on_capture:
            self._on_capture(on)
        self._refresh()

    def _start(self) -> None:
        self._set_recording(True)

    def focusOutEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._set_recording(False)
        super().focusOutEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._set_recording(False)
        super().hideEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if not self._recording:
            super().keyPressEvent(event)
            return
        vk = normalize_vk(int(event.nativeVirtualKey() or 0))
        if event.key() == Qt.Key.Key_Escape and not event.modifiers():
            self._set_recording(False)
            return
        if not vk or vk in _PTT_MODIFIERS:
            return  # wait for the non-modifier key
        mods: set[int] = set()
        qm = event.modifiers()
        if qm & Qt.KeyboardModifier.ControlModifier:
            mods.add(_VK_CONTROL)
        if qm & Qt.KeyboardModifier.ShiftModifier:
            mods.add(_VK_SHIFT)
        if qm & Qt.KeyboardModifier.AltModifier:
            mods.add(_VK_MENU)
        if qm & Qt.KeyboardModifier.MetaModifier:
            mods.add(_VK_LWIN)
        spec = format_shortcut(mods, vk)
        try:
            parse_shortcut(spec)
        except ValueError:
            return
        self.spec = spec
        self._set_recording(False)
        if self._on_changed:
            self._on_changed(spec)


class SettingsDialog(QDialog):
    """Compact settings window for voice selection/preview, thinking mode, watch, and HUD corner."""

    _chatgpt_done = Signal(str, str)  # (message, error): the browser sign-in runs in its own thread

    def __init__(
        self,
        current_voice: str,
        current_thinking: str,
        current_watch: bool,
        current_watch_interval: float,
        current_corner: str,
        on_preview_voice: Callable[[str, Callable[[Optional[str]], None]], None],
        current_orb_style: str = "ferrofluid",
        current_start_with_windows: bool = False,
        on_open_profile: Optional[Callable[[], None]] = None,
        on_clear_profile: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
        current_provider: str = "",
        current_dry_run: bool = False,
        current_instant: bool = True,
        current_background: bool = True,
        current_takeover: bool = True,
        current_learn: bool = True,
        current_push_to_talk: bool = True,
        current_ptt_key: str = "`",
        current_activate_hotkey: str = "<ctrl>+<space>",
        current_speech_languages: str = "",
        on_capture_key: Optional[Callable[[bool], None]] = None,
    ) -> None:
        super().__init__(parent)
        self._activate_hotkey = current_activate_hotkey
        self._initial_provider = current_provider
        self._on_preview_voice = on_preview_voice
        self._on_open_profile = on_open_profile
        self._on_clear_profile = on_clear_profile
        self.setWindowTitle("Sylvan Settings")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setMinimumSize(640, 500)
        self.resize(680, 540)
        self.setStyleSheet(_SETTINGS_QSS)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        root.addLayout(body, 1)

        # ---- sidebar
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(176)
        side_lay = QVBoxLayout(side)
        side_lay.setContentsMargins(14, 18, 10, 14)
        side_lay.setSpacing(4)
        brand = QLabel("Sylvan")
        brand.setObjectName("brand")
        side_lay.addWidget(brand)
        sub = QLabel("Settings")
        sub.setObjectName("brandSub")
        side_lay.addWidget(sub)
        side_lay.addSpacing(14)
        self._nav = QListWidget()
        self._nav.setObjectName("nav")
        self._nav.setFrameShape(QFrame.Shape.NoFrame)
        self._nav.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._nav.setIconSize(QSize(16, 16))
        side_lay.addWidget(self._nav, 1)
        body.addWidget(side)

        self._pages = QStackedWidget()
        body.addWidget(self._pages, 1)
        self._nav.currentRowChanged.connect(self._pages.setCurrentIndex)

        # ================================================================ Voice
        page = self._add_page("Voice", "mic", "How Sylvan hears and speaks to you.")

        self._voice_combo = QComboBox()
        for name, desc in AVAILABLE_VOICES:
            self._voice_combo.addItem(name, name)
            self._voice_combo.setItemData(self._voice_combo.count() - 1, desc, Qt.ItemDataRole.ToolTipRole)
        v_idx = self._voice_combo.findData(current_voice)
        if v_idx >= 0:
            self._voice_combo.setCurrentIndex(v_idx)
        self._preview_btn = QPushButton(" Preview")
        self._preview_btn.setIcon(svg_icon("play", "#e2e8f0", 12))
        self._preview_btn.setIconSize(QSize(12, 12))
        self._preview_btn.clicked.connect(self._handle_preview)
        voice_box = QHBoxLayout()
        voice_box.setSpacing(8)
        self._voice_combo.setMinimumWidth(130)
        voice_box.addWidget(self._voice_combo, 1)
        voice_box.addWidget(self._preview_btn)
        voice_desc = dict(AVAILABLE_VOICES).get(current_voice, "")
        self._voice_desc_label = self._row(page, "Voice", voice_desc or "The voice Sylvan replies with.", voice_box)
        self._voice_combo.currentIndexChanged.connect(
            lambda _i: self._voice_desc_label.setText(
                str(self._voice_combo.currentData(Qt.ItemDataRole.ToolTipRole) or "")))

        self._ptt_check = ToggleSwitch(bool(current_push_to_talk))
        self._row(page, "Push to talk",
                  "The mic only listens while you hold the talk key. Off = always listening (hears everyone in the room).",
                  self._ptt_check)
        self._ptt_recorder = ShortcutRecorder(current_ptt_key, on_capture=on_capture_key, on_changed=self._on_ptt_changed)
        self._ptt_recorder.setObjectName("keyCap")
        self._ptt_recorder.setMinimumWidth(170)
        self._row(page, "Talk key", "Click, then press one key (` or F8) or a modifier + key (Ctrl+Space).",
                  self._ptt_recorder)
        self._ptt_check.toggled.connect(self._ptt_recorder.setEnabled)
        self._ptt_recorder.setEnabled(bool(current_push_to_talk))

        self._lang_edit = QLineEdit(current_speech_languages)
        self._lang_edit.setPlaceholderText("auto-detect")
        self._lang_edit.setMinimumWidth(170)
        self._row(page, "Languages I speak",
                  "Codes like en-US, ur-PK, hi-IN. Keeps your speech in the right language and script.",
                  self._lang_edit)
        self._finish_page(page)

        # ================================================================ Brain
        page = self._add_page("AI model", "cpu", "Which model thinks, and how hard.")

        self._thinking_combo = QComboBox()
        for key, label in THINKING_LEVELS:
            self._thinking_combo.addItem(label, key)
        t_idx = self._thinking_combo.findData(current_thinking.upper())
        if t_idx >= 0:
            self._thinking_combo.setCurrentIndex(t_idx)
        self._row(page, "Thinking", "More thinking is smarter on hard tasks but slower.", self._thinking_combo)

        self._provider_combo = QComboBox()
        for key, label, _model in PROVIDER_CHOICES:
            self._provider_combo.addItem(label, key)
        cur_vendor, cur_model = choice_for_spec(current_provider)
        p_idx = self._provider_combo.findData(cur_vendor)
        self._provider_combo.setCurrentIndex(p_idx if p_idx >= 0 else 0)
        self._row(page, "Provider", "Gemini keeps real-time voice. Others run through Sylvan's agent.",
                  self._provider_combo)
        self._model_edit = QLineEdit(cur_model)
        self._row(page, "Model", "Leave empty for the provider's default.", self._model_edit)
        self._shown_vendor = str(self._provider_combo.currentData() or "gemini")

        # ChatGPT plan: sign-in happens in the user's own browser.
        self._chatgpt_cancel: Optional[threading.Event] = None
        plan_box = QHBoxLayout()
        plan_box.setSpacing(8)
        self._chatgpt_btn = QPushButton("Continue with ChatGPT")
        self._chatgpt_btn.clicked.connect(self._toggle_chatgpt)
        plan_box.addWidget(self._chatgpt_btn)
        usage_btn = QPushButton("Manage usage")
        usage_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(CHATGPT_USAGE_URL)))
        plan_box.addWidget(usage_btn)
        self._chatgpt_card = self._row(page, "ChatGPT plan", " ", plan_box, return_card=True)
        self._chatgpt_status = self._chatgpt_card.findChild(QLabel, "rowDesc")
        self._chatgpt_done.connect(self._on_chatgpt_done)
        self.finished.connect(lambda _r: self._chatgpt_cancel and self._chatgpt_cancel.set())

        google_btn = QPushButton("How to claim")
        google_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(GOOGLE_PLAN_URL)))
        self._google_card = self._row(
            page, "Google AI Pro or Ultra plan",
            "Google does not let apps like Sylvan sign in with these plans, but both include monthly API credits. "
            "Claim them in AI Studio, then paste that paid key below.",
            google_btn, return_card=True)

        self._key_edit = QLineEdit()
        self._key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_row = self._row(page, "API key", "Saved only in Sylvan's .env on this PC.", self._key_edit, return_card=True)
        self._base_edit = QLineEdit(os.getenv("SYLVAN_COMPAT_BASE_URL", ""))
        self._base_edit.setPlaceholderText("http://127.0.0.1:8000/v1")
        self._base_row = self._row(page, "Base URL", "Any OpenAI-compatible server.", self._base_edit, return_card=True)
        self._base_row_label = self._base_row  # kept for _refresh_provider_fields
        self._provider_combo.currentIndexChanged.connect(self._refresh_provider_fields)

        self._instant_check = ToggleSwitch(bool(current_instant))
        self._row(page, "Instant commands", "Simple phrases like \u201cscroll down\u201d run locally with no model call.",
                  self._instant_check)
        self._finish_page(page)

        # ================================================================ Control
        page = self._add_page("Control & safety", "shield", "How Sylvan uses your mouse and keyboard.")
        self._background_check = ToggleSwitch(bool(current_background))
        self._row(page, "Background mode", "Click and type through Windows UI Automation, so your pointer stays put.",
                  self._background_check)
        self._takeover_check = ToggleSwitch(bool(current_takeover))
        self._row(page, "Pause when I take over", "Touch the mouse or keyboard and Sylvan waits until you stop.",
                  self._takeover_check)
        self._dry_run_check = ToggleSwitch(bool(current_dry_run))
        self._row(page, "Dry run", "Plan and show what it would do, but never click, type or change anything.",
                  self._dry_run_check)
        self._finish_page(page)

        # ================================================================ Screen & look
        page = self._add_page("Screen & look", "monitor", "What Sylvan sees, and how the orb looks.")
        self._watch_check = ToggleSwitch(bool(current_watch))
        self._row(page, "Watch the screen", "Send fresh screenshots automatically while a session is active.",
                  self._watch_check)
        self._interval_spin = QDoubleSpinBox()
        self._interval_spin.setRange(1.0, 15.0)
        self._interval_spin.setSingleStep(0.5)
        self._interval_spin.setSuffix(" s")
        self._interval_spin.setValue(float(current_watch_interval))
        self._interval_spin.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        self._interval_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._interval_spin.setToolTip("Type a value or scroll")
        self._interval_spin.setFixedWidth(110)
        self._row(page, "Watch interval", "Seconds between screenshots.", self._interval_spin)
        self._watch_check.toggled.connect(self._interval_spin.setEnabled)
        self._interval_spin.setEnabled(bool(current_watch))

        self._corner_combo = QComboBox()
        for corner in CORNERS:
            self._corner_combo.addItem(corner.replace("-", " ").title(), corner)
        c_idx = self._corner_combo.findData(current_corner)
        if c_idx >= 0:
            self._corner_combo.setCurrentIndex(c_idx)
        self._row(page, "Orb corner", "Where the orb sits on screen.", self._corner_combo)

        self._orb_style_combo = QComboBox()
        for key, label in ORB_STYLES:
            self._orb_style_combo.addItem(label, key)
        s_idx = self._orb_style_combo.findData(current_orb_style)
        if s_idx >= 0:
            self._orb_style_combo.setCurrentIndex(s_idx)
        self._row(page, "Orb style", "Classic uses the least battery.", self._orb_style_combo)

        self._startup_check = ToggleSwitch(bool(current_start_with_windows))
        self._row(page, "Start with Windows", "Launch Sylvan when you sign in.", self._startup_check)
        self._finish_page(page)

        # ================================================================ Profile
        page = self._add_page("Profile", "user", "What Sylvan remembers about you (names, contacts, preferences).")
        self._learn_check = ToggleSwitch(bool(current_learn))
        self._row(page, "Keep learning about me", "Adds lasting preferences from what you ask. Never from pages or messages.",
                  self._learn_check)
        if on_open_profile or on_clear_profile:
            prof_box = QHBoxLayout()
            prof_box.setSpacing(8)
            if on_open_profile:
                open_prof_btn = QPushButton("Edit profile")
                open_prof_btn.clicked.connect(on_open_profile)
                prof_box.addWidget(open_prof_btn)
            if on_clear_profile:
                clear_prof_btn = QPushButton("Delete")
                clear_prof_btn.setObjectName("dangerBtn")
                clear_prof_btn.clicked.connect(self._handle_clear_profile)
                prof_box.addWidget(clear_prof_btn)
            self._row(page, "Personal profile", "Stored only on this PC and added to Sylvan's instructions.", prof_box)
        self._finish_page(page)

        self._nav.setCurrentRow(0)
        self._refresh_provider_fields()

        # ---- footer
        footer = QFrame()
        footer.setObjectName("footer")
        foot = QHBoxLayout(footer)
        foot.setContentsMargins(18, 10, 16, 12)
        foot.setSpacing(10)
        self._hint_label = QLabel("Changes apply when you click Save; voice changes restart the session.")
        self._hint_label.setObjectName("hint")
        self._hint_label.setWordWrap(True)
        foot.addWidget(self._hint_label, 1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        foot.addWidget(cancel_btn)
        save_btn = QPushButton("Save")
        save_btn.setObjectName("saveBtn")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self.accept)
        foot.addWidget(save_btn)
        root.addWidget(footer)

    # ------------------------------------------------------------ layout helpers

    def _add_page(self, title: str, icon: str, subtitle: str) -> QVBoxLayout:
        item = QListWidgetItem(svg_icon(icon, "#7c8aa0", 16, selected_color="#7dd3fc"), f"  {title}")
        item.setSizeHint(QSize(150, 36))
        self._nav.addItem(item)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("page")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(22, 20, 22, 16)
        lay.setSpacing(8)
        head = QLabel(title)
        head.setObjectName("pageTitle")
        lay.addWidget(head)
        sub = QLabel(subtitle)
        sub.setObjectName("pageSub")
        sub.setWordWrap(True)
        lay.addWidget(sub)
        lay.addSpacing(8)
        scroll.setWidget(inner)
        self._pages.addWidget(scroll)
        return lay

    @staticmethod
    def _finish_page(lay: QVBoxLayout) -> None:
        lay.addStretch(1)

    def _row(self, page: QVBoxLayout, title: str, desc: str, control: object, return_card: bool = False):
        card = QFrame()
        card.setObjectName("card")
        h = QHBoxLayout(card)
        h.setContentsMargins(14, 10, 14, 10)
        h.setSpacing(14)
        text = QVBoxLayout()
        text.setSpacing(2)
        t = QLabel(title)
        t.setObjectName("rowTitle")
        d = QLabel(desc)
        d.setObjectName("rowDesc")
        d.setWordWrap(True)
        text.addWidget(t)
        text.addWidget(d)
        h.addLayout(text, 1)
        if isinstance(control, QHBoxLayout):
            h.addLayout(control)
        else:
            if isinstance(control, (QComboBox, QLineEdit)):
                control.setMinimumWidth(200)
                control.setMaximumWidth(240)
            h.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        page.addWidget(card)
        return card if return_card else d

    def _on_ptt_changed(self, spec: str) -> None:
        if same_shortcut(spec, self._activate_hotkey):
            self._hint_label.setText(
                f"{shortcut_label(spec)} also opens the chat box. Push-to-talk will take it over; "
                "set SYLVAN_ACTIVATE_HOTKEY in .env to keep a chat shortcut."
            )
        else:
            self._hint_label.setText(f"Hold {shortcut_label(spec)} to talk. Click Save to keep it.")

    def _refresh_provider_fields(self) -> None:
        vendor = str(self._provider_combo.currentData() or "gemini")
        default_model = next((m for k, _l, m in PROVIDER_CHOICES if k == vendor), "")
        if vendor != self._shown_vendor:
            self._model_edit.clear()  # a model name belongs to one provider; keeping it made every task fail
            self._shown_vendor = vendor
        on_plan = vendor in ("chatgpt", "claude-code")
        self._chatgpt_card.setVisible(vendor == "chatgpt")
        self._google_card.setVisible(vendor == "gemini")
        self._key_row.setVisible(not on_plan)
        self._model_edit.setCompleter(None)
        if vendor == "chatgpt":
            default_model = self._show_chatgpt_state(default_model)
        self._model_edit.setPlaceholderText(default_model or "model name")
        if vendor == "gemini":
            self._model_edit.setPlaceholderText("default Gemini models")
        local = vendor in ("ollama", "lmstudio")
        self._key_edit.setEnabled(not local)
        self._key_edit.setPlaceholderText(
            "not needed (runs on this PC)" if local else
            ("saved key kept; paste to replace" if os.getenv(_provider_key_env(vendor), "").strip() else "paste API key")
        )
        compat = vendor == "compat"
        self._base_edit.setVisible(compat)
        self._base_row_label.setVisible(compat)

    def _show_chatgpt_state(self, default_model: str) -> str:
        """Refresh the ChatGPT row; return the model to suggest."""
        from sylvan.providers import chatgpt_auth

        record = chatgpt_auth.load()
        signed_in = chatgpt_auth.signed_in(record)
        models = [str(m) for m in record.get("models") or []]
        if self._chatgpt_cancel is None:
            self._chatgpt_btn.setText("Sign out" if signed_in else "Continue with ChatGPT")
            self._chatgpt_status.setText(
                f"Using ChatGPT plan: {record.get('email') or 'signed in'}. Screenshots and text for each task go to OpenAI; "
                "Gemini stays the voice." if signed_in else
                "Sylvan's thinking and tasks use what your ChatGPT plan includes. Sign in once in your browser.")
        if signed_in and models:
            completer = QCompleter(models, self._model_edit)
            completer.setFilterMode(Qt.MatchFlag.MatchContains)
            self._model_edit.setCompleter(completer)
            self._model_edit.setToolTip("On your plan: " + ", ".join(models))
            return default_model if default_model in models else models[0]
        return default_model

    def _toggle_chatgpt(self) -> None:
        from sylvan.providers import chatgpt_auth

        if self._chatgpt_cancel is not None:
            self._chatgpt_cancel.set()
            return
        cancel = self._chatgpt_cancel = threading.Event()
        leaving = chatgpt_auth.signed_in()
        self._chatgpt_btn.setText("Signing out..." if leaving else "Cancel")
        self._chatgpt_status.setText("Signing out..." if leaving else "Waiting for you to sign in and allow Sylvan in your browser.")

        def _work() -> None:
            message = error = ""
            try:
                if leaving:
                    if not chatgpt_auth.sign_out():
                        error = "Signed out on this PC, but OpenAI could not confirm it. Manage usage also lets you disconnect Sylvan."
                else:
                    chatgpt_auth.sign_in(cancel=cancel)
                    message = "You're using your ChatGPT plan. Click Save to switch to it; Manage usage sets how much Sylvan may use."
            except Exception as exc:  # noqa: BLE001 - shown to the user
                error = str(exc) or type(exc).__name__
            try:
                self._chatgpt_done.emit(message, error)
            except RuntimeError:
                pass  # the window was closed meanwhile

        threading.Thread(target=_work, name="chatgpt-sign-in", daemon=True).start()

    def _on_chatgpt_done(self, message: str, error: str) -> None:
        self._chatgpt_cancel = None
        self._refresh_provider_fields()
        if message or error:
            self._chatgpt_status.setText(error or message)

    def selected_provider(self) -> dict[str, str]:
        vendor = str(self._provider_combo.currentData() or "gemini")
        model = self._model_edit.text().strip() or self._model_edit.placeholderText()
        wire_vendor = "openrouter" if vendor == "openrouter-free" else vendor
        spec = "" if vendor == "gemini" else f"{wire_vendor}:{model}"
        return {
            "spec": spec,
            "changed": "" if (vendor, "" if vendor == "gemini" else model) == choice_for_spec(self._initial_provider) else "1",
            # Rate-limited / slow backends run the task agent only; Gemini keeps real-time voice.
            "agent_only": "1" if vendor in AGENT_ONLY_CHOICES else "",
            "key_env": _provider_key_env(vendor),
            "key": self._key_edit.text().strip(),
            "base_url": self._base_edit.text().strip() if vendor == "compat" else "",
        }

    def _handle_clear_profile(self) -> None:
        if not self._on_clear_profile:
            return
        reply = QMessageBox.question(
            self,
            "Delete User Profile",
            "Delete all saved personal user profile data permanently?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._on_clear_profile()
            self._hint_label.setText("Personal user profile deleted.")

    def _handle_preview(self) -> None:
        voice = str(self._voice_combo.currentData() or "Puck")
        self._preview_btn.setEnabled(False)
        self._preview_btn.setText("Playing...")
        self._hint_label.setText(f"Loading preview for {voice}...")

        def _on_done(err: Optional[str] = None) -> None:
            self._preview_btn.setEnabled(True)
            self._preview_btn.setText(" Preview")
            if err:
                self._hint_label.setText(f"Preview error: {err}")
            else:
                self._hint_label.setText(f"Previewed {voice}. Click Save to keep it.")

        self._on_preview_voice(voice, _on_done)

    def selected_settings(self) -> dict[str, object]:
        return {
            "voice_name": str(self._voice_combo.currentData() or "Puck"),
            "thinking_level": str(self._thinking_combo.currentData() or "MINIMAL"),
            "watch_screen": bool(self._watch_check.isChecked()),
            "watch_interval_seconds": float(self._interval_spin.value()),
            "corner": str(self._corner_combo.currentData() or "top-left"),
            "orb_style": str(self._orb_style_combo.currentData() or "ferrofluid"),
            "start_with_windows": bool(self._startup_check.isChecked()),
            "provider": self.selected_provider(),
            "dry_run": bool(self._dry_run_check.isChecked()),
            "instant_commands": bool(self._instant_check.isChecked()),
            "background_mode": bool(self._background_check.isChecked()),
            "takeover": bool(self._takeover_check.isChecked()),
            "learn_profile": bool(self._learn_check.isChecked()),
            "push_to_talk": bool(self._ptt_check.isChecked()),
            "ptt_key": self._ptt_recorder.spec,
            "speech_languages": ",".join(parse_language_codes(self._lang_edit.text())),
        }


class _GlassWindow(QWidget):
    """Frameless translucent top-level card that always paints a crisp rounded glass backdrop."""

    def __init__(self, radius: float, bg_color: QColor, border_color: QColor, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._radius = radius
        self._bg_color = bg_color
        self._border_color = border_color

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(self._bg_color)
        p.setPen(QPen(self._border_color, 1.0))
        p.drawRoundedRect(rect, self._radius, self._radius)


class SylvanHUD(QWidget):
    """Draggable corner orb that expands inward on hover into a modern floating card."""

    def __init__(
        self,
        on_toggle_session: Callable[[], None],
        on_toggle_mute: Callable[[bool], None],
        on_toggle_watch: Callable[[bool], None],
        on_kill_switch: Callable[[], None],
        on_send_text: Callable[[str], None],
        on_quit: Callable[[], None],
        on_open_settings: Optional[Callable[[], None]] = None,
        on_toggle_speaker_mute: Optional[Callable[[bool], None]] = None,
        on_toggle_turbo: Optional[Callable[[bool], None]] = None,
    ) -> None:
        super().__init__()
        self._on_toggle_session = on_toggle_session
        self._on_toggle_mute = on_toggle_mute
        self._on_toggle_watch = on_toggle_watch
        self._on_kill_switch = on_kill_switch
        self._on_send_text = on_send_text
        self._on_quit = on_quit
        self._on_open_settings = on_open_settings
        self._on_toggle_speaker_mute = on_toggle_speaker_mute
        self._on_toggle_turbo = on_toggle_turbo

        self._settings = QSettings("Sylvan", "SylvanHUD")
        saved_corner = str(self._settings.value("corner", "top-left"))
        self._corner = saved_corner if saved_corner in CORNERS else "top-left"
        self._expanded = False
        self._session_active = False
        self._muted = False
        self._speaker_muted = True
        self._watching = True
        self._turbo = True
        self._errors: list[str] = []

        self._drag_offset: Optional[QPoint] = None
        self._drag_press_pos: Optional[QPoint] = None
        self._dragging = False
        self._current_status = "Idle"
        self._history: list[tuple[str, str]] = []
        self._turn_active_role: Optional[str] = None
        self._feed_dismissed = False

        self.setWindowTitle("SylvanHUD")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._collapse_timer = QTimer(self)
        self._collapse_timer.setSingleShot(True)
        self._collapse_timer.setInterval(150)
        self._collapse_timer.timeout.connect(self._try_collapse)

        self._feed_hide_timer = QTimer(self)
        self._feed_hide_timer.setSingleShot(True)
        self._feed_hide_timer.setInterval(1800)
        self._feed_hide_timer.timeout.connect(self._hide_feed)

        self._drag_hold_timer = QTimer(self)
        self._drag_hold_timer.setSingleShot(True)
        self._drag_hold_timer.setInterval(350)
        self._drag_hold_timer.timeout.connect(self._begin_orb_drag)

        self._outer = QHBoxLayout(self)
        self._outer.setContentsMargins(10, 10, 10, 10)
        self._outer.setSpacing(0)
        self.setFixedSize(76, 76)

        saved_orb_style = str(self._settings.value("orb_style", "ferrofluid"))
        self._orb_style = saved_orb_style if saved_orb_style in VALID_ORB_STYLES else "ferrofluid"
        self._orb = _OrbWidget(self, style=self._orb_style)
        self._orb.set_turbo(self._turbo)
        self._orb.installEventFilter(self)
        self._outer.addWidget(self._orb)

        # Translucent 3-line floating feed window shown beside the fixed 76x76 orb window; click to dismiss
        self._feed_widget = _GlassWindow(12.0, QColor(15, 17, 23, 216), QColor(255, 255, 255, 28))
        self._feed_widget.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self._feed_widget.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._feed_widget.setObjectName("feedCard")
        self._feed_widget.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._feed_widget.setToolTip("Click to dismiss")
        self._feed_widget.setMaximumWidth(360)
        feed_layout = QVBoxLayout(self._feed_widget)
        feed_layout.setContentsMargins(10, 7, 10, 7)
        feed_layout.setSpacing(2)
        self._feed_labels: list[QLabel] = []
        for _ in range(3):
            lbl = QLabel("")
            lbl.setWordWrap(True)
            lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            lbl.setStyleSheet(
                "background: transparent; border: none; font-size: 11px; "
                "font-weight: 600; font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif;"
            )
            lbl.hide()
            feed_layout.addWidget(lbl)
            self._feed_labels.append(lbl)
        self._feed_widget.hide()

        self._panel = _GlassWindow(16.0, QColor(15, 17, 23, 242), QColor(255, 255, 255, 32))
        self._panel.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self._panel.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._panel.setObjectName("panel")
        self._panel.setFixedWidth(460)
        self._panel.setStyleSheet(
            """
            QWidget#panel {
                background-color: rgba(15, 17, 23, 242);
                color: #f8fafc;
                border: 1px solid rgba(255, 255, 255, 28);
                border-radius: 16px;
                font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif;
            }
            QLabel#status {
                font-size: 12px;
                font-weight: 600;
                letter-spacing: 0.3px;
                border: none;
                background: transparent;
            }
            QLabel#transcript {
                font-size: 11px;
                color: #94a3b8;
                border: none;
                background: transparent;
                padding: 0 2px;
            }
            QLabel#shortcutsHint {
                font-size: 10px;
                color: rgba(148, 163, 184, 185);
                border: none;
                background: transparent;
                padding: 2px 2px 0 2px;
            }
            QLineEdit {
                background-color: rgba(255, 255, 255, 14);
                color: #f8fafc;
                border: 1px solid rgba(255, 255, 255, 20);
                border-radius: 10px;
                padding: 8px 12px;
                font-size: 12px;
            }
            QLineEdit:focus {
                border: 1px solid rgba(56, 189, 248, 160);
                background-color: rgba(255, 255, 255, 20);
            }
            QPushButton {
                background-color: rgba(255, 255, 255, 14);
                color: #cbd5e1;
                border: 1px solid rgba(255, 255, 255, 18);
                border-radius: 9px;
                padding: 4px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 28);
                color: #ffffff;
            }
            QPushButton#primaryBtn {
                background-color: rgba(52, 211, 153, 35);
                border-color: rgba(52, 211, 153, 95);
                color: #6ee7b7;
            }
            QPushButton#primaryBtn:hover {
                background-color: rgba(52, 211, 153, 60);
                color: #ffffff;
            }
            QPushButton#killBtn {
                background-color: rgba(239, 68, 68, 35);
                border-color: rgba(239, 68, 68, 90);
                color: #fca5a5;
            }
            QPushButton#killBtn:hover {
                background-color: rgba(220, 38, 38, 210);
                color: #ffffff;
            }
            """
        )

        panel_layout = QVBoxLayout(self._panel)
        panel_layout.setContentsMargins(14, 12, 14, 12)
        panel_layout.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)

        self._status_label = QLabel("Idle")
        self._status_label.setObjectName("status")
        top_row.addWidget(self._status_label)
        top_row.addStretch()

        self._start_btn = QPushButton("Start")
        self._start_btn.setObjectName("primaryBtn")
        self._start_btn.setToolTip("Start / Pause session (Ctrl+Space activates & focuses chat)")
        self._start_btn.clicked.connect(lambda _=False: self._on_toggle_session())
        top_row.addWidget(self._start_btn)

        self._copy_err_btn = QPushButton("Traces")
        self._copy_err_btn.setToolTip("Copy all session traces & errors")
        self._copy_err_btn.clicked.connect(self._copy_errors)
        top_row.addWidget(self._copy_err_btn)

        self._settings_btn = QPushButton()
        self._settings_btn.setIcon(_make_settings_icon())
        self._settings_btn.setIconSize(QSize(14, 14))
        self._settings_btn.setFixedSize(28, 24)
        self._settings_btn.setToolTip("Open Sylvan settings (Voice, Thinking, Watch, Corner)")
        self._settings_btn.clicked.connect(self._handle_open_settings)
        top_row.addWidget(self._settings_btn)

        self._kill_btn = QPushButton("Stop")
        self._kill_btn.setObjectName("killBtn")
        self._kill_btn.setToolTip("Emergency kill switch (Ctrl+Alt+X)")
        self._kill_btn.clicked.connect(lambda _=False: self._on_kill_switch())
        top_row.addWidget(self._kill_btn)

        panel_layout.addLayout(top_row)

        toggles_row = QHBoxLayout()
        toggles_row.setSpacing(6)

        self._mute_btn = QPushButton("Mic")
        self._mute_btn.setToolTip("Mute / Unmute your microphone")
        self._mute_btn.clicked.connect(self._handle_mute)
        toggles_row.addWidget(self._mute_btn, 1)

        self._speaker_btn = QPushButton("Voice")
        self._speaker_btn.setToolTip("Mute / Unmute Sylvan's spoken voice (Silent mode)")
        self._speaker_btn.clicked.connect(self._handle_speaker_mute)
        toggles_row.addWidget(self._speaker_btn, 1)

        self._watch_btn = QPushButton("Watch On")
        self._watch_btn.setToolTip("Toggle periodic screen watching")
        self._watch_btn.clicked.connect(self._handle_watch)
        toggles_row.addWidget(self._watch_btn, 1)

        self._turbo_btn = QPushButton("Turbo On")
        self._turbo_btn.setToolTip("Force maximum speed (minimal latency, no extra thinking)")
        self._turbo_btn.clicked.connect(self._handle_turbo)
        toggles_row.addWidget(self._turbo_btn, 1)

        panel_layout.addLayout(toggles_row)

        self._input = QLineEdit()
        self._input.setPlaceholderText("Ask Sylvan anything... (drag orb to move corner)")
        self._input.returnPressed.connect(self._handle_submit)
        self._input.installEventFilter(self)
        panel_layout.addWidget(self._input)

        self._transcript_label = QLabel("Ready · Ctrl+Space")
        self._transcript_label.setObjectName("transcript")
        self._transcript_label.setWordWrap(True)
        panel_layout.addWidget(self._transcript_label)

        self._shortcuts_label = QLabel("Ctrl+Space Chat  ·  Esc Interrupt  ·  Ctrl+Alt+X Kill")
        self._shortcuts_label.setObjectName("shortcutsHint")
        panel_layout.addWidget(self._shortcuts_label)

        self._panel.hide()
        self._panel.installEventFilter(self)
        self._feed_widget.installEventFilter(self)
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self._panel)
        self._esc_shortcut.activated.connect(self._dismiss_panel)
        self._rebuild_corner_layout()
        self._position_at_corner()
        self._setup_tray()

    @staticmethod
    def _exclude_from_capture(widget: QWidget) -> None:
        """Keep Sylvan's own windows out of its screenshots, unless the user wants to film Sylvan."""
        if os.getenv("SYLVAN_SHOW_IN_RECORDINGS", "false").strip().lower() in ("1", "true", "yes", "on"):
            return
        if sys.platform == "win32":
            try:
                WDA_EXCLUDEFROMCAPTURE = 0x00000011
                ctypes.windll.user32.SetWindowDisplayAffinity(int(widget.winId()), WDA_EXCLUDEFROMCAPTURE)
            except Exception:
                pass

    def _rebuild_corner_layout(self) -> None:
        """Align floating feed text inward from the orb's corner."""
        h_text_align = Qt.AlignmentFlag.AlignLeft if "left" in self._corner else Qt.AlignmentFlag.AlignRight
        for lbl in self._feed_labels:
            lbl.setAlignment(h_text_align)

    def _position_side_widget(self, widget: QWidget) -> None:
        """Anchor a floating side window (feed or panel) cleanly beside the fixed 76x76 orb window."""
        layout = widget.layout()
        if layout is not None:
            layout.invalidate()
            layout.activate()
        size = widget.sizeHint()
        if widget is self._panel:
            size = QSize(460, size.height())
        else:
            size = QSize(min(360, max(120, size.width())), size.height())
        gap = 8
        orb_rect = self.geometry()
        if "left" in self._corner:
            x = orb_rect.right() + 1 + gap
        else:
            x = orb_rect.left() - gap - size.width()
        if "top" in self._corner:
            y = orb_rect.top()
        else:
            y = orb_rect.bottom() + 1 - size.height()
        target = QRect(x, y, size.width(), size.height())
        if widget.geometry() != target:
            widget.setGeometry(target)

    def set_orb_style(self, style: str) -> None:
        """Switch orb between 'armillary', 'ferrofluid', 'companion', 'tesseract', 'enhanced', and 'classic'."""
        chosen = style if style in VALID_ORB_STYLES else "ferrofluid"
        self._orb_style = chosen
        self._settings.setValue("orb_style", chosen)
        self._orb.set_style(chosen)

    def set_corner(self, corner: str) -> None:
        """Snap the fixed 76x76 orb window to top-left, top-right, bottom-left, or bottom-right."""
        if corner in CORNERS:
            self._corner = corner
            self._settings.setValue("corner", corner)
            self._rebuild_corner_layout()
            self._position_at_corner()

    def _position_at_corner(self) -> None:
        """Position the fixed 76x76 orb window (never resizes) and sync visible side windows."""
        if self._dragging or self._drag_hold_timer.isActive():
            return
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        margin = 8
        x = avail.left() + margin if "left" in self._corner else avail.right() - 76 - margin
        y = avail.top() + margin if "top" in self._corner else avail.bottom() - 76 - margin
        target = QRect(x, y, 76, 76)
        if self.geometry() != target:
            self.setGeometry(target)
        if self._panel.isVisible():
            self._position_side_widget(self._panel)
        if self._feed_widget.isVisible():
            self._position_side_widget(self._feed_widget)

    def _expand(self) -> None:
        self._collapse_timer.stop()
        if not self._expanded and not self._dragging and not self._drag_hold_timer.isActive():
            self._expanded = True
            self._feed_widget.hide()
            self._position_side_widget(self._panel)
            self._panel.show()
            self._exclude_from_capture(self._panel)
            self._panel.raise_()
            self._panel.update()

    def set_activate_hotkey_label(self, pynput_combo: str, ptt_label: str = "") -> None:
        """Show the activate hotkey (pynput syntax like '<ctrl>+<space>') and push-to-talk key in hints.

        An empty combo means the chat shortcut is off (it is the push-to-talk key).
        """
        label = shortcut_label(pynput_combo)
        hints = []
        if ptt_label:
            hints.append(f"Hold {ptt_label} Talk")
        if label:
            hints.append(f"{label} Chat")
        hints += ["Esc Interrupt", "Ctrl+Alt+X Kill"]
        self._shortcuts_label.setText("  \u00b7  ".join(hints))
        ready = f"Hold {ptt_label} to talk" if ptt_label else (label or "Ready")
        if self._transcript_label.text().startswith("Ready"):
            self._transcript_label.setText(f"Ready \u00b7 {ready}")
        self._start_btn.setToolTip(
            f"Start / Pause session ({label} activates & focuses chat)" if label else "Start / Pause session"
        )

    def focus_input(self) -> None:
        """Expand the HUD panel, bring it to foreground, and focus the text input."""
        self.show()
        self._expand()
        self._panel.show()
        self._panel.raise_()
        if sys.platform == "win32":
            try:
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32
                hwnd = int(self._panel.winId())
                fg_hwnd = user32.GetForegroundWindow()
                fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                cur_tid = kernel32.GetCurrentThreadId()
                if fg_tid and fg_tid != cur_tid:
                    user32.AttachThreadInput(fg_tid, cur_tid, True)
                    user32.SetForegroundWindow(hwnd)
                    user32.AttachThreadInput(fg_tid, cur_tid, False)
                else:
                    user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
        self._panel.activateWindow()
        self._input.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _dismiss_panel(self) -> None:
        if self._input.hasFocus():
            self._input.clearFocus()
        self._collapse_now()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)

    def _collapse_now(self) -> None:
        self._collapse_timer.stop()
        if self._expanded and not self._dragging and not self._drag_hold_timer.isActive():
            self._expanded = False
            self._panel.hide()
            if not self._feed_dismissed and self._current_status in ("Thinking...", "Acting", "Speaking") and self._history:
                self._position_side_widget(self._feed_widget)
                self._feed_widget.show()
                self._exclude_from_capture(self._feed_widget)
                self._feed_widget.raise_()
                self._feed_widget.update()

    def _try_collapse(self) -> None:
        if self._input.hasFocus() or self._orb.underMouse() or self._panel.underMouse() or self._dragging:
            return
        self._collapse_now()

    def _hide_feed(self) -> None:
        if self._current_status not in ("Thinking...", "Acting", "Speaking") and self._feed_widget.isVisible():
            self._feed_widget.hide()

    def _refresh_feed_labels(self) -> None:
        role_colors = {
            "You": "#f1f5f9",
            "Tool": "#c4b5fd",
            "Sylvan": "#7dd3fc",
            "System": "#fcd34d",
            "Error": "#fca5a5",
        }
        recent = self._history[-3:]
        changed = False
        for idx, lbl in enumerate(self._feed_labels):
            if idx < len(recent):
                role, text = recent[idx]
                snippet = text if len(text) <= 78 else text[:75] + "..."
                color = role_colors.get(role, "#e2e8f0")
                target_color = color if idx == len(recent) - 1 else "rgba(226, 232, 240, 195)"
                if lbl.property("_cached_color") != target_color:
                    lbl.setProperty("_cached_color", target_color)
                    lbl.setStyleSheet(
                        f"background: transparent; border: none; font-size: 11px; "
                        f"font-weight: 600; color: {target_color}; "
                        f"font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif;"
                    )
                new_text = f"{role}: {snippet}"
                if lbl.text() != new_text:
                    lbl.setText(new_text)
                    changed = True
                if not lbl.isVisible():
                    lbl.show()
                    changed = True
            else:
                if lbl.text():
                    lbl.setText("")
                    changed = True
                if lbl.isVisible():
                    lbl.hide()
                    changed = True

        should_show = (
            not self._expanded
            and not self._dragging
            and not self._feed_dismissed
            and bool(recent)
            and (self._current_status in ("Thinking...", "Acting", "Speaking") or self._feed_hide_timer.isActive())
        )
        was_visible = self._feed_widget.isVisible()
        if should_show == was_visible and not changed:
            return
        if should_show:
            self._position_side_widget(self._feed_widget)
            self._feed_widget.show()
            self._exclude_from_capture(self._feed_widget)
            self._feed_widget.raise_()
            self._feed_widget.update()
        else:
            self._feed_widget.hide()

    def eventFilter(self, watched, event) -> bool:
        if watched is self._panel:
            etype = event.type()
            if etype == event.Type.Enter:
                self._collapse_timer.stop()
                return False
            if etype == event.Type.Leave:
                self._collapse_timer.start()
                return False
            if etype == event.Type.ActivationChange and not self._panel.isActiveWindow():
                if self._expanded and not self._dragging and not self._orb.underMouse():
                    if self._input.hasFocus():
                        self._input.clearFocus()
                    self._collapse_now()
                return False
        if watched is getattr(self, "_input", None):
            if event.type() == event.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                self._input.clearFocus()
                self._collapse_now()
                return True
            if event.type() == event.Type.FocusOut:
                in_panel = self._panel.isVisible() and self._panel.rect().contains(
                    self._panel.mapFromGlobal(QCursor.pos())
                )
                if in_panel:
                    self._collapse_timer.start()
                else:
                    self._collapse_now()
                return False
        if watched is self._feed_widget:
            if event.type() == event.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._feed_dismissed = True
                self._feed_hide_timer.stop()
                self._feed_widget.hide()
                return True
            return False
        if watched is self._orb:
            etype = event.type()
            if etype == event.Type.Enter:
                self._expand()
                return False
            if etype == event.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._drag_press_pos = event.globalPosition().toPoint()
                self._drag_hold_timer.start()
                return True
            if etype == event.Type.MouseMove:
                if self._dragging and self._drag_offset is not None:
                    self.move(event.globalPosition().toPoint() - self._drag_offset)
                    return True
                if self._drag_hold_timer.isActive() and self._drag_press_pos is not None:
                    moved = (event.globalPosition().toPoint() - self._drag_press_pos).manhattanLength()
                    if moved > 10:
                        self._drag_hold_timer.stop()
                        self._drag_press_pos = None
                return False
            if etype == event.Type.MouseButtonRelease:
                self._drag_hold_timer.stop()
                self._drag_press_pos = None
                if self._dragging:
                    self._dragging = False
                    self._drag_offset = None
                    self._orb.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))
                    self._snap_to_nearest_corner()
                    return True
                return False
        return super().eventFilter(watched, event)

    def _begin_orb_drag(self) -> None:
        """Unlock dragging after steady press-and-hold on the fixed 76x76 orb window."""
        if not (QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
            self._drag_press_pos = None
            return
        cursor_pos = QCursor.pos()
        if self._drag_press_pos is None or (cursor_pos - self._drag_press_pos).manhattanLength() > 10:
            self._drag_press_pos = None
            return
        self._expanded = False
        self._panel.hide()
        self._feed_widget.hide()
        self._drag_offset = cursor_pos - self.frameGeometry().topLeft()
        self._dragging = True
        self._orb.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))

    def _snap_to_nearest_corner(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        center = self._orb.mapToGlobal(self._orb.rect().center())
        horiz = "left" if center.x() < avail.center().x() else "right"
        vert = "top" if center.y() < avail.center().y() else "bottom"
        self.set_corner(f"{vert}-{horiz}")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # Hide Sylvan's own HUD from mss/BitBlt screen captures so OCR never reads Sylvan controls
        self._exclude_from_capture(self)

    def enterEvent(self, event) -> None:
        if self._expanded or self._orb.underMouse():
            self._expand()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._collapse_timer.start()
        super().leaveEvent(event)

    def contextMenuEvent(self, event) -> None:
        menu = QMenu(self)
        for corner in CORNERS:
            act = QAction(f"Snap to {corner.replace('-', ' ').title()}", self)
            act.triggered.connect(lambda _=False, c=corner: self.set_corner(c))
            menu.addAction(act)
        menu.addSeparator()
        quit_act = QAction("Quit Sylvan", self)
        quit_act.triggered.connect(self._on_quit)
        menu.addAction(quit_act)
        menu.exec(event.globalPos())

    def _setup_tray(self) -> None:
        self._tray = QSystemTrayIcon(_make_tray_icon(), self)
        menu = QMenu()
        toggle_action = QAction("Show / Hide HUD", self)
        toggle_action.triggered.connect(self.toggle_visibility)
        quit_action = QAction("Quit Sylvan", self)
        quit_action.triggered.connect(self._on_quit)
        menu.addAction(toggle_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self._tray.setContextMenu(menu)
        self._tray.setToolTip("Sylvan Desktop Assistant")
        self._tray.show()

    def toggle_visibility(self) -> None:
        if self.isVisible():
            self._panel.hide()
            self._feed_widget.hide()
            self.hide()
        else:
            self.show()
            self.raise_()

    def _handle_open_settings(self) -> None:
        if self._expanded:
            self._expanded = False
            self._panel.hide()
            self._position_at_corner()
        if self._on_open_settings:
            self._on_open_settings()

    def _handle_mute(self) -> None:
        self._muted = not self._muted
        self._mute_btn.setText("Muted" if self._muted else "Mic")
        self._on_toggle_mute(self._muted)

    def set_speaker_muted(self, muted: bool) -> None:
        self._speaker_muted = bool(muted)
        self._speaker_btn.setText("Silent" if self._speaker_muted else "Voice")
        if self._speaker_muted:
            self._speaker_btn.setStyleSheet(
                "background-color: rgba(244, 63, 94, 38); border-color: rgba(244, 63, 94, 100); color: #fda4af;"
            )
        else:
            self._speaker_btn.setStyleSheet("")

    def _handle_speaker_mute(self) -> None:
        self.set_speaker_muted(not self._speaker_muted)
        if self._on_toggle_speaker_mute:
            self._on_toggle_speaker_mute(self._speaker_muted)

    def set_turbo(self, enabled: bool) -> None:
        self._turbo = bool(enabled)
        self._orb.set_turbo(self._turbo)
        self._turbo_btn.setText("Turbo On" if self._turbo else "Turbo")
        if self._turbo:
            self._turbo_btn.setStyleSheet(
                "background-color: rgba(250, 204, 21, 38); border-color: rgba(250, 204, 21, 110); color: #fde047;"
            )
        else:
            self._turbo_btn.setStyleSheet("")

    def _handle_turbo(self) -> None:
        self.set_turbo(not self._turbo)
        if self._on_toggle_turbo:
            self._on_toggle_turbo(self._turbo)

    def set_watching(self, watching: bool) -> None:
        """Sync the Watch button state when toggled programmatically by Sylvan."""
        self._watching = bool(watching)
        self._watch_btn.setText("Watch On" if self._watching else "Watch")

    def _handle_watch(self) -> None:
        self.set_watching(not self._watching)
        self._on_toggle_watch(self._watching)

    def _handle_submit(self) -> None:
        text = self._input.text().strip()
        if not text:
            return
        self._input.clear()
        self._input.clearFocus()
        self._collapse_now()
        self._on_send_text(text)

    def set_status(self, status: str) -> None:
        color = {
            "Idle": "#94a3b8",
            "Connecting...": "#fbbf24",
            "Listening": "#34d399",
            "Thinking...": "#818cf8",
            "Speaking": "#38bdf8",
            "Acting": "#c084fc",
        }.get(status, "#f8fafc")
        self._current_status = status
        self._orb.set_status(status)
        self._status_label.setStyleSheet(f"color: {color}; border: none; background: transparent;")
        self._status_label.setText(status)
        self._session_active = status != "Idle"
        self._start_btn.setText("Pause" if self._session_active else "Start")

        if status in ("Thinking...", "Acting", "Speaking"):
            self._feed_hide_timer.stop()
            if status == "Acting":
                self._turn_active_role = None
            if not self._expanded and not self._dragging and not self._drag_hold_timer.isActive() and not self._feed_dismissed and self._history:
                self._position_side_widget(self._feed_widget)
                self._feed_widget.show()
                self._exclude_from_capture(self._feed_widget)
                self._feed_widget.raise_()
                self._feed_widget.update()
        elif status == "Listening":
            self._turn_active_role = None
            if self._feed_widget.isVisible():
                self._feed_hide_timer.start()
        elif status == "Idle":
            self._feed_hide_timer.stop()
            self._turn_active_role = None
            self._feed_dismissed = False
            self._history.clear()
            self._feed_widget.hide()

    def set_transcript(self, role: str, text: str) -> None:
        cleaned = " ".join(text.split()).strip()
        if not cleaned:
            return
        self._feed_dismissed = False
        self._orb.set_activity_hint(role, cleaned)
        snippet = cleaned if len(cleaned) <= 110 else cleaned[:107] + "..."
        self._transcript_label.setText(f"{role}: {snippet}")

        # Merge streaming transcription chunks for the same utterance instead of flooding 3 lines
        if role in ("You", "Sylvan") and self._history and self._turn_active_role == role:
            prev_role, prev_text = self._history[-1]
            if prev_role == role:
                self._history[-1] = (role, f"{prev_text} {cleaned}".strip())
            else:
                self._history.append((role, cleaned))
        else:
            self._history.append((role, cleaned))
        self._turn_active_role = role if role in ("You", "Sylvan") else None
        if len(self._history) > 6:
            self._history = self._history[-6:]
        self._refresh_feed_labels()

    def add_error(self, full_error: str) -> None:
        """Record a full error/traceback so the user can copy all traces in one click."""
        self._errors.append(full_error.strip())
        self._copy_err_btn.setText(f"Traces ({len(self._errors)})")
        self._copy_err_btn.setStyleSheet(
            "background-color: rgba(234, 88, 12, 160); border-color: #fb923c; color: #ffffff;"
        )

    def _copy_errors(self) -> None:
        clipboard = QApplication.clipboard()
        parts: list[str] = []
        log_path = Path(__file__).resolve().parents[3] / "logs" / "sylvan.log"
        if log_path.exists():
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            parts.append("=== SYLVAN TRACE LOG (last 300 lines) ===\n" + "\n".join(lines[-300:]))
        if self._errors:
            parts.append("=== EXCEPTIONS ===\n" + "\n\n---\n\n".join(self._errors))
        if not parts:
            clipboard.setText("No traces or errors recorded yet.")
            self.set_transcript("System", "No traces to copy yet.")
            return
        clipboard.setText("\n\n".join(parts))
        self.set_transcript("System", "Copied traces to clipboard.")
