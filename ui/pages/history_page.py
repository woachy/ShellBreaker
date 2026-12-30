"""历史解压记录页：支持搜索过滤、状态胶囊展示、快速定位目录、再次解压与单条/批量清理。"""
from __future__ import annotations

from datetime import datetime
import os
import weakref

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ui.theme.fonts import display_font, text_font
from ui.theme.icons import (
    ICON_CLEAN,
    ICON_DELETE,
    ICON_FILE,
    ICON_FOLDER,
    ICON_FOLDER_OPEN,
    ICON_HISTORY,
    ICON_REFRESH,
    ICON_SEARCH,
    glyph_icon,
    glyph_pixmap,
)
from ui.theme.theme_manager import ensure_theme, get_current_theme, get_theme_notifier, repolish
from ui.theme.tokens import PAGE_MARGIN, TABLE_HEADER_HEIGHT, TABLE_ROW_HEIGHT
from ui.widgets.action_button import SpacedPushButton
from ui.widgets.header_plate import HeaderPlate
from ui.widgets.smooth_label import SmoothLabel
from ui.widgets.status_pill import PrimaryTextDelegate, SecondaryTextDelegate, StatusPillDelegate

HEADERS = ["完成时间", "文件名", "处理状态", "使用引擎", "输出路径 / 备注", "操作"]


def _format_record_time(record: dict) -> str:
    """将历史记录中的完成时间字段格式化为紧凑可读字符串。"""
    raw = None
    for key in ("finished_at", "completed_at", "timestamp", "created_at", "time"):
        val = record.get(key)
        if val is not None and str(val).strip() != "":
            raw = val
            break
    if raw is None:
        return ""

    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw)).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return str(raw)

    text = str(raw).strip()
    if not text:
        return ""

    # 兼容纯数字时间戳字符串
    try:
        num = float(text)
        if num > 0:
            return datetime.fromtimestamp(num).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass

    # 兼容 ISO 8601 格式
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


def _normalize_record(record: dict) -> dict[str, str]:
    """抽取并规范化单条历史记录字段，兼容缺失或别名键。"""
    record_id = str(record.get("record_id") or record.get("id") or "").strip()
    src_path = str(record.get("src_path") or "").strip()
    dest_path = str(record.get("dest_path") or "").strip()
    filename = str(record.get("filename") or "").strip()
    if not filename and src_path:
        filename = os.path.basename(src_path)
    status = str(record.get("status") or "").strip()
    engine = str(record.get("engine") or "").strip()
    remark = str(record.get("remark") or "").strip()
    finished_at = _format_record_time(record)
    display_remark = dest_path or remark
    return {
        "record_id": record_id,
        "finished_at": finished_at,
        "filename": filename,
        "src_path": src_path,
        "dest_path": dest_path,
        "status": status,
        "engine": engine,
        "remark": remark,
        "display_remark": display_remark,
    }


