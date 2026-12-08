"""左侧导航 (NavigationView)。

216px 展开 / 48px 图标栏（窗口宽度 < 1008 时折叠）；
选中项采用 Win11 Fluent 圆角胶囊底色 + 左侧 3×16px 强调色短竖条。
"""
from __future__ import annotations

import weakref

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

from core.version import __version__
from ui.theme.icons import (
    ICON_HISTORY,
    ICON_KEY,
    ICON_MENU,
    ICON_SETTINGS,
    ICON_TASK,
    app_icon_pixmap,
    glyph_icon,
)
from ui.theme.theme_manager import get_current_theme, get_theme_notifier, repolish
from ui.theme.tokens import NAV_COLLAPSED_WIDTH, NAV_WIDTH
from ui.widgets.action_button import SpacedPushButton


class _UpdateDot(QWidget):
    """小巧克制的主题强调色圆点徽标（纯 PySide6 自绘，兼容浅/深色与莫奈主题）。"""

    def __init__(self, diameter: int = 7, parent: QWidget | None = None):
        super().__init__(parent)
        self._diameter = int(diameter)
        self.setFixedSize(self._diameter + 2, self._diameter + 2)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        theme = get_current_theme()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.accent))
        r = self._diameter / 2.0
        painter.drawEllipse(QPointF(self.width() / 2.0, self.height() / 2.0), r, r)
        painter.end()


