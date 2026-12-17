"""状态胶囊委托与通用表格行委托：真胶囊圆角 + 整行悬停统一反馈。

表格单元格文本保持原样（测试断言依赖 item.text()），着色只发生在绘制层。
状态文本不做归一化：成功 / 失败 / 失败(缺失分卷: ...) / 排队中 / 正在提取 / 验证密码 /
待确认继续 / 已跳过 / 已跳过(非首卷分卷) / 已跳过(文件过小) 都原样显示。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QToolTip,
)

from ui.theme.theme_manager import get_current_theme
from ui.theme.tokens import Tokens

PILL_HEIGHT = 20
PILL_PADDING = 10
LEFT_PADDING = 12

_HOVER_PROP = "_hovered_row"
_HOVER_FILTER_ATTR = "_sb_row_hover_filter"


class _TableRowHoverFilter(QObject):
    """挂在表格 viewport 上的轻量事件过滤器，维护整行 _hovered_row 并触发局部重绘。"""

    def __init__(self, view: QAbstractItemView):
        super().__init__(view)
        self._view = view

    def _repaint_row(self, row: int) -> None:
        if row < 0:
            return
        vp = self._view.viewport()
        if vp is None:
            return
        if isinstance(self._view, QTableView):
            y = self._view.rowViewportPosition(row)
            h = self._view.rowHeight(row)
            if h > 0:
                vp.update(QRect(0, y, vp.width(), h))
                return
        vp.update()

    def _set_hovered_row(self, new_row: int) -> None:
        old_raw = self._view.property(_HOVER_PROP)
        old_row = old_raw if isinstance(old_raw, int) else -1
        if new_row == old_row:
            return
        self._view.setProperty(_HOVER_PROP, new_row)
        self._repaint_row(old_row)
        self._repaint_row(new_row)

    def eventFilter(self, obj, event):  # noqa: N802
        etype = event.type()
        if etype in (QEvent.Type.MouseMove, QEvent.Type.HoverMove):
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self._view.indexAt(pos)
            self._set_hovered_row(idx.row() if idx.isValid() else -1)
        elif etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
            vp = self._view.viewport()
            if vp is not None:
                local_pos = vp.mapFromGlobal(QCursor.pos())
                if vp.rect().contains(local_pos):
                    idx = self._view.indexAt(local_pos)
                    if idx.isValid():
                        self._set_hovered_row(idx.row())
                        return False
            self._set_hovered_row(-1)
        return False


def _ensure_row_hover_tracker(view: QAbstractItemView | None) -> None:
    """为父表格幂等安装整行悬停跟踪过滤器。"""
    if view is None or not isinstance(view, QAbstractItemView):
        return
    if getattr(view, _HOVER_FILTER_ATTR, None) is not None:
        return
    vp = view.viewport()
    if vp is None:
        return
    view.setProperty(_HOVER_PROP, -1)
    view.setMouseTracking(True)
    vp.setMouseTracking(True)
    flt = _TableRowHoverFilter(view)
    vp.installEventFilter(flt)
    setattr(view, _HOVER_FILTER_ATTR, flt)


def _is_row_hovered(delegate: QStyledItemDelegate, option: QStyleOptionViewItem, index) -> bool:
    """判断当前单元格所在行是否处于表格整行悬停态。

    注意：严禁在 PySide6 委托 paint() 中读取 ``option.widget`` 裸指针（部分版本会触发
    access violation），统一通过委托的 ``parent()`` 读取父表格的 ``_hovered_row``。
    """
    parent = delegate.parent()
    if not isinstance(parent, QAbstractItemView):
        return False
    hovered_row = parent.property(_HOVER_PROP)
    if not isinstance(hovered_row, int) or hovered_row < 0:
        return False
    row = index.row() if hasattr(index, "row") else -1
    return isinstance(row, int) and row == hovered_row


def status_palette(tokens: Tokens, status: str) -> tuple[str, str]:
    """状态文本 → (前景色, 背景色)。"""
    text = (status or "").strip()
    if text.startswith("成功"):
        return tokens.success, tokens.success_bg
    if text.startswith("失败") or "失败" in text or "中止" in text or "缺失分卷" in text:
        return tokens.danger, tokens.danger_bg
    if text.startswith("待确认") or "待确认" in text:
        return tokens.warning, tokens.warning_bg
    if text.startswith("已跳过") or "跳过" in text:
        return tokens.warning, tokens.warning_bg
    if text.startswith("待开始"):
        return tokens.accent, tokens.accent_tint
    if text.startswith("正在提取") or text.startswith("验证密码") or "正在" in text:
        return tokens.accent, tokens.accent_tint
    return tokens.neutral, tokens.neutral_bg


def status_pill_font(base: QFont) -> QFont:
    font = QFont(base)
    font.setPixelSize(11)
    font.setBold(True)
    return font


class StatusPillDelegate(QStyledItemDelegate):
    """第 2 列（处理状态）专用委托：真胶囊圆角 + 整行悬停底色。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        if isinstance(parent, QAbstractItemView):
            _ensure_row_hover_tracker(parent)

    def paint(self, painter, option, index):  # noqa: D102
        theme = get_current_theme()
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        rect = option.rect
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = (not selected) and _is_row_hovered(self, option, index)

        if selected:
            painter.fillRect(rect, QColor(theme.selection))
        elif hovered:
            painter.fillRect(rect, QColor(theme.row_hover))

        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        if text:
            font = status_pill_font(option.font)
            metrics = QFontMetrics(font)
            fg, bg = status_palette(theme, text)
            max_pill_w = max(0, rect.width() - LEFT_PADDING * 2)
            raw_pill_w = metrics.horizontalAdvance(text) + PILL_PADDING * 2
            pill_w = min(raw_pill_w, max_pill_w)
            x = rect.left() + LEFT_PADDING
            y = rect.top() + (rect.height() - PILL_HEIGHT) / 2.0

            if pill_w > 0:
                pill_rect = QRectF(x, y, pill_w, PILL_HEIGHT)
                pill_radius = pill_rect.height() / 2.0
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(bg))
                painter.drawRoundedRect(pill_rect, pill_radius, pill_radius)

                inner_w = max(0, int(pill_w - PILL_PADDING * 2))
                display_text = (
                    metrics.elidedText(text, Qt.TextElideMode.ElideRight, inner_w)
                    if raw_pill_w > max_pill_w and inner_w > 0
                    else text
                )
                painter.setFont(font)
                painter.setPen(QColor(fg))
                painter.drawText(
                    pill_rect,
                    int(Qt.AlignmentFlag.AlignCenter),
                    display_text,
                )

        # 行分隔线（QSS 的 item 边框对自绘委托无效，这里补上并关闭抗锯齿以保持与文字行一致）
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setPen(QColor(theme.divider))
        painter.drawLine(rect.left(), rect.bottom(), rect.right() + 1, rect.bottom())
        painter.restore()

    def sizeHint(self, option, index) -> QSize:  # noqa: D102
        size = super().sizeHint(option, index)
        return QSize(size.width(), max(size.height(), 44))

    def helpEvent(self, event, view, option, index):  # noqa: N802
        if event is not None and event.type() == QEvent.Type.ToolTip and index.isValid():
            tip = index.data(Qt.ItemDataRole.ToolTipRole)
            text = str(tip or "").strip()
            if not text:
                text = str(index.data(Qt.ItemDataRole.DisplayRole) or "").strip()
            if text:
                QToolTip.showText(event.globalPos(), text, view, option.rect)
                return True
            QToolTip.hideText()
            return False
        return super().helpEvent(event, view, option, index)


