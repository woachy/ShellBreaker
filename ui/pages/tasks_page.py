"""解压任务页（任务看板）。

结构：页头（标题 / 副标题）→ 拖放卡（128）→ 任务卡（卡头 48 + 状态筛选胶囊 + 批量操作 + 表格）→ 状态条（36）。
空状态挂在表格 viewport 上，绝不覆盖表头（审计问题 #1 的根治方案）。
"""
from __future__ import annotations

import os
import subprocess

from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from ui.theme.fonts import display_font, text_font
from ui.theme.icons import (
    ICON_CANCEL,
    ICON_CHECK,
    ICON_DELETE,
    ICON_FILE,
    ICON_FOLDER,
    ICON_REFRESH,
    ICON_TASK,
    glyph_icon,
    glyph_pixmap,
)
from ui.theme.theme_manager import get_current_theme
from ui.theme.tokens import PAGE_MARGIN, TABLE_HEADER_HEIGHT, TABLE_ROW_HEIGHT
from ui.widgets.action_button import SpacedPushButton
from ui.widgets.content_dialog import ContentDialog
from ui.widgets.drop_card import DropCard
from ui.widgets.header_plate import HeaderPlate
from ui.widgets.smooth_label import SmoothLabel
from ui.widgets.status_bar import StatusBar
from ui.widgets.status_pill import PrimaryTextDelegate, SecondaryTextDelegate, StatusPillDelegate

HEADERS = ["文件名", "处理状态", "解压进度", "使用引擎", "详细备注"]
DROP_HINT = "拖入文件或文件夹，自动识别伪装并逐层解压"
RESULT_HINT = "双击成功任务定位解压结果，双击失败、跳过或中止的任务查看详情"
MORE_WIDTH = 28


class _FileNameDelegate(PrimaryTextDelegate):
    @staticmethod
    def elide_mode_for_text(text: str) -> Qt.TextElideMode:
        # 保留文件扩展名和末尾的分卷编号。
        return Qt.TextElideMode.ElideMiddle


class _EngineDelegate(SecondaryTextDelegate):
    def cell_text(self, index) -> str:
        text = super().cell_text(index)
        if text.startswith("未配置 - "):
            return "未配置"
        return text.removesuffix(" (bz.exe)").removesuffix(" (bc.exe)")


class _RemarkDelegate(SecondaryTextDelegate):
    # 始终预留行尾菜单的位置，避免悬停时路径末尾被覆盖或跳动。
    RIGHT_PADDING = MORE_WIDTH + 12

FILTER_ITEMS: list[tuple[str, str]] = [
    ("all", "全部"),
    ("running", "进行中"),
    ("pending", "待处理"),
    ("success", "成功"),
    ("failed_skipped", "失败·跳过"),
]


def classify_task_filter_bucket(status: str) -> str:
    """将任务状态文本归类到筛选胶囊桶（running / success / failed_skipped）。"""
    st = (status or "").strip()
    if st.startswith("成功"):
        return "success"
    if (
        st.startswith("失败")
        or "失败" in st
        or "缺失分卷" in st
        or "中止" in st
        or "跳过" in st
    ):
        return "failed_skipped"
    return "running"


class _FilterPillButton(QPushButton):
    """轻量状态筛选胶囊按钮（自绘真胶囊圆角，自动适配 6 套主题）。"""

    def __init__(self, label: str, filter_key: str, parent: QWidget | None = None):
        super().__init__(label, parent)
        self.filter_key = filter_key
        self._hovered = False
        self.setObjectName("FilterPill")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(26)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        fm = self.fontMetrics()
        self.setMinimumWidth(max(44, fm.horizontalAdvance(label) + 22))

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        theme = get_current_theme()
        checked = self.isChecked()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        rect = QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5)
        radius = rect.height() / 2.0

        if checked:
            painter.setBrush(QColor(theme.accent_tint))
            painter.setPen(QPen(QColor(theme.accent), 1.1))
            text_color = QColor(theme.accent)
            weight = QFont.Weight.DemiBold
        elif self._hovered:
            painter.setBrush(QColor(theme.control_hover))
            painter.setPen(QPen(QColor(theme.divider), 1.0))
            text_color = QColor(theme.text)
            weight = QFont.Weight.Normal
        else:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(Qt.PenStyle.NoPen)
            text_color = QColor(theme.text2)
            weight = QFont.Weight.Normal

        painter.drawRoundedRect(rect, radius, radius)
        painter.setFont(text_font(12, weight))
        painter.setPen(text_color)
        painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), self.text())
        painter.end()


