"""设置行：左侧标题/说明（支持窄窗自动省略），右侧控件。"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPainter, QPaintEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget


class _ElidedLabel(QLabel):
    """窄窗下自动右侧省略（elidedText）的 QLabel，杜绝文字被硬切半个字。

    .text() 始终保持原始完整文本以兼容业务逻辑与测试断言；
    仅在绘制层按可用宽度省略，并在发生省略时自动补充完整文本 Tooltip。
    """

    def __init__(self, text: str = "", parent: QWidget | None = None):
        super().__init__(text, parent)
        self._auto_tooltip: bool = False
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        full_text = self.text()
        if not full_text:
            return

        rect = self.contentsRect()
        avail_w = max(0, rect.width())
        metrics = self.fontMetrics()
        elided = metrics.elidedText(full_text, Qt.TextElideMode.ElideRight, avail_w)

        if elided != full_text:
            if not self.toolTip() or self._auto_tooltip:
                self.setToolTip(full_text)
                self._auto_tooltip = True
        elif self._auto_tooltip:
            self.setToolTip("")
            self._auto_tooltip = False

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        p.setFont(self.font())
        p.setPen(self.palette().color(self.foregroundRole()))
        align = int(self.alignment() | Qt.AlignmentFlag.AlignVCenter)
        p.drawText(rect, align, elided)
        p.end()


class SettingRow(QWidget):
    """一行设置项（固定 64px，无边框，由 SettingsGroup 负责分隔线）。"""

    def __init__(self, title: str, desc: str = "", control: QWidget | None = None, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("SettingRow")
        self.setFixedHeight(64 if desc else 56)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 0, 16, 0)
        lay.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(3)
        text_col.addStretch(1)

        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("RowTitle")
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        text_col.addWidget(self.title_label)

        self.desc_label = _ElidedLabel(desc, self)
        self.desc_label.setObjectName("RowDesc")
        self.desc_label.setVisible(bool(desc))
        text_col.addWidget(self.desc_label)

        self.error_label = _ElidedLabel("", self)
        self.error_label.setObjectName("ErrorText")
        self.error_label.setVisible(False)
        text_col.addWidget(self.error_label)
        text_col.addStretch(1)

        lay.addLayout(text_col, 1)

        self.control = control
        if control is not None:
            is_stretchy = bool(
                control.sizePolicy().horizontalPolicy()
                in (QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding)
            )
            lay.addWidget(control, 1 if is_stretchy else 0, Qt.AlignmentFlag.AlignVCenter)

    # ---- 状态 ----
    def set_error(self, text: str):
        """行内错误提示（红色小字），空串表示清除。"""
        self.error_label.setText(text or "")
        self.error_label.setVisible(bool(text))
        self.desc_label.setVisible(bool(self.desc_label.text()) and not text)

    def set_muted(self, muted: bool):
        """把该行置为“当前不可用”的弱化状态。"""
        val = "true" if muted else "false"
        self.desc_label.setProperty("muted", val)
        self.title_label.setProperty("muted", val)
        for label in (self.title_label, self.desc_label):
            style = label.style()
            if style is not None:
                style.unpolish(label)
                style.polish(label)
            label.update()
        if self.control is not None:
            self.control.setEnabled(not muted)

    def has_error(self) -> bool:
        return self.error_label.isVisible()
