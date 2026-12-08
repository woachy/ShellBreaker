"""路径选择控件：自适应只读等宽输入框（内嵌清除）+ 32×32 图标浏览按钮。"""
from __future__ import annotations

import os
import weakref

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from ui.theme.icons import ICON_CANCEL, ICON_FOLDER_OPEN, glyph_icon
from ui.theme.theme_manager import ensure_theme, get_current_theme, get_theme_notifier
from ui.widgets.action_button import SpacedPushButton


class PathPicker(QWidget):
    """自适应只读路径框（内嵌 × 清除） + 32×32 [浏览…] 图标按钮。"""

    path_changed = Signal(str)

    FILE = "file"
    DIR = "dir"

    def __init__(
        self,
        dialog_title: str,
        mode: str = FILE,
        placeholder: str = "",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        ensure_theme(self)
        self._dialog_title = dialog_title
        self._mode = mode

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMaximumWidth(460)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self.line_edit = QLineEdit(self)
        self.line_edit.setReadOnly(True)
        self.line_edit.setPlaceholderText(placeholder)
        self.line_edit.setMinimumWidth(150)
        self.line_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.line_edit.setProperty("mono", "true")
        self.line_edit.installEventFilter(self)
        lay.addWidget(self.line_edit, 1)

        # 内嵌于输入框右侧的紧凑 × 清除按钮（保留 self.btn_clear 属性名）
        self.btn_clear = QPushButton("", self.line_edit)
        self.btn_clear.setObjectName("LineEditClearButton")
        self.btn_clear.setFixedSize(20, 20)
        self.btn_clear.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_clear.setIconSize(QSize(12, 12))
        self.btn_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clear.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_clear.setToolTip("清除")
        self.btn_clear.setAccessibleName("清除")

        self.btn_browse = SpacedPushButton("", self)
        self.btn_browse.setObjectName("Secondary")
        self.btn_browse.setProperty("iconOnly", "true")
        self.btn_browse.setFixedSize(32, 32)
        self.btn_browse.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_browse.setIconSize(QSize(16, 16))
        self.btn_browse.setToolTip("浏览…")
        self.btn_browse.setAccessibleName("浏览")
        self.btn_browse.setCursor(Qt.CursorShape.PointingHandCursor)
        lay.addWidget(self.btn_browse)

        self.line_edit.textChanged.connect(self._sync_clear_button)
        self.btn_browse.clicked.connect(self._on_browse)
        self.btn_clear.clicked.connect(self._on_clear)

        picker_ref = weakref.ref(self)

        def _on_theme(_mode: str) -> None:
            inst = picker_ref()
            if inst is None:
                try:
                    get_theme_notifier().theme_changed.disconnect(_on_theme)
                except (RuntimeError, TypeError):
                    pass
                return
            try:
                inst._on_theme_changed(_mode)
            except RuntimeError:
                pass

        self._theme_cb = _on_theme
        get_theme_notifier().theme_changed.connect(self._theme_cb)
        self._sync_clear_button()
        self._refresh_icon()

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(360, 32)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(188, 32)

    def _on_theme_changed(self, _mode: str) -> None:
        self._refresh_icon()

    def _position_clear_button(self) -> None:
        w = self.line_edit.width()
        h = self.line_edit.height()
        bw = self.btn_clear.width()
        bh = self.btn_clear.height()
        if w > bw + 6 and h > 0:
            self.btn_clear.move(w - bw - 5, max(0, (h - bh) // 2))

    def _sync_clear_button(self, *_args) -> None:
        has_text = bool(self.line_edit.text())
        self.btn_clear.setVisible(has_text)
        self.line_edit.setTextMargins(0, 0, 26 if has_text else 0, 0)
        if has_text:
            self._position_clear_button()

    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self.line_edit and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._position_clear_button()
        return super().eventFilter(obj, event)

    # ---- 值 ----
    def path(self) -> str:
        return self.line_edit.text().strip()

    def set_path(self, path: str):
        self.line_edit.setText(path or "")
        self.line_edit.setToolTip(path or "")
        self.line_edit.setCursorPosition(0)
        self._sync_clear_button()

    def clear(self):
        self.set_path("")

    def _on_browse(self):
        if self._mode == self.DIR:
            path = QFileDialog.getExistingDirectory(self, self._dialog_title, self.path() or "")
        else:
            path, _ = QFileDialog.getOpenFileName(
                self,
                self._dialog_title,
                self.path() or "",
                "可执行文件 (*.exe);;所有文件 (*)",
            )
        if not path:
            return
        path = os.path.abspath(path)
        self.set_path(path)
        self.path_changed.emit(path)

    def _on_clear(self):
        if not self.path():
            return
        self.clear()
        self.path_changed.emit("")

    def _refresh_icon(self):
        theme = get_current_theme()
        try:
            self.btn_browse.setIcon(glyph_icon(ICON_FOLDER_OPEN, theme.text2, 16))
            self.btn_clear.setIcon(glyph_icon(ICON_CANCEL, theme.text3, 12))
        except Exception:
            pass

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._refresh_icon()