class TaskDetailDialog(ContentDialog):
    """失败 / 跳过 / 中止任务详情卡片：展示完整路径、引擎与说明，提供定位与立即重试。"""

    def __init__(
        self,
        filename: str,
        status: str,
        src_path: str = "",
        engine: str = "",
        remark: str = "",
        parent: QWidget | None = None,
    ):
        st = (status or "").strip()
        is_skipped = "跳过" in st and not ("失败" in st or "缺失分卷" in st)
        title = "任务已跳过详情" if is_skipped else "任务异常详情"

        super().__init__(
            title=title,
            message="",
            width=520,
            parent=parent,
            confirm_text="立即重试",
            cancel_text="关闭",
        )
        self.src_path = str(src_path or "").strip()
        self.retry_requested: bool = False
        self._src_exists = bool(self.src_path and os.path.exists(os.path.normpath(self.src_path)))

        # ---- 顶部状态摘要条 ----
        info_bar = QFrame(self.card)
        info_bar.setObjectName("InfoBar")
        info_bar.setProperty("severity", "warning" if is_skipped else "error")
        bar_lay = QHBoxLayout(info_bar)
        bar_lay.setContentsMargins(12, 8, 12, 8)
        bar_lay.setSpacing(8)
        summary = QLabel(f"{filename or '未知文件'}  ·  {st or '未知状态'}", info_bar)
        summary.setWordWrap(True)
        summary.setFont(text_font(13, QFont.Weight.DemiBold))
        bar_lay.addWidget(summary, 1)
        self.body_layout.addWidget(info_bar)

        # ---- 元数据明细区 ----
        detail_grid = QGridLayout()
        detail_grid.setContentsMargins(2, 4, 2, 4)
        detail_grid.setHorizontalSpacing(12)
        detail_grid.setVerticalSpacing(8)
        detail_grid.setColumnStretch(1, 1)

        rows_data = [
            ("源文件路径", self.src_path or "未记录源路径", True),
            ("使用引擎", engine or "自动 / 未调用", False),
            ("详细说明", remark or "无更多说明", False),
        ]
        self._value_labels: list[QLabel] = []
        for idx, (label_text, val_text, is_mono) in enumerate(rows_data):
            key_lbl = QLabel(label_text, self.card)
            key_lbl.setObjectName("RowDesc")
            key_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            detail_grid.addWidget(key_lbl, idx, 0)

            val_lbl = QLabel(val_text, self.card)
            if is_mono:
                val_lbl.setObjectName("MonoText")
            val_lbl.setWordWrap(True)
            val_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            detail_grid.addWidget(val_lbl, idx, 1)
            self._value_labels.append(val_lbl)

        self.body_layout.addLayout(detail_grid)

        # ---- 底部按钮：[定位源文件]  <stretch>  [关闭] [立即重试] ----
        theme = get_current_theme()
        self.btn_locate_source = SpacedPushButton("定位源文件", self.card)
        self.btn_locate_source.setObjectName("Secondary")
        self.btn_locate_source.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_locate_source.setIcon(glyph_icon(ICON_FOLDER, theme.text2, 15))
        self.btn_locate_source.setEnabled(self._src_exists)
        if not self._src_exists:
            self.btn_locate_source.setToolTip("源文件不存在或已被移动")

        self.btn_retry = self.btn_confirm
        self.btn_retry.setIcon(glyph_icon(ICON_REFRESH, theme.accent_text, 15))
        self.btn_retry.setEnabled(self._src_exists)
        if not self._src_exists:
            self.btn_retry.setToolTip("源文件不存在，无法重试")

        card_layout = self.card.layout()
        if card_layout is not None and card_layout.count() > 0:
            btn_row_item = card_layout.itemAt(card_layout.count() - 1)
            btn_row = btn_row_item.layout() if btn_row_item is not None else None
            if btn_row is not None:
                btn_row.insertWidget(0, self.btn_locate_source)

        self.btn_locate_source.clicked.connect(self._on_locate_source)
        self.btn_retry.clicked.disconnect()
        self.btn_retry.clicked.connect(self._on_retry_clicked)

    def _on_locate_source(self) -> None:
        if not self.src_path:
            return
        norm = os.path.normpath(self.src_path)
        if not os.path.exists(norm):
            QMessageBox.information(self, "提示", f"源文件不存在或已被移动:\n{norm}")
            return
        try:
            if os.path.isdir(norm):
                os.startfile(norm)
            else:
                subprocess.Popen(["explorer", f"/select,{norm}"])
        except Exception as exc:
            QMessageBox.warning(self, "打开失败", f"无法定位源文件:\n{norm}\n错误: {exc}")

    def _on_retry_clicked(self) -> None:
        self.retry_requested = True
        self.accept()


