"""任务页顶部拖放卡片（空列表 128px 大卡片 / 有任务 56px 单行紧凑条）。

整窗拖放由 MainWindow 统一处理，本控件只负责视觉反馈（高亮 / 提示文案），
不注册自己的 drop handler，避免一次拖入被提交两次。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.theme.fonts import text_font
from ui.theme.icons import ICON_FOLDER, glyph_pixmap
from ui.theme.theme_manager import get_current_theme, repolish
from ui.widgets.action_button import SpacedPushButton
from ui.widgets.smooth_label import SmoothLabel

DEFAULT_TITLE = "拖入压缩包或文件夹"
DEFAULT_SUBTITLE = "支持 ZIP / RAR / 7Z / TAR 与伪装后缀，自动递归解压"
DRAG_TITLE = "松开放置文件"
DRAG_SUBTITLE = "将立即开始识别与解压"
COMPACT_TITLE = "拖入压缩包或文件夹 · 支持 ZIP / RAR / 7Z / TAR 与伪装后缀"


class DropCard(QFrame):
    """拖放目标卡片（支持 128px 大卡片与 56px 单行紧凑条自动切换）。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("DropCard")
        self._compact: bool = False
        self._drag_active: bool = False
        self._received_hint: str = ""
        self.setFixedHeight(128)
        self.setProperty("drag", "false")
        self.setProperty("compact", "false")

        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(20, 16, 20, 16)
        self._lay.setSpacing(16)

        # ---- 图标底板（展开 56x56 / 紧凑 28x28） ----
        self.icon_box = QLabel(self)
        self.icon_box.setObjectName("DropIconBox")
        self.icon_box.setFixedSize(56, 56)
        self.icon_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._refresh_icon()
        self._lay.addWidget(self.icon_box, 0, Qt.AlignmentFlag.AlignVCenter)

        # ---- 文案 ----
        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(4)
        text_col.addStretch(1)

        self.title_label = SmoothLabel(DEFAULT_TITLE, self, get_current_theme().text)
        self.title_label.setObjectName("DropTitle")
        self.title_label.setFont(text_font(16, QFont.Weight.DemiBold))
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        text_col.addWidget(self.title_label)

        self.subtitle_label = QLabel(DEFAULT_SUBTITLE, self)
        self.subtitle_label.setObjectName("DropSubtitle")
        self.subtitle_label.setWordWrap(False)
        self.subtitle_label.setMinimumWidth(0)
        self.subtitle_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        text_col.addWidget(self.subtitle_label)
        text_col.addStretch(1)
        self._lay.addLayout(text_col, 1)

        # ---- 动作按钮 ----
        self.btn_select_files = SpacedPushButton("选择文件", self)
        self.btn_select_files.setObjectName("Primary")
        self.btn_select_files.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_select_files.setMinimumWidth(96)
        self.btn_select_files.setFixedHeight(32)

        self.btn_select_dir = SpacedPushButton("选择文件夹", self)
        self.btn_select_dir.setObjectName("Secondary")
        self.btn_select_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_select_dir.setMinimumWidth(104)
        self.btn_select_dir.setFixedHeight(32)
        self.btn_select_folder = self.btn_select_dir  # 兼容别名

        self._lay.addWidget(self.btn_select_files, 0, Qt.AlignmentFlag.AlignVCenter)
        self._lay.addWidget(self.btn_select_dir, 0, Qt.AlignmentFlag.AlignVCenter)

        # 向后兼容旧字段名
        self._hint_label = self.subtitle_label

    # ---- 紧凑态切换 ----
    def is_compact(self) -> bool:
        return self._compact

    def set_compact(self, compact: bool) -> None:
        target = bool(compact)
        if target == self._compact:
            return
        self._compact = target
        self.setProperty("compact", "true" if target else "false")
        if target:
            self.setFixedHeight(56)
            self._lay.setContentsMargins(16, 8, 16, 8)
            self._lay.setSpacing(12)
            self.icon_box.setFixedSize(28, 28)
            self.title_label.setFont(text_font(13, QFont.Weight.DemiBold))
            self.subtitle_label.setVisible(False)
        else:
            self.setFixedHeight(128)
            self._lay.setContentsMargins(20, 16, 20, 16)
            self._lay.setSpacing(16)
            self.icon_box.setFixedSize(56, 56)
            self.title_label.setFont(text_font(16, QFont.Weight.DemiBold))
            self.subtitle_label.setVisible(True)
        self._sync_texts()
        self._refresh_icon()
        repolish(self)
        self.updateGeometry()
        self.update()

    def _sync_texts(self) -> None:
        if self._drag_active:
            self.title_label.setText(DRAG_TITLE)
            self.title_label.setToolTip("")
            self.subtitle_label.setText(DRAG_SUBTITLE)
            return

        if self._compact:
            if self._received_hint:
                avail_w = max(160, self.title_label.width() or 360)
                elided = self.title_label.fontMetrics().elidedText(
                    self._received_hint, Qt.TextElideMode.ElideMiddle, avail_w
                )
                self.title_label.setText(elided)
                self.title_label.setToolTip(self._received_hint if elided != self._received_hint else "")
            else:
                self.title_label.setText(COMPACT_TITLE)
                self.title_label.setToolTip("")
            self.subtitle_label.setText(self._received_hint or DEFAULT_SUBTITLE)
        else:
            self.title_label.setText(DEFAULT_TITLE)
            self.title_label.setToolTip("")
            self.subtitle_label.setText(self._received_hint or DEFAULT_SUBTITLE)

    # ---- 图标 ----
    def _refresh_icon(self) -> None:
        theme = get_current_theme()
        icon_px = 16 if self._compact else 26
        pixmap = glyph_pixmap(ICON_FOLDER, theme.accent, icon_px, dpr=self.devicePixelRatioF() or 2.0)
        self.icon_box.setPixmap(pixmap)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if self._compact and self._received_hint and not self._drag_active:
            self._sync_texts()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._refresh_icon()

    # ---- 拖拽高亮 ----
    def set_drag_active(self, active: bool) -> None:
        self._drag_active = bool(active)
        self.setProperty("drag", "true" if self._drag_active else "false")
        self._sync_texts()
        repolish(self)
        self.update()

    # 兼容旧方法名
    def _set_drag_active(self, active: bool) -> None:
        self.set_drag_active(active)

    # ---- 提示 ----
    def set_received_hint(self, text: str) -> None:
        self._received_hint = str(text or "")
        self.subtitle_label.setText(self._received_hint)
        self._sync_texts()

    def reset_hint(self) -> None:
        self._received_hint = ""
        self.subtitle_label.setText(DEFAULT_SUBTITLE)
        self._sync_texts()