class RowTextDelegate(QStyledItemDelegate):
    """通用文本列委托：自绘行背景（选中 / 整行悬停）+ 12px 左内边距 + 底部分隔线。

    所有列共用同一套背景绘制与 _hovered_row 状态，行悬停时整行颜色一致无半行断裂；
    路径文本（含 \\ 或 /）自动采用 ElideMiddle 中间省略，普通文本保持 ElideRight，
    并在未显式设置 ToolTipRole 时自动以全文作为悬停提示兜底。
    """

    TEXT_PADDING = 12
    RIGHT_PADDING = 8

    def cell_text(self, index) -> str:
        return str(index.data(Qt.ItemDataRole.DisplayRole) or "")

    def __init__(self, parent=None, color_key: str = "text2"):
        super().__init__(parent)
        self._color_key = color_key
        if isinstance(parent, QAbstractItemView):
            _ensure_row_hover_tracker(parent)

    @staticmethod
    def elide_mode_for_text(text: str) -> Qt.TextElideMode:
        if "\\" in text or "/" in text:
            return Qt.TextElideMode.ElideMiddle
        return Qt.TextElideMode.ElideRight

    def initStyleOption(self, option: QStyleOptionViewItem, index):  # noqa: N802
        super().initStyleOption(option, index)
        theme = get_current_theme()
        color = theme.text if self._color_key == "text" else theme.text2
        option.palette.setColor(option.palette.ColorRole.Text, QColor(color))
        option.palette.setColor(option.palette.ColorRole.HighlightedText, QColor(theme.text))

    def helpEvent(self, event, view, option, index):  # noqa: N802
        if event is not None and event.type() == QEvent.Type.ToolTip and index.isValid():
            tip = index.data(Qt.ItemDataRole.ToolTipRole)
            text = str(tip or "").strip()
            if not text:
                text = str(index.data(Qt.ItemDataRole.DisplayRole) or "").strip()
            if text:
                QToolTip.showText(event.globalPos(), text, view, option.rect)
                return True
            QToolTip.hideText()
            return False
        return super().helpEvent(event, view, option, index)

    def paint(self, painter, option, index):  # noqa: D102
        theme = get_current_theme()
        painter.save()
        rect = option.rect
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = (not selected) and _is_row_hovered(self, option, index)

        if selected:
            painter.fillRect(rect, QColor(theme.selection))
        elif hovered:
            painter.fillRect(rect, QColor(theme.row_hover))

        text = self.cell_text(index)
        if text:
            painter.setFont(option.font)
            if selected or self._color_key == "text":
                color = theme.text
            else:
                color = theme.text2
            painter.setPen(QColor(color))
            text_rect = rect.adjusted(self.TEXT_PADDING, 0, -self.RIGHT_PADDING, 0)
            metrics = painter.fontMetrics()
            elide_mode = self.elide_mode_for_text(text)
            elided = metrics.elidedText(text, elide_mode, max(0, text_rect.width()))
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )

        painter.setPen(QColor(theme.divider))
        painter.drawLine(rect.left(), rect.bottom(), rect.right() + 1, rect.bottom())
        painter.restore()


class PrimaryTextDelegate(RowTextDelegate):
    """主文本列（文件名 / 密码）：theme.text 颜色。"""

    def __init__(self, parent=None):
        super().__init__(parent, color_key="text")


class SecondaryTextDelegate(RowTextDelegate):
    """次要文本列（引擎 / 备注 / 次数 / 标签）：theme.text2 颜色。"""

    def __init__(self, parent=None):
        super().__init__(parent, color_key="text2")