class TasksPage(QWidget):
    """任务页容器。"""

    COL_FILENAME = 0
    COL_STATUS = 1
    COL_PROGRESS = 2
    COL_ENGINE = 3
    COL_REMARK = 4

    filter_changed = Signal(str)
    row_more_requested = Signal(int, QPoint)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("TasksPage")
        self._active_filter: str = "all"
        self._hovered_more_row: int = -1

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        content = QWidget(self)
        content_lay = QVBoxLayout(content)
        content_lay.setContentsMargins(PAGE_MARGIN, 8, PAGE_MARGIN, 14)
        content_lay.setSpacing(0)

        # ---- 页头 ----
        self.header_plate = HeaderPlate(content)
        header = QVBoxLayout(self.header_plate)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(5)
        self.title_label = SmoothLabel("解压任务", self.header_plate, get_current_theme().text)
        self.title_label.setObjectName("PageTitle")
        self.title_label.setFont(display_font(28))
        self.title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.subtitle_label = QLabel(DROP_HINT, self.header_plate)
        self.subtitle_label.setObjectName("PageSubtitle")
        self.subtitle_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        title_row = QHBoxLayout()
        title_row.addWidget(self.title_label, 1)
        self.btn_passwords = SpacedPushButton("输入密码", self.header_plate)
        self.btn_passwords.setObjectName("PrimaryButton")
        self.btn_passwords.hide()
        self.btn_report = SpacedPushButton("批次报告", self.header_plate)
        self.btn_report.setObjectName("Secondary")
        title_row.addWidget(self.btn_passwords)
        title_row.addWidget(self.btn_report)
        header.addLayout(title_row)
        header.addWidget(self.subtitle_label)
        self.header_plate.sync_plate()
        content_lay.addWidget(self.header_plate)
        content_lay.addSpacing(16)

        # ---- 拖放卡 ----
        self.drop_card = DropCard(self)
        content_lay.addWidget(self.drop_card)
        content_lay.addSpacing(12)

        # ---- 任务卡 ----
        self.task_card = QFrame(self)
        self.task_card.setObjectName("Card")
        card_lay = QVBoxLayout(self.task_card)
        card_lay.setContentsMargins(0, 0, 0, 0)
        card_lay.setSpacing(0)

        card_header = QWidget(self.task_card)
        card_header.setFixedHeight(48)
        self._actions_header = card_header
        self._header_rows = QHBoxLayout(card_header)
        self._header_rows.setContentsMargins(16, 6, 12, 6)
        self._header_rows.setSpacing(6)
        head_lay = QHBoxLayout()
        self._header_rows.addLayout(head_lay, 1)
        head_lay.setSpacing(6)

        self.card_title = SmoothLabel("任务", card_header, get_current_theme().text)
        self.card_title.setObjectName("CardTitle")
        self.card_title.setFont(text_font(14, QFont.Weight.DemiBold))
        head_lay.addWidget(self.card_title, 0, Qt.AlignmentFlag.AlignVCenter)

        self.count_badge = QLabel("0", card_header)
        self.count_badge.setObjectName("CountBadge")
        self.count_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.count_badge.setFixedHeight(18)
        self.count_badge.setMinimumWidth(22)
        head_lay.addWidget(self.count_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        head_lay.addSpacing(8)

        # ---- 状态筛选胶囊条 ----
        self.filter_buttons: dict[str, _FilterPillButton] = {}
        self._filter_group = QButtonGroup(self)
        self._filter_group.setExclusive(True)
        for idx, (fkey, label) in enumerate(FILTER_ITEMS):
            pill = _FilterPillButton(label, fkey, card_header)
            if fkey == "all":
                pill.setChecked(True)
            self.filter_buttons[fkey] = pill
            self._filter_group.addButton(pill, idx)
            head_lay.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
            pill.clicked.connect(lambda _checked=False, k=fkey: self.set_filter(k))

        head_lay.addStretch(1)
        self._filter_row = head_lay
        head_lay = QHBoxLayout()
        head_lay.setSpacing(6)
        self._header_rows.addLayout(head_lay)
        self._action_row = head_lay
        head_lay.addStretch(1)

        # ---- 批量控制按钮 ----
        self.btn_confirm_start = SpacedPushButton("确认开始", card_header)
        self.btn_confirm_start.setObjectName("PrimaryButton")
        self.btn_confirm_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_confirm_start.setFixedHeight(28)
        self.btn_confirm_start.setIconSize(QSize(14, 14))
        self.btn_confirm_start.setToolTip("开始解压全部「待开始」任务")
        self.btn_confirm_start.setVisible(False)
        head_lay.addWidget(self.btn_confirm_start, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_retry_failed = SpacedPushButton("重试失败", card_header)
        self.btn_retry_failed.setObjectName("Subtle")
        self.btn_retry_failed.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_retry_failed.setFixedHeight(28)
        self.btn_retry_failed.setIconSize(QSize(14, 14))
        self.btn_retry_failed.setEnabled(False)
        self.btn_retry_failed.setToolTip("一键重新解压所有失败或中止的任务")
        head_lay.addWidget(self.btn_retry_failed, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_abort_all = SpacedPushButton("全部中止", card_header)
        self.btn_abort_all.setObjectName("DangerSubtle")
        self.btn_abort_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_abort_all.setFixedHeight(28)
        self.btn_abort_all.setIconSize(QSize(14, 14))
        self.btn_abort_all.setEnabled(False)
        self.btn_abort_all.setToolTip("中止全部正在进行与排队中的任务")
        head_lay.addWidget(self.btn_abort_all, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_clean_finished = SpacedPushButton("清空已完成", card_header)
        self.btn_clean_finished.setObjectName("Subtle")
        self.btn_clean_finished.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clean_finished.setFixedHeight(28)
        self.btn_clean_finished.setIconSize(QSize(15, 15))
        head_lay.addWidget(self.btn_clean_finished, 0, Qt.AlignmentFlag.AlignVCenter)

        card_lay.addWidget(card_header)

        # ---- 表格 ----
        self.table = QTableWidget(0, len(HEADERS), self.task_card)
        self.table.setObjectName("TaskTable")
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(TABLE_ROW_HEIGHT)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setFrameShape(QFrame.Shape.NoFrame)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # 拖放统一交给 MainWindow，避免表格吞掉 drop 事件造成重复提交
        self.table.setAcceptDrops(False)
        self.table.viewport().setAcceptDrops(False)
        self.table.setMouseTracking(True)
        self.table.viewport().setMouseTracking(True)

        # ---- 行尾轻量悬停拓展按钮（不新增第 6 列，保持 5 列结构） ----
        self.btn_row_more = QPushButton("⋯", self.table.viewport())
        self.btn_row_more.setObjectName("RowMoreButton")
        self.btn_row_more.setFixedSize(MORE_WIDTH, 24)
        self.btn_row_more.setAccessibleName("更多任务操作")
        self.btn_row_more.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_row_more.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_row_more.setToolTip("单任务操作（切换引擎 / 修改输出目录）")
        self.btn_row_more.setVisible(False)
        self.btn_row_more.clicked.connect(self._on_row_more_clicked)
        self.btn_row_more.installEventFilter(self)

        self.table.verticalScrollBar().valueChanged.connect(self._hide_row_more_button)
        self.table.horizontalScrollBar().valueChanged.connect(self._hide_row_more_button)

        header_view = self.table.horizontalHeader()
        header_view.setFixedHeight(TABLE_HEADER_HEIGHT)
        header_view.setHighlightSections(False)
        header_view.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header_view.setSectionResizeMode(self.COL_FILENAME, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(self.COL_STATUS, QHeaderView.ResizeMode.Fixed)
        header_view.resizeSection(self.COL_STATUS, 132)
        header_view.setSectionResizeMode(self.COL_PROGRESS, QHeaderView.ResizeMode.Fixed)
        header_view.resizeSection(self.COL_PROGRESS, 214)
        header_view.setSectionResizeMode(self.COL_ENGINE, QHeaderView.ResizeMode.Fixed)
        header_view.resizeSection(self.COL_ENGINE, 92)
        header_view.setSectionResizeMode(self.COL_REMARK, QHeaderView.ResizeMode.Stretch)

        self.table.setItemDelegateForColumn(self.COL_FILENAME, _FileNameDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_STATUS, StatusPillDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_PROGRESS, SecondaryTextDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_ENGINE, _EngineDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_REMARK, _RemarkDelegate(self.table))

        card_lay.addWidget(self.table, 1)
        content_lay.addWidget(self.task_card, 1)

        root.addWidget(content, 1)

        # ---- 状态条 ----
        self.status_bar = StatusBar(self)
        root.addWidget(self.status_bar)

        # ---- 空状态（挂在 viewport 上，不遮表头） ----
        self.empty_widget = QWidget(self.table.viewport())
        self.empty_widget.setObjectName("EmptyState")
        empty_lay = QVBoxLayout(self.empty_widget)
        empty_lay.setContentsMargins(24, 24, 24, 24)
        empty_lay.setSpacing(6)
        empty_lay.addStretch(1)

        self.empty_icon = QLabel(self.empty_widget)
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_icon)

        self.empty_title = QLabel("还没有任务", self.empty_widget)
        self.empty_title.setObjectName("EmptyTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_title)

        self.empty_desc = QLabel("进度详情、解压引擎与输出目录将在此实时呈现", self.empty_widget)
        self.empty_desc.setObjectName("EmptyDesc")
        self.empty_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_desc)

        empty_lay.addSpacing(8)
        empty_btn_row = QHBoxLayout()
        empty_btn_row.setContentsMargins(0, 0, 0, 0)
        empty_btn_row.addStretch(1)
        self.btn_empty_select_files = SpacedPushButton("选择文件", self.empty_widget)
        self.btn_empty_select_files.setObjectName("Secondary")
        self.btn_empty_select_files.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_empty_select_files.setFixedHeight(32)
        self.btn_empty_select_files.setIconSize(QSize(15, 15))
        self.btn_empty_select_files.setToolTip("选择待解压的压缩包或伪装文件")
        self.btn_empty_select_files.clicked.connect(self.drop_card.btn_select_files.click)
        empty_btn_row.addWidget(self.btn_empty_select_files)
        empty_btn_row.addStretch(1)
        empty_lay.addLayout(empty_btn_row)
        empty_lay.addStretch(1)

        self.table.installEventFilter(self)
        self.table.viewport().installEventFilter(self)
        self.refresh_icons()
        self.update_empty_state()

    # ---- 兼容属性 ----
    @property
    def cb_delete_source(self):
        return self.status_bar.cb_delete_source

    @property
    def lbl_stats(self):
        return self.status_bar.lbl_stats

    # ---- 筛选胶囊 ----
    def current_filter(self) -> str:
        return self._active_filter

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_action_row"):
            self._fit_actions()

    def _fit_actions(self):
        required = self._filter_row.sizeHint().width() + self._action_row.sizeHint().width() + 42
        stacked = self.width() < required + 48
        direction = QHBoxLayout.Direction
        self._header_rows.setDirection(direction.TopToBottom if stacked else direction.LeftToRight)
        self._actions_header.setFixedHeight(80 if stacked else 48)

    def set_filter(self, filter_key: str) -> None:
        key = filter_key if filter_key in self.filter_buttons else "all"
        changed = key != self._active_filter
        self._active_filter = key
        for fkey, btn in self.filter_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(fkey == key)
            btn.blockSignals(False)
            btn.update()
        self.apply_status_filter()
        if changed:
            self.filter_changed.emit(key)

    def apply_status_filter(self) -> int:
        """按当前筛选胶囊实时显隐行（仅使用 setRowHidden，绝不改动 _task_rows 行号映射）。"""
        visible_count = 0
        active = self._active_filter
        for row in range(self.table.rowCount()):
            if active == "all":
                matched = True
            else:
                item = self.table.item(row, self.COL_STATUS)
                st = item.text() if item else ""
                matched = (st in ("待开始", "待输入密码", "待嵌套确认", "待确认继续")
                           if active == "pending" else classify_task_filter_bucket(st) == active)
            self.table.setRowHidden(row, not matched)
            if matched:
                visible_count += 1
        if (
            self._hovered_more_row < 0
            or self._hovered_more_row >= self.table.rowCount()
            or self.table.isRowHidden(self._hovered_more_row)
        ):
            self._hide_row_more_button()
        self.update_empty_state(visible_count=visible_count)
        return visible_count

    def _refresh_confirm_icon(self) -> None:
        theme = get_current_theme()
        color = theme.accent_text if self.btn_confirm_start.isEnabled() else theme.text3
        self.btn_confirm_start.setIcon(glyph_icon(ICON_CHECK, color, 14))

    def update_confirm_start_state(self, pending_count: int, auto_confirm: bool) -> None:
        """根据待开始任务数与自动解压开关更新右上角「确认开始」主按钮状态。"""
        count = max(0, int(pending_count))
        if count > 0:
            self.btn_confirm_start.setText(f"确认开始 ({count})")
            self.btn_confirm_start.setEnabled(True)
            self.btn_confirm_start.setVisible(True)
        elif not auto_confirm:
            self.btn_confirm_start.setText("确认开始")
            self.btn_confirm_start.setEnabled(False)
            self.btn_confirm_start.setVisible(True)
        else:
            self.btn_confirm_start.setText("确认开始")
            self.btn_confirm_start.setEnabled(False)
            self.btn_confirm_start.setVisible(False)
        self._refresh_confirm_icon()
        self._fit_actions()

    def _hide_row_more_button(self, *_args) -> None:
        self._hovered_more_row = -1
        if hasattr(self, "btn_row_more"):
            self.btn_row_more.setVisible(False)

    def _position_row_more_button(self, row: int) -> None:
        if row < 0 or row >= self.table.rowCount() or self.table.isRowHidden(row):
            self._hide_row_more_button()
            return
        model = self.table.model()
        if model is None:
            self._hide_row_more_button()
            return
        remark_idx = model.index(row, self.COL_REMARK)
        rect = self.table.visualRect(remark_idx)
        vp = self.table.viewport()
        vp_rect = vp.rect()
        if not rect.isValid() or rect.height() <= 0 or rect.bottom() < 0 or rect.top() > vp_rect.bottom():
            self._hide_row_more_button()
            return
        right_edge = min(rect.right(), vp_rect.right())
        btn_w = self.btn_row_more.width()
        btn_h = self.btn_row_more.height()
        x = max(rect.left() + 4, right_edge - btn_w - 6)
        y = rect.top() + (rect.height() - btn_h) // 2
        self._hovered_more_row = row
        self.btn_row_more.move(x, y)
        self.btn_row_more.setVisible(True)
        self.btn_row_more.raise_()

    def _on_row_more_clicked(self) -> None:
        row = self._hovered_more_row
        if row < 0 or row >= self.table.rowCount() or self.table.isRowHidden(row):
            self._hide_row_more_button()
            return
        global_bl = self.btn_row_more.mapToGlobal(QPoint(0, self.btn_row_more.height()))
        self.row_more_requested.emit(row, global_bl)

    # ---- 图标与空状态 ----
    def refresh_icons(self) -> None:
        theme = get_current_theme()
        self._refresh_confirm_icon()
        self._fit_actions()
        self.btn_retry_failed.setIcon(glyph_icon(ICON_REFRESH, theme.text2, 14))
        self.btn_abort_all.setIcon(glyph_icon(ICON_CANCEL, theme.danger, 14))
        self.btn_clean_finished.setIcon(glyph_icon(ICON_DELETE, theme.text2, 15))
        if hasattr(self, "btn_empty_select_files"):
            self.btn_empty_select_files.setIcon(glyph_icon(ICON_FILE, theme.text2, 15))
        for btn in self.filter_buttons.values():
            btn.update()
        self._refresh_empty_icon()

    def _refresh_empty_icon(self) -> None:
        theme = get_current_theme()
        pixmap = glyph_pixmap(ICON_TASK, theme.text3, 32, dpr=self.devicePixelRatioF() or 2.0)
        self.empty_icon.setPixmap(pixmap)

    def _resize_empty(self) -> None:
        self.empty_widget.setGeometry(self.table.viewport().rect())

    def eventFilter(self, obj, event):  # noqa: N802
        etype = event.type()
        vp = self.table.viewport()
        if obj is vp:
            if etype in (QEvent.Type.Resize, QEvent.Type.Show):
                self._resize_empty()
                if self.btn_row_more.isVisible() and self._hovered_more_row >= 0:
                    self._position_row_more_button(self._hovered_more_row)
            elif etype in (QEvent.Type.MouseMove, QEvent.Type.HoverMove):
                pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
                idx = self.table.indexAt(pos)
                if idx.isValid() and not self.table.isRowHidden(idx.row()):
                    self._position_row_more_button(idx.row())
                else:
                    self._hide_row_more_button()
            elif etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                local_cursor = vp.mapFromGlobal(QCursor.pos())
                if not (
                    self.btn_row_more.isVisible()
                    and vp.rect().contains(local_cursor)
                    and self.btn_row_more.geometry().contains(local_cursor)
                ):
                    self._hide_row_more_button()
            elif etype == QEvent.Type.Wheel:
                self._hide_row_more_button()
        elif obj is self.table:
            if etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                local_cursor = vp.mapFromGlobal(QCursor.pos())
                if not (
                    self.btn_row_more.isVisible()
                    and vp.rect().contains(local_cursor)
                    and self.btn_row_more.geometry().contains(local_cursor)
                ):
                    self._hide_row_more_button()
        elif obj is self.btn_row_more:
            if etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                local_cursor = vp.mapFromGlobal(QCursor.pos())
                if vp.rect().contains(local_cursor):
                    idx = self.table.indexAt(local_cursor)
                    if idx.isValid() and not self.table.isRowHidden(idx.row()):
                        self._position_row_more_button(idx.row())
                    else:
                        self._hide_row_more_button()
                else:
                    self._hide_row_more_button()
        return super().eventFilter(obj, event)

    def update_empty_state(self, visible_count: int | None = None) -> None:
        """按总行数与筛选可见行数显示/隐藏空状态（不影响表头）。"""
        self._resize_empty()
        total = self.table.rowCount()
        self.subtitle_label.setText(RESULT_HINT if total else DROP_HINT)
        self.drop_card.set_compact(total > 0)
        if visible_count is None:
            visible_count = sum(1 for r in range(total) if not self.table.isRowHidden(r))
        if total == 0:
            self._hide_row_more_button()
            self.empty_title.setText("还没有任务")
            self.empty_desc.setText("进度详情、解压引擎与输出目录将在此实时呈现")
            self.btn_empty_select_files.setVisible(True)
            self.empty_widget.setVisible(True)
            self.empty_widget.raise_()
        elif visible_count == 0:
            self._hide_row_more_button()
            self.empty_title.setText("当前筛选条件下无任务")
            self.empty_desc.setText("切换上方状态筛选可查看其他任务")
            self.btn_empty_select_files.setVisible(False)
            self.empty_widget.setVisible(True)
            self.empty_widget.raise_()
        else:
            self.empty_widget.setVisible(False)
        self.set_task_count(total)

    def set_task_count(self, count: int) -> None:
        self.count_badge.setText(str(count))

    def showEvent(self, event):  # noqa: N802
        self.refresh_icons()
        self._resize_empty()
        super().showEvent(event)
