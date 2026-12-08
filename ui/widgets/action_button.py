"""统一图标+文字间距按钮组件：解决 Qt 原生 QPushButton 无法通过 QSS 设 icon-text 间距的问题。

保留全部原生 QSS 选择器（#Primary / #PrimaryButton / #Secondary / #Subtle / #DangerSubtle 等）
及其悬停、按下、禁用、选中状态视觉表现，兼容 100% / 125% / 150% DPI。
"""
from __future__ import annotations

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QIcon, QPaintEvent
from PySide6.QtWidgets import QPushButton, QStyle, QStyleOptionButton, QStylePainter, QWidget


class SpacedPushButton(QPushButton):
    """在图标与非空文本之间统一留出指定逻辑像素间距（默认 7px）的 QPushButton。"""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        gap: int = 7,
        left_align: bool = False,
    ):
        super().__init__(text, parent)
        self._icon_text_gap: int = max(0, int(gap))
        self._left_align: bool = bool(left_align)

    def icon_text_gap(self) -> int:
        return self._icon_text_gap

    def set_icon_text_gap(self, gap: int) -> None:
        new_gap = max(0, int(gap))
        if new_gap != self._icon_text_gap:
            self._icon_text_gap = new_gap
            self.updateGeometry()
            self.update()

    def _has_icon_and_text(self) -> bool:
        return (not self.icon().isNull()) and bool(self.text())

    def sizeHint(self) -> QSize:  # noqa: N802
        sz = super().sizeHint()
        if self._has_icon_and_text():
            return QSize(sz.width() + self._icon_text_gap, sz.height())
        return sz

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        sz = super().minimumSizeHint()
        if self._has_icon_and_text():
            return QSize(sz.width() + self._icon_text_gap, sz.height())
        return sz

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        if opt.icon.isNull() or not opt.text:
            super().paintEvent(event)
            return

        p = QStylePainter(self)
        bevel_opt = QStyleOptionButton(opt)
        bevel_opt.text = ""
        bevel_opt.icon = QIcon()
        p.drawControl(QStyle.ControlElement.CE_PushButtonBevel, bevel_opt)

        cr = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, opt, self)
        base_sz = (
            opt.iconSize
            if opt.iconSize.isValid() and not opt.iconSize.isEmpty()
            else QSize(16, 16)
        )
        actual_sz = opt.icon.actualSize(base_sz)
        iw = min(actual_sz.width() if actual_sz.width() > 0 else base_sz.width(), cr.width())
        ih = min(actual_sz.height() if actual_sz.height() > 0 else base_sz.height(), cr.height())

        fm = self.fontMetrics()
        tw = fm.horizontalAdvance(opt.text)
        gap = self._icon_text_gap

        if self._left_align:
            ix = cr.left()
            tx = ix + iw + gap
            tw_rect = max(0, cr.right() - tx + 1)
        else:
            total_w = min(cr.width(), iw + gap + tw)
            ix = cr.left() + max(0, (cr.width() - total_w) // 2)
            tx = ix + iw + gap
            tw_rect = max(0, min(tw + 2, cr.right() - tx + 1))

        iy = cr.top() + (cr.height() - ih) // 2
        icon_rect = QRect(ix, iy, iw, ih)
        icon_mode = (
            QIcon.Mode.Normal
            if (opt.state & QStyle.StateFlag.State_Enabled)
            else QIcon.Mode.Disabled
        )
        icon_state = (
            QIcon.State.On
            if (opt.state & QStyle.StateFlag.State_On)
            else QIcon.State.Off
        )
        opt.icon.paint(p, icon_rect, Qt.AlignmentFlag.AlignCenter, icon_mode, icon_state)

        label_opt = QStyleOptionButton(opt)
        label_opt.icon = QIcon()
        label_opt.iconSize = QSize(0, 0)
        label_opt.rect = QRect(tx, cr.top(), tw_rect, cr.height())
        p.drawControl(QStyle.ControlElement.CE_PushButtonLabel, label_opt)
        p.end()


ActionButton = SpacedPushButton