class _RowActionsWidget(QWidget):
    """历史记录操作列容器：保持整行悬停不断开，并在占满行高时绘制底部分割线。"""

    def __init__(self, table: QTableWidget):
        super().__init__(table)
        self._table = table
        self.setObjectName("RowActions")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)
        self.setMouseTracking(True)

    def event(self, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.ToolTip:
            pos = event.pos()
            child = self.childAt(pos)
            if isinstance(child, QPushButton) and not child.isEnabled():
                tip = child.toolTip()
                if tip:
                    QToolTip.showText(event.globalPos(), tip, child)
                    return True
        return super().event(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        vp = self._table.viewport()
        if vp is not None:
            pos_in_vp = self.mapTo(vp, event.position().toPoint())
            idx = self._table.indexAt(pos_in_vp)
            row = idx.row() if idx.isValid() else -1
            if self._table.property("_hovered_row") != row:
                self._table.setProperty("_hovered_row", row)
                vp.update()
        super().mouseMoveEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        row = self._table.rowAt(self.y() + self.height() // 2)
        if row >= 0:
            row_bottom = self._table.rowViewportPosition(row) + self._table.rowHeight(row) - 1
            self_bottom = self.y() + self.height() - 1
            if self_bottom >= row_bottom:
                theme = get_current_theme()
                p = QPainter(self)
                p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
                p.setPen(QColor(theme.divider))
                p.drawLine(0, self.height() - 1, max(0, self.width() - 1), self.height() - 1)
                p.end()
        super().paintEvent(event)


class _HistoryTable(QTableWidget):
    """行数据始终完整，操作按钮在行进入视口或被直接读取时创建。"""

    def __init__(self, page: HistoryPage, parent: QWidget):
        super().__init__(0, len(HEADERS), parent)
        self._page = weakref.ref(page)

    def cellWidget(self, row: int, column: int) -> QWidget | None:  # noqa: N802
        widget = super().cellWidget(row, column)
        page = self._page()
        if widget is None and page is not None and column == page.COL_ACTIONS:
            item = self.item(row, column)
            if item is not None:
                widget = page._make_actions_widget(item.data(Qt.ItemDataRole.UserRole))
                self.setCellWidget(row, column, widget)
        return widget

    def ensure_visible_actions(self) -> None:
        page = self._page()
        # QStackedWidget 切页时暂时禁用绘制，Show 事件仍需准备首屏按钮。
        if page is None or not self.isVisible():
            return
        # rowAt 直接跳过搜索隐藏的行，也包含上下边缘只显示一部分的行。
        y = 0
        while y < self.viewport().height():
            row = self.rowAt(y)
            if row < 0:
                break
            self.cellWidget(row, page.COL_ACTIONS)
            y = max(y + 1, self.rowViewportPosition(row) + self.rowHeight(row))


class HistoryPage(QWidget):
    """独立「历史解压记录」页面。"""

    COL_TIME = 0
    COL_FILENAME = 1
    COL_STATUS = 2
    COL_ENGINE = 3
    COL_REMARK = 4
    COL_ACTIONS = 5

    reextract_requested = Signal(str)
    delete_requested = Signal(str)
    clear_all_requested = Signal()
    open_dir_requested = Signal(str, str)
    open_source_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        ensure_theme(self)
        self.setObjectName("HistoryPage")
        self._records: list[dict[str, str]] = []

        self._build_ui()
        self._bind_theme_notifier()
        self.refresh_icons()
        self.update_empty_state()

    def _build_ui(self) -> None:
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
        self.title_label = SmoothLabel("历史记录", self.header_plate, get_current_theme().text)
        self.title_label.setObjectName("PageTitle")
        self.title_label.setFont(display_font(28))
        self.title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.subtitle_label = QLabel(
            "查看过往解压记录，支持搜索过滤、快速定位目录与再次解压", self.header_plate
        )
        self.subtitle_label.setObjectName("PageSubtitle")
        self.subtitle_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        header.addWidget(self.title_label)
        header.addWidget(self.subtitle_label)
        self.header_plate.sync_plate()
        content_lay.addWidget(self.header_plate)
        content_lay.addSpacing(16)

        # ---- 主卡片 ----
        self.history_card = QFrame(self)
        self.history_card.setObjectName("Card")
        card_lay = QVBoxLayout(self.history_card)
        card_lay.setContentsMargins(0, 0, 0, 0)
        card_lay.setSpacing(0)

        card_header = QWidget(self.history_card)
        card_header.setFixedHeight(48)
        head_lay = QHBoxLayout(card_header)
        head_lay.setContentsMargins(16, 0, 12, 0)
        head_lay.setSpacing(8)

        self.card_title = SmoothLabel("记录", card_header, get_current_theme().text)
        self.card_title.setObjectName("CardTitle")
        self.card_title.setFont(text_font(14, QFont.Weight.DemiBold))
        head_lay.addWidget(self.card_title, 0, Qt.AlignmentFlag.AlignVCenter)

        self.count_badge = QLabel("0", card_header)
        self.count_badge.setObjectName("CountBadge")
        self.count_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.count_badge.setFixedHeight(18)
        self.count_badge.setMinimumWidth(22)
        head_lay.addWidget(self.count_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        head_lay.addStretch(1)

        self.search_input = QLineEdit(card_header)
        self.search_input.setObjectName("HistorySearch")
        self.search_input.setPlaceholderText("搜索文件名、路径、引擎或状态...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setFixedHeight(32)
        self.search_input.setMinimumWidth(240)
        self.search_input.setMaximumWidth(380)
        self._search_action = self.search_input.addAction(
            glyph_icon(ICON_SEARCH, get_current_theme().text3, 14),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        head_lay.addWidget(self.search_input, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_clear_all = SpacedPushButton("一键清空", card_header)
        self.btn_clear_all.setObjectName("DangerSubtle")
        self.btn_clear_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clear_all.setFixedHeight(28)
        self.btn_clear_all.setIconSize(QSize(15, 15))
        self.btn_clear_all.setEnabled(False)
        self.btn_clear_all.setToolTip("清空全部历史解压记录")
        head_lay.addWidget(self.btn_clear_all, 0, Qt.AlignmentFlag.AlignVCenter)

        card_lay.addWidget(card_header)

        # ---- 表格 ----
        self.table = _HistoryTable(self, self.history_card)
        self.table.setObjectName("HistoryTable")
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(TABLE_ROW_HEIGHT)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        self.table.setWordWrap(False)
        self.table.setFrameShape(QFrame.Shape.NoFrame)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        header_view = self.table.horizontalHeader()
        header_view.setFixedHeight(TABLE_HEADER_HEIGHT)
        header_view.setHighlightSections(False)
        header_view.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header_view.setStretchLastSection(False)
        header_view.setSectionResizeMode(self.COL_TIME, QHeaderView.ResizeMode.Fixed)
        header_view.resizeSection(self.COL_TIME, 152)
        header_view.setSectionResizeMode(self.COL_FILENAME, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(self.COL_STATUS, QHeaderView.ResizeMode.Fixed)
        header_view.resizeSection(self.COL_STATUS, 132)
        header_view.setSectionResizeMode(self.COL_ENGINE, QHeaderView.ResizeMode.Fixed)
        header_view.resizeSection(self.COL_ENGINE, 152)
        header_view.setSectionResizeMode(self.COL_REMARK, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(self.COL_ACTIONS, QHeaderView.ResizeMode.Fixed)
        header_view.resizeSection(self.COL_ACTIONS, 212)

        self.table.setItemDelegateForColumn(self.COL_TIME, SecondaryTextDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_FILENAME, PrimaryTextDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_STATUS, StatusPillDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_ENGINE, SecondaryTextDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_REMARK, SecondaryTextDelegate(self.table))
        self.table.setItemDelegateForColumn(self.COL_ACTIONS, SecondaryTextDelegate(self.table))

        card_lay.addWidget(self.table, 1)
        content_lay.addWidget(self.history_card, 1)
        root.addWidget(content, 1)

        # ---- 空状态（挂在 viewport 上，绝不遮盖表头） ----
        self.empty_widget = QWidget(self.table.viewport())
        self.empty_widget.setObjectName("EmptyState")
        empty_lay = QVBoxLayout(self.empty_widget)
        empty_lay.setContentsMargins(24, 24, 24, 24)
        empty_lay.setSpacing(6)
        empty_lay.addStretch(1)

        self.empty_icon = QLabel(self.empty_widget)
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_icon)

        self.empty_title = QLabel("暂无历史解压记录", self.empty_widget)
        self.empty_title.setObjectName("EmptyTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_title)

        self.empty_desc = QLabel(
            "解压任务完成后将在此保留记录，支持快速定位与再次解压", self.empty_widget
        )
        self.empty_desc.setObjectName("EmptyDesc")
        self.empty_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_desc)
        empty_lay.addStretch(1)

        self.table.viewport().installEventFilter(self)
        self.table.verticalScrollBar().valueChanged.connect(self.table.ensure_visible_actions)

        # ---- 信号绑定 ----
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.btn_clear_all.clicked.connect(self.clear_all_requested.emit)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)

    def _bind_theme_notifier(self) -> None:
        page_ref = weakref.ref(self)

        def _on_theme(_mode: str) -> None:
            inst = page_ref()
            if inst is None:
                try:
                    get_theme_notifier().theme_changed.disconnect(_on_theme)
                except (RuntimeError, TypeError):
                    pass
                return
            try:
                inst._on_theme_changed()
            except RuntimeError:
                pass

        self._theme_cb = _on_theme
        get_theme_notifier().theme_changed.connect(self._theme_cb)

    def _on_theme_changed(self) -> None:
        theme = get_current_theme()
        self.title_label.set_text_color(theme.text)
        self.card_title.set_text_color(theme.text)
        self.refresh_icons()
        self.table.viewport().update()
        self.table.horizontalHeader().viewport().update()
        repolish(self)
        self.update()

    # ------------------------------------------------------------------ 图标与空态
    def refresh_icons(self) -> None:
        theme = get_current_theme()
        self._search_action.setIcon(glyph_icon(ICON_SEARCH, theme.text3, 14))
        clear_color = theme.danger if self.btn_clear_all.isEnabled() else theme.text3
        self.btn_clear_all.setIcon(glyph_icon(ICON_CLEAN, clear_color, 15))
        self._refresh_empty_icon()

    def _refresh_empty_icon(self) -> None:
        theme = get_current_theme()
        dpr = self.devicePixelRatioF() or 2.0
        self.empty_icon.setPixmap(glyph_pixmap(ICON_HISTORY, theme.text3, 32, dpr=dpr))

    def _resize_empty(self) -> None:
        self.empty_widget.setGeometry(self.table.viewport().rect())

    def update_empty_state(self, visible_count: int | None = None) -> None:
        self._resize_empty()
        total = self.table.rowCount()
        if visible_count is None:
            visible_count = sum(1 for r in range(total) if not self.table.isRowHidden(r))
        if total == 0:
            self.empty_title.setText("暂无历史解压记录")
            self.empty_desc.setText("解压任务完成后将在此保留记录，支持快速定位与再次解压")
            self.empty_widget.setVisible(True)
            self.empty_widget.raise_()
        elif visible_count == 0:
            self.empty_title.setText("没有匹配的历史记录")
            self.empty_desc.setText("尝试调整或清空上方搜索关键词")
            self.empty_widget.setVisible(True)
            self.empty_widget.raise_()
        else:
            self.empty_widget.setVisible(False)
        self.count_badge.setText(str(total))

    # ------------------------------------------------------------------ 数据填充与过滤
    def _make_actions_widget(self, rec: dict[str, str]) -> QWidget:
        container = _RowActionsWidget(self.table)

        lay = QHBoxLayout(container)
        lay.setContentsMargins(8, 0, 8, 0)
        lay.setSpacing(12)

        record_id = rec["record_id"]
        src_path = rec["src_path"]
        dest_path = rec["dest_path"]

        can_open = bool(dest_path or src_path)
        btn_open = QPushButton("打开目录", container)
        btn_open.setObjectName("RowMoreButton")
        btn_open.setProperty("actionRole", "link")
        btn_open.setCursor(
            Qt.CursorShape.PointingHandCursor if can_open else Qt.CursorShape.ArrowCursor
        )
        btn_open.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_open.setFixedHeight(26)
        btn_open.setEnabled(can_open)
        btn_open.setToolTip(
            f"打开目录：{dest_path or src_path}" if can_open else "输出目录不存在"
        )
        btn_open.clicked.connect(
            lambda _checked=False, d=dest_path, s=src_path: self.open_dir_requested.emit(d, s)
        )
        lay.addWidget(btn_open)

        can_reextract = bool(src_path)
        btn_reextract = QPushButton("再次解压", container)
        btn_reextract.setObjectName("RowMoreButton")
        btn_reextract.setProperty("actionRole", "link")
        btn_reextract.setCursor(
            Qt.CursorShape.PointingHandCursor if can_reextract else Qt.CursorShape.ArrowCursor
        )
        btn_reextract.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_reextract.setFixedHeight(26)
        btn_reextract.setEnabled(can_reextract)
        btn_reextract.setToolTip(
            f"再次解压：{src_path}" if can_reextract else "源文件不存在，无法再次解压"
        )
        btn_reextract.clicked.connect(
            lambda _checked=False, s=src_path: self.reextract_requested.emit(s)
        )
        lay.addWidget(btn_reextract)

        btn_delete = QPushButton("删除", container)
        btn_delete.setObjectName("RowMoreButton")
        btn_delete.setProperty("danger", "true")
        btn_delete.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_delete.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_delete.setFixedHeight(26)
        btn_delete.setToolTip("删除此条历史记录")
        btn_delete.clicked.connect(
            lambda _checked=False, rid=record_id: self.delete_requested.emit(rid)
        )
        lay.addWidget(btn_delete)
        lay.addStretch(1)

        return container

    def set_records(self, records: list[dict]) -> None:
        """全量刷新历史记录列表并按当前搜索框关键词实时过滤渲染。"""
        normalized = [_normalize_record(r) for r in (records or []) if isinstance(r, dict)]
        if normalized and normalized == self._records and self.table.rowCount() == len(normalized):
            self.apply_search_filter()
            return
        self._records = normalized

        self.table.setUpdatesEnabled(False)
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(0)
            self.table.setRowCount(len(self._records))
            for row, rec in enumerate(self._records):
                time_item = QTableWidgetItem(rec["finished_at"])
                time_item.setData(Qt.ItemDataRole.UserRole, rec)
                time_item.setToolTip(rec["finished_at"])
                self.table.setItem(row, self.COL_TIME, time_item)

                name_item = QTableWidgetItem(rec["filename"])
                name_item.setData(Qt.ItemDataRole.UserRole, rec)
                name_item.setToolTip(rec["src_path"] or rec["filename"])
                self.table.setItem(row, self.COL_FILENAME, name_item)

                status_item = QTableWidgetItem(rec["status"])
                status_item.setData(Qt.ItemDataRole.UserRole, rec)
                status_item.setToolTip(rec["status"])
                self.table.setItem(row, self.COL_STATUS, status_item)

                engine_item = QTableWidgetItem(rec["engine"])
                engine_item.setData(Qt.ItemDataRole.UserRole, rec)
                engine_item.setToolTip(rec["engine"])
                self.table.setItem(row, self.COL_ENGINE, engine_item)

                remark_text = rec["display_remark"]
                remark_tooltip = remark_text
                if rec["dest_path"] and rec["remark"] and rec["remark"] != rec["dest_path"]:
                    remark_tooltip = f"{rec['dest_path']}\n{rec['remark']}"
                remark_item = QTableWidgetItem(remark_text)
                remark_item.setData(Qt.ItemDataRole.UserRole, rec)
                remark_item.setToolTip(remark_tooltip)
                self.table.setItem(row, self.COL_REMARK, remark_item)

                actions_item = QTableWidgetItem("")
                actions_item.setData(Qt.ItemDataRole.UserRole, rec)
                self.table.setItem(row, self.COL_ACTIONS, actions_item)
        finally:
            self.table.blockSignals(False)
            self.table.setUpdatesEnabled(True)

        has_records = len(self._records) > 0
        self.btn_clear_all.setEnabled(has_records)
        self.refresh_icons()
        self.apply_search_filter()

    def _on_search_text_changed(self, text: str) -> None:
        self.apply_search_filter(text)

    def apply_search_filter(self, keyword: str | None = None) -> int:
        """按搜索框文本实时过滤历史记录行，返回当前可见行数。"""
        query = (self.search_input.text() if keyword is None else keyword).strip().lower()
        visible = 0
        for row in range(self.table.rowCount()):
            if not query:
                matched = True
            else:
                rec = self._record_at_row(row)
                haystack = " ".join(
                    (
                        rec.get("filename", ""),
                        rec.get("src_path", ""),
                        rec.get("dest_path", ""),
                        rec.get("engine", ""),
                        rec.get("status", ""),
                        rec.get("remark", ""),
                        rec.get("finished_at", ""),
                    )
                ).lower()
                matched = query in haystack
            self.table.setRowHidden(row, not matched)
            if matched:
                visible += 1
        self.update_empty_state(visible_count=visible)
        self.table.ensure_visible_actions()
        return visible

    def _record_at_row(self, row: int) -> dict[str, str]:
        if row < 0 or row >= self.table.rowCount():
            return {}
        item = self.table.item(row, self.COL_FILENAME) or self.table.item(row, self.COL_TIME)
        if item is None:
            return {}
        data = item.data(Qt.ItemDataRole.UserRole)
        return dict(data) if isinstance(data, dict) else {}

    # ------------------------------------------------------------------ 交互事件
    def _on_cell_double_clicked(self, row: int, _column: int) -> None:
        if row < 0 or row >= self.table.rowCount() or self.table.isRowHidden(row):
            return
        rec = self._record_at_row(row)
        dest_path = rec.get("dest_path", "")
        src_path = rec.get("src_path", "")
        if dest_path or src_path:
            self.open_dir_requested.emit(dest_path, src_path)

    def _on_table_context_menu(self, pos: QPoint) -> None:
        row = self.table.rowAt(pos.y())
        if row < 0 or row >= self.table.rowCount() or self.table.isRowHidden(row):
            return
        self.table.selectRow(row)

        rec = self._record_at_row(row)
        if not rec:
            return
        record_id = rec.get("record_id", "")
        src_path = rec.get("src_path", "")
        dest_path = rec.get("dest_path", "")
        remark = rec.get("remark", "")

        theme = get_current_theme()
        menu = QMenu(self)

        act_open_dir = menu.addAction(glyph_icon(ICON_FOLDER_OPEN, theme.text2, 16), "打开输出目录")
        act_open_dir.setEnabled(bool(dest_path or src_path))

        act_open_src = menu.addAction(glyph_icon(ICON_FOLDER, theme.text2, 16), "打开源路径")
        act_open_src.setEnabled(bool(src_path))

        copy_target = dest_path or remark or src_path
        act_copy = menu.addAction(glyph_icon(ICON_FILE, theme.text2, 16), "复制输出路径")
        act_copy.setEnabled(bool(copy_target))

        menu.addSeparator()

        act_reextract = menu.addAction(glyph_icon(ICON_REFRESH, theme.text2, 16), "再次解压")
        act_reextract.setEnabled(bool(src_path))

        act_delete = menu.addAction(glyph_icon(ICON_DELETE, theme.danger, 16), "删除此条记录")

        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if not chosen:
            return

        if chosen == act_open_dir:
            self.open_dir_requested.emit(dest_path, src_path)
        elif chosen == act_open_src:
            self.open_source_requested.emit(src_path)
        elif chosen == act_copy:
            clipboard = QGuiApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(copy_target)
        elif chosen == act_reextract:
            self.reextract_requested.emit(src_path)
        elif chosen == act_delete:
            self.delete_requested.emit(record_id)

    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self.table.viewport() and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
        ):
            self._resize_empty()
            self.table.ensure_visible_actions()
        return super().eventFilter(obj, event)

    def showEvent(self, event) -> None:  # noqa: N802
        self.refresh_icons()
        self._resize_empty()
        super().showEvent(event)
