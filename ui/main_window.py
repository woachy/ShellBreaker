"""
便捷解压 — 主窗口（V2：40px 自绘标题栏 + 导航壳 + 任务看板）

表现层全部重写；业务逻辑（拖放分流、任务表同步、右键菜单、密码交互、
设置联动、统计）保持原有行为不变。
"""
from __future__ import annotations

import ctypes
import html
import logging
import os
import re
import subprocess
import sys
import threading
import urllib.parse
import uuid
from collections import deque
from ctypes import wintypes
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPaintEvent,
    QPixmap,
    QRadialGradient,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import core.sandbox as core_sandbox
from core.engine import get_engine_display_name, list_available_engines
from core.sandbox import PROTECTED_ENDPOINT_EXTS, SandboxManager, is_secondary_volume
from core.system_integration import WatchFolderService
from core.task_queue import TaskQueue
from core.version import GITHUB_REPO, __version__
from data.config_manager import ConfigManager
from data.history_manager import HistoryManager
from ui.pages.history_page import HistoryPage
from ui.pages.passwords_page import PasswordsPage
from ui.pages.settings_page import SettingsPage
from ui.pages.tasks_page import TaskDetailDialog, TasksPage
from ui.theme.icons import (
    ICON_ADD,
    ICON_CANCEL,
    ICON_CHECK,
    ICON_CLEAN,
    ICON_DELETE,
    ICON_FILE,
    ICON_FOLDER,
    ICON_INFO,
    ICON_REFRESH,
    app_icon,
    glyph_icon,
)
from ui.theme.monet import resolve_custom_wallpaper_path
from ui.theme.theme_manager import (
    ThemeManager,
    ensure_theme,
    get_current_theme,
    get_theme_notifier,
    repolish,
)
from ui.theme.tokens import NAV_COLLAPSE_THRESHOLD, TITLE_BAR_HEIGHT
from ui.widgets.content_dialog import ContentDialog, PasswordInputDialog
from ui.widgets.drop_card import DropCard
from ui.widgets.extraction_progress_bar import ExtractionProgressWidget
from ui.widgets.navigation import NavigationView
from ui.widgets.path_picker import PathPicker
from ui.widgets.smooth_label import SmoothLabel
from ui.widgets.title_bar import TitleBar
from ui.widgets.update_dialog import UpdateDialog, UpdateNoticeDialog

logger = logging.getLogger("ShellBreaker.MainWindow")

_UNSET = object()

# 任务状态 → 展示颜色（语义色由主题令牌提供，这里保留常量以便外部引用）
STATUS_COLORS = {
    "成功": "#0F7B0F",
    "失败": "#C42B1C",
    "正在提取": "#0E7490",
    "验证密码": "#9D5D00",
    "待确认继续": "#9D5D00",
    "排队中": "#5D5D5D",
    "已跳过": "#9D5D00",
    "已中止": "#C42B1C",
}
_DEFAULT_STATUS_COLOR = "#16212B"


def _is_terminal_status(status: str) -> bool:
    """判断任务状态文本是否已进入终态。"""
    s = (status or "").strip()
    return (
        s.startswith("成功")
        or s.startswith("失败")
        or "失败" in s
        or "缺失分卷" in s
        or s.startswith("已中止")
        or "中止" in s
        or s.startswith("已跳过")
        or "跳过" in s
    )


def _call_is_secondary_volume(path: Path) -> bool:
    """兼容调用 is_secondary_volume(path_or_name)（优先传完整 Path 以识别独立数字伪装包）。"""
    try:
        return bool(is_secondary_volume(path))
    except TypeError:
        return bool(is_secondary_volume(path.name))

# 无边框窗口的命中测试（Windows WM_NCHITTEST）
_WM_NCHITTEST = 0x0084
_HTCLIENT = 1
_RESIZE_BORDER = 6

# DWM：深色标题栏 / 窗口圆角偏好 / 边框颜色
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_BORDER_COLOR = 34
_DWMWA_COLOR_NONE = 0xFFFFFFFE
_DWMWCP_ROUND = 2

# 无边框窗口补回原生风格 + 取消非客户区
_WM_NCCALCSIZE = 0x0083
_GWL_STYLE = -16
_WS_CAPTION = 0x00C00000
_WS_SYSMENU = 0x00080000
_WS_THICKFRAME = 0x00040000
_WS_MINIMIZEBOX = 0x00020000
_WS_MAXIMIZEBOX = 0x00010000
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020


class _MARGINS(ctypes.Structure):
    _fields_ = [
        ("cxLeftWidth", ctypes.c_int),
        ("cxRightWidth", ctypes.c_int),
        ("cyTopHeight", ctypes.c_int),
        ("cyBottomHeight", ctypes.c_int),
    ]


def clean_path_from_url(raw_url: str) -> str:
    """路径清洗（铁律一：剔除 file:/// 前缀并 unquote 解码，转为绝对路径）。"""
    if raw_url.startswith("file:///"):
        path = raw_url[8:]
    elif raw_url.startswith("file://"):
        path = raw_url[7:]
    else:
        path = raw_url
    path = urllib.parse.unquote(path)
    return os.path.abspath(path)


class DropZone(DropCard):
    """向后兼容的 DropZone 包装类。"""

    clean_path_from_url = staticmethod(clean_path_from_url)


class NestedLimitConfirmDialog(ContentDialog):
    """V2 Fluent 三态嵌套解压确认弹窗：继续解压 / 停止并保留当前产物 / 彻底取消任务。"""

    def __init__(self, filename: str, total_extract_count: int, parent: QWidget | None = None):
        safe_name = html.escape(str(filename or "未知文件"))
        count = int(total_extract_count)
        message = (
            f"文件 <b>{safe_name}</b> 已累计完成 <b>{count}</b> 次有效解压，"
            f"且下一层仍存在待解压压缩包。<br>"
            f"选择「继续解压」将重置本轮计数并继续向下拆解；"
            f"选择「停止并保留当前产物」将交付目前已解出的内容。"
        )
        super().__init__(
            title="检测到连续多层嵌套解压",
            message="",
            width=520,
            parent=parent,
            confirm_text="继续解压",
            cancel_text="停止并保留当前产物",
        )
        # Esc 或关闭窗口安全默认保留当前已解产物，避免误丢数据
        self._choice: str = "stop_keep"

        self.message_label.setTextFormat(Qt.TextFormat.RichText)
        self.message_label.setText(message)
        self.message_label.setVisible(True)

        # 醒目摘要提示条
        info_bar = QFrame(self.card)
        info_bar.setObjectName("InfoBar")
        info_bar.setProperty("severity", "warning")
        info_lay = QHBoxLayout(info_bar)
        info_lay.setContentsMargins(12, 8, 12, 8)
        info_lay.setSpacing(8)
        summary_lbl = QLabel(
            f"当前任务：{filename or '未知文件'}（已完成 {count} 次解压）",
            info_bar,
        )
        summary_lbl.setWordWrap(True)
        info_lay.addWidget(summary_lbl, 1)
        self.body_layout.addWidget(info_bar)

        # 三态按钮：左侧危险动作「彻底取消任务」，右侧「停止并保留当前产物」与主按钮「继续解压」
        self.btn_continue = self.btn_confirm
        self.btn_stop_keep = self.btn_cancel

        self.btn_cancel_task = QPushButton("彻底取消任务", self.card)
        self.btn_cancel_task.setObjectName("DangerSubtle")
        self.btn_cancel_task.setCursor(Qt.CursorShape.PointingHandCursor)

        card_layout = self.card.layout()
        if card_layout is not None and card_layout.count() > 0:
            btn_row_item = card_layout.itemAt(card_layout.count() - 1)
            btn_row = btn_row_item.layout() if btn_row_item is not None else None
            if btn_row is not None:
                btn_row.insertWidget(0, self.btn_cancel_task)

        self.btn_continue.clicked.disconnect()
        self.btn_stop_keep.clicked.disconnect()
        self.btn_continue.clicked.connect(self._on_continue)
        self.btn_stop_keep.clicked.connect(self._on_stop_keep)
        self.btn_cancel_task.clicked.connect(self._on_cancel_task)

    @property
    def choice(self) -> str:
        return self._choice

    def get_choice(self) -> str:
        return self._choice

    def _on_continue(self):
        self._choice = "continue"
        self.accept()

    def _on_stop_keep(self):
        self._choice = "stop_keep"
        self.reject()

    def _on_cancel_task(self):
        self._choice = "cancel"
        self.reject()


