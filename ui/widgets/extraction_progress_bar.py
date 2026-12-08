"""解压进度与绿格折叠组件 (ExtractionProgressWidget)。

符合 V2/V3 设计体系（适配全部经典与莫奈主题，零硬编码色值）：
- 左侧已完成层绿格区：
  - completed_count <= 0：不绘制、不占宽；
  - 1 <= completed_count <= max_green_cells：横向绘制等量柔和绿格 (10x14, r=2, gap=3)；
  - completed_count > max_green_cells：折叠收敛为「1 个绿格 + × N」加粗文本。
- 右侧当前层进度条区：
  - 圆角槽 (h=14, r=4) + 主题协调进度条（读取 theme.progress_bar / progress_cell / progress_track），
    支持不确定态往返滑块动画；
  - 右侧定宽 36px 右对齐紧凑文字（45% / 100% / 等待 / 中止 / 失败 / 跳过）。
"""
from __future__ import annotations

import math
from typing import Optional

from PySide6.QtCore import QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPaintEvent
from PySide6.QtWidgets import QSizePolicy, QTableView, QWidget

from ui.theme.theme_manager import get_current_theme
from ui.theme.tokens import Tokens

# 几何常量（逻辑像素）
_PAD_LEFT = 12.0
_PAD_RIGHT = 8.0
_CELL_W = 10.0
_CELL_H = 14.0
_CELL_RADIUS = 2.0
_CELL_GAP = 3.0
_COLLAPSED_TEXT_GAP = 4.0
_SECTION_GAP = 6.0
_TRACK_H = 14.0
_TRACK_RADIUS = 4.0
_TEXT_GAP = 6.0
_PERCENT_TEXT_W = 36.0
_MIN_TRACK_W = 24.0

_ANIM_INTERVAL_MS = 30
_ANIM_STEP = 0.032


