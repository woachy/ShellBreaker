"""密码库页（V2）：3 列表格 + 搜索与掩码工具栏 + 自绘添加弹窗 + 多选批量操作 + 空状态。"""
from __future__ import annotations

import os

from PySide6.QtCore import QEvent, QPoint, QSize, Qt
from PySide6.QtGui import QFont, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from data.password_manager import PasswordManager, parse_passwords_text, read_text_safe
import ui.theme.icons as _icons_mod
from ui.theme.fonts import display_font, text_font
from ui.theme.icons import (
    ICON_ADD,
    ICON_CLEAN,
    ICON_DELETE,
    ICON_EYE,
    ICON_EYE_HIDE,
    ICON_FILE,
    ICON_IMPORT,
    ICON_KEY,
    ICON_PASTE,
    ICON_SEARCH,
    glyph_icon,
    glyph_pixmap,
)
from ui.theme.theme_manager import ensure_theme, get_current_theme
from ui.theme.tokens import DIALOG_WIDTH, MONO_FAMILIES, PAGE_MARGIN
from ui.widgets.action_button import SpacedPushButton
from ui.widgets.content_dialog import ContentDialog, ImportPreviewDialog
from ui.widgets.header_plate import HeaderPlate
from ui.widgets.smooth_label import SmoothLabel
from ui.widgets.status_pill import PrimaryTextDelegate, SecondaryTextDelegate

_ICON_EYE_MASK = getattr(_icons_mod, "ICON_EYE_OFF", ICON_EYE_HIDE)

PASSWORD_HEADERS = ["密码（明文）", "使用次数", "标签"]
PASSWORD_HEADERS_MASKED = ["密码（已掩码）", "使用次数", "标签"]
MASK_PLACEHOLDER = "••••••"
TAG_MANUAL = "[手动入库]"
TAG_CLIP = "[剪贴板导入]"
TAG_FILE = "[文件导入]"