class Shell(QFrame):
    """窗口外壳：离屏 QPixmap 缓存三段底色渐变 / 自定义壁纸 Cover + 莫奈双光晕漫射画布。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._bg_cache: QPixmap | None = None
        self._bg_cache_key: tuple | None = None
        self._wp_src_cache_key: tuple[str, int] | None = None
        self._wp_src_image: QImage | None = None

    def invalidate_background(self) -> None:
        self._bg_cache = None
        self._bg_cache_key = None
        self._wp_src_cache_key = None
        self._wp_src_image = None
        self.update()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        self._bg_cache = None
        self._bg_cache_key = None
        super().resizeEvent(event)

    def _load_custom_wallpaper_image(self, wp_path: Path, mtime_ns: int) -> QImage | None:
        key = (str(wp_path), mtime_ns)
        if (
            self._wp_src_cache_key == key
            and self._wp_src_image is not None
            and not self._wp_src_image.isNull()
        ):
            return self._wp_src_image
        img = QImage(str(wp_path))
        if img.isNull():
            return None
        self._wp_src_cache_key = key
        self._wp_src_image = img
        return img

    @staticmethod
    def _draw_monet_blooms(
        p: QPainter,
        w: int,
        h: int,
        full_rect: QRectF,
        bloom_primary: str,
        bloom_secondary: str,
        alpha_scale: float = 1.0,
    ) -> None:
        c1 = QColor(bloom_primary)
        if c1.isValid() and c1.alpha() > 0:
            c1.setAlpha(max(0, min(255, int(round(c1.alpha() * alpha_scale)))))
            radius1 = max(w, h) * 0.62
            rg1 = QRadialGradient(QPointF(w * 0.16, h * 0.12), radius1)
            c1_mid = QColor(c1)
            c1_mid.setAlpha(int(round(c1.alpha() * 0.45)))
            c1_end = QColor(c1)
            c1_end.setAlpha(0)
            rg1.setColorAt(0.0, c1)
            rg1.setColorAt(0.5, c1_mid)
            rg1.setColorAt(1.0, c1_end)
            p.fillRect(full_rect, rg1)

        c2 = QColor(bloom_secondary)
        if c2.isValid() and c2.alpha() > 0:
            c2.setAlpha(max(0, min(255, int(round(c2.alpha() * alpha_scale)))))
            radius2 = max(w, h) * 0.58
            rg2 = QRadialGradient(QPointF(w * 0.86, h * 0.88), radius2)
            c2_mid = QColor(c2)
            c2_mid.setAlpha(int(round(c2.alpha() * 0.42)))
            c2_end = QColor(c2)
            c2_end.setAlpha(0)
            rg2.setColorAt(0.0, c2)
            rg2.setColorAt(0.5, c2_mid)
            rg2.setColorAt(1.0, c2_end)
            p.fillRect(full_rect, rg2)

    def _ensure_bg_cache(self) -> QPixmap | None:
        w = self.width()
        h = self.height()
        if w <= 0 or h <= 0:
            return None

        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        theme = get_current_theme()
        mode = ThemeManager.current_mode()
        bloom_primary = str(getattr(theme, "bloom_primary", "#00000000") or "#00000000")
        bloom_secondary = str(getattr(theme, "bloom_secondary", "#00000000") or "#00000000")

        wp_path: Path | None = None
        wp_mtime_ns = 0
        mask_opacity = 72
        if mode == "monet_custom_wallpaper":
            wp_path = resolve_custom_wallpaper_path()
            if wp_path is not None:
                try:
                    wp_mtime_ns = wp_path.stat().st_mtime_ns
                except OSError:
                    wp_path = None
            raw_mask = ConfigManager().get("custom_wallpaper_mask_opacity", 72)
            try:
                mask_opacity = max(30, min(92, int(72 if raw_mask is None else raw_mask)))
            except (TypeError, ValueError):
                mask_opacity = 72

        if wp_path is not None:
            key = (
                w,
                h,
                round(dpr, 2),
                mode,
                str(wp_path),
                wp_mtime_ns,
                mask_opacity,
                theme.window,
                bloom_primary,
                bloom_secondary,
            )
        else:
            key = (
                w,
                h,
                round(dpr, 2),
                theme.window_top,
                theme.window,
                theme.window_bottom,
                bloom_primary,
                bloom_secondary,
            )
        if self._bg_cache is not None and self._bg_cache_key == key:
            return self._bg_cache

        pm = QPixmap(max(1, int(round(w * dpr))), max(1, int(round(h * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)

        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        full_rect = QRectF(0.0, 0.0, float(w), float(h))

        drawn_custom_wp = False
        if wp_path is not None:
            src_img = self._load_custom_wallpaper_image(wp_path, wp_mtime_ns)
            if src_img is not None and not src_img.isNull() and src_img.width() > 0 and src_img.height() > 0:
                img_w = float(src_img.width())
                img_h = float(src_img.height())
                scale = max(float(w) / img_w, float(h) / img_h)
                draw_w = img_w * scale
                draw_h = img_h * scale
                draw_x = (float(w) - draw_w) * 0.5
                draw_y = (float(h) - draw_h) * 0.5
                p.fillRect(full_rect, QColor(theme.window))
                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                p.drawImage(QRectF(draw_x, draw_y, draw_w, draw_h), src_img)

                mask_color = QColor(theme.window)
                mask_color.setAlpha(max(0, min(255, int(round(mask_opacity / 100.0 * 255)))))
                p.fillRect(full_rect, mask_color)
                self._draw_monet_blooms(p, w, h, full_rect, bloom_primary, bloom_secondary, alpha_scale=0.35)

                # 顶部页头带 (0 ~ 115px) 与底部状态栏带 (底部 48px) 柔和线性渐变托底柔化层
                top_h = min(float(h), 115.0)
                if top_h > 0.0:
                    c_top = QColor(theme.window)
                    c_top.setAlpha(0xB8)
                    c_mid = QColor(theme.window)
                    c_mid.setAlpha(0x78)
                    c_end = QColor(theme.window)
                    c_end.setAlpha(0x00)
                    top_grad = QLinearGradient(0.0, 0.0, 0.0, top_h)
                    top_grad.setColorAt(0.0, c_top)
                    top_grad.setColorAt(0.55, c_mid)
                    top_grad.setColorAt(1.0, c_end)
                    p.fillRect(QRectF(0.0, 0.0, float(w), top_h), top_grad)

                bot_h = min(float(h), 48.0)
                if bot_h > 0.0:
                    y0 = float(h) - bot_h
                    c_bot0 = QColor(theme.window)
                    c_bot0.setAlpha(0x00)
                    c_bot1 = QColor(theme.window)
                    c_bot1.setAlpha(0xB8)
                    bot_grad = QLinearGradient(0.0, y0, 0.0, float(h))
                    bot_grad.setColorAt(0.0, c_bot0)
                    bot_grad.setColorAt(1.0, c_bot1)
                    p.fillRect(QRectF(0.0, y0, float(w), bot_h), bot_grad)

                drawn_custom_wp = True

        if not drawn_custom_wp:
            # 1) 三段柔和纵向线性底色渐变
            grad = QLinearGradient(0.0, 0.0, 0.0, float(h))
            grad.setColorAt(0.0, QColor(theme.window_top))
            grad.setColorAt(0.55, QColor(theme.window))
            grad.setColorAt(1.0, QColor(theme.window_bottom))
            p.fillRect(full_rect, grad)

            # 2) 左上印象派主光晕 & 右下冷暖伴色漫射光晕
            self._draw_monet_blooms(p, w, h, full_rect, bloom_primary, bloom_secondary, alpha_scale=1.0)

        p.end()
        self._bg_cache = pm
        self._bg_cache_key = key
        return pm

    def paintEvent(self, event: QPaintEvent):  # noqa: N802
        pm = self._ensure_bg_cache()
        if pm is None:
            return
        p = QPainter(self)
        p.drawPixmap(0, 0, pm)
        p.end()


class MainWindow(QMainWindow):
    """便捷解压 主窗口。"""

    _update_check_done = Signal(bool, object, str)

    def __init__(self):
        super().__init__()
        ensure_theme(self)

        self.setWindowTitle("便捷解压")
        self.setWindowIcon(app_icon())
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        self.setMinimumSize(900, 600)
        self.setAcceptDrops(True)  # 全局窗口拖拽入口（唯一负责接收 dropEvent，防重复提交）

        # ---- 核心层 ----
        self._config = ConfigManager()
        raw_w = self._config.get("window_width", 1160)
        raw_h = self._config.get("window_height", 760)
        try:
            cfg_w = int(1160 if raw_w is None else raw_w)
        except (TypeError, ValueError):
            cfg_w = 1160
        try:
            cfg_h = int(760 if raw_h is None else raw_h)
        except (TypeError, ValueError):
            cfg_h = 760

        screen = QGuiApplication.primaryScreen()
        if screen is None and hasattr(self, "screen"):
            screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            if avail.width() >= 900:
                cfg_w = min(cfg_w, avail.width())
            if avail.height() >= 600:
                cfg_h = min(cfg_h, avail.height())
        init_w = max(900, cfg_w)
        init_h = max(600, cfg_h)
        self.resize(init_w, init_h)
        self._last_normal_size = QSize(init_w, init_h)
        self._restore_maximized_on_show = bool(self._config.get("window_maximized", False))
        self._user_nav_collapsed = bool(self._config.get("nav_collapsed", False))
        self._was_narrow_window = init_w < NAV_COLLAPSE_THRESHOLD

        self.history_manager = HistoryManager()
        self._history_recorded_tasks: set[str] = set()
        self._task_queue = TaskQueue()
        self._sandbox_mgr = SandboxManager()

        # ---- 信号绑定 ----
        self._task_queue.task_status_changed.connect(self._on_task_status_changed)
        self._task_queue.task_progress.connect(self._on_task_progress)
        self._task_queue.password_needed.connect(self._on_password_needed)
        self._task_queue.password_wrong.connect(self._on_password_wrong)
        if hasattr(self._task_queue, "task_registered"):
            self._task_queue.task_registered.connect(self._on_task_registered)
        if hasattr(self._task_queue, "task_layer_progress"):
            self._task_queue.task_layer_progress.connect(self._on_task_layer_progress)
        if hasattr(self._task_queue, "nested_limit_reached"):
            self._task_queue.nested_limit_reached.connect(self._on_nested_limit_reached)

        # ---- 外壳布局： [导航 | (标题栏 + 页面)] ----
        central = QWidget(self)
        central.setObjectName("Root")
        self.setCentralWidget(central)
        root_lay = QVBoxLayout(central)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        self.shell = Shell(central)
        self.shell.setObjectName("Shell")
        root_lay.addWidget(self.shell)

        shell_lay = QHBoxLayout(self.shell)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)

        self.nav = NavigationView(self.shell)
        self.nav.set_collapsed(True if self._was_narrow_window else self._user_nav_collapsed)
        self.nav.toggle_requested.connect(self._on_nav_toggle_requested)
        shell_lay.addWidget(self.nav)

        right = QWidget(self.shell)
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(0)

        self.title_bar = TitleBar(self, "", self.shell)
        compact_bar_h = min(TITLE_BAR_HEIGHT, 34)
        self.title_bar.setFixedHeight(compact_bar_h)
        for btn in (self.title_bar.btn_min, self.title_bar.btn_max, self.title_bar.btn_close):
            btn.setFixedHeight(compact_bar_h)
        # 应用名由导航品牌行承载，标题栏只保留窗口按钮与拖动区
        self.title_bar.icon_label.hide()
        self.title_bar.title_label.hide()
        right_lay.addWidget(self.title_bar)

        self.stack = QStackedWidget(right)
        self.stack.setObjectName("Content")
        right_lay.addWidget(self.stack, 1)
        shell_lay.addWidget(right, 1)

        # ---- 页面（全部立即创建：控件构造后即可用，不做懒加载） ----
        self.tasks_page = TasksPage(self)
        self.stack.addWidget(self.tasks_page)

        self.history_page = HistoryPage(self)
        self.history_page.reextract_requested.connect(self._on_history_reextract_requested)
        self.history_page.delete_requested.connect(self._on_history_delete_requested)
        self.history_page.clear_all_requested.connect(self._on_history_clear_all_requested)
        self.history_page.open_dir_requested.connect(self._on_history_open_dir_requested)
        self.history_page.open_source_requested.connect(self._on_history_open_source_requested)
        self.stack.addWidget(self.history_page)

        self.passwords_page = PasswordsPage(self)
        self.stack.addWidget(self.passwords_page)

        self.settings_page = SettingsPage(self)
        self.settings_page.settingsChanged.connect(self._on_settings_page_changed)
        self.settings_page.check_update_requested.connect(self._on_manual_check_update)
        self.stack.addWidget(self.settings_page)

        # 导航切换联动
        self.nav.page_changed.connect(self._on_nav_page_changed)

        # ---- 兼容层：测试与业务代码强依赖的属性 ----
        self._table = self.tasks_page.table
        self._cb_delete_source = self.tasks_page.cb_delete_source
        self._lbl_stats = self.tasks_page.lbl_stats
        self.drop_zone = self.tasks_page.drop_card
        self.btn_clean_finished = self.tasks_page.btn_clean_finished

        # 绑定任务页操作事件
        self.tasks_page.drop_card.btn_select_files.clicked.connect(self._on_select_files_clicked)
        self.tasks_page.drop_card.btn_select_dir.clicked.connect(self._on_select_dir_clicked)
        self.tasks_page.btn_confirm_start.clicked.connect(self._on_confirm_start_clicked)
        self.tasks_page.btn_retry_failed.clicked.connect(self._on_retry_failed_clicked)
        self.tasks_page.btn_abort_all.clicked.connect(self._on_abort_all_clicked)
        self.tasks_page.btn_clean_finished.clicked.connect(self._on_clean_finished_clicked)
        self.tasks_page.row_more_requested.connect(self._on_row_more_requested)
        self._table.customContextMenuRequested.connect(self._on_table_context_menu)
        self._table.cellDoubleClicked.connect(self._on_cell_double_clicked)

        # 初始化源文件删除状态
        self._cb_delete_source.setChecked(bool(self._config.get("delete_source_after_extract", False)))
        self._cb_delete_source.toggled.connect(self._on_delete_source_toggled)

        # ---- 兼容按钮（不进入布局，仅保留旧属性） ----
        self.btn_clear_cache = QPushButton("清空缓存", self)
        self.btn_password_mgr = QPushButton("密码管理", self)
        self.btn_settings = QPushButton("全局设置", self)
        for btn in (self.btn_clear_cache, self.btn_password_mgr, self.btn_settings):
            btn.hide()
        self.btn_clear_cache.clicked.connect(self._on_clear_cache_clicked)
        self.btn_password_mgr.clicked.connect(self._on_password_mgr_clicked)
        self.btn_settings.clicked.connect(self._on_settings_clicked)

        # ---- 标题栏拖动（导航品牌行同样可拖） ----
        for widget in (
            self.nav.brand_row,
            self.nav.app_icon_lbl,
            self.nav.app_title_lbl,
        ):
            widget.installEventFilter(self)

        # 映射与元数据记录
        self._task_rows: dict[str, int] = {}
        self._task_data: dict[str, dict] = {}
        self._progress_widgets: dict[str, ExtractionProgressWidget] = {}
        self._removed_task_ids: set[str] = set()
        self._pending_nested_confirms: deque[tuple[str, str, int]] = deque()
        self._nested_dialog_open: bool = False
        # 统一 FIFO 模态交互队列: ("password_needed" | "password_wrong" | "nested_confirm", task_id, payload)
        self._modal_queue: deque[tuple[str, str, tuple]] = deque()
        self._modal_dialog_open: bool = False
        self._active_modal_dialog: QDialog | None = None
        self._active_modal_task_id: str | None = None
        self._is_closing: bool = False

        # 监听文件夹服务
        self.watch_service = WatchFolderService(self)
        self.watch_service.file_ready.connect(self._on_watch_file_ready)

        # 在线更新与单实例桥状态
        self._single_instance_bridge = None
        self._manual_update_checking: bool = False
        self._auto_update_checking: bool = False
        self._latest_release_info = None
        self._deferred_update_exe: Path | None = None
        self._deferred_update_prompted: bool = False
        self._update_check_done.connect(self._on_update_check_done)

        # 动态主题切换响应
        get_theme_notifier().theme_changed.connect(self._on_theme_changed)

        # 启动调度器与监听服务
        self._task_queue.start()
        self._sync_watch_folder()
        self._refresh_history_page()
        self._update_statistics()

        # 启动延迟静默更新检查（严禁在 pytest / offscreen 无头测试环境偷发公网请求）
        if self._should_auto_check_update():
            QTimer.singleShot(2500, self._start_auto_update_check)

    @property
    def task_queue(self) -> TaskQueue:
        """向后/契约兼容：公开任务队列引用。"""
        return self._task_queue

    @property
    def _watch_service(self):
        """契约兼容别名：与 self.watch_service 指向同一实例。"""
        return self.watch_service

    @_watch_service.setter
    def _watch_service(self, value) -> None:
        self.watch_service = value

    def set_single_instance_bridge(self, bridge) -> None:
        """绑定单实例 IPC 桥引用，供热更新退出前释放本地命名管道。"""
        self._single_instance_bridge = bridge

    # ---------- 窗口绘制与自适应 ----------

    def _on_nav_toggle_requested(self) -> None:
        """点击侧边栏汉堡折叠按钮：立即切换并持久化用户偏好（窄窗下同样生效）。"""
        new_collapsed = not self.nav.is_collapsed()
        self.nav.set_collapsed(new_collapsed)
        self._user_nav_collapsed = new_collapsed
        self._config.set("nav_collapsed", new_collapsed)
        self._config.save()

    def resizeEvent(self, event: QResizeEvent):
        """响应式布局：仅在跨越 1008px 阈值时自动收起或恢复用户侧边栏偏好。"""
        super().resizeEvent(event)
        w = self.width()
        if not (self.isMaximized() or self.isMinimized() or self.isFullScreen()):
            self._last_normal_size = QSize(w, self.height())
        if hasattr(self, "nav") and not self.isMinimized():
            is_narrow = w < NAV_COLLAPSE_THRESHOLD
            if is_narrow != self._was_narrow_window:
                self._was_narrow_window = is_narrow
                if is_narrow:
                    self.nav.set_collapsed(True)
                else:
                    self.nav.set_collapsed(self._user_nav_collapsed)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "title_bar"):
            self.title_bar.sync_state()

    def closeEvent(self, event):
        self._is_closing = True
        try:
            get_theme_notifier().theme_changed.disconnect(self._on_theme_changed)
        except (RuntimeError, TypeError):
            pass
        if hasattr(self, "settings_page"):
            try:
                self.settings_page.flush()
            except Exception as e:
                logger.warning(f"关闭窗口刷新设置失败: {e}")
            self.settings_page.close()
        try:
            win_state = self.windowState()
            is_max = bool(self.isMaximized() or (win_state & Qt.WindowState.WindowMaximized))
            is_min = bool(self.isMinimized() or (win_state & Qt.WindowState.WindowMinimized))
            is_full = bool(self.isFullScreen() or (win_state & Qt.WindowState.WindowFullScreen))
            norm_size = self._last_normal_size if (is_max or is_min or is_full) else self.size()
            self._config.set("window_width", max(900, int(norm_size.width())))
            self._config.set("window_height", max(600, int(norm_size.height())))
            self._config.set("window_maximized", is_max)
            self._config.set("nav_collapsed", bool(getattr(self, "_user_nav_collapsed", False)))
            self._config.save()
        except Exception as e:
            logger.warning(f"保存窗口几何状态失败: {e}")
        if hasattr(self, "watch_service"):
            self.watch_service.stop()
            try:
                self.watch_service.file_ready.disconnect(self._on_watch_file_ready)
            except (RuntimeError, TypeError):
                pass
        self._dismiss_modal_for_task(None)
        for widget in self._progress_widgets.values():
            widget.stop_animation()
        if hasattr(self._task_queue, "abort_all"):
            self._task_queue.abort_all()
        self._task_queue.shutdown(wait=True)
        super().closeEvent(event)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if not getattr(self, "_native_frame_ready", False):
            self._native_frame_ready = True
            self._apply_native_frame()
        if getattr(self, "_restore_maximized_on_show", False):
            self._restore_maximized_on_show = False
            self.showMaximized()

    def _apply_dwm_dark_mode(self, is_dark: bool) -> None:
        """同步 Windows DWM 标题栏深色/浅色沉浸模式属性（仅真实 Windows 平台插件生效）。"""
        if sys.platform != "win32":
            return
        if (QGuiApplication.platformName() or "").strip().lower() != "windows":
            return
        try:
            hwnd = wintypes.HWND(int(self.winId()))
            dwmapi = ctypes.windll.dwmapi
            dwm_set = dwmapi.DwmSetWindowAttribute
            dwm_set.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
            dwm_set.restype = ctypes.c_long
            value = ctypes.c_int(1 if is_dark else 0)
            hr = dwm_set(
                hwnd,
                _DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
            if hr != 0:
                # 兼容旧版 Windows 10 (1903/1909)
                dwm_set(
                    hwnd, 19, ctypes.byref(value), ctypes.sizeof(value)
                )
        except Exception:  # pragma: no cover - 非 Windows 或无 DWM 静默降级
            pass

    def _on_theme_changed(self, mode: str) -> None:
        """运行时动态切换主题后刷新 DWM 属性、自绘容器、图标与子页面。"""
        theme = get_current_theme()
        is_dark = bool(
            getattr(theme, "is_dark", "dark" in str(mode or "").strip().lower())
        )

        if getattr(self, "_native_frame_ready", False) or self.isVisible():
            self._apply_dwm_dark_mode(is_dark)

        # 1. 刷新所有 SmoothLabel 的文字颜色
        for lbl in self.findChildren(SmoothLabel):
            lbl.set_text_color(theme.text)

        # 2. 刷新导航栏图标与选中样式
        if hasattr(self, "nav"):
            for btn in getattr(self.nav, "_buttons", ()):
                if hasattr(btn, "_apply_icon"):
                    btn._apply_icon()
                repolish(btn)
            repolish(self.nav)
            self.nav.update()

        # 3. 刷新标题栏与自绘系统按钮
        if hasattr(self, "title_bar"):
            repolish(self.title_bar)
            for btn in (self.title_bar.btn_min, self.title_bar.btn_max, self.title_bar.btn_close):
                btn.update()
            self.title_bar.update()

        # 4. 刷新任务页（拖放卡、按钮图标、筛选胶囊、空状态、状态条色点、表格与进度组件）
        if hasattr(self, "tasks_page"):
            self.tasks_page.drop_card._refresh_icon()
            repolish(self.tasks_page.drop_card)
            self.tasks_page.refresh_icons()
            self.tasks_page.status_bar._apply_colors()
            repolish(self.tasks_page.status_bar)
            self.tasks_page.status_bar.update()
            self._table.viewport().update()
            self._table.horizontalHeader().viewport().update()
            for pw in self._progress_widgets.values():
                pw.update()
            repolish(self.tasks_page)

        # 5. 刷新历史记录页图标与表格
        if hasattr(self, "history_page"):
            self.history_page.refresh_icons()
            self.history_page.table.viewport().update()
            self.history_page.table.horizontalHeader().viewport().update()
            repolish(self.history_page)

        # 6. 刷新密码页图标与表格
        if hasattr(self, "passwords_page"):
            self.passwords_page._refresh_icons()
            self.passwords_page._table.viewport().update()
            self.passwords_page._table.horizontalHeader().viewport().update()
            repolish(self.passwords_page)

        # 6. 刷新设置页图标与路径选择器
        if hasattr(self, "settings_page"):
            self.settings_page._refresh_icons()
            for picker in self.settings_page.findChildren(PathPicker):
                picker._refresh_icon()
            repolish(self.settings_page)

        # 7. 失效并重绘外壳离屏光晕画布，杜绝残影
        repolish(self.shell)
        self.shell.invalidate_background()
        for child in self.findChildren(QWidget):
            child.update()
        self.update()

    def _apply_native_frame(self):
        """让 DWM 负责圆角与窗口投影。

        自绘 1px 直角边框在高分屏上会显得“硬切”。做法是给无边框窗口补回
        WS_THICKFRAME/WS_CAPTION 风格（DWM 才会画圆角与阴影），再用
        WM_NCCALCSIZE 把非客户区清零，保证客户端仍然铺满整个窗口。
        """
        if sys.platform != "win32":
            return
        if (QGuiApplication.platformName() or "").strip().lower() != "windows":
            return
        try:
            hwnd = wintypes.HWND(int(self.winId()))
            user32 = ctypes.windll.user32
            get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
            set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
            get_long.argtypes = [wintypes.HWND, ctypes.c_int]
            get_long.restype = ctypes.c_ssize_t
            set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            set_long.restype = ctypes.c_ssize_t

            set_pos = user32.SetWindowPos
            set_pos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            set_pos.restype = wintypes.BOOL

            style = get_long(hwnd, _GWL_STYLE)
            style |= _WS_THICKFRAME | _WS_CAPTION | _WS_SYSMENU | _WS_MAXIMIZEBOX | _WS_MINIMIZEBOX
            set_long(hwnd, _GWL_STYLE, style)
            set_pos(
                hwnd,
                None,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_FRAMECHANGED | _SWP_NOACTIVATE,
            )

            dwmapi = ctypes.windll.dwmapi
            dwm_set = dwmapi.DwmSetWindowAttribute
            dwm_set.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
            dwm_set.restype = ctypes.c_long
            corner = ctypes.c_int(_DWMWCP_ROUND)
            dwm_set(
                hwnd, _DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner), ctypes.sizeof(corner)
            )
            # 去掉 DWM 的 1px 硬描边，只保留圆角 + 投影，避免边缘“硬切”
            border = ctypes.c_uint(_DWMWA_COLOR_NONE)
            dwm_set(
                hwnd, _DWMWA_BORDER_COLOR, ctypes.byref(border), ctypes.sizeof(border)
            )
            cur_theme = get_current_theme()
            self._apply_dwm_dark_mode(
                bool(getattr(cur_theme, "is_dark", "dark" in (cur_theme.name or "").lower()))
            )
        except Exception:  # pragma: no cover - 老系统或非 DWM 环境静默降级
            pass

    # ---------- 无边框窗口：原生缩放 ----------
    def nativeEvent(self, event_type, message):
        if sys.platform == "win32" and event_type == b"windows_generic_MSG":
            try:
                msg = wintypes.MSG.from_address(int(message))
                # 把非客户区清零：保留 DWM 圆角/阴影，但不留系统边框
                if msg.message == _WM_NCCALCSIZE and msg.wParam:
                    return True, 0
                if msg.message == _WM_NCHITTEST and not (
                    self.isMaximized() or self.isFullScreen()
                ):
                    code = self._hit_test_code(msg.lParam)
                    if code is not None:
                        return True, code
            except Exception:  # pragma: no cover - 非 Windows 或消息结构不符
                pass
        return super().nativeEvent(event_type, message)

    def _hit_test_code(self, lparam: int) -> int | None:
        raw_x = ctypes.c_short(lparam & 0xFFFF).value
        raw_y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
        # WM_NCHITTEST 的坐标是“物理像素”，而 Qt 的 mapFromGlobal 用逻辑像素。
        # 高分屏下不换算会把窗口内部误判成边框，导致所有按钮点击变成缩放窗口。
        dpr = self.devicePixelRatioF() or 1.0
        pos = self.mapFromGlobal(QPoint(round(raw_x / dpr), round(raw_y / dpr)))
        w, h = self.width(), self.height()
        b = _RESIZE_BORDER
        left = pos.x() < b
        right = pos.x() >= w - b
        top = pos.y() < b
        bottom = pos.y() >= h - b
        # 标题栏右上角的三个系统按钮不能被顶边缩放带吃掉
        if top and self._over_caption_buttons(pos):
            top = False
        if top and left:
            return 13  # HTTOPLEFT
        if top and right:
            return 14  # HTTOPRIGHT
        if bottom and left:
            return 16  # HTBOTTOMLEFT
        if bottom and right:
            return 17  # HTBOTTOMRIGHT
        if left:
            return 10  # HTLEFT
        if right:
            return 11  # HTRIGHT
        if top:
            return 12  # HTTOP
        if bottom:
            return 15  # HTBOTTOM
        return None if pos.x() >= 0 and pos.y() >= 0 else _HTCLIENT

    def _over_caption_buttons(self, pos: QPoint) -> bool:
        bar = self.title_bar
        if bar is None:
            return False
        left = bar.btn_min.mapTo(self, QPoint(0, 0)).x()
        right = bar.btn_close.mapTo(self, QPoint(bar.btn_close.width(), 0)).x()
        return left <= pos.x() <= right

    def eventFilter(self, obj, event):  # noqa: N802
        """导航品牌行 = 标题栏拖动区。"""
        if obj in (self.nav.brand_row, self.nav.app_icon_lbl, self.nav.app_title_lbl):
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                handle = self.windowHandle()
                if handle is not None and handle.startSystemMove():
                    return True
            if event.type() == QEvent.Type.MouseButtonDblClick:
                self.title_bar.toggle_maximize()
                return True
        return super().eventFilter(obj, event)

    # ---------- 导航 ----------

    def _on_nav_page_changed(self, index: int):
        """响应左侧导航切换（使用动态索引并在离开设置页时即时落盘）。"""
        tasks_idx = self.stack.indexOf(self.tasks_page)
        history_idx = self.stack.indexOf(self.history_page)
        pwd_idx = self.stack.indexOf(self.passwords_page)
        settings_idx = self.stack.indexOf(self.settings_page)

        if self.stack.currentIndex() == settings_idx and index != settings_idx:
            self.settings_page.flush()

        if index == history_idx:
            self._refresh_history_page()
            self.stack.setCurrentIndex(history_idx)
        elif index == pwd_idx:
            self.passwords_page.refresh_table()
            self.stack.setCurrentIndex(pwd_idx)
        elif index == settings_idx:
            self.settings_page.reload_from_config()
            self.stack.setCurrentIndex(settings_idx)
        else:
            self.stack.setCurrentIndex(tasks_idx)

    # ---------- 历史记录页面联动 ----------

    def _refresh_history_page(self) -> None:
        if hasattr(self, "history_page") and hasattr(self, "history_manager"):
            self.history_page.set_records(self.history_manager.get_records())

    def _open_path_in_explorer(
        self,
        target_path: str,
        *,
        missing_title: str = "提示",
        missing_prefix: str = "路径不存在或已被移动",
    ) -> None:
        norm = os.path.normpath(str(target_path or "").strip())
        if not norm or not os.path.exists(norm):
            QMessageBox.information(self, missing_title, f"{missing_prefix}:\n{norm}")
            return
        try:
            if os.path.isdir(norm):
                os.startfile(norm)
            else:
                subprocess.Popen(["explorer", f"/select,{norm}"])
            logger.info(f"已在资源管理器中定位打开: {norm}")
        except Exception as e:
            logger.error(f"无法在资源管理器中定位路径 ({norm}): {e}")
            QMessageBox.warning(self, "打开失败", f"无法打开路径:\n{norm}\n错误: {e}")

    def _on_history_delete_requested(self, record_id: str) -> None:
        if self.history_manager.remove_record(record_id):
            self._refresh_history_page()

    def _execute_clear_all_history(self) -> None:
        """直接清空全部历史记录并刷新历史页面（供确认后及测试调用）。"""
        self.history_manager.clear_all()
        self._refresh_history_page()

    def _on_history_clear_all_requested(self) -> None:
        dlg = ContentDialog(
            title="清空历史记录",
            message="确定要清空全部历史解压记录吗？此操作不可撤销。",
            parent=self,
            confirm_text="全部清空",
            cancel_text="取消",
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._execute_clear_all_history()
        finally:
            dlg.deleteLater()

    def _on_history_open_dir_requested(self, dest_path: str, src_path: str) -> None:
        dest = str(dest_path or "").strip()
        src = str(src_path or "").strip()
        target = dest or src
        if not target:
            QMessageBox.information(self, "提示", "该记录未保存输出目录或源文件路径。")
            return
        missing_prefix = (
            "输出目录或文件不存在（可能已被移动或删除）"
            if dest
            else "源文件不存在（可能已被移动或移至回收站）"
        )
        self._open_path_in_explorer(target, missing_prefix=missing_prefix)

    def _on_history_open_source_requested(self, src_path: str) -> None:
        src = str(src_path or "").strip()
        if not src:
            QMessageBox.information(self, "提示", "该记录未保存源文件路径。")
            return
        self._open_path_in_explorer(
            src, missing_prefix="源文件不存在（可能已被移动或移至回收站）"
        )

    def _on_history_reextract_requested(self, src_path: str) -> None:
        raw = str(src_path or "").strip()
        norm = os.path.normpath(raw) if raw else ""
        if not norm or not os.path.exists(norm):
            QMessageBox.information(
                self,
                "提示",
                f"源文件不存在（可能已被移动或移至回收站）:\n{norm or raw}",
            )
            return
        tasks_idx = self.stack.indexOf(self.tasks_page)
        self.nav.set_current_index(tasks_idx)
        self.stack.setCurrentIndex(tasks_idx)
        is_protected = os.path.splitext(norm)[1].lower() in PROTECTED_ENDPOINT_EXTS
        self._enqueue_single_path(
            norm, silent=False, force_auto_start=True, allow_protected=is_protected
        )

    # ---------- 全局拖拽支持（唯一 drop target，绝不双重触发） ----------

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.tasks_page.drop_card.set_drag_active(True)
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent):
        self.tasks_page.drop_card.set_drag_active(False)
        event.accept()

    def dropEvent(self, event: QDropEvent):
        self.tasks_page.drop_card.set_drag_active(False)
        mime_data = event.mimeData()
        if not mime_data.hasUrls():
            return
        urls = mime_data.urls()
        if not urls:
            return
        event.acceptProposedAction()
        clean_paths = [
            (u.toLocalFile() if hasattr(u, "isLocalFile") and u.isLocalFile() else clean_path_from_url(u.toString()))
            for u in urls
        ]
        logger.info(f"主窗口全局拖拽接收到 {len(clean_paths)} 个路径: {clean_paths}")
        self._on_drop_paths_ready(clean_paths)
        if len(clean_paths) == 1:
            self.tasks_page.drop_card.set_received_hint(f"已接收: {clean_paths[0]}")
        else:
            self.tasks_page.drop_card.set_received_hint(f"已接收 {len(clean_paths)} 个文件/文件夹")

    # ---------- 手动选择按钮事件 ----------

    def _on_select_files_clicked(self):
        """点击 [选择文件] 按钮。"""
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择待解压文件",
            "",
            "压缩包与伪装媒体 (*.zip *.rar *.7z *.tar *.gz *.bz2 *.mp4 *.jpg *.png *.pdf);;所有文件 (*.*)",
        )
        if not files:
            return
        clean_paths = [os.path.abspath(urllib.parse.unquote(f)) for f in files]
        logger.info(f"文件对话框选中 {len(clean_paths)} 个文件")
        self._on_drop_paths_ready(clean_paths)

    def _on_select_dir_clicked(self):
        """点击 [选择文件夹] 按钮。"""
        selected_dir = QFileDialog.getExistingDirectory(self, "选择待扫描文件夹")
        if not selected_dir:
            return
        clean_dir = os.path.abspath(urllib.parse.unquote(selected_dir))
        logger.info(f"文件夹对话框选中目录: {clean_dir}")
        self._handle_directory_drop(clean_dir)

    # ---------- 路径调度与安检 ----------

    def _on_drop_paths_ready(self, clean_paths: list[str]):
        """批量处理拖入或选择的路径。"""
        for path in clean_paths:
            self._on_drop_path_ready(path)

    def _on_drop_path_ready(self, clean_path: str):
        """拖拽入口安检：严格分流文件与文件夹（铁律一）。"""
        self._enqueue_single_path(clean_path, silent=False)

    def _enqueue_single_path(
        self,
        clean_path: str,
        silent: bool = False,
        force_auto_start: bool = False,
        allow_protected: bool = False,
    ) -> bool:
        """统一路径入队安检（供拖拽、监听文件夹、命令行与单实例 IPC 复用）。"""
        defer = False if force_auto_start else (not bool(self._config.get("auto_confirm_extract", True)))
        if os.path.isfile(clean_path):
            task_id = str(uuid.uuid4())[:8]
            filename = os.path.basename(clean_path)
            self._task_data[task_id] = {
                "src_path": clean_path,
                "filename": filename,
                "status": "待开始" if defer else "排队中",
                "engine": "",
                "dest_path": "",
                "remark": "等待确认开始" if defer else "",
                "engine_override": None,
                "output_dir_override": None,
            }

            # 受保护终点程序检查 (.apk, .exe, .msi)
            ext = os.path.splitext(clean_path)[1].lower()
            if ext in PROTECTED_ENDPOINT_EXTS and not allow_protected:
                self._add_task_row(task_id, filename, force_scroll=True)
                row = self._task_rows[task_id]
                self._set_cell(row, TasksPage.COL_STATUS, "已跳过")
                self._set_cell(row, TasksPage.COL_REMARK, f"受保护终点程序 ({ext})")
                self._ensure_progress_widget(task_id, row).set_terminal_state("已跳过")
                self._task_data[task_id]["status"] = "已跳过"
                self._task_data[task_id]["remark"] = f"受保护终点程序 ({ext})"
                self._update_statistics()
                logger.info(f"终点白名单保护，跳过: {filename}")
                return True

            # 非首卷分卷检查 (.part02+ 或 .002+；传入完整 Path 以正确识别独立数字伪装包如 .666)
            if _call_is_secondary_volume(Path(clean_path)):
                self._add_task_row(task_id, filename, force_scroll=True)
                row = self._task_rows[task_id]
                self._set_cell(row, TasksPage.COL_STATUS, "已跳过")
                self._set_cell(row, TasksPage.COL_REMARK, "非首卷分卷（由首卷统一解压）")
                self._ensure_progress_widget(task_id, row).set_terminal_state("已跳过")
                self._task_data[task_id]["status"] = "已跳过"
                self._task_data[task_id]["remark"] = "非首卷分卷（由首卷统一解压）"
                self._update_statistics()
                logger.info(f"非首卷分卷，跳过单独解压: {filename}")
                return True

            self._add_task_row(task_id, filename, force_scroll=True)
            row = self._task_rows[task_id]
            if defer:
                self._set_cell(row, TasksPage.COL_STATUS, "待开始")
                self._set_cell(row, TasksPage.COL_REMARK, "等待确认开始")
                self._ensure_progress_widget(task_id, row).update_state(0, 0, "等待确认开始")
            else:
                self._set_cell(row, TasksPage.COL_STATUS, "排队中")
            if allow_protected:
                self._task_queue.submit_existing(
                    task_id, clean_path, defer_start=defer, allow_protected=True
                )
            else:
                self._task_queue.submit_existing(task_id, clean_path, defer_start=defer)
            self._update_statistics()
            return True
        elif os.path.isdir(clean_path):
            self._handle_directory_drop(clean_path, force_auto_start=force_auto_start)
            return True
        else:
            if not silent:
                QMessageBox.warning(self, "路径错误", f"路径不存在:\n{clean_path}")
            return False

    # ---------- 监听文件夹 & 命令行 / 单实例入队 ----------

    def _sync_watch_folder(self) -> None:
        """根据当前配置实时启动、切换或停止 WatchFolderService。"""
        enabled = bool(self._config.get("enable_watch_folder", False))
        folder_path = str(self._config.get("watch_folder_path", "") or "").strip()

        if not enabled or not folder_path or not os.path.isdir(folder_path):
            if self.watch_service.is_running():
                logger.info("监听文件夹已关闭或目录无效，停止监听服务")
                self.watch_service.stop()
            return

        try:
            target_dir = Path(folder_path).resolve()
        except OSError:
            if self.watch_service.is_running():
                self.watch_service.stop()
            return

        if self.watch_service.is_running() and self.watch_service.watch_dir() == target_dir:
            return

        if not self.watch_service.start(target_dir):
            logger.warning(f"启动监听文件夹服务失败: {target_dir}")

    def _on_watch_file_ready(self, file_path: str) -> None:
        """响应 WatchFolderService 检测到稳定新压缩包，静默直接加入解压队列。"""
        if not file_path or not os.path.isfile(file_path):
            return
        clean_path = os.path.abspath(file_path)
        logger.info(f"监听文件夹静默入队: {clean_path}")
        self._enqueue_single_path(clean_path, silent=True, force_auto_start=True)

    def enqueue_cli_paths(self, paths: list[str]) -> int:
        """接收命令行或单实例 IPC 转发的路径：激活窗口、切至任务页并全部直通入队。"""
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

        valid_paths: list[str] = []
        seen: set[str] = set()
        for raw in paths or []:
            text = str(raw or "").strip()
            if not text:
                continue
            cleaned = clean_path_from_url(text)
            if not os.path.exists(cleaned):
                logger.warning(f"CLI/IPC 路径不存在，已忽略: {raw}")
                continue
            norm_key = os.path.normcase(cleaned)
            if norm_key in seen:
                continue
            seen.add(norm_key)
            valid_paths.append(cleaned)

        if not valid_paths:
            return 0

        tasks_idx = self.stack.indexOf(self.tasks_page)
        self.nav.set_current_index(tasks_idx)
        self.stack.setCurrentIndex(tasks_idx)

        accepted = 0
        for path in valid_paths:
            if self._enqueue_single_path(path, silent=True, force_auto_start=True):
                accepted += 1

        if accepted == 1:
            self.tasks_page.drop_card.set_received_hint(f"已接收: {valid_paths[0]}")
        elif accepted > 1:
            self.tasks_page.drop_card.set_received_hint(f"已接收 {accepted} 个文件/文件夹")

        logger.info(f"CLI/IPC 入队完成，共接收 {accepted} 个有效路径")
        return accepted

    def _handle_directory_drop(self, dir_path: str, *, force_auto_start: bool = False):
        """将文件夹转交递归扫描器。"""
        defer = False if force_auto_start else (not bool(self._config.get("auto_confirm_extract", True)))
        logger.info(f"启动文件夹递归扫描 (defer_start={defer}): {dir_path}")
        self.tasks_page.drop_card.set_received_hint(f"🔍 正在扫描文件夹: {dir_path}")
        self._task_queue.scan_directory(dir_path, defer_start=defer)
        self.tasks_page.drop_card.reset_hint()
        self._update_statistics()

    # ---------- 任务表核心逻辑 ----------

    def _ensure_progress_widget(self, task_id: str, row: int) -> ExtractionProgressWidget:
        """定位或创建指定任务行的解压进度与绿格组件。"""
        existing = self._table.cellWidget(row, TasksPage.COL_PROGRESS)
        if isinstance(existing, ExtractionProgressWidget):
            self._progress_widgets[task_id] = existing
            return existing

        max_cells = int(self._config.get("max_green_cells", 5) or 5)
        widget = ExtractionProgressWidget(max_green_cells=max_cells, parent=self._table)
        self._table.setCellWidget(row, TasksPage.COL_PROGRESS, widget)
        self._progress_widgets[task_id] = widget
        return widget

    def _add_task_row(self, task_id: str, filename: str, force_scroll: bool = False):
        vbar = self._table.verticalScrollBar()
        was_near_bottom = True if vbar is None else (vbar.maximum() - vbar.value()) <= 24

        row = self._table.rowCount()
        self._table.insertRow(row)
        for col in range(self._table.columnCount()):
            item = QTableWidgetItem(filename if col == TasksPage.COL_FILENAME else "")
            item.setData(Qt.ItemDataRole.UserRole, task_id)
            if col == TasksPage.COL_FILENAME and filename:
                item.setToolTip(filename)
            self._table.setItem(row, col, item)
        self._ensure_progress_widget(task_id, row)
        self._task_rows[task_id] = row
        self._update_statistics()
        if force_scroll or was_near_bottom:
            self._table.scrollToBottom()

    def _on_task_registered(self, task_id: str, src_path: str):
        """接收任务队列注册的源文件路径（修复文件夹扫描任务缺少 src_path）。"""
        if not task_id or task_id in self._removed_task_ids:
            return
        info = self._task_data.get(task_id)
        if info is None:
            self._task_data[task_id] = {
                "src_path": src_path,
                "filename": os.path.basename(src_path) if src_path else "",
                "status": "排队中",
                "engine": "",
                "dest_path": "",
                "remark": "",
                "engine_override": None,
                "output_dir_override": None,
            }
        elif src_path:
            info["src_path"] = src_path
            if not info.get("filename"):
                info["filename"] = os.path.basename(src_path)

    def _on_task_status_changed(self, task_id: str, filename: str, status: str, engine: str, remark: str):
        """信号驱动：原地更新表格行，绝不插入重复行。状态文本原样保留不归一化。"""
        if task_id in self._removed_task_ids:
            return
        row = self._task_rows.get(task_id)
        if row is None:
            self._add_task_row(task_id, filename, force_scroll=False)
            row = self._task_rows[task_id]
            if task_id not in self._task_data:
                src_path = (
                    self._task_queue.get_task_src_path(task_id)
                    if hasattr(self._task_queue, "get_task_src_path")
                    else ""
                )
                self._task_data[task_id] = {
                    "src_path": src_path or "",
                    "filename": filename,
                    "status": status,
                    "engine": engine,
                    "dest_path": "",
                    "remark": remark,
                    "engine_override": None,
                    "output_dir_override": None,
                }

        # 更新元数据记录（先记录变更前状态，防止未执行的「待开始」任务在中止/退出时污染历史记录）
        prev_status = ""
        if task_id in self._task_data:
            prev_status = self._task_data[task_id].get("status", "")
            if not self._task_data[task_id].get("src_path") and hasattr(self._task_queue, "get_task_src_path"):
                fallback_src = self._task_queue.get_task_src_path(task_id)
                if fallback_src:
                    self._task_data[task_id]["src_path"] = fallback_src
            self._task_data[task_id]["status"] = status
            if engine:
                self._task_data[task_id]["engine"] = engine
            if remark:
                self._task_data[task_id]["remark"] = remark
                if status == "成功":
                    self._task_data[task_id]["dest_path"] = remark
            if hasattr(self._task_queue, "get_task_overrides"):
                if status == "待开始":
                    try:
                        q_eng, q_out = self._task_queue.get_task_overrides(task_id)
                        self._task_data[task_id]["engine_override"] = q_eng
                        self._task_data[task_id]["output_dir_override"] = q_out
                    except Exception:
                        pass
                elif not _is_terminal_status(status):
                    try:
                        q_eng, q_out = self._task_queue.get_task_overrides(task_id)
                        if q_eng is not None:
                            self._task_data[task_id]["engine_override"] = q_eng
                        if q_out is not None:
                            self._task_data[task_id]["output_dir_override"] = q_out
                    except Exception:
                        pass

        if filename:
            item = self._table.item(row, TasksPage.COL_FILENAME)
            if item:
                item.setText(filename)
        self._set_cell(row, TasksPage.COL_STATUS, status)
        self._set_cell(row, TasksPage.COL_ENGINE, engine)
        self._set_cell(row, TasksPage.COL_REMARK, remark)

        if _is_terminal_status(status):
            self._ensure_progress_widget(task_id, row).set_terminal_state(status)
            self._dismiss_modal_for_task(task_id)
            was_never_started = (
                (status == "已中止" and prev_status == "待开始")
                or (remark == "待开始任务已中止")
            )
            if (
                "跳过" not in status
                and not was_never_started
                and task_id not in self._history_recorded_tasks
                and (status == "成功" or status.startswith("失败") or status == "已中止")
            ):
                self._history_recorded_tasks.add(task_id)
                info = self._task_data.get(task_id, {})
                src_path = info.get("src_path") or self._resolve_task_src_path(task_id)
                dest_path = info.get("dest_path") or (remark if status == "成功" else "")
                eff_filename = filename or info.get("filename") or (
                    os.path.basename(src_path) if src_path else ""
                )
                eff_engine = engine or info.get("engine", "")
                pw_widget = self._progress_widgets.get(task_id)
                layers = pw_widget.completed_count if pw_widget is not None else 0
                self.history_manager.add_record(
                    filename=eff_filename,
                    src_path=src_path,
                    dest_path=dest_path,
                    engine=eff_engine,
                    status=status,
                    remark=remark,
                    layers=layers,
                )
                self._refresh_history_page()
        elif status in ("待开始", "排队中", "待确认继续") or status.startswith(
            ("待开始", "排队", "等待", "待确认")
        ):
            widget = self._ensure_progress_widget(task_id, row)
            widget.set_waiting_state(status)
            if remark:
                widget.setToolTip(remark)
        else:
            pct_match = re.search(r"(\d{1,3})\s*%", status or "")
            if pct_match:
                pct = max(0, min(100, int(pct_match.group(1))))
                widget = self._ensure_progress_widget(task_id, row)
                if widget.current_percent <= 0 and not widget.terminal_state:
                    widget.update_state(pct, widget.completed_count, status)

        self._update_statistics()
        if _is_terminal_status(status):
            self._maybe_trigger_deferred_update()

    def _on_task_layer_progress(
        self,
        task_id: str,
        current_percent: int,
        completed_count: int,
        status_text: str,
    ):
        """实时更新当前层解压进度条与已完成层绿格；严禁覆盖终态备注或终态进度。"""
        if task_id in self._removed_task_ids:
            return
        row = self._task_rows.get(task_id)
        if row is None:
            return
        current_status = self._get_cell_text(row, TasksPage.COL_STATUS)
        data_status = self._task_data.get(task_id, {}).get("status", "")
        if _is_terminal_status(current_status) or _is_terminal_status(data_status):
            return

        widget = self._ensure_progress_widget(task_id, row)
        widget.update_state(current_percent, completed_count, status_text)
        if status_text and status_text.strip() != "任务结束":
            self._set_cell(row, TasksPage.COL_REMARK, status_text)

    def _set_cell(self, row: int, col: int, text: str):
        item = self._table.item(row, col)
        if item is None:
            item = QTableWidgetItem(text)
            self._table.setItem(row, col, item)
        else:
            item.setText(text)

        if col in (TasksPage.COL_FILENAME, TasksPage.COL_ENGINE, TasksPage.COL_REMARK):
            item.setToolTip(text)

        if col == TasksPage.COL_STATUS:
            # 状态列由 StatusPillDelegate 负责着色；这里只保留加粗语义
            font = item.font()
            font.setBold(True)
            item.setFont(font)

    def _on_task_progress(self, task_id: str, status_text: str | int | float):
        """保持兼容：仅在非终态下同步数值进度条或非“任务结束”文本到备注列。"""
        if task_id in self._removed_task_ids:
            return
        row = self._task_rows.get(task_id)
        if row is None:
            return
        current_status = self._get_cell_text(row, TasksPage.COL_STATUS)
        data_status = self._task_data.get(task_id, {}).get("status", "")
        if _is_terminal_status(current_status) or _is_terminal_status(data_status):
            return
        if isinstance(status_text, (int, float)) and not isinstance(status_text, bool):
            pct = int(round(status_text))
            if pct == -1 or (0 <= pct <= 100):
                widget = self._ensure_progress_widget(task_id, row)
                widget.update_state(pct, widget.completed_count, current_status or "")
            return
        text = str(status_text or "").strip()
        if not text or text == "任务结束":
            return
        self._set_cell(row, TasksPage.COL_REMARK, str(status_text))

    def _sync_task_rows(self):
        """重新同步 self._task_rows 映射。"""
        self._task_rows.clear()
        for r in range(self._table.rowCount()):
            item = self._table.item(r, TasksPage.COL_FILENAME)
            if item:
                tid = item.data(Qt.ItemDataRole.UserRole)
                if tid:
                    self._task_rows[tid] = r

    def _get_cell_text(self, row: int, col: int) -> str:
        item = self._table.item(row, col)
        return item.text() if item else ""

    # ---------- 双击行定位 / 异常详情与右键菜单 ----------

    def _resolve_task_src_path(self, task_id: str | None) -> str:
        if not task_id:
            return ""
        info = self._task_data.get(task_id, {})
        src_path = info.get("src_path", "")
        if not src_path and hasattr(self._task_queue, "get_task_src_path"):
            src_path = self._task_queue.get_task_src_path(task_id) or ""
            if src_path and task_id in self._task_data:
                self._task_data[task_id]["src_path"] = src_path
        return src_path

    def _on_cell_double_clicked(self, row: int, column: int):
        """双击成功行定位目录；双击失败/跳过/中止行弹出任务详情卡片。"""
        if row < 0 or row >= self._table.rowCount():
            return
        status = self._get_cell_text(row, TasksPage.COL_STATUS)
        if status.startswith("成功"):
            self._locate_task_target(row)
        elif (
            status.startswith("失败")
            or "失败" in status
            or "缺失分卷" in status
            or status.startswith("已跳过")
            or "跳过" in status
            or "中止" in status
        ):
            self._show_task_detail_dialog(row)

    def _show_task_detail_dialog(self, row: int) -> None:
        if row < 0 or row >= self._table.rowCount():
            return
        item_0 = self._table.item(row, TasksPage.COL_FILENAME)
        if not item_0:
            return
        task_id = item_0.data(Qt.ItemDataRole.UserRole)
        filename = item_0.text()
        status = self._get_cell_text(row, TasksPage.COL_STATUS)
        engine = self._get_cell_text(row, TasksPage.COL_ENGINE)
        remark = self._get_cell_text(row, TasksPage.COL_REMARK)
        src_path = self._resolve_task_src_path(task_id)

        dlg = TaskDetailDialog(
            filename=filename,
            status=status,
            src_path=src_path,
            engine=engine,
            remark=remark,
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.retry_requested:
                target_row = self._task_rows.get(task_id, row)
                if 0 <= target_row < self._table.rowCount():
                    self._retry_task(target_row, task_id)
        finally:
            dlg.deleteLater()

    def _locate_task_target(self, row: int):
        if row < 0 or row >= self._table.rowCount():
            return
        item_0 = self._table.item(row, TasksPage.COL_FILENAME)
        if not item_0:
            return
        task_id = item_0.data(Qt.ItemDataRole.UserRole)
        info = self._task_data.get(task_id, {})
        status = self._get_cell_text(row, TasksPage.COL_STATUS)
        remark = self._get_cell_text(row, TasksPage.COL_REMARK)

        if not status.startswith("成功"):
            return

        target_path = info.get("dest_path") or remark
        if not target_path:
            return

        self._open_path_in_explorer(target_path, missing_prefix="目标路径不存在或已被移动")

    def _on_confirm_start_clicked(self) -> None:
        """点击主页右上角「确认开始」主按钮，批量启动全部待开始任务。"""
        if hasattr(self._task_queue, "confirm_pending_tasks"):
            started = self._task_queue.confirm_pending_tasks()
            logger.info(f"用户点击「确认开始」，已启动 {started} 个待开始任务")
        self._update_statistics()

    def _on_row_more_requested(self, row: int, global_pos: QPoint) -> None:
        """点击行尾 ⋯ 悬停按钮，弹出单行任务菜单。"""
        if row < 0 or row >= self._table.rowCount() or self._table.isRowHidden(row):
            return
        self._show_task_row_menu(row, global_pos)

    def _include_skipped_task_as_pending(self, row: int, task_id: str) -> bool:
        """将已跳过任务（非副卷）原地翻转为「待开始」入队，绕过体积与白名单预检。"""
        src_path = self._resolve_task_src_path(task_id)
        if not src_path or not os.path.exists(src_path):
            return False

        filename = os.path.basename(src_path)
        new_task_id = str(uuid.uuid4())[:8]
        if task_id:
            self._removed_task_ids.add(task_id)
        self._task_rows.pop(task_id, None)
        self._task_data.pop(task_id, None)
        self._progress_widgets.pop(task_id, None)

        self._task_rows[new_task_id] = row
        self._task_data[new_task_id] = {
            "src_path": src_path,
            "filename": filename,
            "status": "待开始",
            "engine": "",
            "dest_path": "",
            "remark": "等待确认开始",
            "engine_override": None,
            "output_dir_override": None,
        }

        for col in range(self._table.columnCount()):
            item = self._table.item(row, col)
            if item:
                item.setData(Qt.ItemDataRole.UserRole, new_task_id)

        widget = self._ensure_progress_widget(new_task_id, row)
        widget.update_state(0, 0, "等待确认开始")

        self._set_cell(row, TasksPage.COL_STATUS, "待开始")
        self._set_cell(row, TasksPage.COL_ENGINE, "")
        self._set_cell(row, TasksPage.COL_REMARK, "等待确认开始")
        is_protected = os.path.splitext(src_path)[1].lower() in PROTECTED_ENDPOINT_EXTS
        if is_protected:
            self._task_queue.submit_existing(
                new_task_id, src_path, defer_start=True, allow_protected=True
            )
        else:
            self._task_queue.submit_existing(new_task_id, src_path, defer_start=True)
        self._update_statistics()
        logger.info(f"已将跳过任务纳入待解压 [old={task_id}, new={new_task_id}]: {src_path}")
        return True

    def _on_table_context_menu(self, pos: QPoint):
        """表格右键快捷菜单（单选复用 _show_task_row_menu，多选支持批量确认/纳入/中止/重试/移除）。"""
        row = self._table.rowAt(pos.y())
        if row < 0 or row >= self._table.rowCount():
            return

        sel_model = self._table.selectionModel()
        selected_rows = (
            sorted({idx.row() for idx in sel_model.selectedRows() if not self._table.isRowHidden(idx.row())})
            if sel_model is not None
            else []
        )
        if row not in selected_rows:
            selected_rows = [row]

        global_pos = self._table.viewport().mapToGlobal(pos)
        if len(selected_rows) <= 1:
            self._show_task_row_menu(row, global_pos)
            return

        theme = get_current_theme()
        pending_pairs: list[tuple[int, str]] = []
        includable_pairs: list[tuple[int, str]] = []
        in_progress_ids: list[str] = []
        retryable_pairs: list[tuple[int, str]] = []
        removable_pairs: list[tuple[int, str]] = []

        for r in selected_rows:
            it0 = self._table.item(r, TasksPage.COL_FILENAME)
            if not it0:
                continue
            tid = it0.data(Qt.ItemDataRole.UserRole)
            st = self._get_cell_text(r, TasksPage.COL_STATUS)
            rm = self._get_cell_text(r, TasksPage.COL_REMARK)
            src = self._resolve_task_src_path(tid)
            src_exists = bool(src) and os.path.exists(src)

            if st == "待开始":
                if tid:
                    pending_pairs.append((r, tid))
                    removable_pairs.append((r, tid))
                continue

            is_skipped = ("跳过" in st) and not ("失败" in st or "缺失分卷" in st)
            is_sec_vol = is_skipped and ("非首卷分卷" in st or "非首卷分卷" in rm)
            if is_skipped and (not is_sec_vol) and src_exists:
                includable_pairs.append((r, tid))

            if (not _is_terminal_status(st)) and (
                st in ("正在提取", "验证密码", "排队中", "待确认继续") or "正在" in st
            ):
                if tid:
                    in_progress_ids.append(tid)
            if (
                not is_sec_vol
                and (
                    st.startswith("失败")
                    or "失败" in st
                    or "缺失分卷" in st
                    or "跳过" in st
                    or "中止" in st
                )
                and src_exists
            ):
                retryable_pairs.append((r, tid))
            if _is_terminal_status(st):
                removable_pairs.append((r, tid))

        menu = QMenu(self)
        act_batch_confirm = None
        if pending_pairs:
            act_batch_confirm = menu.addAction(
                glyph_icon(ICON_CHECK, theme.accent, 16),
                f"批量确认开始 ({len(pending_pairs)})",
            )
        act_batch_include = None
        if includable_pairs:
            act_batch_include = menu.addAction(
                glyph_icon(ICON_ADD, theme.accent, 16),
                f"批量纳入待解压 ({len(includable_pairs)})",
            )
        if act_batch_confirm is not None or act_batch_include is not None:
            menu.addSeparator()

        act_batch_abort = menu.addAction(
            glyph_icon(ICON_CANCEL, theme.danger, 16),
            f"批量中止解压 ({len(in_progress_ids)})",
        )
        act_batch_abort.setEnabled(bool(in_progress_ids))

        act_batch_retry = menu.addAction(
            glyph_icon(ICON_REFRESH, theme.text2, 16),
            f"批量重新解压 ({len(retryable_pairs)})",
        )
        act_batch_retry.setEnabled(bool(retryable_pairs))

        menu.addSeparator()

        act_batch_remove = menu.addAction(
            glyph_icon(ICON_CLEAN, theme.danger, 16),
            f"批量从列表中移除 ({len(removable_pairs)})",
        )
        act_batch_remove.setEnabled(bool(removable_pairs))

        chosen = menu.exec(global_pos)
        if not chosen:
            return
        if act_batch_confirm is not None and chosen == act_batch_confirm:
            if hasattr(self._task_queue, "confirm_pending_tasks"):
                self._task_queue.confirm_pending_tasks([tid for _r, tid in pending_pairs])
            self._update_statistics()
        elif act_batch_include is not None and chosen == act_batch_include:
            for r, tid in includable_pairs:
                self._include_skipped_task_as_pending(r, tid)
        elif chosen == act_batch_abort:
            for tid in in_progress_ids:
                self._abort_task(tid)
        elif chosen == act_batch_retry:
            for r, tid in retryable_pairs:
                self._retry_task(r, tid, silent_missing=True)
        elif chosen == act_batch_remove:
            for r, tid in sorted(removable_pairs, key=lambda pair: pair[0], reverse=True):
                self._remove_task_row(r, tid)

    def _show_task_row_menu(self, row: int, global_pos: QPoint) -> None:
        """单行任务操作菜单（表格右键与行尾 ⋯ 悬停按钮共用）。"""
        if row < 0 or row >= self._table.rowCount():
            return
        item_0 = self._table.item(row, TasksPage.COL_FILENAME)
        if not item_0:
            return
        task_id = item_0.data(Qt.ItemDataRole.UserRole)
        info = self._task_data.get(task_id, {})
        status = self._get_cell_text(row, TasksPage.COL_STATUS)
        remark = self._get_cell_text(row, TasksPage.COL_REMARK)
        current_engine_text = self._get_cell_text(row, TasksPage.COL_ENGINE)
        target_path = info.get("dest_path") or (remark if status.startswith("成功") else "")
        src_path = self._resolve_task_src_path(task_id)

        is_pending = status == "待开始"
        is_terminal = _is_terminal_status(status)
        is_in_progress = (not is_terminal) and (not is_pending) and (
            status in ("正在提取", "验证密码", "排队中", "待确认继续") or "正在" in status
        )
        is_skipped = ("跳过" in status) and not ("失败" in status or "缺失分卷" in status)
        is_secondary_vol = is_skipped and ("非首卷分卷" in status or "非首卷分卷" in remark)
        is_detail_row = (
            status.startswith("失败")
            or "失败" in status
            or "缺失分卷" in status
            or status.startswith("已跳过")
            or "跳过" in status
            or "中止" in status
        )

        has_valid_target = bool(target_path and os.path.exists(os.path.normpath(target_path)))
        has_valid_src = bool(src_path and os.path.exists(os.path.normpath(src_path)))

        ov_eng = info.get("engine_override")
        ov_out = info.get("output_dir_override")
        if hasattr(self._task_queue, "get_task_overrides") and task_id:
            try:
                q_eng, q_out = self._task_queue.get_task_overrides(task_id)
                if is_pending:
                    ov_eng, ov_out = q_eng, q_out
                else:
                    if ov_eng is None:
                        ov_eng = q_eng
                    if ov_out is None:
                        ov_out = q_out
            except Exception:
                pass

        theme = get_current_theme()
        menu = QMenu(self)

        act_confirm_one = None
        if is_pending:
            act_confirm_one = menu.addAction(
                glyph_icon(ICON_CHECK, theme.accent, 16), "确认开始此任务"
            )
            menu.addSeparator()

        # 1. 打开所在目录
        act_open = menu.addAction(glyph_icon(ICON_FOLDER, theme.text2, 16), "打开所在目录")
        act_open.setEnabled((not is_pending) and (has_valid_target or has_valid_src))

        # 2. 打开源路径
        act_open_source = menu.addAction(glyph_icon(ICON_FOLDER, theme.text2, 16), "打开源路径")
        act_open_source.setEnabled(has_valid_src)

        # 3. 复制输出路径
        act_copy = menu.addAction(glyph_icon(ICON_FILE, theme.text2, 16), "复制输出路径")
        copy_candidate = target_path or (remark if status.startswith("成功") else "") or src_path
        act_copy.setEnabled((not is_pending) and bool(copy_candidate))

        act_detail = None
        if is_detail_row:
            act_detail = menu.addAction(glyph_icon(ICON_INFO, theme.text2, 16), "查看任务详情")

        act_include_pending = None
        if is_skipped and (not is_secondary_vol) and has_valid_src:
            act_include_pending = menu.addAction(
                glyph_icon(ICON_ADD, theme.accent, 16), "纳入待解压"
            )

        menu.addSeparator()

        # 单任务覆写区：切换引擎解压 / 单独修改输出目录
        can_override_single = has_valid_src and (is_pending or (is_terminal and not is_secondary_vol))
        engine_submenu = QMenu("切换引擎解压", menu)
        engine_submenu.setIcon(glyph_icon(ICON_REFRESH, theme.text2, 16))
        avail_engines = list_available_engines(self._config)
        if avail_engines:
            for etype, _exe_path, display_name in avail_engines:
                is_cur = (ov_eng == etype) or (
                    ov_eng is None and bool(current_engine_text) and display_name == current_engine_text
                )
                label = f"{display_name}（当前）" if is_cur else display_name
                eng_act = engine_submenu.addAction(label)
                eng_act.setCheckable(True)
                eng_act.setChecked(is_cur)
                eng_act.setData(("switch_engine", etype))
        else:
            empty_eng_act = engine_submenu.addAction("未检测到可用引擎")
            empty_eng_act.setEnabled(False)
        engine_submenu.setEnabled(can_override_single and bool(avail_engines))
        engine_submenu.menuAction().setEnabled(can_override_single and bool(avail_engines))
        menu.addMenu(engine_submenu)

        act_override_out = menu.addAction(
            glyph_icon(ICON_FOLDER, theme.text2, 16), "单独修改输出目录..."
        )
        act_override_out.setEnabled(can_override_single)

        act_reset_out = None
        if is_pending and ov_out:
            act_reset_out = menu.addAction(
                glyph_icon(ICON_REFRESH, theme.text2, 16), "恢复默认输出目录"
            )

        menu.addSeparator()

        # 4. 中止解压
        act_abort = menu.addAction(glyph_icon(ICON_CLEAN, theme.danger, 16), "中止解压")
        act_abort.setEnabled(is_in_progress)

        # 5. 重新解压（兼容既有测试：仅失败/非副卷跳过/中止行启用，"成功" 与 "待开始" 保持禁用）
        act_retry = menu.addAction(glyph_icon(ICON_REFRESH, theme.text2, 16), "重新解压")
        can_retry = (not is_pending) and is_detail_row and (not is_secondary_vol) and has_valid_src
        act_retry.setEnabled(can_retry)

        # 6. 从列表中移除（终态或待开始可用，运行中禁用）
        act_remove = menu.addAction(glyph_icon(ICON_CLEAN, theme.danger, 16), "从列表中移除")
        act_remove.setEnabled(is_terminal or is_pending)

        selected_action = menu.exec(global_pos)
        if not selected_action:
            return

        # 阻塞菜单期间行索引或任务状态可能因后台信号/删行而变化，按 task_id 重新校准
        cur_row = self._resolve_row_for_task(task_id, row)
        if cur_row is None:
            return
        cur_status = self._get_cell_text(cur_row, TasksPage.COL_STATUS)
        cur_is_pending = cur_status == "待开始"
        cur_is_terminal = _is_terminal_status(cur_status)

        action_data = selected_action.data()
        if isinstance(action_data, tuple) and len(action_data) == 2 and action_data[0] == "switch_engine":
            chosen_etype = action_data[1]
            if cur_is_pending:
                self._task_queue.set_task_overrides(task_id, engine_override=chosen_etype)
                if task_id in self._task_data:
                    self._task_data[task_id]["engine_override"] = chosen_etype
                self._update_statistics()
            elif cur_is_terminal:
                self._retry_task(cur_row, task_id, engine_override=chosen_etype)
            return

        if act_confirm_one is not None and selected_action == act_confirm_one:
            if cur_is_pending and hasattr(self._task_queue, "confirm_pending_tasks"):
                self._task_queue.confirm_pending_tasks([task_id])
            self._update_statistics()

        elif selected_action == act_open:
            if has_valid_target:
                self._open_path_in_explorer(target_path, missing_prefix="目标路径不存在或已被移动")
            elif has_valid_src:
                self._open_path_in_explorer(src_path, missing_prefix="源路径不存在或已被移动")

        elif selected_action == act_open_source:
            if has_valid_src:
                self._open_path_in_explorer(src_path, missing_prefix="源路径不存在或已被移动")

        elif selected_action == act_copy:
            QGuiApplication.clipboard().setText(copy_candidate)
            logger.info(f"已复制路径到剪贴板: {copy_candidate}")

        elif act_detail is not None and selected_action == act_detail:
            self._show_task_detail_dialog(cur_row)

        elif act_include_pending is not None and selected_action == act_include_pending:
            self._include_skipped_task_as_pending(cur_row, task_id)

        elif selected_action == act_override_out:
            if not (cur_is_pending or cur_is_terminal):
                return
            initial_dir = ov_out or (os.path.dirname(src_path) if src_path else "")
            chosen_dir = QFileDialog.getExistingDirectory(
                self, "选择此任务的独立输出目录", initial_dir
            )
            if not chosen_dir:
                return
            cur_row = self._resolve_row_for_task(task_id, cur_row)
            if cur_row is None:
                return
            cur_status = self._get_cell_text(cur_row, TasksPage.COL_STATUS)
            clean_dir = os.path.normpath(os.path.abspath(chosen_dir))
            if cur_status == "待开始":
                self._task_queue.set_task_overrides(task_id, output_dir_override=clean_dir)
                if task_id in self._task_data:
                    self._task_data[task_id]["output_dir_override"] = clean_dir
                self._update_statistics()
            elif _is_terminal_status(cur_status):
                self._retry_task(cur_row, task_id, output_dir_override=clean_dir)

        elif act_reset_out is not None and selected_action == act_reset_out:
            if cur_is_pending:
                self._task_queue.set_task_overrides(task_id, output_dir_override=None)
                if task_id in self._task_data:
                    self._task_data[task_id]["output_dir_override"] = None
                self._update_statistics()

        elif selected_action == act_abort:
            self._abort_task(task_id)

        elif selected_action == act_retry:
            if cur_is_terminal:
                self._retry_task(cur_row, task_id)

        elif selected_action == act_remove:
            if cur_is_terminal or cur_is_pending:
                self._remove_task_row(cur_row, task_id)

    def _abort_task(self, task_id: str):
        """中止指定的任务并关闭该任务关联的活跃/排队模态弹窗。"""
        logger.info(f"UI 触发中止任务: {task_id}")
        self._task_queue.abort_task(task_id)
        self._dismiss_modal_for_task(task_id)

    def _resolve_row_for_task(self, task_id: str | None, fallback_row: int) -> int | None:
        """按 task_id 动态解析最新表格行号（兼容直接 insertRow 未写 _task_rows 的测试场景）。"""
        if task_id:
            if task_id in self._removed_task_ids:
                return None
            mapped = self._task_rows.get(task_id)
            if mapped is not None and 0 <= mapped < self._table.rowCount():
                return mapped
            for r in range(self._table.rowCount()):
                it = self._table.item(r, TasksPage.COL_FILENAME)
                if it is not None and it.data(Qt.ItemDataRole.UserRole) == task_id:
                    return r
        if 0 <= fallback_row < self._table.rowCount():
            return fallback_row
        return None

    def _retry_task(
        self,
        row: int,
        task_id: str,
        *,
        silent_missing: bool = False,
        engine_override=_UNSET,
        output_dir_override=_UNSET,
    ) -> bool:
        """重新解压任务（支持单任务引擎与输出目录覆写，未显式传入时继承既有覆写）。"""
        resolved_row = self._resolve_row_for_task(task_id, row)
        if resolved_row is None:
            return False
        row = resolved_row
        src_path = self._resolve_task_src_path(task_id)
        if not src_path or not os.path.exists(src_path):
            if not silent_missing:
                QMessageBox.warning(self, "错误", f"源文件不存在，无法重新解压:\n{src_path}")
            return False

        filename = os.path.basename(src_path)

        prev_data = self._task_data.get(task_id, {})
        q_eng, q_out = (None, None)
        if task_id and hasattr(self._task_queue, "get_task_overrides"):
            try:
                q_eng, q_out = self._task_queue.get_task_overrides(task_id)
            except Exception:
                q_eng, q_out = (None, None)

        if engine_override is _UNSET:
            eff_engine_override = prev_data.get("engine_override")
            if eff_engine_override is None:
                eff_engine_override = q_eng
        else:
            eff_engine_override = engine_override

        if output_dir_override is _UNSET:
            eff_output_dir_override = prev_data.get("output_dir_override")
            if eff_output_dir_override is None:
                eff_output_dir_override = q_out
        else:
            eff_output_dir_override = output_dir_override

        if isinstance(eff_output_dir_override, str):
            eff_output_dir_override = eff_output_dir_override.strip() or None

        new_task_id = str(uuid.uuid4())[:8]
        if task_id:
            self._removed_task_ids.add(task_id)
        self._task_rows.pop(task_id, None)
        self._task_data.pop(task_id, None)
        self._progress_widgets.pop(task_id, None)

        eff_engine_name = (
            get_engine_display_name(eff_engine_override) if eff_engine_override is not None else ""
        )
        if eff_output_dir_override:
            remark_msg = f"预设输出至: {eff_output_dir_override}"
        elif eff_engine_override is not None:
            remark_msg = f"切换引擎 ({eff_engine_name}) 重新解压..."
        else:
            remark_msg = "准备重新解压..."

        self._task_rows[new_task_id] = row
        self._task_data[new_task_id] = {
            "src_path": src_path,
            "filename": filename,
            "status": "排队中",
            "engine": eff_engine_name,
            "dest_path": "",
            "remark": remark_msg,
            "engine_override": eff_engine_override,
            "output_dir_override": eff_output_dir_override,
        }

        for col in range(self._table.columnCount()):
            item = self._table.item(row, col)
            if item:
                item.setData(Qt.ItemDataRole.UserRole, new_task_id)

        widget = self._ensure_progress_widget(new_task_id, row)
        widget.update_state(0, 0, remark_msg)

        self._set_cell(row, TasksPage.COL_STATUS, "排队中")
        self._set_cell(row, TasksPage.COL_ENGINE, eff_engine_name)
        self._set_cell(row, TasksPage.COL_REMARK, remark_msg)
        is_protected = os.path.splitext(src_path)[1].lower() in PROTECTED_ENDPOINT_EXTS
        if eff_engine_override is None and eff_output_dir_override is None and not is_protected:
            self._task_queue.submit_existing(new_task_id, src_path)
        else:
            kwargs: dict = {
                "defer_start": False,
                "engine_override": eff_engine_override,
                "output_dir_override": eff_output_dir_override,
            }
            if is_protected:
                kwargs["allow_protected"] = True
            self._task_queue.submit_existing(new_task_id, src_path, **kwargs)
        self._update_statistics()
        logger.info(f"任务已重新提交入队 [old={task_id}, new={new_task_id}]: {src_path}")
        return True

    def _on_retry_failed_clicked(self) -> None:
        """一键重试列表中所有失败/中止任务。"""
        targets: list[tuple[int, str]] = []
        for r in range(self._table.rowCount()):
            st = self._get_cell_text(r, TasksPage.COL_STATUS)
            if st.startswith("失败") or "失败" in st or "缺失分卷" in st or "中止" in st:
                it0 = self._table.item(r, TasksPage.COL_FILENAME)
                tid = it0.data(Qt.ItemDataRole.UserRole) if it0 else ""
                if tid:
                    targets.append((r, tid))
        if not targets:
            return
        retried = 0
        for r, tid in targets:
            if self._retry_task(r, tid, silent_missing=True):
                retried += 1
        if retried == 0:
            QMessageBox.information(self, "提示", "没有可重试的失败任务（源文件可能已移动或删除）。")
        else:
            logger.info(f"批量重试失败任务完成，共重新提交 {retried} 个任务")

    def _on_abort_all_clicked(self) -> None:
        """一键中止全部正在进行与排队中的任务。"""
        logger.info("UI 触发全部中止")
        self._dismiss_modal_for_task(None)
        if hasattr(self._task_queue, "abort_all"):
            self._task_queue.abort_all()

    def _remove_task_row(self, row: int, task_id: str):
        """从表格中移除单行任务；若为待开始同步清理待开始队列，若运行中则防御性先中止任务。"""
        row_status = self._get_cell_text(row, TasksPage.COL_STATUS) if 0 <= row < self._table.rowCount() else ""
        data_status = self._task_data.get(task_id, {}).get("status", "")
        is_pending = (
            row_status == "待开始"
            or data_status == "待开始"
            or (
                bool(task_id)
                and hasattr(self._task_queue, "is_pending_confirm")
                and self._task_queue.is_pending_confirm(task_id)
            )
        )
        if task_id and is_pending:
            if hasattr(self._task_queue, "remove_pending_task"):
                self._task_queue.remove_pending_task(task_id)
        elif task_id and not (_is_terminal_status(row_status) or _is_terminal_status(data_status)):
            logger.info(f"移除非终态任务前防御性中止: {task_id} (status={row_status or data_status})")
            if hasattr(self._task_queue, "abort_task"):
                self._task_queue.abort_task(task_id)

        if task_id:
            self._removed_task_ids.add(task_id)
            self._dismiss_modal_for_task(task_id)

        self._task_rows.pop(task_id, None)
        self._task_data.pop(task_id, None)
        widget = self._progress_widgets.pop(task_id, None)
        if widget is not None:
            widget.stop_animation()
        if 0 <= row < self._table.rowCount():
            self._table.removeRow(row)
        self._sync_task_rows()
        self._update_statistics()
        logger.info(f"已从任务列表中移除: {task_id}")

    # ---------- 底部状态统计栏 ----------

    def _update_statistics(self):
        """刷新底部状态统计栏数据、右上角确认开始按钮与任务空态。"""
        total = self._table.rowCount()
        success = 0
        failed = 0
        in_progress = 0
        skipped = 0
        for r in range(total):
            st = self._get_cell_text(r, TasksPage.COL_STATUS)
            if not st:
                continue
            if st.startswith("成功"):
                success += 1
            elif st.startswith("失败") or "失败" in st or "缺失分卷" in st or "中止" in st:
                failed += 1
            elif "跳过" in st:
                skipped += 1
            elif st in ("待开始", "正在提取", "验证密码", "排队中", "待确认继续") or "正在" in st:
                in_progress += 1

        pending_count = (
            self._task_queue.pending_confirm_count()
            if hasattr(self._task_queue, "pending_confirm_count")
            else 0
        )
        auto_confirm = bool(self._config.get("auto_confirm_extract", True))

        self._lbl_stats.setText(f"共 {total} 个任务")
        self.tasks_page.status_bar.set_counts(total, success, failed, in_progress, skipped)
        self.tasks_page.update_confirm_start_state(pending_count, auto_confirm)
        self.tasks_page.btn_retry_failed.setEnabled(failed > 0)
        self.tasks_page.btn_abort_all.setEnabled(in_progress > 0)
        self.tasks_page.drop_card.set_compact(total > 0)
        self.tasks_page.apply_status_filter()

    def _on_clean_finished_clicked(self):
        """点击 [清空已完成]：清理表格中所有“成功”或“已跳过”的行。"""
        cleaned_count = 0
        for r in range(self._table.rowCount() - 1, -1, -1):
            item_status = self._table.item(r, TasksPage.COL_STATUS)
            if item_status:
                st = item_status.text()
                if st.startswith("成功") or "跳过" in st:
                    item_0 = self._table.item(r, TasksPage.COL_FILENAME)
                    if item_0:
                        tid = item_0.data(Qt.ItemDataRole.UserRole)
                        if tid:
                            self._removed_task_ids.add(tid)
                        self._task_rows.pop(tid, None)
                        self._task_data.pop(tid, None)
                        widget = self._progress_widgets.pop(tid, None)
                        if widget is not None:
                            widget.stop_animation()
                    self._table.removeRow(r)
                    cleaned_count += 1
        self._sync_task_rows()
        self._update_statistics()
        logger.info(f"清空已完成任务，共清理 {cleaned_count} 条记录")

    # ---------- 统一 FIFO 模态交互队列（密码 + 嵌套确认串行防重入 exec，自动回收僵尸弹窗） ----------

    def _is_task_inactive_for_modal(self, task_id: str) -> bool:
        if self._is_closing or task_id in self._removed_task_ids:
            return True
        if hasattr(self._task_queue, "is_aborted") and self._task_queue.is_aborted(task_id):
            return True
        data_status = self._task_data.get(task_id, {}).get("status", "")
        if _is_terminal_status(data_status):
            return True
        return False

    def _dismiss_modal_for_task(self, task_id: str | None = None) -> None:
        """清理指定任务（或全部任务）排队中的模态项，并对关联的当前活跃对话框调用 reject() 防僵尸弹窗。"""
        kept: deque[tuple[str, str, tuple]] = deque()
        dropped: list[tuple[str, str, tuple]] = []
        while self._modal_queue:
            item = self._modal_queue.popleft()
            if task_id is None or item[1] == task_id:
                dropped.append(item)
            else:
                kept.append(item)
        self._modal_queue = kept

        if task_id is None:
            self._pending_nested_confirms.clear()
        else:
            self._pending_nested_confirms = deque(
                entry for entry in self._pending_nested_confirms if entry[0] != task_id
            )

        for kind, tid, _payload in dropped:
            if kind == "nested_confirm":
                if hasattr(self._task_queue, "supply_nested_confirm"):
                    self._task_queue.supply_nested_confirm(tid, "cancel")
            elif kind in ("password_needed", "password_wrong"):
                self._task_queue.supply_password(tid, None)

        if self._active_modal_dialog is not None and (
            task_id is None or self._active_modal_task_id == task_id
        ):
            dlg = self._active_modal_dialog
            try:
                dlg.reject()
            except RuntimeError:
                pass

    def _on_nested_limit_reached(self, task_id: str, filename: str, total_extract_count: int):
        """嵌套解压达到上限阈值：加入统一 FIFO 队列并串行弹窗确认。"""
        if self._is_task_inactive_for_modal(task_id):
            if hasattr(self._task_queue, "supply_nested_confirm"):
                self._task_queue.supply_nested_confirm(task_id, "cancel")
            return
        entry = (task_id, filename, int(total_extract_count))
        self._pending_nested_confirms.append(entry)
        self._modal_queue.append(("nested_confirm", task_id, entry))
        self._drain_modal_queue()

    def _drain_nested_confirm_queue(self):
        """向后兼容入口：委托统一 FIFO 模态队列串行消费。"""
        self._drain_modal_queue()

    def _on_password_needed(self, task_id: str, archive_name: str):
        """需要输入密码：加入统一 FIFO 模态队列，避免多任务并发重入 exec()。"""
        if self._is_task_inactive_for_modal(task_id):
            self._task_queue.supply_password(task_id, None)
            return
        self._modal_queue.append(("password_needed", task_id, (archive_name,)))
        self._drain_modal_queue()

    def _on_password_wrong(self, task_id: str):
        """密码错误：加入统一 FIFO 模态队列，再次请求输入。"""
        if self._is_task_inactive_for_modal(task_id):
            self._task_queue.supply_password(task_id, None)
            return
        self._modal_queue.append(("password_wrong", task_id, ()))
        self._drain_modal_queue()

    def _drain_modal_queue(self):
        """统一串行消费密码框、嵌套确认框与更新弹窗队列，保证同一时刻最多打开 1 个模态对话框。"""
        if self._modal_dialog_open:
            return
        self._modal_dialog_open = True
        staged_exe_to_apply: Path | None = None
        try:
            while self._modal_queue:
                kind, task_id, payload = self._modal_queue.popleft()
                if kind == "nested_confirm" and self._pending_nested_confirms:
                    try:
                        self._pending_nested_confirms.remove(payload)
                    except ValueError:
                        pass

                if kind == "nested_confirm":
                    filename, total_count = payload[1], payload[2]
                    if self._is_task_inactive_for_modal(task_id):
                        logger.info(f"[{task_id}] 任务已中止或进入终态，跳过嵌套确认弹窗")
                        if hasattr(self._task_queue, "supply_nested_confirm"):
                            self._task_queue.supply_nested_confirm(task_id, "cancel")
                        continue

                    logger.info(f"[{task_id}] 弹出嵌套解压确认弹窗: {filename} (已完成 {total_count} 次)")
                    dlg = NestedLimitConfirmDialog(filename, total_count, parent=self)
                    self._nested_dialog_open = True
                    self._active_modal_dialog = dlg
                    self._active_modal_task_id = task_id
                    try:
                        dlg.exec()
                    finally:
                        self._nested_dialog_open = False
                        if self._active_modal_dialog is dlg:
                            self._active_modal_dialog = None
                            self._active_modal_task_id = None

                    choice = "cancel" if self._is_task_inactive_for_modal(task_id) else dlg.get_choice()
                    logger.info(f"[{task_id}] 用户嵌套确认选择: {choice}")
                    if hasattr(self._task_queue, "supply_nested_confirm"):
                        self._task_queue.supply_nested_confirm(task_id, choice)

                elif kind in ("password_needed", "password_wrong"):
                    if self._is_task_inactive_for_modal(task_id):
                        logger.info(f"[{task_id}] 任务已中止或进入终态，跳过密码弹窗")
                        self._task_queue.supply_password(task_id, None)
                        continue

                    is_retry = (kind == "password_wrong")
                    if is_retry:
                        task_info = self._task_data.get(task_id, {})
                        archive_name = task_info.get("filename", "未知文件")
                        logger.info(f"[{task_id}] 密码错误，弹出重试密码框")
                    else:
                        archive_name = payload[0]
                        logger.info(f"[{task_id}] 弹出密码输入框: {archive_name}")

                    dlg = PasswordInputDialog(archive_name, is_retry=is_retry, parent=self)
                    self._active_modal_dialog = dlg
                    self._active_modal_task_id = task_id
                    try:
                        res = dlg.exec()
                    finally:
                        if self._active_modal_dialog is dlg:
                            self._active_modal_dialog = None
                            self._active_modal_task_id = None

                    if self._is_task_inactive_for_modal(task_id):
                        self._task_queue.supply_password(task_id, None)
                        continue
                    if res == QDialog.DialogCode.Accepted:
                        pwd = dlg.get_password()
                        if pwd:
                            self._task_queue.supply_password(task_id, pwd)
                            continue
                    self._task_queue.supply_password(task_id, None)

                elif kind == "update_dialog":
                    if self._is_closing:
                        continue
                    info = payload[0]
                    mirror_prefix = str(self._config.get("update_mirror_prefix", "") or "").strip()
                    dlg = UpdateDialog(info, mirror_prefix=mirror_prefix, parent=self)
                    self._active_modal_dialog = dlg
                    self._active_modal_task_id = task_id
                    try:
                        res = dlg.exec()
                    finally:
                        if self._active_modal_dialog is dlg:
                            self._active_modal_dialog = None
                            self._active_modal_task_id = None

                    if (
                        not self._is_closing
                        and res == QDialog.DialogCode.Accepted
                        and dlg.staged_exe_path is not None
                    ):
                        staged_exe_to_apply = dlg.staged_exe_path
                        break

                elif kind == "update_notice":
                    if self._is_closing:
                        continue
                    notice_mode, notice_detail = payload
                    dlg = UpdateNoticeDialog(
                        mode=notice_mode,
                        detail=notice_detail,
                        parent=self,
                    )
                    self._active_modal_dialog = dlg
                    self._active_modal_task_id = task_id
                    try:
                        dlg.exec()
                    finally:
                        if self._active_modal_dialog is dlg:
                            self._active_modal_dialog = None
                            self._active_modal_task_id = None
        finally:
            self._modal_dialog_open = False
            self._nested_dialog_open = False

        if staged_exe_to_apply is not None and not self._is_closing:
            self._execute_self_update(staged_exe_to_apply)

    # ---------- 菜单与动作事件 ----------

    def _on_clear_cache_clicked(self):
        logger.info("用户点击「清空缓存」")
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
            self, "确认清空", "确定要清除所有沙箱临时文件吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        count = self._sandbox_mgr.clean_all()
        QMessageBox.information(self, "完成", f"已清空 {count} 个临时沙箱目录")

    def _on_password_mgr_clicked(self):
        logger.info("切换到「密码管理」页面")
        pwd_idx = self.stack.indexOf(self.passwords_page)
        self.nav.set_current_index(pwd_idx)
        self.passwords_page.refresh_table()
        self.stack.setCurrentIndex(pwd_idx)

    def _on_delete_source_toggled(self, checked: bool):
        self._config.set("delete_source_after_extract", checked)
        self._config.save()
        logger.info(f"源文件自动删除快捷开关变更为: {checked}")
        if hasattr(self, "settings_page"):
            self.settings_page.sync_delete_source_from_config()

    def _on_settings_clicked(self):
        logger.info("切换到「全局设置」页面")
        settings_idx = self.stack.indexOf(self.settings_page)
        self.nav.set_current_index(settings_idx)
        self.settings_page.reload_from_config()
        self.stack.setCurrentIndex(settings_idx)

    def _on_settings_page_changed(self, key: str):
        """响应设置页的数据修改。"""
        if self._is_closing:
            return
        if key in (
            "default_engine",
            "max_workers",
            "bandizip_path",
            "winrar_path",
            "sevenzip_path",
            "reset_defaults",
            "flush",
        ):
            self._task_queue.reload_config()
        if key in ("delete_source_after_extract", "delete_source_mode", "reset_defaults", "flush"):
            is_del = bool(self._config.get("delete_source_after_extract", False))
            self._cb_delete_source.blockSignals(True)
            self._cb_delete_source.setChecked(is_del)
            self._cb_delete_source.blockSignals(False)
        if key in ("enable_watch_folder", "watch_folder_path", "reset_defaults", "flush"):
            self._sync_watch_folder()
        if key in ("max_green_cells", "reset_defaults", "flush"):
            max_cells = int(self._config.get("max_green_cells", 5) or 5)
            for widget in self._progress_widgets.values():
                widget.set_max_green_cells(max_cells)
        if key in (
            "custom_wallpaper_path",
            "custom_wallpaper_mask_opacity",
            "theme",
            "reset_defaults",
            "flush",
        ):
            self.shell.invalidate_background()
        if key in ("auto_confirm_extract", "reset_defaults", "flush"):
            self._update_statistics()

    # ---------- 在线更新编排与四道业务安全守卫 ----------

    def _should_auto_check_update(self) -> bool:
        """仅在用户开启自动更新且非自动化/无头测试环境时允许启动静默检查。"""
        if not bool(self._config.get("auto_check_update", True)):
            return False
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return False
        return True

    def _start_auto_update_check(self) -> None:
        """启动延迟后的静默后台更新检查（遵守 12h 节流与忽略版本过滤）。"""
        if self._is_closing or self._auto_update_checking or self._manual_update_checking:
            return
        self._start_update_check(manual=False)

    def _on_manual_check_update(self) -> None:
        """设置页点击「检查更新」触发强制检查（忽略 12h 节流与忽略版本过滤）。"""
        if self._is_closing or self._manual_update_checking:
            return
        self._start_update_check(manual=True)

    def _start_update_check(self, *, manual: bool) -> None:
        if manual:
            self._manual_update_checking = True
            if hasattr(self, "settings_page"):
                self.settings_page.set_update_checking(True)
        else:
            self._auto_update_checking = True

        mirror_prefix = str(self._config.get("update_mirror_prefix", "") or "").strip()

        def _worker() -> None:
            import core.updater as updater_mod

            try:
                info = updater_mod.check_for_updates(
                    force=manual,
                    mirror_prefix=mirror_prefix,
                )
                try:
                    self._update_check_done.emit(manual, info, "")
                except RuntimeError:
                    pass
            except Exception as exc:
                try:
                    self._update_check_done.emit(manual, None, str(exc) or "网络请求异常")
                except RuntimeError:
                    pass

        threading.Thread(
            target=_worker,
            name="ShellBreaker-UpdateCheck",
            daemon=True,
        ).start()

    def _on_update_check_done(self, is_manual: bool, info, err_msg: str) -> None:
        if is_manual:
            self._manual_update_checking = False
            if hasattr(self, "settings_page"):
                self.settings_page.set_update_checking(False)
        else:
            self._auto_update_checking = False

        if self._is_closing:
            return

        if err_msg:
            if is_manual:
                self._enqueue_update_notice("error", err_msg)
            else:
                logger.debug(f"启动静默检查更新失败（已忽略）: {err_msg}")
            return

        if info is None:
            self._latest_release_info = None
            if hasattr(self, "nav"):
                self.nav.set_update_badge(False)
            if is_manual:
                self._enqueue_update_notice("up_to_date")
            return

        self._latest_release_info = info
        if hasattr(self, "nav"):
            self.nav.set_update_badge(True, info.version)

        if is_manual:
            self._enqueue_update_dialog(info)
            return

        ignored_ver = str(self._config.get("ignored_update_version", "") or "").strip().lstrip("vV")
        if str(info.version).strip().lstrip("vV") == ignored_ver and ignored_ver:
            logger.info(f"新版本 v{info.version} 已被用户忽略，仅保留导航栏徽标提示")
            return
        self._enqueue_update_dialog(info)

    def _enqueue_update_dialog(self, info) -> None:
        """通过统一 FIFO 模态队列展示 UpdateDialog，避免与密码/嵌套弹窗重入堆叠。"""
        if isinstance(self._active_modal_dialog, UpdateDialog):
            return
        for kind, _tid, _payload in self._modal_queue:
            if kind == "update_dialog":
                return
        self._modal_queue.append(("update_dialog", "__update__", (info,)))
        self._drain_modal_queue()

    def _enqueue_update_notice(self, mode: str, detail: str = "") -> None:
        """通过统一 FIFO 模态队列展示无边框 UpdateNoticeDialog，替代原生 QMessageBox。"""
        if isinstance(self._active_modal_dialog, UpdateNoticeDialog):
            return
        for kind, _tid, _payload in self._modal_queue:
            if kind == "update_notice":
                return
        self._modal_queue.append(("update_notice", "__update_notice__", (mode, detail)))
        self._drain_modal_queue()

    def _has_active_work_for_update(self) -> bool:
        """检查任务队列或监听目录缓冲是否存在未完成工作。"""
        has_tasks = (
            bool(self._task_queue.has_unfinished_work())
            if hasattr(self._task_queue, "has_unfinished_work")
            else False
        )
        watch_svc = getattr(self, "watch_service", None)
        has_pending_watch = (
            bool(watch_svc.has_pending_files())
            if (watch_svc is not None and hasattr(watch_svc, "has_pending_files"))
            else False
        )
        return has_tasks or has_pending_watch

    def _maybe_trigger_deferred_update(self) -> None:
        """当延迟更新已登记且全部任务与监听缓冲归零时，提示一键重启更新。"""
        if self._is_closing or self._deferred_update_exe is None or self._deferred_update_prompted:
            return
        if self._has_active_work_for_update():
            return
        self._deferred_update_prompted = True
        QTimer.singleShot(150, self._prompt_deferred_update)

    def _prompt_deferred_update(self) -> None:
        if self._is_closing or self._deferred_update_exe is None:
            return
        if self._has_active_work_for_update():
            self._deferred_update_prompted = False
            return
        staged_exe = self._deferred_update_exe
        if not Path(staged_exe).exists():
            self._deferred_update_exe = None
            return

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("任务已全部完成")
        box.setText("当前所有解压任务均已完成，是否立即重启并完成新版本更新？")
        btn_now = box.addButton("立即重启更新", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("稍后", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_now)
        box.exec()

        self._deferred_update_exe = None
        if box.clickedButton() == btn_now:
            self._execute_self_update(Path(staged_exe))

    def _stop_single_instance_bridge(self) -> None:
        """释放本地单实例命名管道，确保新进程顺利接管。"""
        bridge = self._single_instance_bridge
        if bridge is None:
            app = QApplication.instance()
            if app is not None:
                bridge = (
                    getattr(app, "_single_instance_bridge", None)
                    or getattr(app, "single_instance_bridge", None)
                    or app.property("single_instance_bridge")
                )
        if bridge is not None and hasattr(bridge, "stop_server"):
            try:
                bridge.stop_server()
            except Exception as exc:
                logger.warning(f"关闭单实例 IPC 服务失败: {exc}")

    def _execute_self_update(self, staged_exe: Path) -> bool:
        """执行自替换更新前的四道业务安全守卫与原子交接。"""
        import core.updater as updater_mod

        staged_path = Path(staged_exe)

        # ---- 守卫 1：运行模式与自更新权限检查 ----
        ok, reason = updater_mod.can_apply_self_update()
        if not ok:
            QMessageBox.information(
                self,
                "无法自动替换",
                reason or "当前运行模式不支持自动替换更新。",
            )
            return False

        # ---- 守卫 2：活跃任务与监听缓冲守卫 ----
        if self._has_active_work_for_update():
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("当前有未完成的任务")
            box.setText(
                "当前仍有正在执行的解压任务或监听目录等待稳定的文件。\n"
                "建议等待当前任务完成后再重启更新，以避免中断解压与临时沙箱。"
            )
            btn_defer = box.addButton(
                "待当前任务完成后再更新", QMessageBox.ButtonRole.AcceptRole
            )
            btn_abort = box.addButton(
                "中止全部任务并立即更新", QMessageBox.ButtonRole.DestructiveRole
            )
            box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_defer)
            box.exec()

            clicked = box.clickedButton()
            if clicked == btn_defer:
                self._deferred_update_exe = staged_path
                self._deferred_update_prompted = False
                logger.info(f"用户选择待当前任务完成后再更新: {staged_path}")
                return False
            if clicked == btn_abort:
                logger.info("用户确认中止全部任务并立即应用更新")
                self._dismiss_modal_for_task(None)
                if hasattr(self._task_queue, "abort_all"):
                    self._task_queue.abort_all()
            else:
                return False

        # ---- 守卫 3：监听停机、设置落盘与重命名事务自愈守卫 ----
        watch_svc = getattr(self, "watch_service", None)
        was_watching = bool(
            watch_svc is not None
            and hasattr(watch_svc, "is_running")
            and watch_svc.is_running()
        )
        if watch_svc is not None and hasattr(watch_svc, "stop"):
            watch_svc.stop()

        if hasattr(self, "settings_page"):
            try:
                self.settings_page.flush()
            except Exception as exc:
                logger.warning(f"更新前保存设置失败: {exc}")

        try:
            recovered = core_sandbox.recover_interrupted_renames()
            if recovered:
                logger.info(f"更新前重命名事务自愈：已归还 {recovered} 个伪装原文件名")
        except Exception as exc:
            logger.warning(f"更新前重命名事务自愈检查异常: {exc}")

        # ---- 守卫 4：拉起替换进程（UAC 取消可无损恢复）-> 成功后释放管道与日志锁并退出 ----
        try:
            updater_mod.apply_self_update_and_relaunch(staged_path)
        except updater_mod.UpdateError as exc:
            logger.warning(f"应用自更新未完成（已保持当前进程运行）: {exc}")
            if was_watching:
                self._sync_watch_folder()
            QMessageBox.warning(
                self,
                "更新已取消",
                f"未能完成自动更新：{exc}",
            )
            return False
        except Exception as exc:
            logger.exception(f"应用自更新发生未预期异常: {exc}")
            if was_watching:
                self._sync_watch_folder()
            QMessageBox.warning(
                self,
                "更新失败",
                f"应用更新时发生错误：{exc}",
            )
            return False

        self._stop_single_instance_bridge()
        logging.shutdown()
        os._exit(0)
        return True