class ExtractionProgressWidget(QWidget):
    """任务表「解压进度」列自绘控件：已完成层绿格（支持折叠）+ 当前层进度条。"""

    def __init__(self, max_green_cells: int = 5, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._max_green_cells: int = max(1, int(max_green_cells))
        self._current_percent: int = 0
        self._completed_count: int = 0
        self._status_text: str = ""
        self._terminal_state: Optional[str] = None
        self._has_started: bool = False
        self._waiting_state: bool = False

        # 不确定态往返滑块相位 [0.0, 2.0)
        self._anim_phase: float = 0.0
        self._indeterminate_timer = QTimer(self)
        self._indeterminate_timer.setInterval(_ANIM_INTERVAL_MS)
        self._indeterminate_timer.timeout.connect(self._on_anim_tick)

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)
        self.setMinimumWidth(150)
        self.setMinimumHeight(24)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    # ---- 只读属性 ----
    @property
    def current_percent(self) -> int:
        return self._current_percent

    @property
    def completed_count(self) -> int:
        return self._completed_count

    @property
    def max_green_cells(self) -> int:
        return self._max_green_cells

    @property
    def status_text(self) -> str:
        return self._status_text

    @property
    def terminal_state(self) -> Optional[str]:
        return self._terminal_state

    @property
    def is_collapsed(self) -> bool:
        return self._completed_count > self._max_green_cells

    @property
    def is_indeterminate(self) -> bool:
        return self._current_percent < 0 and self._terminal_state is None

    # ---- 尺寸建议 ----
    def sizeHint(self) -> QSize:
        return QSize(196, 24)

    def minimumSizeHint(self) -> QSize:
        return QSize(150, 24)

    # ---- 公共状态控制 ----
    @staticmethod
    def _is_waiting_text(text: str) -> bool:
        s = (text or "").strip()
        return any(tok in s for tok in ("排队", "等待", "待开始", "待确认"))

    def set_waiting_state(self, status_text: str = "") -> None:
        """进入排队 / 等待 / 待开始 / 待确认继续展示态（不画进度轨道，仅显示弱化破折号）。"""
        self._terminal_state = None
        self._waiting_state = True
        self._has_started = False
        if status_text:
            self._status_text = str(status_text)
            self.setToolTip(self._status_text)
        self.stop_animation()
        self.update()

    def update_state(
        self,
        current_percent: int,
        completed_count: int,
        status_text: str = "",
    ) -> None:
        """更新当前层百分比、已完成层绿格数与悬浮提示文本。"""
        raw_pct = int(current_percent)
        self._current_percent = min(100, raw_pct) if raw_pct >= 0 else raw_pct
        self._completed_count = max(0, int(completed_count))
        self._status_text = str(status_text or "")
        self._terminal_state = None
        waiting_hint = self._is_waiting_text(self._status_text)
        self._has_started = (
            self._current_percent != 0
            or self._completed_count > 0
            or (bool(self._status_text) and not waiting_hint)
        )
        self._waiting_state = (
            self._current_percent == 0
            and self._completed_count == 0
            and (waiting_hint or not self._has_started)
        )
        self.setToolTip(self._status_text)

        if self._current_percent < 0 and not self._waiting_state:
            if not self._indeterminate_timer.isActive():
                self._indeterminate_timer.start()
        else:
            if self._indeterminate_timer.isActive():
                self._indeterminate_timer.stop()

        self.update()

    def set_max_green_cells(self, max_cells: int) -> None:
        """设置绿格折叠阈值，超出该值自动收敛为「1 绿格 × N」。"""
        clamped = max(1, int(max_cells))
        if clamped != self._max_green_cells:
            self._max_green_cells = clamped
            self.update()

    def set_terminal_state(self, status: str) -> None:
        """进入终态（成功 / 失败 / 已中止 / 已跳过）：停止动画并呈现终态视觉。"""
        text = (status or "").strip()
        self._terminal_state = text
        self._waiting_state = False
        self.stop_animation()

        if text.startswith("成功"):
            self._current_percent = 100
            self._has_started = True
        elif self._current_percent < 0:
            # 不确定模式下遭遇失败/中止：冻结在静态进度态，不再滚动
            self._current_percent = 0

        if text and not self._status_text:
            self.setToolTip(text)

        self.update()

    def stop_animation(self) -> None:
        """停止不确定态定时器（释放 CPU 占用）。"""
        if self._indeterminate_timer.isActive():
            self._indeterminate_timer.stop()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.stop_animation()
        super().closeEvent(event)

    # ---- 内部动画 ----
    def _on_anim_tick(self) -> None:
        self._anim_phase = (self._anim_phase + _ANIM_STEP) % 2.0
        self.update()

    # ---- 文本与颜色辅助 ----
    def _right_label_text(self) -> str:
        term = self._terminal_state
        if term:
            if term.startswith("成功"):
                return "100%"
            if "中止" in term:
                return "中止"
            if term.startswith("失败"):
                return "失败"
            if "跳过" in term:
                return "跳过"
        if self._current_percent < 0:
            if "等待" in self._status_text or "排队" in self._status_text:
                return "等待"
            return "提取中"
        if not self._has_started and self._current_percent == 0 and self._completed_count == 0:
            return "等待"
        pct = max(0, min(100, self._current_percent))
        return f"{pct}%"

    def _bar_fill_color(self, theme: Tokens) -> QColor:
        term = self._terminal_state
        if term:
            if term.startswith("成功"):
                return QColor(theme.progress_cell or theme.success)
            if term.startswith("失败"):
                return QColor(theme.danger)
            return QColor(theme.text3 if theme.is_dark else theme.neutral)
        return QColor(theme.progress_bar or theme.accent)

    def _right_text_color(self, theme: Tokens) -> QColor:
        term = self._terminal_state
        if term:
            if term.startswith("成功"):
                return QColor(theme.success)
            if term.startswith("失败") or "中止" in term:
                return QColor(theme.danger)
            if "跳过" in term:
                return QColor(theme.warning)
        return QColor(theme.text2)

    # ---- 自绘 ----
    def _draw_table_bottom_divider(self, p: QPainter, theme: Tokens, w: float, h: float) -> None:
        parent_vp = self.parentWidget()
        table = parent_vp.parentWidget() if parent_vp is not None else None
        if not isinstance(table, QTableView):
            return
        row = table.rowAt(self.y() + int(h // 2))
        if row < 0:
            return
        row_bottom = table.rowViewportPosition(row) + table.rowHeight(row) - 1
        self_bottom = self.y() + int(h) - 1
        if self_bottom >= row_bottom:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            p.setPen(QColor(theme.divider))
            p.drawLine(0, int(h) - 1, max(0, int(w) - 1), int(h) - 1)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        theme = get_current_theme()
        w = float(self.width())
        h = float(self.height())

        is_success = bool(self._terminal_state and self._terminal_state.startswith("成功"))
        is_non_success_terminal = bool(self._terminal_state and not is_success)
        is_waiting = (
            self._terminal_state is None
            and (
                self._waiting_state
                or (
                    not self._has_started
                    and self._current_percent == 0
                    and self._completed_count == 0
                )
            )
        )
        if is_non_success_terminal or is_waiting:
            dash_font = QFont(self.font())
            dash_font.setPixelSize(12)
            p.setFont(dash_font)
            p.setPen(QColor(theme.text3))
            p.drawText(
                QRectF(_PAD_LEFT, 0.0, max(0.0, w - _PAD_LEFT - _PAD_RIGHT), h),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                "—",
            )
            self._draw_table_bottom_divider(p, theme, w, h)
            p.end()
            return

        cy = h / 2.0
        cell_y = cy - _CELL_H / 2.0
        track_y = cy - _TRACK_H / 2.0

        x = _PAD_LEFT

        # 1. 左侧已完成层绿格区
        if self._completed_count > 0:
            cell_color = QColor(theme.progress_cell or theme.success)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(cell_color)

            if self._completed_count <= self._max_green_cells:
                for i in range(self._completed_count):
                    p.drawRoundedRect(
                        QRectF(x, cell_y, _CELL_W, _CELL_H),
                        _CELL_RADIUS,
                        _CELL_RADIUS,
                    )
                    x += _CELL_W
                    if i < self._completed_count - 1:
                        x += _CELL_GAP
            else:
                # 折叠态：1 个绿格 + 加粗 "× N"
                p.drawRoundedRect(
                    QRectF(x, cell_y, _CELL_W, _CELL_H),
                    _CELL_RADIUS,
                    _CELL_RADIUS,
                )
                x += _CELL_W + _COLLAPSED_TEXT_GAP

                count_font = QFont(self.font())
                count_font.setPixelSize(12)
                count_font.setBold(True)
                p.setFont(count_font)
                count_text = f"× {self._completed_count}"
                fm = QFontMetricsF(count_font)
                text_w = fm.horizontalAdvance(count_text)
                p.setPen(QColor(theme.success))
                p.drawText(
                    QRectF(x, 0.0, text_w + 2.0, h),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    count_text,
                )
                x += text_w

            x += _SECTION_GAP

        # 2. 右侧紧凑百分比/状态文字区域（定宽右对齐，防止进度条宽度抖动）
        label_x = max(x + _MIN_TRACK_W + _TEXT_GAP, w - _PAD_RIGHT - _PERCENT_TEXT_W)
        track_right = label_x - _TEXT_GAP
        track_w = max(_MIN_TRACK_W, track_right - x)

        # 3. 当前层进度槽与填充条
        track_rect = QRectF(x, track_y, track_w, _TRACK_H)
        track_path = QPainterPath()
        track_path.addRoundedRect(track_rect, _TRACK_RADIUS, _TRACK_RADIUS)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(theme.progress_track or theme.divider))
        p.drawPath(track_path)

        fill_color = self._bar_fill_color(theme)
        p.save()
        p.setClipPath(track_path)
        p.setBrush(fill_color)

        if self.is_indeterminate:
            # 往返正弦缓动滑块
            slider_w = max(18.0, track_w * 0.32)
            travel = max(0.0, track_w - slider_w)
            t = 0.5 - 0.5 * math.cos(self._anim_phase * math.pi)
            slider_x = x + travel * t
            p.drawRoundedRect(
                QRectF(slider_x, track_y, slider_w, _TRACK_H),
                _TRACK_RADIUS,
                _TRACK_RADIUS,
            )
        else:
            pct = max(0, min(100, self._current_percent))
            if pct > 0:
                fill_w = track_w * (pct / 100.0)
                if fill_w < 4.0:
                    fill_w = 4.0
                p.drawRoundedRect(
                    QRectF(x, track_y, min(track_w, fill_w), _TRACK_H),
                    _TRACK_RADIUS,
                    _TRACK_RADIUS,
                )
        p.restore()

        # 4. 绘制右侧百分比/状态文字
        pct_font = QFont(self.font())
        pct_font.setPixelSize(11)
        pct_font.setBold(bool(self._terminal_state and self._terminal_state.startswith("成功")))
        p.setFont(pct_font)
        p.setPen(self._right_text_color(theme))
        p.drawText(
            QRectF(label_x, 0.0, _PERCENT_TEXT_W, h),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            self._right_label_text(),
        )

        self._draw_table_bottom_divider(p, theme, w, h)
        p.end()
