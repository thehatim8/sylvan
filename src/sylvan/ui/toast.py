"""Interactive Windows-style Allow/Block toast notification for Tier 2 actions."""

from __future__ import annotations

import asyncio
import winsound
from typing import Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication, QTextOption
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class ApprovalToast(QWidget):
    """Bottom-right always-on-top toast popup with Allow and Block buttons."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            # Never take the keyboard: an Enter or Space the user is typing elsewhere must not press "Allow", and the
            # chat box Sylvan is about to type into has to keep its focus.
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setFixedWidth(380)
        self.setStyleSheet(
            """
            QWidget {
                background-color: #181a20;
                color: #f3f4f6;
                border: 1px solid #303440;
                border-radius: 10px;
                font-family: 'Segoe UI';
            }
            QLabel#header {
                font-size: 12px;
                font-weight: 600;
                color: #fbbf24;
                border: none;
            }
            QLabel#summary {
                font-size: 14px;
                font-weight: 700;
                color: #ffffff;
                border: none;
            }
            QPlainTextEdit#detail {
                font-size: 12px;
                color: #cbd5e1;
                background-color: #111318;
                padding: 8px;
                border-radius: 6px;
                border: 1px solid #262933;
            }
            QPushButton#allowBtn {
                background-color: #16a34a;
                color: #ffffff;
                font-weight: 600;
                padding: 8px 16px;
                border-radius: 6px;
                border: none;
            }
            QPushButton#allowBtn:hover { background-color: #15803d; }
            QPushButton#blockBtn {
                background-color: #dc2626;
                color: #ffffff;
                font-weight: 600;
                padding: 8px 16px;
                border-radius: 6px;
                border: none;
            }
            QPushButton#blockBtn:hover { background-color: #b91c1c; }
            """
        )

        self._future: Optional[asyncio.Future[bool]] = None
        self._remaining = 30

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self._header_label = QLabel("Sylvan Permission Request (30s)")
        self._header_label.setObjectName("header")
        layout.addWidget(self._header_label)

        self._summary_label = QLabel("")
        self._summary_label.setObjectName("summary")
        self._summary_label.setWordWrap(True)
        layout.addWidget(self._summary_label)

        # Plain text (a message can't pass itself off as formatting), wraps inside long links, scrolls when very long.
        self._detail_label = QPlainTextEdit("")
        self._detail_label.setObjectName("detail")
        self._detail_label.setReadOnly(True)
        self._detail_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._detail_label.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self._detail_label.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self._detail_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self._allow_btn = QPushButton("Allow")
        self._allow_btn.setObjectName("allowBtn")
        self._allow_btn.clicked.connect(lambda: self._resolve(True))

        self._block_btn = QPushButton("Block")
        self._block_btn.setObjectName("blockBtn")
        self._block_btn.clicked.connect(lambda: self._resolve(False))

        btn_row.addWidget(self._allow_btn)
        btn_row.addWidget(self._block_btn)
        layout.addLayout(btn_row)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_tick)

    MAX_DETAIL_HEIGHT = 300

    def _set_detail(self, text: str) -> None:
        """Show all of the text the user is approving, growing the box to fit (then scrolling)."""
        box = self._detail_label
        box.setPlainText(text)
        margins = self.layout().contentsMargins()
        box.setFixedWidth(self.width() - margins.left() - margins.right())
        self.ensurePolished()
        box.ensurePolished()
        chrome = 2 * int(box.document().documentMargin()) + 22  # style padding, border, scroll bar allowance
        flags = int(Qt.TextFlag.TextWrapAnywhere)
        rect = box.fontMetrics().boundingRect(0, 0, box.width() - chrome - 10, 100000, flags, text)
        box.setFixedHeight(min(self.MAX_DETAIL_HEIGHT, rect.height() + box.fontMetrics().lineSpacing() + chrome))

    def _position_bottom_right(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        self.adjustSize()
        x = avail.right() - self.width() - 18
        y = avail.bottom() - self.height() - 18
        self.move(x, y)

    def _on_tick(self) -> None:
        self._remaining -= 1
        if self._remaining <= 0:
            self._resolve(False)
            return
        self._header_label.setText(f"Sylvan Permission Request ({self._remaining}s)")

    def _resolve(self, allowed: bool) -> None:
        self._timer.stop()
        self.hide()
        if self._future is not None and not self._future.done():
            self._future.set_result(allowed)

    def force_block(self) -> None:
        """Immediately reject any active toast (e.g., on Kill Switch)."""
        if self.isVisible() or (self._future is not None and not self._future.done()):
            self._resolve(False)

    async def request_approval(
        self,
        summary: str,
        detail: str,
        timeout_seconds: int = 30,
    ) -> bool:
        """Show the toast and await user Allow/Block click (defaults to Block on timeout)."""
        loop = asyncio.get_running_loop()
        self._future = loop.create_future()
        self._remaining = max(1, timeout_seconds)

        self._header_label.setText(f"Sylvan Permission Request ({self._remaining}s)")
        self._summary_label.setText(summary)
        self._set_detail(detail)

        self._position_bottom_right()
        self.show()
        self.raise_()
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

        self._timer.start()
        return await self._future
