"""Click-through transparent ripple overlay showing exact click coordinates."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget


class ClickRippleOverlay(QWidget):
    """Brief (~300ms) click-through visual ripple rendered at the exact click point."""

    _SIZE = 72
    _DURATION_STEPS = 19  # 19 * 16ms ~= 304ms

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("SylvanClickOverlay")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(self._SIZE, self._SIZE)

        self._step = 0
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._advance)

    def _to_logical_point(self, x: int, y: int) -> tuple[int, int]:
        dpr = 1.0
        screens = QGuiApplication.screens()
        for screen in screens:
            geo = screen.geometry()
            sdpr = float(screen.devicePixelRatio() or 1.0)
            phys_left = int(geo.x() * sdpr)
            phys_top = int(geo.y() * sdpr)
            phys_right = phys_left + int(geo.width() * sdpr)
            phys_bottom = phys_top + int(geo.height() * sdpr)
            if phys_left <= x < phys_right and phys_top <= y < phys_bottom:
                dpr = sdpr
                break
        else:
            primary = QGuiApplication.primaryScreen()
            if primary is not None:
                dpr = float(primary.devicePixelRatio() or 1.0)
        return int(round(x / dpr)), int(round(y / dpr))

    def show_click(self, x: int, y: int) -> None:
        """Display the ripple animation centered on physical screen pixel (x, y)."""
        lx, ly = self._to_logical_point(int(x), int(y))
        half = self._SIZE // 2
        self.move(lx - half, ly - half)
        self._step = 0
        self.show()
        self.raise_()
        self.update()
        self._timer.start()

    def _advance(self) -> None:
        self._step += 1
        if self._step >= self._DURATION_STEPS:
            self._timer.stop()
            self.hide()
            return
        self.update()

    def paintEvent(self, _event) -> None:
        progress = min(1.0, max(0.0, self._step / float(self._DURATION_STEPS)))
        alpha = int(230 * (1.0 - progress))
        if alpha <= 0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        center = QPointF(self._SIZE / 2.0, self._SIZE / 2.0)

        # Expanding cyan-emerald ring
        radius = 6.0 + progress * 24.0
        ring_color = QColor(34, 211, 238, alpha)
        pen = QPen(ring_color, 2.5)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(center, radius, radius)

        # Crisp center dot
        dot_alpha = int(255 * (1.0 - progress * 0.7))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(16, 185, 129, dot_alpha))
        painter.drawEllipse(center, 4.0, 4.0)
