"""设置页（V2）：分组卡片 + 每个控件即时自动保存。"""
from __future__ import annotations

import os
import weakref
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPaintEvent, QPainterPath, QPen, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from core.engine import resolve_bandizip_cli
from core.sandbox import SandboxManager
from core.version import APP_NAME, DISPLAY_NAME, __version__
import data.config_manager as cfg_mod
from data.config_manager import ConfigManager
import ui.theme.theme_manager as _theme_manager_mod
import ui.theme.tokens as _tokens_mod
from ui.theme.fonts import display_font, text_font
from ui.theme.tokens import PAGE_MARGIN
from ui.theme.icons import (
    ICON_CHECK, ICON_CHEVRON_DOWN, ICON_CHEVRON_UP, ICON_DELETE, ICON_REFRESH,
    glyph_icon, glyph_pixmap,
)
import ui.theme.monet as _monet_mod
from ui.theme.monet import (
    invalidate_wallpaper_cache,
    resolve_custom_wallpaper_path,
)
from ui.theme.theme_manager import (
    ensure_theme,
    get_current_theme,
    get_theme_notifier,
    repolish,
    set_theme,
)
from ui.widgets.action_button import SpacedPushButton
from ui.widgets.combo_box import combo_with_items
from ui.widgets.header_plate import HeaderPlate
from ui.widgets.number_box import NumberBox
from ui.widgets.path_picker import PathPicker
from ui.widgets.setting_row import SettingRow
from ui.widgets.settings_group import SettingsGroup
from ui.widgets.smooth_label import SmoothLabel
from ui.widgets.toggle_switch import ToggleSwitch

SAVED_TEXT = "所有更改已保存"
SAVING_TEXT = "正在保存…"
INVALID_TEXT = "路径无效，尚未保存"
RESET_TEXT = "已恢复默认设置"

ENGINE_ITEMS = [
    ("Bandizip (bz.exe)", "bandizip"),
    ("WinRAR (WinRAR.exe)", "winrar"),
    ("7-Zip（内置 / 系统）", "7zip"),
]
OUTPUT_ITEMS = [("源文件同级目录", "source_directory"), ("自定义目录", "custom")]
DELETE_SOURCE_MODE_ITEMS = [
    ("不删除源文件", "keep"),
    ("移至 Windows 回收站（推荐）", "recycle_bin"),
    ("永久物理删除（不可恢复）", "permanent"),
]
_FALLBACK_THEME_REGISTRY: list[tuple[str, str, str, tuple[str, str, str]]] = [
    ("light", "经典浅色", "纯净雾白", ("#F6F8FA", "#0E7490", "#D6EEF5")),
    ("dark", "经典深色", "深邃暗夜", ("#1C2126", "#22B8CF", "#1A3A44")),
    ("monet_waterlilies", "莫奈·睡莲晨雾", "雾蓝灰青", ("#EDF2F7", "#3B7A8C", "#D8C4DC")),
    ("monet_giverny", "莫奈·吉维尼花园", "鼠尾草暖米", ("#F4F3EC", "#4A7C62", "#E8C8B8")),
    ("monet_twilight", "莫奈·暮色鸢尾", "夜幕柔紫", ("#1C1D29", "#8EA4E8", "#4A3F6E")),
    ("monet_wallpaper", "莫奈·壁纸拾色", "随桌面壁纸生成", ("#EEF2F6", "#5A7D9A", "#D4C2D8")),
    ("monet_custom_wallpaper", "自定义壁纸", "导入图片铺底 · 莫奈浅色拾色", ("#E5F4F9", "#017890", "#9EC0E2")),
]


def _get_theme_registry() -> list[tuple[str, str, str, tuple[str, str, str]]]:
    reg = getattr(_tokens_mod, "THEME_REGISTRY", None)
    if isinstance(reg, (list, tuple)) and len(reg) > 0:
        return list(reg)
    return list(_FALLBACK_THEME_REGISTRY)


def _normalize_theme_id(raw_mode: str | None) -> str:
    text = str(raw_mode or "light").strip().lower()
    if text == "v2-dark":
        text = "dark"
    elif text == "v2-light":
        text = "light"
    valid_ids = {item[0] for item in _get_theme_registry()}
    return text if text in valid_ids else "light"


THEME_ITEMS = [(display_name, theme_id) for theme_id, display_name, _sub, _colors in _get_theme_registry()]


class _ThemeSwatchCard(QPushButton):
    """可视化主题色卡：展示三色迷你调色圆环、主题名与副标题，选中态带强调色描边。"""

    def __init__(
        self,
        theme_id: str,
        display_name: str,
        subtitle: str,
        palette: tuple[str, str, str],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.theme_id = theme_id
        self.display_name = display_name
        self.subtitle = subtitle
        self._palette = palette
        self._hovered = False

        self.setObjectName("ThemeSwatchCard")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(64)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip(f"{display_name} — {subtitle}")
        self.setAccessibleName(display_name)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(180, 64)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(140, 64)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def _effective_palette(self) -> tuple[QColor, QColor, QColor]:
        bg_hex, accent_hex, bloom_hex = self._palette
        if self.theme_id in ("monet_wallpaper", "monet_custom_wallpaper") and self.isChecked():
            cur = get_current_theme()
            bg_c = QColor(cur.window)
            accent_c = QColor(cur.accent)
            bloom_raw = QColor(getattr(cur, "bloom_secondary", "") or getattr(cur, "bloom_primary", "") or bloom_hex)
            if not bloom_raw.isValid() or bloom_raw.alpha() == 0:
                bloom_c = QColor(bloom_hex)
            else:
                bloom_c = QColor(bloom_raw.red(), bloom_raw.green(), bloom_raw.blue(), 255)
            return (
                bg_c if bg_c.isValid() else QColor(bg_hex),
                accent_c if accent_c.isValid() else QColor(accent_hex),
                bloom_c if bloom_c.isValid() else QColor(bloom_hex),
            )
        return QColor(bg_hex), QColor(accent_hex), QColor(bloom_hex)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        theme = get_current_theme()
        checked = self.isChecked()
        radius = float(max(4, int(getattr(theme, "card_radius", 8) or 8)))

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        # ---- 卡片底色与边框 ----
        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        if checked:
            fill = QColor(theme.accent_tint)
            border = QColor(theme.accent)
            border_w = 1.8
        elif self._hovered:
            fill = QColor(theme.control_hover)
            border = QColor(theme.accent)
            border_w = 1.0
        else:
            fill = QColor(theme.control)
            border = QColor(theme.card_border)
            border_w = 1.0

        painter.setBrush(fill)
        painter.setPen(QPen(border, border_w))
        painter.drawRoundedRect(rect, radius, radius)

        # ---- 左侧三色迷你色环预览 ----
        bg_c, accent_c, bloom_c = self._effective_palette()
        swatch_d = 30.0
        sx = 12.0
        sy = (self.height() - swatch_d) / 2.0
        swatch_rect = QRectF(sx, sy, swatch_d, swatch_d)

        painter.save()
        clip_path = QPainterPath()
        clip_path.addEllipse(swatch_rect)
        painter.setClipPath(clip_path)

        # 底色圆
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg_c)
        painter.drawRect(swatch_rect)

        # 右下伴色弧（印象派冷暖伴色）
        bloom_dot = QRectF(sx + swatch_d * 0.34, sy + swatch_d * 0.32, swatch_d * 0.85, swatch_d * 0.85)
        painter.setBrush(bloom_c)
        painter.drawEllipse(bloom_dot)

        # 左上/中心强调色点
        accent_r = swatch_d * 0.28
        painter.setBrush(accent_c)
        painter.drawEllipse(QPointF(sx + swatch_d * 0.36, sy + swatch_d * 0.38), accent_r, accent_r)
        painter.restore()

        # 色环外框描边
        ring_pen_color = QColor(theme.accent if checked else theme.card_border)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ring_pen_color, 1.3 if checked else 1.0))
        painter.drawEllipse(swatch_rect)

        # ---- 右侧主标题与副标题 ----
        text_left = int(sx + swatch_d + 10)
        right_pad = 26 if checked else 10
        text_w = max(20, self.width() - text_left - right_pad)

        title_f = text_font(13, QFont.Weight.DemiBold if checked else QFont.Weight.Medium)
        painter.setFont(title_f)
        painter.setPen(QColor(theme.text))
        title_rect = QRectF(text_left, 11.0, text_w, 20.0)
        title_elided = painter.fontMetrics().elidedText(
            self.display_name, Qt.TextElideMode.ElideRight, int(text_w)
        )
        painter.drawText(title_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), title_elided)

        sub_f = text_font(11, QFont.Weight.Normal)
        painter.setFont(sub_f)
        painter.setPen(QColor(theme.text2))
        sub_rect = QRectF(text_left, 33.0, text_w, 18.0)
        sub_elided = painter.fontMetrics().elidedText(
            self.subtitle, Qt.TextElideMode.ElideRight, int(text_w)
        )
        painter.drawText(sub_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), sub_elided)

        # ---- 选中态右上角强调色对勾徽章 ----
        if checked:
            badge_d = 16.0
            bx = self.width() - badge_d - 8.0
            by = 8.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.accent))
            painter.drawEllipse(QRectF(bx, by, badge_d, badge_d))
            pm = glyph_pixmap(ICON_CHECK, theme.accent_text, 10, dpr=self.devicePixelRatioF() or 2.0)
            painter.drawPixmap(int(bx + 3), int(by + 3), 10, 10, pm)

        painter.end()