class AddPasswordDialog(ContentDialog):
    """自研无边框添加密码输入卡片（替代原生 QInputDialog）。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(
            title="添加密码",
            message="输入要保存到密码库的常用解压密码（支持中英文与符号）。",
            width=DIALOG_WIDTH,
            parent=parent,
            confirm_text="保存",
            cancel_text="取消",
        )
        self.pwd_edit = QLineEdit(self.card)
        self.pwd_edit.setPlaceholderText("请输入密码")
        self.pwd_edit.setMinimumHeight(32)
        self.body_layout.addWidget(self.pwd_edit)

        self.error_lbl = QLabel("", self.card)
        self.error_lbl.setObjectName("ErrorText")
        self.error_lbl.setVisible(False)
        self.body_layout.addWidget(self.error_lbl)

        self.pwd_edit.textChanged.connect(self._clear_error)

    def _clear_error(self) -> None:
        if self.error_lbl.isVisible():
            self.error_lbl.setVisible(False)
            self.pwd_edit.setProperty("error", "false")
            self.pwd_edit.style().unpolish(self.pwd_edit)
            self.pwd_edit.style().polish(self.pwd_edit)

    def get_password(self) -> str:
        return self.pwd_edit.text().strip()

    def accept(self) -> None:  # noqa: N802
        if not self.get_password():
            self.error_lbl.setText("密码不能为空")
            self.error_lbl.setVisible(True)
            self.pwd_edit.setProperty("error", "true")
            self.pwd_edit.style().unpolish(self.pwd_edit)
            self.pwd_edit.style().polish(self.pwd_edit)
            self.pwd_edit.setFocus()
            return
        super().accept()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.pwd_edit.setFocus()


class PasswordsPage(QWidget):
    """密码库页面。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        ensure_theme(self)
        self.setObjectName("PasswordsPage")

        self._mgr = PasswordManager()
        self._masked: bool = False  # 默认保持明文，兼容现有使用习惯与测试断言

        self._build_ui()
        self._refresh_table()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        content = QWidget(self)
        self.column = content
        col = QVBoxLayout(content)
        col.setContentsMargins(PAGE_MARGIN, 8, PAGE_MARGIN, 20)
        col.setSpacing(0)
        root.addWidget(content, 1)

        # ---- 页头 ----
        self.header_plate = HeaderPlate(content)
        header = QVBoxLayout(self.header_plate)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(5)
        self.title_label = SmoothLabel("密码库", self.header_plate, get_current_theme().text)
        self.title_label.setObjectName("PageTitle")
        self.title_label.setFont(display_font(28))
        self.title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.subtitle_label = QLabel("共 0 条密码 · 按使用频率排序", self.header_plate)
        self.subtitle_label.setObjectName("PageSubtitle")
        self.subtitle_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        header.addWidget(self.title_label)
        header.addWidget(self.subtitle_label)
        self.header_plate.sync_plate()
        col.addWidget(self.header_plate)
        col.addSpacing(16)

        # ---- 表格卡 ----
        self.table_card = QFrame(content)
        self.table_card.setObjectName("Card")
        card = QVBoxLayout(self.table_card)
        card.setContentsMargins(0, 0, 0, 0)
        card.setSpacing(0)

        head = QWidget(self.table_card)
        head.setFixedHeight(48)
        head_lay = QHBoxLayout(head)
        head_lay.setContentsMargins(16, 0, 16, 0)
        head_lay.setSpacing(6)

        self.card_title = SmoothLabel("全部密码", head, get_current_theme().text)
        self.card_title.setObjectName("CardTitle")
        self.card_title.setFont(text_font(14, QFont.Weight.DemiBold))
        head_lay.addWidget(self.card_title, 0, Qt.AlignmentFlag.AlignVCenter)

        self.count_badge = QLabel("0", head)
        self.count_badge.setObjectName("CountBadge")
        self.count_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.count_badge.setFixedHeight(18)
        self.count_badge.setMinimumWidth(22)
        head_lay.addWidget(self.count_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        head_lay.addStretch(1)

        self._btn_add = SpacedPushButton("添加密码", head)
        self._btn_add.setObjectName("Primary")
        self._btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        head_lay.addWidget(self._btn_add, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_import_clip = SpacedPushButton("从剪贴板导入", head)
        self._btn_import_clip.setObjectName("Subtle")
        self._btn_import_clip.setCursor(Qt.CursorShape.PointingHandCursor)
        head_lay.addWidget(self._btn_import_clip, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_import_file = SpacedPushButton("从文件导入", head)
        self._btn_import_file.setObjectName("Subtle")
        self._btn_import_file.setCursor(Qt.CursorShape.PointingHandCursor)
        head_lay.addWidget(self._btn_import_file, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_delete = SpacedPushButton("删除", head)
        self._btn_delete.setObjectName("Subtle")
        self._btn_delete.setCursor(Qt.CursorShape.PointingHandCursor)
        head_lay.addWidget(self._btn_delete, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_clear = SpacedPushButton("清空", head)
        self._btn_clear.setObjectName("DangerSubtle")
        self._btn_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        head_lay.addWidget(self._btn_clear, 0, Qt.AlignmentFlag.AlignVCenter)
        card.addWidget(head)

        # ---- 搜索与掩码工具栏 ----
        toolbar = QWidget(self.table_card)
        toolbar_lay = QHBoxLayout(toolbar)
        toolbar_lay.setContentsMargins(16, 0, 16, 10)
        toolbar_lay.setSpacing(8)

        self._search_edit = QLineEdit(toolbar)
        self._search_edit.setObjectName("PasswordSearch")
        self._search_edit.setPlaceholderText("搜索密码或标签…")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setFixedHeight(32)
        self._search_action = self._search_edit.addAction(
            glyph_icon(ICON_SEARCH, get_current_theme().text3, 14),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        self.search_edit = self._search_edit
        toolbar_lay.addWidget(self._search_edit, 1)

        self._btn_toggle_mask = SpacedPushButton("隐藏明文", toolbar)
        self._btn_toggle_mask.setObjectName("Subtle")
        self._btn_toggle_mask.setCheckable(True)
        self._btn_toggle_mask.setChecked(False)
        self._btn_toggle_mask.setFixedHeight(32)
        self._btn_toggle_mask.setIconSize(QSize(15, 15))
        self._btn_toggle_mask.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_toggle_mask.setToolTip("一键切换密码列明文 / 掩码显示（防录屏投屏泄密）")
        self.btn_toggle_mask = self._btn_toggle_mask
        toolbar_lay.addWidget(self._btn_toggle_mask)

        card.addWidget(toolbar)

        self._table = QTableWidget(0, 3, self.table_card)
        self._table.setHorizontalHeaderLabels(PASSWORD_HEADERS)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(44)
        self._table.horizontalHeader().setFixedHeight(36)
        self._table.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self._table.horizontalHeader().setHighlightSections(False)
        self._table.setShowGrid(False)
        self._table.setAlternatingRowColors(False)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setWordWrap(False)
        self._table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.horizontalHeader().setStretchLastSection(False)
        self._table.setColumnWidth(0, 420)
        self._table.setColumnWidth(1, 110)
        self._table.setColumnWidth(2, 200)
        self._table.horizontalHeader().setSectionResizeMode(0, self._table.horizontalHeader().ResizeMode.Stretch)
        self._table.horizontalHeader().setSectionResizeMode(1, self._table.horizontalHeader().ResizeMode.Fixed)
        self._table.horizontalHeader().setSectionResizeMode(2, self._table.horizontalHeader().ResizeMode.Fixed)
        self._table.setItemDelegateForColumn(0, PrimaryTextDelegate(self._table))
        self._table.setItemDelegateForColumn(1, SecondaryTextDelegate(self._table))
        self._table.setItemDelegateForColumn(2, SecondaryTextDelegate(self._table))
        card.addWidget(self._table, 1)

        col.addWidget(self.table_card, 1)

        # ---- 空状态（挂在 viewport 上，绝不遮挡表头） ----
        self.empty_widget = QWidget(self._table.viewport())
        self.empty_widget.setObjectName("EmptyState")
        empty_lay = QVBoxLayout(self.empty_widget)
        empty_lay.setContentsMargins(0, 0, 0, 0)
        empty_lay.setSpacing(6)
        empty_lay.addStretch(1)
        self.empty_icon = QLabel(self.empty_widget)
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_icon)
        self.empty_title = QLabel("还没有保存的密码", self.empty_widget)
        self.empty_title.setObjectName("EmptyTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_title)
        self.empty_desc = QLabel("从剪贴板或文件导入，或在解压时自动学习保存", self.empty_widget)
        self.empty_desc.setObjectName("EmptyDesc")
        self.empty_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.empty_desc)

        self.empty_actions = QWidget(self.empty_widget)
        actions_lay = QHBoxLayout(self.empty_actions)
        actions_lay.setContentsMargins(0, 8, 0, 0)
        actions_lay.setSpacing(8)
        actions_lay.addStretch(1)

        self.btn_empty_add = SpacedPushButton("添加密码", self.empty_actions)
        self.btn_empty_add.setObjectName("Primary")
        self.btn_empty_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_empty_add.setFixedHeight(32)
        self.btn_empty_add.setIconSize(QSize(15, 15))
        actions_lay.addWidget(self.btn_empty_add)

        self.btn_empty_import_clip = SpacedPushButton("从剪贴板导入", self.empty_actions)
        self.btn_empty_import_clip.setObjectName("Secondary")
        self.btn_empty_import_clip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_empty_import_clip.setFixedHeight(32)
        self.btn_empty_import_clip.setIconSize(QSize(15, 15))
        actions_lay.addWidget(self.btn_empty_import_clip)

        actions_lay.addStretch(1)
        empty_lay.addWidget(self.empty_actions)
        empty_lay.addStretch(1)
        self.empty_widget.hide()

        self._table.viewport().installEventFilter(self)
        self._table.installEventFilter(self)

        # ---- 信号 ----
        self._btn_add.clicked.connect(self._on_add)
        self._btn_import_clip.clicked.connect(self._on_import_clipboard)
        self.btn_empty_add.clicked.connect(lambda _checked=False: self._on_add())
        self.btn_empty_import_clip.clicked.connect(lambda _checked=False: self._on_import_clipboard())
        self._btn_import_file.clicked.connect(self._on_import_file)
        self._btn_delete.clicked.connect(self._on_delete)
        self._btn_clear.clicked.connect(self._on_clear)
        self._search_edit.textChanged.connect(self._apply_search_filter)
        self._btn_toggle_mask.toggled.connect(self._on_toggle_mask)
        self._table.customContextMenuRequested.connect(self._on_table_context_menu)

        self._refresh_icons()

    def _refresh_icons(self):
        theme = get_current_theme()
        self._btn_add.setIcon(glyph_icon(ICON_ADD, theme.accent_text, 16))
        self._btn_import_clip.setIcon(glyph_icon(ICON_PASTE, theme.text2, 16))
        self._btn_import_file.setIcon(glyph_icon(ICON_IMPORT, theme.text2, 16))
        self._btn_delete.setIcon(glyph_icon(ICON_DELETE, theme.text2, 16))
        self._btn_clear.setIcon(glyph_icon(ICON_CLEAN, theme.danger, 16))
        self._search_action.setIcon(glyph_icon(ICON_SEARCH, theme.text3, 14))
        mask_glyph = ICON_EYE if self._masked else _ICON_EYE_MASK
        self._btn_toggle_mask.setIcon(glyph_icon(mask_glyph, theme.text2, 15))
        if hasattr(self, "btn_empty_add"):
            self.btn_empty_add.setIcon(glyph_icon(ICON_ADD, theme.accent_text, 15))
        if hasattr(self, "btn_empty_import_clip"):
            self.btn_empty_import_clip.setIcon(glyph_icon(ICON_PASTE, theme.text2, 15))
        self._refresh_empty_icon()

    def _refresh_empty_icon(self):
        theme = get_current_theme()
        self.empty_icon.setPixmap(glyph_pixmap(ICON_KEY, theme.text3, 32, 2.0))

    # ---------------------------------------------------------------- 掩码与搜索
    def is_masked(self) -> bool:
        return self._masked

    def set_masked(self, masked: bool) -> None:
        target = bool(masked)
        if self._btn_toggle_mask.isChecked() != target:
            self._btn_toggle_mask.setChecked(target)
        else:
            self._on_toggle_mask(target)

    def _on_toggle_mask(self, checked: bool) -> None:
        self._masked = bool(checked)
        self._btn_toggle_mask.setText("显示明文" if self._masked else "隐藏明文")
        self._table.setHorizontalHeaderLabels(
            PASSWORD_HEADERS_MASKED if self._masked else PASSWORD_HEADERS
        )
        self._refresh_icons()
        for row in range(self._table.rowCount()):
            cell = self._table.item(row, 0)
            if cell is None:
                continue
            real_pwd = str(cell.data(Qt.ItemDataRole.UserRole) or "")
            if self._masked:
                cell.setText(MASK_PLACEHOLDER)
                cell.setToolTip("已隐藏明文（可右键或按 Ctrl+C 复制）")
            else:
                cell.setText(real_pwd)
                cell.setToolTip(real_pwd)

    def _apply_search_filter(self, keyword: str | None = None) -> int:
        query = (self._search_edit.text() if keyword is None else keyword).strip().lower()
        visible = 0
        for row in range(self._table.rowCount()):
            item_pwd = self._table.item(row, 0)
            item_tag = self._table.item(row, 2)
            real_pwd = str(item_pwd.data(Qt.ItemDataRole.UserRole) or "") if item_pwd else ""
            tag_text = item_tag.text() if item_tag else ""
            matched = (not query) or (query in real_pwd.lower()) or (query in tag_text.lower())
            self._table.setRowHidden(row, not matched)
            if matched:
                visible += 1
        self.update_empty_state(visible_count=visible)
        return visible

    # ---------------------------------------------------------------- 表格
    def _refresh_table(self):
        """重新从管理器拉取数据并填充表格（按使用频率排序）。"""
        items = self._mgr.get_all()
        self._table.blockSignals(True)
        self._table.setRowCount(0)
        mono = QFont()
        mono.setFamilies(MONO_FAMILIES)
        mono.setPixelSize(13)
        for row, item in enumerate(items):
            self._table.insertRow(row)
            pwd = str(item.get("password", ""))
            count_text = str(item.get("count", 0))
            tag = str(item.get("tag", ""))
            display_pwd = MASK_PLACEHOLDER if self._masked else pwd
            for col, text in enumerate((display_pwd, count_text, tag)):
                cell = QTableWidgetItem(text)
                cell.setData(Qt.ItemDataRole.UserRole, pwd)
                if col == 0:
                    cell.setFont(mono)
                    cell.setToolTip(
                        "已隐藏明文（可右键或按 Ctrl+C 复制）" if self._masked else pwd
                    )
                else:
                    cell.setToolTip(text)
                self._table.setItem(row, col, cell)
        self._table.blockSignals(False)

        total = len(items)
        self.count_badge.setText(str(total))
        self.subtitle_label.setText(f"共 {total} 条密码 · 按使用频率排序")
        self._apply_search_filter()

    # 兼容别名
    refresh_table = _refresh_table

    def update_empty_state(self, visible_count: int | None = None):
        total = self._table.rowCount()
        if visible_count is None:
            visible_count = sum(1 for r in range(total) if not self._table.isRowHidden(r))
        if total == 0:
            self.empty_title.setText("还没有保存的密码")
            self.empty_desc.setText("从剪贴板或文件导入，或在解压时自动学习保存")
            self.empty_actions.setVisible(True)
            self.empty_widget.setVisible(True)
            self._resize_empty()
            self.empty_widget.raise_()
        elif visible_count == 0:
            self.empty_title.setText("没有匹配的密码")
            self.empty_desc.setText("尝试调整或清空上方搜索关键词")
            self.empty_actions.setVisible(False)
            self.empty_widget.setVisible(True)
            self._resize_empty()
            self.empty_widget.raise_()
        else:
            self.empty_widget.setVisible(False)

    def _resize_empty(self):
        self.empty_widget.setGeometry(self._table.viewport().rect())

    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self._table.viewport() and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._resize_empty()
        elif obj is self._table and event.type() == QEvent.Type.KeyPress:
            if event.matches(QKeySequence.StandardKey.Copy):
                self._copy_selected_passwords()
                return True
        return super().eventFilter(obj, event)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._refresh_empty_icon()
        self._resize_empty()

    def _password_at_row(self, row: int) -> str | None:
        if row < 0 or row >= self._table.rowCount():
            return None
        item = self._table.item(row, 0)
        if item is None:
            return None
        real = item.data(Qt.ItemDataRole.UserRole)
        return str(real) if real else item.text()

    def _selected_passwords(self) -> list[str]:
        sel_model = self._table.selectionModel()
        rows: list[int] = []
        if sel_model is not None:
            rows = sorted(
                {
                    idx.row()
                    for idx in sel_model.selectedRows()
                    if not self._table.isRowHidden(idx.row())
                }
            )
        if not rows:
            cur = self._table.currentRow()
            if cur >= 0 and not self._table.isRowHidden(cur):
                rows = [cur]
        result: list[str] = []
        seen: set[str] = set()
        for r in rows:
            pwd = self._password_at_row(r)
            if pwd and pwd not in seen:
                seen.add(pwd)
                result.append(pwd)
        return result

    def _selected_password(self) -> str | None:
        pwds = self._selected_passwords()
        return pwds[0] if pwds else None

    def _copy_selected_passwords(self) -> bool:
        pwds = self._selected_passwords()
        if not pwds:
            return False
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText("\n".join(pwds))
        return True

    def _on_table_context_menu(self, pos: QPoint) -> None:
        row = self._table.rowAt(pos.y())
        if row < 0 or row >= self._table.rowCount() or self._table.isRowHidden(row):
            return
        sel_model = self._table.selectionModel()
        selected_rows = {idx.row() for idx in sel_model.selectedRows()} if sel_model else set()
        if row not in selected_rows:
            self._table.selectRow(row)

        pwds = self._selected_passwords()
        if not pwds:
            return

        theme = get_current_theme()
        menu = QMenu(self)
        copy_label = "复制密码" if len(pwds) == 1 else f"复制所选 {len(pwds)} 条密码"
        act_copy = menu.addAction(glyph_icon(ICON_FILE, theme.text2, 15), copy_label)
        menu.addSeparator()
        del_label = "删除密码" if len(pwds) == 1 else f"删除所选 {len(pwds)} 条密码"
        act_delete = menu.addAction(glyph_icon(ICON_DELETE, theme.danger, 15), del_label)

        chosen = menu.exec(self._table.viewport().mapToGlobal(pos))
        if chosen == act_copy:
            self._copy_selected_passwords()
        elif chosen == act_delete:
            self._on_delete()

    # ---------------------------------------------------------------- 动作
    def _on_add(self):
        dlg = AddPasswordDialog(parent=self)
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            pwd = dlg.get_password()
            if not pwd:
                return
            self._mgr.add(pwd, TAG_MANUAL)
            self._refresh_table()
        finally:
            dlg.deleteLater()

    def _on_delete(self):
        pwds = self._selected_passwords()
        if not pwds:
            QMessageBox.information(self, "提示", "请先选择要删除的密码。")
            return
        prompt = (
            "确定要删除选中的密码吗？"
            if len(pwds) == 1
            else f"确定要删除选中的 {len(pwds)} 条密码吗？"
        )
        reply = QMessageBox.question(
            self,
            "删除密码",
            prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        for pwd in pwds:
            self._mgr.delete_by_password(pwd)
        self._refresh_table()

    def _on_clear(self):
        reply = QMessageBox.warning(
            self,
            "清空密码库",
            "确定要清空所有已保存的密码吗？此操作不可撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._mgr.clear_all()
        self._refresh_table()

    def _preview_and_import(self, candidates: list[str], source_name: str, tag: str):
        if not candidates:
            QMessageBox.information(self, "提示", "没有解析到可用密码。")
            return
        dlg = ImportPreviewDialog(candidates, source_name, self)
        if dlg.exec() != ImportPreviewDialog.DialogCode.Accepted:
            return
        selected = dlg.result_passwords()
        if not selected:
            return
        added, duplicates = self._mgr.batch_add(selected, tag)
        QMessageBox.information(self, "导入完成", f"新增 {added} 条，忽略重复 {duplicates} 条。")
        self._refresh_table()

    def _on_import_clipboard(self):
        raw = QApplication.clipboard().text() or ""
        candidates = parse_passwords_text(raw)
        self._preview_and_import(candidates, "剪贴板", TAG_CLIP)

    def _on_import_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择密码文本文件", "", "文本文件 (*.txt *.log *.csv);;所有文件 (*)"
        )
        if not path:
            return
        raw = read_text_safe(path)
        candidates = parse_passwords_text(raw)
        self._preview_and_import(candidates, os.path.basename(path), TAG_FILE)