class _NavToggleButton(QPushButton):
    """侧边栏汉堡折叠按钮：悬停/按下绘制左右内缩 5px、圆角 6px 胶囊背景。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._hovered = False
        self._collapsed = False

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        self.setProperty("collapsed", "true" if collapsed else "false")
        repolish(self)
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(32, 36)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        theme = get_current_theme()
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        pressed = bool(opt.state & QStyle.StateFlag.State_Sunken)
        hovered = self._hovered or bool(opt.state & QStyle.StateFlag.State_MouseOver)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        pill_rect = QRectF(
            5.0,
            2.0,
            max(0.0, float(self.width()) - 10.0),
            max(0.0, float(self.height()) - 4.0),
        )
        bg_hex = theme.nav_checked if pressed else (theme.nav_hover if hovered else "")
        if bg_hex:
            bg_color = QColor(bg_hex)
            if bg_color.isValid():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg_color)
                painter.drawRoundedRect(pill_rect, 6.0, 6.0)

        icon_sz = 16
        ix = (self.width() - icon_sz) // 2 if self._collapsed else 16
        iy = (self.height() - icon_sz) // 2
        icon_mode = QIcon.Mode.Normal if self.isEnabled() else QIcon.Mode.Disabled
        self.icon().paint(
            painter,
            QRect(ix, iy, icon_sz, icon_sz),
            Qt.AlignmentFlag.AlignCenter,
            icon_mode,
        )
        painter.end()


class NavItem(SpacedPushButton):
    """导航条目：Win11 Fluent 圆角胶囊底色 + 左侧 3×16px 短指示条 + 图标 + 文本 + 可选徽标圆点。"""

    def __init__(self, text: str, glyph: str, parent: QWidget | None = None):
        super().__init__(text, parent, gap=9, left_align=True)
        self._glyph = glyph
        self._text = text
        self._collapsed = False
        self._hovered = False
        self._has_badge = False
        self._badge_tooltip = ""
        self.setObjectName("NavItem")
        self.setCheckable(True)
        self.setFixedHeight(40)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setIconSize(QSize(16, 16))
        # 不参与 Tab 焦点链，避免出现焦点描边破坏选中态视觉
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.toggled.connect(lambda _checked=False: self._apply_icon())
        self._apply_icon()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(32, 40)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def _apply_icon(self) -> None:
        theme = get_current_theme()
        color = theme.accent if self.isChecked() else theme.text2
        self.setIcon(glyph_icon(self._glyph, color, 16))

    def _sync_tooltip(self) -> None:
        if self._has_badge and self._badge_tooltip:
            self.setToolTip(self._badge_tooltip)
        else:
            self.setToolTip(self._text if self._collapsed else "")

    def set_badge(self, visible: bool, tooltip: str = "") -> None:
        self._has_badge = bool(visible)
        self._badge_tooltip = str(tooltip or "").strip()
        self._sync_tooltip()
        self.update()

    def has_badge(self) -> bool:
        return self._has_badge

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        self.setText("" if collapsed else self._text)
        self._sync_tooltip()
        self.setAccessibleName(self._text)
        self.setProperty("collapsed", "true" if collapsed else "false")
        repolish(self)
        self.update()

    def setChecked(self, checked: bool):  # noqa: N802 - Qt 命名
        super().setChecked(checked)
        self._apply_icon()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        theme = get_current_theme()
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        checked = self.isChecked()
        pressed = bool(opt.state & QStyle.StateFlag.State_Sunken)
        hovered = self._hovered or bool(opt.state & QStyle.StateFlag.State_MouseOver)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        # 1. 圆角胶囊底色（左右各内缩 5px，上下各留 2px 防粘连，圆角 6px）
        pill_rect = QRectF(
            5.0,
            2.0,
            max(0.0, float(self.width()) - 10.0),
            max(0.0, float(self.height()) - 4.0),
        )
        bg_hex = ""
        if checked or pressed:
            bg_hex = theme.nav_checked
        elif hovered:
            bg_hex = theme.nav_hover
        if bg_hex:
            bg_color = QColor(bg_hex)
            if bg_color.isValid():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg_color)
                painter.drawRoundedRect(pill_rect, 6.0, 6.0)

        # 2. 选中态左侧垂直居中短竖条（3×16px，圆角 1.5px，贴合胶囊左缘）
        if checked:
            ind_w = 3.0
            ind_h = 16.0
            ind_x = pill_rect.left()
            ind_y = (float(self.height()) - ind_h) / 2.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.accent))
            painter.drawRoundedRect(QRectF(ind_x, ind_y, ind_w, ind_h), 1.5, 1.5)

        # 3. 16×16 图标
        icon_sz = 16
        iy = (self.height() - icon_sz) // 2
        if self._collapsed or not self.text():
            ix = (self.width() - icon_sz) // 2
        else:
            ix = 16
        icon_rect = QRect(ix, iy, icon_sz, icon_sz)
        icon_mode = QIcon.Mode.Normal if self.isEnabled() else QIcon.Mode.Disabled
        icon_state = QIcon.State.On if checked else QIcon.State.Off
        self.icon().paint(painter, icon_rect, Qt.AlignmentFlag.AlignCenter, icon_mode, icon_state)

        # 4. 展开态文本（9px 间距）
        if (not self._collapsed) and self.text():
            tx = ix + icon_sz + self._icon_text_gap
            right_pad = 26 if self._has_badge else 12
            tw = max(0, self.width() - tx - right_pad)
            text_rect = QRectF(float(tx), 0.0, float(tw), float(self.height()))
            font = QFont(self.font())
            font.setPixelSize(13)
            font.setWeight(QFont.Weight.DemiBold if checked else QFont.Weight.Normal)
            painter.setFont(font)
            painter.setPen(QColor(theme.text if (checked or hovered) else theme.text2))
            elided = painter.fontMetrics().elidedText(
                self.text(), Qt.TextElideMode.ElideRight, tw
            )
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )

        # 5. 新版本提示圆点徽标
        if self._has_badge:
            ring_hex = (
                theme.nav_checked
                if checked
                else (getattr(theme, "nav_surface", "") or theme.nav)
            )
            ring_color = QColor(ring_hex)
            if not ring_color.isValid():
                ring_color = QColor(theme.nav)
            painter.setPen(QPen(ring_color, 1.5))
            painter.setBrush(QColor(theme.accent))
            if self._collapsed:
                cx = self.width() / 2.0 + 7.5
                cy = self.height() / 2.0 - 6.5
                radius = 3.5
            else:
                cx = float(self.width() - 18)
                cy = self.height() / 2.0
                radius = 3.5
            painter.drawEllipse(QPointF(cx, cy), radius, radius)

        painter.end()


class NavigationView(QFrame):
    """应用导航栏。"""

    page_changed = Signal(int)
    toggle_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("Nav")
        self.setFixedWidth(NAV_WIDTH)
        self._collapsed = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 8, 0, 12)
        root.setSpacing(0)

        # ---- 品牌行 ----
        self.brand_row = QWidget(self)
        brand_lay = QHBoxLayout(self.brand_row)
        brand_lay.setContentsMargins(16, 8, 12, 14)
        brand_lay.setSpacing(8)

        self.app_icon_lbl = QLabel(self.brand_row)
        self.app_icon_lbl.setObjectName("AppIcon")
        self.app_icon_lbl.setFixedSize(20, 20)
        pixmap = app_icon_pixmap(20)
        if not pixmap.isNull():
            self.app_icon_lbl.setPixmap(pixmap)
        brand_lay.addWidget(
            self.app_icon_lbl,
            0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )

        self.app_title_lbl = QLabel("便捷解压", self.brand_row)
        self.app_title_lbl.setObjectName("AppTitle")
        brand_lay.addWidget(self.app_title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        brand_lay.addStretch(1)
        root.addWidget(self.brand_row)

        # ---- 汉堡折叠按钮（品牌行正下方，与下方 NavItem 16px 图标水平对齐） ----
        self.btn_toggle = _NavToggleButton(self)
        self.btn_toggle.setObjectName("NavToggleButton")
        self.btn_toggle.setFixedHeight(36)
        self.btn_toggle.setIconSize(QSize(16, 16))
        self.btn_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_toggle.setAccessibleName("切换侧边栏")
        self.btn_toggle.setProperty("collapsed", "false")
        self.btn_toggle.setToolTip("收起侧边栏")
        self.btn_toggle.clicked.connect(self.toggle_requested.emit)
        root.addWidget(self.btn_toggle)

        # ---- 工作区 ----
        self.lbl_workspace = self._make_section("工作区")
        root.addWidget(self.lbl_workspace)

        self.btn_tasks = NavItem("解压任务", ICON_TASK, self)
        self.btn_history = NavItem("历史记录", ICON_HISTORY, self)
        self.btn_passwords = NavItem("密码库", ICON_KEY, self)
        root.addWidget(self.btn_tasks)
        root.addWidget(self.btn_history)
        root.addWidget(self.btn_passwords)

        root.addStretch(1)

        # ---- 设置（只有一项，不再显示“应用”分组标题） ----
        self.lbl_app = self._make_section("")
        self.lbl_app.setVisible(False)
        root.addWidget(self.lbl_app)

        self.btn_settings = NavItem("设置", ICON_SETTINGS, self)
        root.addWidget(self.btn_settings)

        # ---- 底部版本信息与新版本提示圆点 ----
        self.version_row = QWidget(self)
        version_lay = QHBoxLayout(self.version_row)
        version_lay.setContentsMargins(16, 10, 12, 2)
        version_lay.setSpacing(6)

        self.version_lbl = QLabel(f"v{__version__}", self.version_row)
        self.version_lbl.setObjectName("SavedStatus")
        version_lay.addWidget(self.version_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.update_dot = _UpdateDot(7, self.version_row)
        self.update_dot.setVisible(False)
        version_lay.addWidget(self.update_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        version_lay.addStretch(1)
        root.addWidget(self.version_row)

        self._has_update = False
        self._update_version = ""

        self._buttons = [
            self.btn_tasks,
            self.btn_history,
            self.btn_passwords,
            self.btn_settings,
        ]
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        for index, button in enumerate(self._buttons):
            self._group.addButton(button, index)
            button.clicked.connect(lambda _=False, i=index: self._on_item_clicked(i))

        self._current = 0
        self.btn_tasks.setChecked(True)
        self._apply_toggle_icon()

        # 使用弱引用订阅主题变化，确保独立实例与主窗口中图标均实时同步且无循环引用
        nav_ref = weakref.ref(self)

        def _on_theme_changed(_mode: str) -> None:
            inst = nav_ref()
            if inst is None:
                try:
                    get_theme_notifier().theme_changed.disconnect(_on_theme_changed)
                except (RuntimeError, TypeError):
                    pass
                return
            try:
                inst.refresh_icons()
            except RuntimeError:
                pass

        self._theme_changed_cb = _on_theme_changed
        get_theme_notifier().theme_changed.connect(self._theme_changed_cb)

    def _apply_toggle_icon(self) -> None:
        theme = get_current_theme()
        self.btn_toggle.setIcon(glyph_icon(ICON_MENU, theme.text2, 16))

    def refresh_icons(self) -> None:
        """重绘汉堡折叠按钮与全部导航项图标（主题切换时调用）。"""
        self._apply_toggle_icon()
        for button in self._buttons:
            button._apply_icon()
            repolish(button)
        repolish(self.btn_toggle)
        self.update_dot.update()
        self.update()

    def is_collapsed(self) -> bool:
        return self._collapsed

    # ---- 构建辅助 ----
    def _make_section(self, text: str) -> QLabel:
        label = QLabel(text, self)
        label.setObjectName("NavSection")
        label.setContentsMargins(17, 6, 0, 6)
        return label

    # ---- 行为 ----
    def _on_item_clicked(self, index: int) -> None:
        self._current = index
        self.page_changed.emit(index)

    def set_current_index(self, index: int) -> None:
        if 0 <= index < len(self._buttons):
            self._current = index
            self._buttons[index].setChecked(True)
            for i, button in enumerate(self._buttons):
                if i != index:
                    button.setChecked(False)

    def current_index(self) -> int:
        return self._current

    def set_update_badge(self, has_update: bool, version: str = "") -> None:
        """点亮或熄灭新版本提示圆点（同步更新「设置」项徽标与底部版本号提示）。"""
        self._has_update = bool(has_update)
        self._update_version = str(version or "").strip()
        if self._has_update:
            ver_suffix = f" v{self._update_version.lstrip('vV')}" if self._update_version else ""
            tip = f"发现新版本{ver_suffix}，前往「设置」检查更新"
            self.btn_settings.set_badge(True, tooltip=tip)
            self.version_row.setToolTip(tip)
            self.update_dot.setVisible(True)
        else:
            self.btn_settings.set_badge(False, tooltip="")
            self.version_row.setToolTip("")
            self.update_dot.setVisible(False)
        self.update_dot.update()
        self.update()

    def has_update_badge(self) -> bool:
        return self._has_update

    def set_collapsed(self, collapsed: bool) -> None:
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        self.setFixedWidth(NAV_COLLAPSED_WIDTH if collapsed else NAV_WIDTH)
        self.app_title_lbl.setVisible(not collapsed)
        self.lbl_workspace.setVisible(not collapsed)
        # lbl_app（原“应用”分组标题）已停用，始终保持隐藏
        self.lbl_app.setVisible(False)
        self.version_row.setVisible(not collapsed)
        self.brand_row.layout().setContentsMargins(
            14 if collapsed else 16, 8, 12 if not collapsed else 0, 14
        )
        for button in self._buttons:
            button.set_collapsed(collapsed)
        self.btn_toggle.setToolTip("展开侧边栏" if collapsed else "收起侧边栏")
        self.btn_toggle.set_collapsed(collapsed)
        if collapsed:
            self.app_icon_lbl.setFixedSize(20, 20)
            self.brand_row.layout().setAlignment(
                self.app_icon_lbl,
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            )
        else:
            self.app_icon_lbl.setFixedSize(20, 20)
            self.brand_row.layout().setAlignment(
                self.app_icon_lbl,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            self._apply_toggle_icon()
            for button in self._buttons:
                button._apply_icon()

    def showEvent(self, event) -> None:  # noqa: N802
        self.refresh_icons()
        super().showEvent(event)