def parse_ad_filter_patterns(raw_text: str) -> list[str]:
    """将逗号分隔的推广文件过滤规则清洗为非空去重列表（保持原顺序）。"""
    normalized = str(raw_text or "").replace("，", ",").replace("\n", ",")
    seen: set[str] = set()
    result: list[str] = []
    for part in normalized.split(","):
        item = part.strip()
        if not item:
            continue
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


class SettingsPage(QWidget):
    """设置页。任何控件变更立即写入单个配置键并保存。"""

    settingsChanged = Signal(str)
    check_update_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        ensure_theme(self)
        self.setObjectName("SettingsPage")

        self._config = ConfigManager()
        self._sandbox_mgr = SandboxManager()
        self._is_loading = True
        self._save_dirty = False

        # NumberBox 高频写盘防抖：内存 config.set 同步立即生效，磁盘 config.save 延迟 200ms 合并落盘
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(200)
        self._save_timer.timeout.connect(self._flush_pending_save)

        # 并发数防抖：reload_config 延迟 400ms 只发一次
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.setInterval(400)
        self._reload_timer.timeout.connect(lambda: self.settingsChanged.emit("max_workers"))

        self._reset_status_timer = QTimer(self)
        self._reset_status_timer.setSingleShot(True)
        self._reset_status_timer.setInterval(2000)
        self._reset_status_timer.timeout.connect(self._set_status_saved)

        self._build_ui()
        self.reload_from_config()
        self._is_loading = False

        self._bind_theme_notifier()

    def _bind_theme_notifier(self) -> None:
        page_ref = weakref.ref(self)

        def _on_theme(mode: str) -> None:
            inst = page_ref()
            if inst is None:
                try:
                    get_theme_notifier().theme_changed.disconnect(_on_theme)
                except (RuntimeError, TypeError):
                    pass
                return
            try:
                inst._on_theme_changed(mode)
            except RuntimeError:
                pass

        self._theme_cb = _on_theme
        get_theme_notifier().theme_changed.connect(self._theme_cb)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._sync_scroll_right_margin()
        if hasattr(self, "custom_wallpaper_panel") and self.custom_wallpaper_panel.isVisible():
            self._sync_custom_wallpaper_ui()

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._sync_scroll_right_margin()
        if hasattr(self, "jump_panel"):
            self._position_jump_panel()

    def eventFilter(self, watched, event):  # noqa: N802
        sb = self.scroll.verticalScrollBar() if hasattr(self, "scroll") else None
        if watched is sb and event.type() in (
            QEvent.Type.Show,
            QEvent.Type.Hide,
            QEvent.Type.Resize,
        ):
            self._sync_scroll_right_margin()
        return super().eventFilter(watched, event)

    def _sync_scroll_right_margin(self) -> None:
        """扣除可见垂直滚动条宽度，使设置页 HeaderPlate 与卡片右外缘与其余三页 0px 对齐。"""
        col = getattr(self, "_col_layout", None)
        scroll = getattr(self, "scroll", None)
        if col is None or scroll is None:
            return
        sb = scroll.verticalScrollBar()
        sb_w = sb.width() if (sb is not None and sb.isVisible()) else 0
        right_margin = max(0, PAGE_MARGIN - sb_w)
        m = col.contentsMargins()
        if m.right() != right_margin:
            col.setContentsMargins(PAGE_MARGIN, 8, right_margin, 24)

    def hideEvent(self, event):  # noqa: N802
        self._flush_pending_save()
        super().hideEvent(event)

    def closeEvent(self, event):  # noqa: N802
        self._flush_pending_save()
        self._save_timer.stop()
        self._reload_timer.stop()
        self._reset_status_timer.stop()
        cb = getattr(self, "_theme_cb", None)
        if cb is not None:
            try:
                get_theme_notifier().theme_changed.disconnect(cb)
            except (RuntimeError, TypeError):
                pass
            self._theme_cb = None
        super().closeEvent(event)

    def _jump_to_group(self, group: SettingsGroup) -> None:
        self.scroll.setFocus()
        bar = self.scroll.verticalScrollBar()
        if bar.maximum() > 0:
            self._set_jump_panel(True)
            bar.setValue(group.y() - 8)

    def _back_to_top(self) -> None:
        self.scroll.setFocus()
        self.scroll.verticalScrollBar().setValue(0)

    def _show_group_menu(self) -> None:
        button = self.btn_jump if self.jump_panel.isHidden() else self.btn_jump_again
        self.group_menu.popup(button.mapToGlobal(QPoint(0, button.height() + 4)))

    def _position_jump_panel(self) -> None:
        self.jump_panel.adjustSize()
        self.jump_panel.move(self.width() - PAGE_MARGIN - self.jump_panel.width(), 4)

    def _set_jump_panel(self, visible: bool) -> None:
        if visible == (not self.jump_panel.isHidden()):
            return
        self._position_jump_panel()
        self.jump_panel.setVisible(visible)
        # 给浮条留出独立的空间，滚动到任意位置都不会挡住右侧开关和输入框。
        self.scroll.setViewportMargins(0, self.jump_panel.height() + 8 if visible else 0, 0, 0)

    def _sync_jump_panel(self, value: int) -> None:
        # 进入/离开固定区时补偿视口高度差，避免滚动内容跳动。
        top = self.scroll.viewportMargins().top()
        threshold = self.btn_jump.mapTo(self.column, QPoint()).y()
        visible = value - top >= threshold
        if visible == (not self.jump_panel.isHidden()):
            return
        self._set_jump_panel(visible)
        self.scroll.verticalScrollBar().setValue(value - top + self.scroll.viewportMargins().top())

    def _build_jump_panel(self) -> None:
        self.jump_panel = QFrame(self)
        self.jump_panel.setObjectName("Card")
        self.jump_panel.hide()
        layout = QHBoxLayout(self.jump_panel)
        layout.setContentsMargins(4, 3, 4, 3)
        layout.setSpacing(2)
        self.btn_jump_again = SpacedPushButton("跳转到分组", self.jump_panel)
        self.btn_jump_again.setToolTip("跳转到设置分组 (Ctrl+G)")
        self.btn_jump_again.clicked.connect(self._show_group_menu)
        self.btn_back_top = SpacedPushButton("回到顶部", self.jump_panel)
        self.btn_back_top.clicked.connect(self._back_to_top)
        for button in (self.btn_jump_again, self.btn_back_top):
            button.setObjectName("Subtle")
            button.setFixedHeight(28)
            button.setIconSize(QSize(13, 13))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            layout.addWidget(button)
        self.scroll.verticalScrollBar().valueChanged.connect(self._sync_jump_panel)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("ScrollArea")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(self.scroll)

        holder = QWidget(self.scroll)
        holder.setObjectName("ScrollBody")
        self.column = holder
        col = QVBoxLayout(holder)
        col.setContentsMargins(PAGE_MARGIN, 8, PAGE_MARGIN, 24)
        col.setSpacing(16)
        self._col_layout = col
        vsb = self.scroll.verticalScrollBar()
        if vsb is not None:
            vsb.installEventFilter(self)
            vsb.rangeChanged.connect(lambda _min, _max: self._sync_scroll_right_margin())

        # ---- 页头 ----
        self.header_plate = HeaderPlate(self.column)
        header = QVBoxLayout(self.header_plate)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(5)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(12)

        self.title_label = SmoothLabel("设置", self.header_plate, get_current_theme().text)
        self.title_label.setObjectName("PageTitle")
        self.title_label.setFont(display_font(28))
        self.title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        title_row.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)

        self.btn_jump = QPushButton("跳转到分组", self.header_plate)
        self.btn_jump.setObjectName("Subtle")
        self.btn_jump.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_jump.setFixedHeight(28)
        self.btn_jump.setToolTip("跳转到设置分组 (Ctrl+G)")
        self.btn_jump.clicked.connect(self._show_group_menu)
        self.jump_shortcut = QShortcut("Ctrl+G", self)
        self.jump_shortcut.activated.connect(self._show_group_menu)
        title_row.addWidget(self.btn_jump, 0, Qt.AlignmentFlag.AlignVCenter)

        self.status_label = QLabel(SAVED_TEXT, self.header_plate)
        self.status_label.setObjectName("SavedStatus")
        self.status_label.setProperty("state", "saved")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        title_row.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)

        header.addLayout(title_row)

        self.subtitle_label = QLabel("更改会立即保存；路径无效时不会写入配置。", self.header_plate)
        self.subtitle_label.setObjectName("PageSubtitle")
        self.subtitle_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        header.addWidget(self.subtitle_label)

        self.header_plate.sync_plate()
        col.addWidget(self.header_plate)

        # ---- 分组：引擎 ----
        self.grp_engine = SettingsGroup("引擎", "选择解压内核，并手动指定可执行文件位置。", self.column)
        self.combo_engine = combo_with_items([], self)
        for text, data in ENGINE_ITEMS:
            self.combo_engine.addItem(text, data)
        self.row_engine = SettingRow("默认执行引擎", "自动解压时优先调用的程序", self.combo_engine)
        self.grp_engine.add_row(self.row_engine)

        self.picker_bandizip = PathPicker("选择 Bandizip 可执行文件", PathPicker.FILE, "留空则自动检测")
        self.row_bandizip = SettingRow("Bandizip 路径", "bz.exe 完整路径，留空自动检测", self.picker_bandizip)
        self.grp_engine.add_row(self.row_bandizip)

        self.picker_winrar = PathPicker("选择 WinRAR 可执行文件", PathPicker.FILE, "留空则自动检测")
        self.row_winrar = SettingRow("WinRAR 路径", "WinRAR.exe 完整路径，留空自动检测", self.picker_winrar)
        self.grp_engine.add_row(self.row_winrar)

        self.picker_sevenzip = PathPicker(
            "选择 7-Zip 可执行文件", PathPicker.FILE, "留空自动使用内置/系统 7-Zip"
        )
        self.row_sevenzip = SettingRow(
            "7-Zip (7z.exe / 7za.exe) 路径",
            "留空自动使用内置/系统 7-Zip",
            self.picker_sevenzip,
        )
        self.grp_engine.add_row(self.row_sevenzip)
        col.addWidget(self.grp_engine)

        # ---- 分组：输出 ----
        self.grp_output = SettingsGroup("输出", "设置解压产物的落盘位置。", self.column)
        self.combo_output = combo_with_items([], self)
        for text, data in OUTPUT_ITEMS:
            self.combo_output.addItem(text, data)
        self.row_output = SettingRow("输出位置", "解压结果默认保存到哪里", self.combo_output)
        self.grp_output.add_row(self.row_output)

        self.picker_custom = PathPicker("选择自定义输出目录", PathPicker.DIR, "源目录模式下无需填写")
        self.row_custom = SettingRow("自定义输出目录", "仅在输出位置选择“自定义目录”时生效", self.picker_custom)
        self.grp_output.add_row(self.row_custom)
        col.addWidget(self.grp_output)

        # ---- 分组：性能与过滤 ----
        self.grp_perf = SettingsGroup("性能与过滤", "控制并发与扫描深度，避免一次性压垮磁盘。", self.column)
        self.spin_workers = NumberBox(1, 16, 2, " 个", self)
        self.row_workers = SettingRow("并发任务数", "同时进行的解压任务数量（1–16）", self.spin_workers)
        self.grp_perf.add_row(self.row_workers)

        self.spin_scan_depth = NumberBox(1, 50, 4, " 层", self)
        self.row_scan_depth = SettingRow("最大扫描层数", "拖入文件夹时递归扫描子目录的最大层数（1–50）", self.spin_scan_depth)
        self.grp_perf.add_row(self.row_scan_depth)

        self.spin_min_size = NumberBox(0, 10000, 50, " MB", self)
        self.row_min_size = SettingRow(
            "最小解压文件大小",
            "小于该体积的文件将被跳过（适用于拖入文件夹扫描与嵌套伪装探测，设为 0 表示不限制）",
            self.spin_min_size,
        )
        self.grp_perf.add_row(self.row_min_size)
        col.addWidget(self.grp_perf)

        # ---- 分组：清理与安全 ----
        self.grp_behavior = SettingsGroup("清理与安全", "解压启动确认、完成后源文件清理策略与推广垃圾文件过滤。", self.column)

        self.cb_auto_confirm = ToggleSwitch("", self)
        self.row_auto_confirm = SettingRow(
            "拖入后自动开始解压",
            "关闭后，手动拖入或选择的文件将先进入「待开始」状态，点击主页「确认开始」后再统一解压（监听文件夹不受影响）",
            self.cb_auto_confirm,
        )
        self.grp_behavior.add_row(self.row_auto_confirm)

        self.combo_delete_source_mode = combo_with_items(DELETE_SOURCE_MODE_ITEMS, self)
        self.combo_delete_source_mode.setMinimumWidth(220)
        self.row_delete_source = SettingRow(
            "解压成功后处理源文件",
            "控制解压成功后对源压缩包与分卷的清理方式",
            self.combo_delete_source_mode,
        )
        self.grp_behavior.add_row(self.row_delete_source)

        # 向后兼容隐藏开关：与 combo_delete_source_mode 双向同步，确保旧代码与单测无缝兼容
        self.cb_delete_source = ToggleSwitch("", self)
        self.cb_delete_source.hide()

        self.cb_ad_filter = ToggleSwitch("", self)
        self.row_ad_filter = SettingRow(
            "推广垃圾文件过滤",
            "交付前自动清理网址快捷方式、扫码关注等常见推广文件",
            self.cb_ad_filter,
        )
        self.grp_behavior.add_row(self.row_ad_filter)

        self.edit_ad_patterns = QLineEdit(self)
        self.edit_ad_patterns.setPlaceholderText("*.url, *扫码关注*, *资源发布页*")
        self.edit_ad_patterns.setMinimumWidth(240)
        self.edit_ad_patterns.setMaximumWidth(360)
        self.row_ad_patterns = SettingRow(
            "推广文件匹配规则",
            "逗号分隔通配符规则，回车或失去焦点自动清洗保存",
            self.edit_ad_patterns,
        )
        self.grp_behavior.add_row(self.row_ad_patterns)
        col.addWidget(self.grp_behavior)

        # ---- 分组：系统集成与自动化 ----
        self.grp_system = SettingsGroup(
            "系统集成与自动化",
            "配置监听目录自动解压，新增压缩包写入稳定后自动加入解压队列。",
            self.column,
        )

        self.cb_watch_folder = ToggleSwitch("", self)
        self.row_watch_folder = SettingRow(
            "监听文件夹自动解压",
            "自动监控指定目录新增压缩包，写入稳定后静默加入解压队列",
            self.cb_watch_folder,
        )
        self.grp_system.add_row(self.row_watch_folder)

        self.picker_watch_folder = PathPicker(
            "选择监听文件夹", PathPicker.DIR, "选择需要自动监听的目录"
        )
        self.row_watch_folder_path = SettingRow(
            "监听目录路径",
            "仅在开启“监听文件夹自动解压”后生效",
            self.picker_watch_folder,
        )
        self.grp_system.add_row(self.row_watch_folder_path)
        col.addWidget(self.grp_system)

        # ---- 分组：外观 ----
        self.grp_appearance = SettingsGroup(
            "外观", "内置经典与莫奈艺术主题，支持桌面壁纸实时拾色。", self.column
        )

        theme_ctrl = QWidget(self)
        theme_ctrl_lay = QHBoxLayout(theme_ctrl)
        theme_ctrl_lay.setContentsMargins(0, 0, 0, 0)
        theme_ctrl_lay.setSpacing(8)

        self.btn_refresh_wallpaper = SpacedPushButton("重新拾色", theme_ctrl)
        self.btn_refresh_wallpaper.setObjectName("Secondary")
        self.btn_refresh_wallpaper.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh_wallpaper.setFixedHeight(30)
        self.btn_refresh_wallpaper.setIconSize(QSize(14, 14))
        self.btn_refresh_wallpaper.setToolTip("重新从当前桌面壁纸提取莫奈配色")
        self.btn_refresh_wallpaper.setVisible(False)
        theme_ctrl_lay.addWidget(self.btn_refresh_wallpaper)

        self.combo_theme = combo_with_items(THEME_ITEMS, theme_ctrl)
        self.combo_theme.setMinimumWidth(180)
        self.combo_theme.setVisible(False)  # 保留属性与双向同步链路，仅隐藏避免与下方色卡重复
        theme_ctrl_lay.addWidget(self.combo_theme)

        self.row_theme = SettingRow("界面主题", "切换后立即生效并自动持久化保存", theme_ctrl)
        self.grp_appearance.add_row(self.row_theme)

        self.theme_swatch_panel = QWidget(self)
        swatch_grid = QGridLayout(self.theme_swatch_panel)
        swatch_grid.setContentsMargins(16, 14, 16, 14)
        swatch_grid.setHorizontalSpacing(10)
        swatch_grid.setVerticalSpacing(10)

        self.theme_cards: dict[str, _ThemeSwatchCard] = {}
        self._theme_card_group = QButtonGroup(self)
        self._theme_card_group.setExclusive(True)
        for idx, (theme_id, display_name, subtitle, palette) in enumerate(_get_theme_registry()):
            card = _ThemeSwatchCard(theme_id, display_name, subtitle, palette, self.theme_swatch_panel)
            self.theme_cards[theme_id] = card
            self._theme_card_group.addButton(card, idx)
            swatch_grid.addWidget(card, idx // 3, idx % 3)
            card.clicked.connect(lambda _checked=False, tid=theme_id: self._on_theme_card_clicked(tid))

        self.grp_appearance.add_row(self.theme_swatch_panel)

        # ---- 自定义壁纸专属配置面板（仅 monet_custom_wallpaper 主题可见） ----
        self.custom_wallpaper_panel = QWidget(self)
        wp_panel_lay = QVBoxLayout(self.custom_wallpaper_panel)
        wp_panel_lay.setContentsMargins(0, 0, 0, 0)
        wp_panel_lay.setSpacing(0)

        wp_top_div = QFrame(self.custom_wallpaper_panel)
        wp_top_div.setObjectName("RowDivider")
        wp_top_div.setFixedHeight(1)
        wp_panel_lay.addWidget(wp_top_div)

        wp_file_ctrl = QWidget(self.custom_wallpaper_panel)
        wp_file_ctrl_lay = QHBoxLayout(wp_file_ctrl)
        wp_file_ctrl_lay.setContentsMargins(0, 0, 0, 0)
        wp_file_ctrl_lay.setSpacing(8)

        self.lbl_wallpaper_name = QLabel("未选择图片（使用默认浅色拾色）", wp_file_ctrl)
        self.lbl_wallpaper_name.setObjectName("RowDesc")
        self.lbl_wallpaper_name.setMaximumWidth(220)
        wp_file_ctrl_lay.addWidget(self.lbl_wallpaper_name, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_select_wallpaper = SpacedPushButton("选择壁纸图片...", wp_file_ctrl)
        self.btn_select_wallpaper.setObjectName("Secondary")
        self.btn_select_wallpaper.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_select_wallpaper.setFixedHeight(30)
        wp_file_ctrl_lay.addWidget(self.btn_select_wallpaper, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_clear_wallpaper = SpacedPushButton("清除", wp_file_ctrl)
        self.btn_clear_wallpaper.setObjectName("Subtle")
        self.btn_clear_wallpaper.setCursor(Qt.CursorShape.ArrowCursor)
        self.btn_clear_wallpaper.setFixedHeight(30)
        self.btn_clear_wallpaper.setEnabled(False)
        wp_file_ctrl_lay.addWidget(self.btn_clear_wallpaper, 0, Qt.AlignmentFlag.AlignVCenter)

        self.row_custom_wallpaper = SettingRow(
            "自定义壁纸图片",
            "自动缩放至 2560px 内并缓存到程序配置目录，仅保留浅色雾面莫奈拾色",
            wp_file_ctrl,
        )
        wp_panel_lay.addWidget(self.row_custom_wallpaper)

        wp_mid_div = QFrame(self.custom_wallpaper_panel)
        wp_mid_div.setObjectName("RowDivider")
        wp_mid_div.setFixedHeight(1)
        wp_panel_lay.addWidget(wp_mid_div)

        wp_mask_ctrl = QWidget(self.custom_wallpaper_panel)
        wp_mask_ctrl_lay = QHBoxLayout(wp_mask_ctrl)
        wp_mask_ctrl_lay.setContentsMargins(0, 0, 0, 0)
        wp_mask_ctrl_lay.setSpacing(10)

        self.slider_wallpaper_mask = QSlider(Qt.Orientation.Horizontal, wp_mask_ctrl)
        self.slider_wallpaper_mask.setRange(30, 92)
        self.slider_wallpaper_mask.setValue(72)
        self.slider_wallpaper_mask.setMinimumWidth(180)
        self.slider_wallpaper_mask.setCursor(Qt.CursorShape.PointingHandCursor)
        wp_mask_ctrl_lay.addWidget(self.slider_wallpaper_mask, 1, Qt.AlignmentFlag.AlignVCenter)

        self.lbl_wallpaper_mask_val = QLabel("72%", wp_mask_ctrl)
        self.lbl_wallpaper_mask_val.setObjectName("StatusText")
        self.lbl_wallpaper_mask_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_wallpaper_mask_val.setMinimumWidth(38)
        wp_mask_ctrl_lay.addWidget(self.lbl_wallpaper_mask_val, 0, Qt.AlignmentFlag.AlignVCenter)

        self.row_wallpaper_mask = SettingRow(
            "背景遮罩浓度",
            "调节浅色雾面遮罩不透明度（30%–92%），确保任务列表文字清晰可读",
            wp_mask_ctrl,
        )
        wp_panel_lay.addWidget(self.row_wallpaper_mask)

        self.custom_wallpaper_panel.setVisible(False)
        self.grp_appearance._card_lay.addWidget(self.custom_wallpaper_panel)
        col.addWidget(self.grp_appearance)

        # ---- 分组：高级选项 ----
        self.grp_advanced = SettingsGroup("高级选项", "嵌套解压保护与维护类操作。", self.column)

        self.cb_nested_limit_confirm = ToggleSwitch("", self)
        self.row_nested_limit_confirm = SettingRow(
            "开启反复解压次数限制",
            "连续多层嵌套解压达到阈值时暂停并弹窗询问是否继续",
            self.cb_nested_limit_confirm,
        )
        self.grp_advanced.add_row(self.row_nested_limit_confirm)

        self.spin_nested_confirm_limit = NumberBox(3, 50, 10, " 次", self)
        self.row_nested_confirm_limit = SettingRow(
            "单轮最大连续解压次数",
            "达到该次数后触发确认弹窗，选择继续将重置本轮计数（3–50）",
            self.spin_nested_confirm_limit,
        )
        self.grp_advanced.add_row(self.row_nested_confirm_limit)

        self.btn_clean_cache = SpacedPushButton("清空缓存…", self)
        self.btn_clean_cache.setObjectName("DangerSubtle")
        self.btn_clean_cache.setCursor(Qt.CursorShape.PointingHandCursor)
        self.row_clean_cache = SettingRow(
            "清理临时文件",
            "删除所有沙箱临时目录，释放磁盘空间",
            self.btn_clean_cache,
        )
        self.grp_advanced.add_row(self.row_clean_cache)

        self.btn_reset_defaults = SpacedPushButton("恢复默认", self)
        self.btn_reset_defaults.setObjectName("Subtle")
        self.btn_reset_defaults.setCursor(Qt.CursorShape.PointingHandCursor)
        self.row_reset = SettingRow(
            "恢复默认设置",
            "所有选项回到初始值，此操作不可撤销",
            self.btn_reset_defaults,
        )
        self.grp_advanced.add_row(self.row_reset)
        col.addWidget(self.grp_advanced)

        # ---- 分组：关于与更新 ----
        self.grp_about = SettingsGroup("关于与更新", "查看应用版本并配置在线更新策略。", self.column)

        self.btn_check_update = SpacedPushButton("检查更新", self)
        self.btn_check_update.setObjectName("Secondary")
        self.btn_check_update.setMinimumWidth(96)
        self.btn_check_update.setCursor(Qt.CursorShape.PointingHandCursor)
        self.row_version = SettingRow(
            "当前版本",
            f"{APP_NAME} ({DISPLAY_NAME}) v{__version__}",
            self.btn_check_update,
        )
        self.grp_about.add_row(self.row_version)

        self.cb_auto_check_update = ToggleSwitch("", self)
        self.row_auto_check_update = SettingRow(
            "启动时自动检查更新",
            "启动后静默检测新版本（每 12 小时最多检查一次）",
            self.cb_auto_check_update,
        )
        self.grp_about.add_row(self.row_auto_check_update)

        self.edit_update_mirror = QLineEdit(self)
        self.edit_update_mirror.setPlaceholderText("留空直连/跟随系统代理，如 https://ghfast.top/")
        self.edit_update_mirror.setMinimumWidth(240)
        self.edit_update_mirror.setMaximumWidth(360)
        self.row_update_mirror = SettingRow(
            "GitHub 下载加速前缀（可选）",
            "无法直连 GitHub 时可填写镜像前缀，回车或失去焦点自动保存",
            self.edit_update_mirror,
        )
        self.grp_about.add_row(self.row_update_mirror)
        col.addWidget(self.grp_about)

        col.addStretch(1)

        self.scroll.setWidget(holder)

        self.group_menu = QMenu(self)
        for group in holder.findChildren(SettingsGroup, options=Qt.FindChildOption.FindDirectChildrenOnly):
            action = self.group_menu.addAction(group.title_label.text())
            action.triggered.connect(lambda _checked=False, target=group: self._jump_to_group(target))
        self._build_jump_panel()

        # ---- 信号 ----
        self.combo_engine.currentIndexChanged.connect(self._on_engine_changed)
        self.combo_output.currentIndexChanged.connect(self._on_output_mode_changed)
        self.picker_bandizip.path_changed.connect(self._on_bandizip_path_changed)
        self.picker_winrar.path_changed.connect(self._on_winrar_path_changed)
        self.picker_sevenzip.path_changed.connect(self._on_sevenzip_path_changed)
        self.picker_custom.path_changed.connect(self._on_custom_path_changed)
        self.spin_workers.valueChanged.connect(self._on_workers_changed)
        self.spin_scan_depth.valueChanged.connect(self._on_scan_depth_changed)
        self.spin_min_size.valueChanged.connect(self._on_min_size_changed)
        self.cb_auto_confirm.toggled.connect(self._on_auto_confirm_toggled)
        self.combo_delete_source_mode.currentIndexChanged.connect(self._on_delete_source_mode_changed)
        self.cb_delete_source.toggled.connect(self._on_delete_source_toggled)
        self.cb_ad_filter.toggled.connect(self._on_ad_filter_toggled)
        self.edit_ad_patterns.editingFinished.connect(self._on_ad_patterns_finished)
        self.cb_watch_folder.toggled.connect(self._on_watch_folder_toggled)
        self.picker_watch_folder.path_changed.connect(self._on_watch_folder_path_changed)
        self.combo_theme.currentIndexChanged.connect(self._on_theme_combo_changed)
        self.btn_refresh_wallpaper.clicked.connect(self._on_refresh_wallpaper_clicked)
        self.btn_select_wallpaper.clicked.connect(self._on_select_wallpaper_clicked)
        self.btn_clear_wallpaper.clicked.connect(self._on_clear_wallpaper_clicked)
        self.slider_wallpaper_mask.valueChanged.connect(self._on_wallpaper_mask_changed)
        self.cb_nested_limit_confirm.toggled.connect(self._on_nested_limit_confirm_toggled)
        self.spin_nested_confirm_limit.valueChanged.connect(self._on_nested_confirm_limit_changed)
        self.btn_clean_cache.clicked.connect(self._on_clean_cache_clicked)
        self.btn_reset_defaults.clicked.connect(self._on_reset_defaults_clicked)
        self.btn_check_update.clicked.connect(self._on_check_update_clicked)
        self.cb_auto_check_update.toggled.connect(self._on_auto_check_update_toggled)
        self.edit_update_mirror.editingFinished.connect(self._on_update_mirror_finished)

        self._refresh_icons()

    def _refresh_icons(self):
        theme = get_current_theme()
        self.btn_jump_again.setIcon(glyph_icon(ICON_CHEVRON_DOWN, theme.accent, 13))
        self.btn_back_top.setIcon(glyph_icon(ICON_CHEVRON_UP, theme.text2, 13))
        self._position_jump_panel()
        self.btn_clean_cache.setIcon(glyph_icon(ICON_DELETE, theme.danger, 16))
        self.btn_reset_defaults.setIcon(glyph_icon(ICON_REFRESH, theme.text2, 16))
        self.btn_check_update.setIcon(glyph_icon(ICON_REFRESH, theme.text2, 16))
        if hasattr(self, "btn_refresh_wallpaper"):
            self.btn_refresh_wallpaper.setIcon(glyph_icon(ICON_REFRESH, theme.text2, 14))

    def _on_theme_changed(self, mode: str):
        theme = get_current_theme()
        self._refresh_icons()
        for lbl in self.findChildren(SmoothLabel):
            lbl.set_text_color(theme.text)
        for picker in self.findChildren(PathPicker):
            picker._refresh_icon()
        norm = _normalize_theme_id(mode)
        self._sync_theme_controls(norm)
        for card in self.theme_cards.values():
            card.update()
        repolish(self)
        self.update()

    # 兼容别名（旧代码/测试使用 edit_* 名称）
    @property
    def edit_bandizip_path(self):
        return self.picker_bandizip.line_edit

    @property
    def edit_winrar_path(self):
        return self.picker_winrar.line_edit

    @property
    def edit_sevenzip_path(self):
        return self.picker_sevenzip.line_edit

    @property
    def edit_custom_path(self):
        return self.picker_custom.line_edit

    @property
    def edit_watch_folder_path(self):
        return self.picker_watch_folder.line_edit

    # ------------------------------------------------------------- 状态机
    def _set_status(self, text: str, state: str):
        self.status_label.setText(text)
        self.status_label.setProperty("state", state)
        repolish(self.status_label)

    def _set_status_saved(self):
        self._set_status(SAVED_TEXT, "saved")

    def _set_status_saving(self):
        self._set_status(SAVING_TEXT, "saving")

    def _set_status_invalid(self):
        self._set_status(INVALID_TEXT, "invalid")

    def _set_status_reset(self):
        self._set_status(RESET_TEXT, "saving")
        self._reset_status_timer.start()

    # ------------------------------------------------------------- 读写
    def _flush_pending_save(self):
        """立即将防抖队列中的内存配置更改落盘。"""
        if self._save_timer.isActive():
            self._save_timer.stop()
        if self._save_dirty:
            self._save_dirty = False
            self._config.save()
            self._set_status_saved()

    def _commit_debounced_save(self, key: str, value, emit_signal: bool = True):
        """同步更新内存配置，仅对磁盘写盘做 200ms 防抖合并（供 NumberBox 高频触发使用）。"""
        self._set_status_saving()
        self._config.set(key, value)
        self._save_dirty = True
        self._save_timer.start()
        if emit_signal:
            self.settingsChanged.emit(key)

    def _commit(self, key: str, value):
        """只写一个键并立即落盘，然后广播变更。"""
        self._set_status_saving()
        if self._save_timer.isActive():
            self._save_timer.stop()
        self._save_dirty = False
        self._config.set(key, value)
        self._config.save()
        self._set_status_saved()
        self.settingsChanged.emit(key)

    def sync_delete_source_from_config(self):
        """静默同步源文件删除模式下拉框与兼容开关（不触发写盘）。"""
        del_mode = self._config.get("delete_source_mode")
        if del_mode not in ("keep", "recycle_bin", "permanent"):
            del_mode = "recycle_bin" if bool(self._config.get("delete_source_after_extract", False)) else "keep"

        self.combo_delete_source_mode.blockSignals(True)
        idx = self.combo_delete_source_mode.findData(del_mode)
        self.combo_delete_source_mode.setCurrentIndex(idx if idx >= 0 else 0)
        self.combo_delete_source_mode.blockSignals(False)

        self.cb_delete_source.blockSignals(True)
        self.cb_delete_source.setChecked(del_mode != "keep")
        self.cb_delete_source.blockSignals(False)

    def reload_from_config(self):
        """从配置回填所有控件（不触发写盘，绝不写注册表）。"""
        self._is_loading = True
        try:
            cfg = self._config.get_all()

            idx = self.combo_engine.findData(cfg.get("default_engine", "bandizip"))
            self.combo_engine.setCurrentIndex(idx if idx >= 0 else 0)

            mode = cfg.get("output_mode", "source_directory")
            out_idx = self.combo_output.findData(mode)
            self.combo_output.setCurrentIndex(out_idx if out_idx >= 0 else 0)

            bz_cfg = str(cfg.get("bandizip_path", "") or "").strip()
            if bz_cfg and os.path.basename(bz_cfg).lower() == "bandizip.exe":
                resolved_bz = resolve_bandizip_cli(bz_cfg)
                if resolved_bz:
                    bz_cfg = resolved_bz
            self.picker_bandizip.set_path(bz_cfg)
            self.picker_winrar.set_path(cfg.get("winrar_path", ""))
            self.picker_sevenzip.set_path(cfg.get("sevenzip_path", ""))
            self.picker_custom.set_path(cfg.get("custom_output_path", ""))
            self.row_bandizip.set_error("")
            self.row_winrar.set_error("")
            self.row_sevenzip.set_error("")
            self.row_custom.set_error("")

            self.spin_workers.setValue(int(cfg.get("max_workers", 2) or 2))
            self.spin_scan_depth.setValue(int(cfg.get("max_scan_depth", 4) or 4))
            min_size_mb = cfg.get("min_file_size_mb", 50)
            self.spin_min_size.setValue(int(50 if min_size_mb is None else min_size_mb))

            self.sync_delete_source_from_config()

            auto_confirm_val = cfg.get("auto_confirm_extract", True)
            self.cb_auto_confirm.setChecked(True if auto_confirm_val is None else bool(auto_confirm_val))

            self.cb_ad_filter.setChecked(bool(cfg.get("enable_ad_filter", True)))
            raw_patterns = cfg.get("ad_filter_patterns", [])
            if isinstance(raw_patterns, list):
                patterns_str = ", ".join(str(p).strip() for p in raw_patterns if str(p).strip())
            else:
                patterns_str = str(raw_patterns or "")
            self.edit_ad_patterns.setText(patterns_str)
            self.edit_ad_patterns.setToolTip(patterns_str)

            self.cb_watch_folder.setChecked(bool(cfg.get("enable_watch_folder", False)))
            self.picker_watch_folder.set_path(cfg.get("watch_folder_path", ""))
            self.row_watch_folder_path.set_error("")

            theme_mode = _normalize_theme_id(cfg.get("theme", "light"))
            self._sync_theme_controls(theme_mode)
            self._sync_custom_wallpaper_ui(cfg)

            self.cb_nested_limit_confirm.setChecked(bool(cfg.get("enable_nested_limit_confirm", True)))
            nested_limit = cfg.get("nested_confirm_limit", 10)
            self.spin_nested_confirm_limit.setValue(int(10 if nested_limit is None else nested_limit))

            self.cb_auto_check_update.setChecked(bool(cfg.get("auto_check_update", True)))
            mirror_prefix = str(cfg.get("update_mirror_prefix", "") or "").strip()
            self.edit_update_mirror.setText(mirror_prefix)
            self.edit_update_mirror.setToolTip(mirror_prefix)
            self.row_update_mirror.set_error("")

            self._sync_custom_state()
            self._sync_ad_filter_state()
            self._sync_watch_folder_state()
            self._sync_nested_limit_state()
            self._set_status_saved()
        finally:
            self._is_loading = False

    def _sync_custom_state(self):
        is_custom = self.combo_output.currentData() == "custom"
        self.row_custom.set_muted(not is_custom)
        if is_custom:
            self.row_custom.desc_label.setText("解压产物将保存到该目录")
        else:
            self.row_custom.desc_label.setText("仅在输出位置选择“自定义目录”时生效")

    def _sync_ad_filter_state(self):
        enabled = self.cb_ad_filter.isChecked()
        self.row_ad_patterns.set_muted(not enabled)

    def _sync_watch_folder_state(self):
        enabled = self.cb_watch_folder.isChecked()
        self.row_watch_folder_path.set_muted(not enabled)
        if enabled:
            self.row_watch_folder_path.desc_label.setText("新增到该目录的压缩包将在稳定后自动解压")
        else:
            self.row_watch_folder_path.desc_label.setText("仅在开启“监听文件夹自动解压”后生效")

    def _sync_nested_limit_state(self):
        enabled = self.cb_nested_limit_confirm.isChecked()
        self.row_nested_confirm_limit.set_muted(not enabled)

    # ------------------------------------------------------------- 控件事件
    def _on_engine_changed(self, _index: int):
        if self._is_loading:
            return
        value = self.combo_engine.currentData()
        if not value:
            return
        self._commit("default_engine", value)

    def _on_output_mode_changed(self, _index: int):
        if self._is_loading:
            return
        mode = self.combo_output.currentData() or "source_directory"
        self._sync_custom_state()
        if mode == "custom":
            path = self.picker_custom.path()
            if not path or not os.path.isdir(path):
                # 切到自定义但目录尚不可用：只切换模式，不写坏路径
                self._commit("output_mode", mode)
                if self.row_custom.control is not None:
                    self.row_custom.control.setEnabled(True)
                self.picker_custom.btn_browse.setFocus()
                return
        self._commit("output_mode", mode)

    def _on_bandizip_path_changed(self, path: str):
        if self._is_loading:
            return
        if path:
            if not os.path.exists(path):
                self.row_bandizip.set_error("路径无效：找不到该文件")
                self._set_status_invalid()
                return
            is_gui_or_dir = (
                os.path.basename(path).lower() == "bandizip.exe" or os.path.isdir(path)
            )
            resolved = resolve_bandizip_cli(path)
            if resolved is None:
                if is_gui_or_dir:
                    self.row_bandizip.set_error(
                        "不能使用图形界面程序 Bandizip.exe，请选择命令行程序 bz.exe"
                    )
                else:
                    self.row_bandizip.set_error(
                        "请选择 Bandizip 命令行程序 bz.exe（或 bc.exe）"
                    )
                self._set_status_invalid()
                return
            if is_gui_or_dir or resolved != path:
                self.picker_bandizip.set_path(resolved)
                self.row_bandizip.set_error("")
                self._commit("bandizip_path", resolved)
                if is_gui_or_dir:
                    self._set_status("已自动切换为命令行程序 bz.exe", "saved")
                    self._reset_status_timer.start()
                return
        self.row_bandizip.set_error("")
        self._commit("bandizip_path", path)

    def _on_winrar_path_changed(self, path: str):
        if self._is_loading:
            return
        if path and not os.path.isfile(path):
            self.row_winrar.set_error("路径无效：找不到该文件")
            self._set_status_invalid()
            return
        self.row_winrar.set_error("")
        self._commit("winrar_path", path)

    def _on_sevenzip_path_changed(self, path: str):
        if self._is_loading:
            return
        if path and not os.path.isfile(path):
            self.row_sevenzip.set_error("路径无效：找不到该文件")
            self._set_status_invalid()
            return
        self.row_sevenzip.set_error("")
        self._commit("sevenzip_path", path)

    def _on_custom_path_changed(self, path: str):
        if self._is_loading:
            return
        if path and not os.path.isdir(path):
            self.row_custom.set_error("目录不存在")
            self._set_status_invalid()
            return
        self.row_custom.set_error("")
        self._commit("custom_output_path", path)

    def _on_workers_changed(self, value: int):
        if self._is_loading:
            return
        self._commit_debounced_save("max_workers", int(value), emit_signal=False)
        self._reload_timer.start()

    def _on_scan_depth_changed(self, value: int):
        if self._is_loading:
            return
        self._commit_debounced_save("max_scan_depth", int(value))

    def _on_min_size_changed(self, value: int):
        if self._is_loading:
            return
        self._commit_debounced_save("min_file_size_mb", int(value))

    def _on_auto_confirm_toggled(self, checked: bool):
        if self._is_loading:
            return
        self._commit("auto_confirm_extract", bool(checked))

    def _on_delete_source_mode_changed(self, _index: int):
        if self._is_loading:
            return
        mode = self.combo_delete_source_mode.currentData() or "keep"
        self.cb_delete_source.blockSignals(True)
        self.cb_delete_source.setChecked(mode != "keep")
        self.cb_delete_source.blockSignals(False)
        self._commit("delete_source_mode", mode)

    def _on_delete_source_toggled(self, checked: bool):
        if self._is_loading:
            return
        current_mode = self.combo_delete_source_mode.currentData() or "keep"
        if checked:
            target_mode = current_mode if current_mode == "permanent" else "recycle_bin"
        else:
            target_mode = "keep"
        self.combo_delete_source_mode.blockSignals(True)
        idx = self.combo_delete_source_mode.findData(target_mode)
        self.combo_delete_source_mode.setCurrentIndex(idx if idx >= 0 else 0)
        self.combo_delete_source_mode.blockSignals(False)
        self._commit("delete_source_mode", target_mode)

    def _on_ad_filter_toggled(self, checked: bool):
        if self._is_loading:
            return
        self._sync_ad_filter_state()
        self._commit("enable_ad_filter", bool(checked))

    def _on_ad_patterns_finished(self):
        if self._is_loading:
            return
        patterns = parse_ad_filter_patterns(self.edit_ad_patterns.text())
        formatted = ", ".join(patterns)
        self.edit_ad_patterns.setText(formatted)
        self.edit_ad_patterns.setToolTip(formatted)
        self._commit("ad_filter_patterns", patterns)

    def _on_watch_folder_toggled(self, checked: bool):
        if self._is_loading:
            return
        self._sync_watch_folder_state()
        self._commit("enable_watch_folder", bool(checked))
        if checked:
            path = self.picker_watch_folder.path()
            if not path or not os.path.isdir(path):
                self.picker_watch_folder.btn_browse.setFocus()

    def _on_watch_folder_path_changed(self, path: str):
        if self._is_loading:
            return
        if path and not os.path.isdir(path):
            self.row_watch_folder_path.set_error("目录不存在")
            self._set_status_invalid()
            return
        self.row_watch_folder_path.set_error("")
        self._commit("watch_folder_path", path)

    def _sync_custom_wallpaper_ui(self, cfg: dict | None = None) -> None:
        """同步自定义壁纸名称、清除按钮启用态与遮罩浓度滑块。"""
        data = cfg if cfg is not None else self._config.get_all()
        raw_wp = str(data.get("custom_wallpaper_path", "") or "").strip()
        resolved = resolve_custom_wallpaper_path(raw_wp) if raw_wp else None
        if resolved is not None:
            self.lbl_wallpaper_name.setText(resolved.name)
            self.lbl_wallpaper_name.setToolTip(str(resolved))
            self.btn_clear_wallpaper.setEnabled(True)
            self.btn_clear_wallpaper.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.lbl_wallpaper_name.setText("未选择图片（使用默认浅色拾色）")
            self.lbl_wallpaper_name.setToolTip("")
            self.btn_clear_wallpaper.setEnabled(False)
            self.btn_clear_wallpaper.setCursor(Qt.CursorShape.ArrowCursor)

        raw_mask = data.get("custom_wallpaper_mask_opacity", 72)
        try:
            mask_val = max(30, min(92, int(72 if raw_mask is None else raw_mask)))
        except (TypeError, ValueError):
            mask_val = 72
        self.slider_wallpaper_mask.blockSignals(True)
        self.slider_wallpaper_mask.setValue(mask_val)
        self.slider_wallpaper_mask.blockSignals(False)
        self.lbl_wallpaper_mask_val.setText(f"{mask_val}%")

    def _sync_theme_controls(self, theme_id: str) -> None:
        """静默同步主题下拉框、主题色卡选中态与壁纸控件可见性。"""
        norm = _normalize_theme_id(theme_id)
        self.combo_theme.blockSignals(True)
        idx = self.combo_theme.findData(norm)
        self.combo_theme.setCurrentIndex(idx if idx >= 0 else 0)
        self.combo_theme.blockSignals(False)

        self._theme_card_group.blockSignals(True)
        for tid, card in self.theme_cards.items():
            card.blockSignals(True)
            card.setChecked(tid == norm)
            card.blockSignals(False)
            card.update()
        self._theme_card_group.blockSignals(False)

        if hasattr(self, "btn_refresh_wallpaper"):
            self.btn_refresh_wallpaper.setVisible(norm == "monet_wallpaper")
        if hasattr(self, "custom_wallpaper_panel"):
            self.custom_wallpaper_panel.setVisible(norm == "monet_custom_wallpaper")
            if norm == "monet_custom_wallpaper":
                self._sync_custom_wallpaper_ui()

    def apply_custom_wallpaper_file(self, src_img_path: str | Path) -> bool:
        """校验、缩放并导入自定义壁纸图片至当前配置目录，触发实时拾色与重绘。"""
        src = Path(src_img_path)
        img = QImage(str(src))
        if img.isNull():
            QMessageBox.warning(
                self,
                "图片无效",
                f"无法读取所选壁纸图片，请确认文件格式有效：\n{src}",
            )
            return False

        if img.width() > 2560 or img.height() > 2560:
            img = img.scaled(
                2560,
                2560,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )

        data_dir = Path(cfg_mod.CONFIG_PATH).parent
        data_dir.mkdir(parents=True, exist_ok=True)
        ext = ".jpg" if src.suffix.lower() in (".jpg", ".jpeg") else ".png"
        dst_path = data_dir / f"custom_wallpaper{ext}"

        for old_ext in (".png", ".jpg"):
            old_candidate = data_dir / f"custom_wallpaper{old_ext}"
            if old_candidate != dst_path and old_candidate.exists():
                try:
                    old_candidate.unlink()
                except OSError:
                    pass

        saved_ok = img.save(str(dst_path), quality=92 if ext == ".jpg" else -1)
        if not saved_ok:
            QMessageBox.warning(self, "保存失败", f"无法写入壁纸缓存文件：\n{dst_path}")
            return False

        try:
            app_root = _monet_mod._app_root_dir().resolve()
            resolved_dst = dst_path.resolve()
            stored_path = (
                resolved_dst.relative_to(app_root).as_posix()
                if resolved_dst.is_relative_to(app_root)
                else str(resolved_dst)
            )
        except OSError:
            stored_path = str(dst_path.resolve())

        self._config.set("custom_wallpaper_path", stored_path)
        self._config.save()
        invalidate_wallpaper_cache()
        refresh_fn = getattr(_theme_manager_mod, "refresh_dynamic_theme", None)
        if callable(refresh_fn):
            refresh_fn()
        self._sync_custom_wallpaper_ui()
        for card in self.theme_cards.values():
            card.update()
        self._set_status("已应用自定义壁纸", "saved")
        self._reset_status_timer.start()
        self.settingsChanged.emit("custom_wallpaper_path")
        return True

    def _on_select_wallpaper_clicked(self):
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "选择自定义壁纸图片",
            "",
            "图片文件 (*.png *.jpg *.jpeg *.webp *.bmp);;所有文件 (*.*)",
        )
        if not selected:
            return
        self.apply_custom_wallpaper_file(selected)

    @staticmethod
    def _remove_custom_wallpaper_files() -> None:
        """删除配置目录下的自定义壁纸缓存文件（.png / .jpg）。"""
        data_dir = Path(cfg_mod.CONFIG_PATH).parent
        for ext in (".png", ".jpg"):
            candidate = data_dir / f"custom_wallpaper{ext}"
            if candidate.exists():
                try:
                    candidate.unlink()
                except OSError:
                    pass

    def _on_clear_wallpaper_clicked(self):
        self._remove_custom_wallpaper_files()
        self._config.set("custom_wallpaper_path", "")
        self._config.save()
        invalidate_wallpaper_cache()
        refresh_fn = getattr(_theme_manager_mod, "refresh_dynamic_theme", None)
        if callable(refresh_fn):
            refresh_fn()
        self._sync_custom_wallpaper_ui()
        for card in self.theme_cards.values():
            card.update()
        self._set_status("已清除自定义壁纸", "saved")
        self._reset_status_timer.start()
        self.settingsChanged.emit("custom_wallpaper_path")

    def _on_wallpaper_mask_changed(self, value: int):
        val = max(30, min(92, int(value)))
        self.lbl_wallpaper_mask_val.setText(f"{val}%")
        if self._is_loading:
            return
        self._commit_debounced_save("custom_wallpaper_mask_opacity", val)

    def _apply_theme_selection(self, mode: str) -> None:
        norm = _normalize_theme_id(mode)
        self._sync_theme_controls(norm)
        self._commit("theme", norm)
        set_theme(norm)

    def _on_theme_combo_changed(self, _index: int):
        if self._is_loading:
            return
        mode = self.combo_theme.currentData() or "light"
        self._apply_theme_selection(mode)

    def _on_theme_card_clicked(self, theme_id: str):
        if self._is_loading:
            return
        self._apply_theme_selection(theme_id)

    def _on_refresh_wallpaper_clicked(self):
        mgr_cls = getattr(_theme_manager_mod, "ThemeManager", None)
        refreshed = False
        if mgr_cls is not None and hasattr(mgr_cls, "instance"):
            mgr = mgr_cls.instance()
            if hasattr(mgr, "refresh_dynamic_theme"):
                mgr.refresh_dynamic_theme()
                refreshed = True
        if not refreshed:
            fn = getattr(_theme_manager_mod, "refresh_dynamic_theme", None)
            if callable(fn):
                fn()
                refreshed = True
        if not refreshed:
            set_theme("monet_wallpaper")
        for card in self.theme_cards.values():
            card.update()
        self._set_status("已重新拾取壁纸配色", "saved")
        self._reset_status_timer.start()

    def _on_nested_limit_confirm_toggled(self, checked: bool):
        if self._is_loading:
            return
        self._sync_nested_limit_state()
        self._commit("enable_nested_limit_confirm", bool(checked))

    def _on_nested_confirm_limit_changed(self, value: int):
        if self._is_loading:
            return
        self._commit_debounced_save("nested_confirm_limit", int(value))

    def _on_clean_cache_clicked(self):
        has_active = (
            bool(self._sandbox_mgr.has_active_sandboxes())
            if hasattr(self._sandbox_mgr, "has_active_sandboxes")
            else bool(getattr(self._sandbox_mgr, "_active_sandboxes", None))
        )
        if has_active:
            QMessageBox.warning(
                self,
                "无法清空缓存",
                "当前有正在进行的解压任务，请先等待任务完成或手动中止后再清空缓存。",
            )
            return

        reply = QMessageBox.question(
            self,
            "确认清空",
            "确定要清除所有沙箱临时文件吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        count = self._sandbox_mgr.clean_all()
        QMessageBox.information(self, "完成", f"已清空 {count} 个临时沙箱目录")

    def _on_reset_defaults_clicked(self):
        reply = QMessageBox.question(
            self,
            "恢复默认设置？",
            "所有选项将恢复为初始值，此操作不可撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._save_timer.isActive():
            self._save_timer.stop()
        self._save_dirty = False
        self._remove_custom_wallpaper_files()
        self._config.reset_defaults()
        invalidate_wallpaper_cache()
        self.reload_from_config()
        set_theme(self._config.get("theme", "light"))
        self._set_status_reset()
        self.settingsChanged.emit("reset_defaults")

    def set_update_checking(self, checking: bool) -> None:
        """设置「检查更新」按钮的检查中防连点状态（供 MainWindow 统一控制）。"""
        is_checking = bool(checking)
        self.btn_check_update.setEnabled(not is_checking)
        self.btn_check_update.setText("检查中…" if is_checking else "检查更新")

    def _on_check_update_clicked(self):
        if not self.btn_check_update.isEnabled():
            return
        self.set_update_checking(True)
        self.check_update_requested.emit()

    def _on_auto_check_update_toggled(self, checked: bool):
        if self._is_loading:
            return
        self._commit("auto_check_update", bool(checked))

    def _on_update_mirror_finished(self):
        if self._is_loading:
            return
        raw = self.edit_update_mirror.text().strip()
        if raw and not raw.lower().startswith(("http://", "https://")):
            self.row_update_mirror.set_error("加速前缀须以 http:// 或 https:// 开头")
            self._set_status_invalid()
            return
        self.row_update_mirror.set_error("")
        self.edit_update_mirror.setText(raw)
        self.edit_update_mirror.setToolTip(raw)
        self._commit("update_mirror_prefix", raw)

    # ------------------------------------------------------------- 兼容层
    def flush(self) -> bool:
        """写回全部控件当前值（无论是否 dirty）。校验失败时不写盘，不修改注册表。"""
        ok = True
        bz = self.picker_bandizip.path()
        if bz:
            if not os.path.exists(bz):
                self.row_bandizip.set_error("路径无效：找不到该文件")
                ok = False
            else:
                resolved_bz = resolve_bandizip_cli(bz)
                if resolved_bz is None:
                    if os.path.basename(bz).lower() == "bandizip.exe" or os.path.isdir(bz):
                        self.row_bandizip.set_error(
                            "不能使用图形界面程序 Bandizip.exe，请选择命令行程序 bz.exe"
                        )
                    else:
                        self.row_bandizip.set_error(
                            "请选择 Bandizip 命令行程序 bz.exe（或 bc.exe）"
                        )
                    ok = False
                else:
                    if resolved_bz != bz:
                        self.picker_bandizip.set_path(resolved_bz)
                        bz = resolved_bz
                    self.row_bandizip.set_error("")
        else:
            self.row_bandizip.set_error("")

        wr = self.picker_winrar.path()
        if wr and not os.path.isfile(wr):
            self.row_winrar.set_error("路径无效：找不到该文件")
            ok = False
        else:
            self.row_winrar.set_error("")

        sz = self.picker_sevenzip.path()
        if sz and not os.path.isfile(sz):
            self.row_sevenzip.set_error("路径无效：找不到该文件")
            ok = False
        else:
            self.row_sevenzip.set_error("")

        mode = self.combo_output.currentData() or "source_directory"
        custom = self.picker_custom.path()
        if mode == "custom" and (not custom or not os.path.isdir(custom)):
            self.row_custom.set_error("目录不存在，无法保存")
            ok = False
        else:
            self.row_custom.set_error("")

        watch_path = self.picker_watch_folder.path()
        if watch_path and not os.path.isdir(watch_path):
            self.row_watch_folder_path.set_error("目录不存在")
            ok = False
        else:
            self.row_watch_folder_path.set_error("")

        mirror_prefix = self.edit_update_mirror.text().strip()
        if mirror_prefix and not mirror_prefix.lower().startswith(("http://", "https://")):
            self.row_update_mirror.set_error("加速前缀须以 http:// 或 https:// 开头")
            ok = False
        else:
            self.row_update_mirror.set_error("")

        if not ok:
            self._set_status_invalid()
            return False

        prev_theme = _normalize_theme_id(self._config.get("theme", "light"))
        del_mode = self.combo_delete_source_mode.currentData() or "keep"
        patterns = parse_ad_filter_patterns(self.edit_ad_patterns.text())
        theme_mode = _normalize_theme_id(self.combo_theme.currentData() or "light")

        self._set_status_saving()
        if self._save_timer.isActive():
            self._save_timer.stop()
        self._save_dirty = False
        self._config.set("default_engine", self.combo_engine.currentData() or "bandizip")
        self._config.set("output_mode", mode)
        self._config.set("custom_output_path", custom)
        self._config.set("bandizip_path", bz)
        self._config.set("winrar_path", wr)
        self._config.set("sevenzip_path", sz)
        self._config.set("max_workers", int(self.spin_workers.value()))
        self._config.set("max_scan_depth", int(self.spin_scan_depth.value()))
        self._config.set("min_file_size_mb", int(self.spin_min_size.value()))
        self._config.set("delete_source_mode", del_mode)
        self._config.set("auto_confirm_extract", bool(self.cb_auto_confirm.isChecked()))
        self._config.set("enable_ad_filter", bool(self.cb_ad_filter.isChecked()))
        self._config.set("ad_filter_patterns", patterns)
        self._config.set("enable_watch_folder", bool(self.cb_watch_folder.isChecked()))
        self._config.set("watch_folder_path", watch_path)
        self._config.set("theme", theme_mode)
        self._config.set(
            "custom_wallpaper_mask_opacity",
            max(30, min(92, int(self.slider_wallpaper_mask.value()))),
        )
        self._config.set("enable_nested_limit_confirm", bool(self.cb_nested_limit_confirm.isChecked()))
        self._config.set("nested_confirm_limit", int(self.spin_nested_confirm_limit.value()))
        self._config.set("auto_check_update", bool(self.cb_auto_check_update.isChecked()))
        self._config.set("update_mirror_prefix", mirror_prefix)
        self._config.save()

        if prev_theme != theme_mode:
            set_theme(theme_mode)

        self._set_status_saved()
        self.settingsChanged.emit("flush")
        return True
