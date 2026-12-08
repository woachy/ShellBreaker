"""自绘对话框：通用内容框（含父窗烟熏遮罩与拖拽移动）、密码输入框、密码导入预览。"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QSize, Qt
from PySide6.QtGui import QColor, QKeyEvent, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractSlider,
    QAbstractSpinBox,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ui.theme.fonts import display_font
from ui.theme.icons import (
    ICON_EYE,
    ICON_EYE_HIDE,
    ICON_KEY,
    ICON_WARNING,
    glyph_icon,
    glyph_pixmap,
)
from ui.theme.theme_manager import ensure_theme, get_current_theme, get_theme_notifier
from ui.theme.tokens import DIALOG_WIDTH
from ui.widgets.action_button import SpacedPushButton
from ui.widgets.smooth_label import SmoothLabel

_NON_DRAGGABLE_TYPES = (
    QAbstractButton,
    QLineEdit,
    QTextEdit,
    QPlainTextEdit,
    QComboBox,
    QAbstractSpinBox,
    QAbstractItemView,
    QAbstractSlider,
)


def _theme_is_dark(theme) -> bool:
    return bool(
        getattr(
            theme,
            "is_dark",
            "dark" in (getattr(theme, "name", "") or "").lower(),
        )
    )


def _destroy_scrim(scrim: _ModalScrim | None) -> None:
    if scrim is None:
        return
    try:
        host = scrim.parentWidget()
        if host is not None:
            host.removeEventFilter(scrim)
    except RuntimeError:
        pass
    try:
        scrim.hide()
        scrim.setParent(None)
        scrim.deleteLater()
    except RuntimeError:
        pass


class _ModalScrim(QWidget):
    """覆盖顶层父窗口的柔和半透明压暗遮罩（随父窗缩放自动贴合）。"""

    def __init__(self, host: QWidget):
        super().__init__(host)
        self.setObjectName("ModalScrim")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setGeometry(host.rect())
        host.installEventFilter(self)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        theme = get_current_theme()
        color = QColor("#68000000" if _theme_is_dark(theme) else "#50000000")
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.fillRect(self.rect(), color)
        painter.end()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.parentWidget() and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
        ):
            host = self.parentWidget()
            if host is not None:
                self.setGeometry(host.rect())
                self.raise_()
        return super().eventFilter(obj, event)


class ContentDialog(QDialog):
    """无边框圆角对话框：标题 + 说明 + 自定义内容 + 右下角按钮。

    支持：
    - 顶层父窗口全窗烟熏压暗遮罩（show 挂载，hide/done/销毁 100% 干净移除）；
    - 标题区与卡片空白处左键按住拖拽移动；
    - 投影阴影色自动跟随当前主题 Tokens.shadow。
    """

    def __init__(
        self,
        title: str,
        message: str = "",
        width: int = DIALOG_WIDTH,
        parent: QWidget | None = None,
        confirm_text: str = "确定",
        cancel_text: str | None = "取消",
    ):
        super().__init__(parent)
        self.setProperty("framelessDialog", True)
        ensure_theme(self)
        self.setModal(True)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumWidth(width)
        self.resize(width, 200)

        self._scrim: _ModalScrim | None = None
        self._scrim_ref: list[_ModalScrim | None] = [None]
        self._drag_active: bool = False
        self._drag_offset: QPoint = QPoint()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.setSpacing(0)

        self.card = QFrame(self)
        self.card.setObjectName("DialogCard")
        self._shadow = QGraphicsDropShadowEffect(self.card)
        self._shadow.setBlurRadius(28)
        self._shadow.setOffset(0, 8)
        self._apply_shadow_color()
        self.card.setGraphicsEffect(self._shadow)
        outer.addWidget(self.card)

        card = QVBoxLayout(self.card)
        card.setContentsMargins(24, 20, 24, 20)
        card.setSpacing(12)

        self.title_label = SmoothLabel(title, self.card, get_current_theme().text)
        self.title_label.setObjectName("DialogTitle")
        self.title_label.setFont(display_font(20))
        self.title_label.setWordWrap(True)
        card.addWidget(self.title_label)

        self.message_label = QLabel(message, self.card)
        self.message_label.setObjectName("DialogMessage")
        self.message_label.setWordWrap(True)
        self.message_label.setVisible(bool(message))
        card.addWidget(self.message_label)

        self.body_layout = QVBoxLayout()
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(8)
        card.addLayout(self.body_layout)

        card.addSpacing(4)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        self.btn_cancel = SpacedPushButton(cancel_text or "取消", self.card)
        self.btn_cancel.setObjectName("Secondary")
        self.btn_cancel.setMinimumWidth(88)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.setVisible(bool(cancel_text))
        btn_row.addWidget(self.btn_cancel)

        self.btn_confirm = SpacedPushButton(confirm_text, self.card)
        self.btn_confirm.setObjectName("Primary")
        self.btn_confirm.setMinimumWidth(88)
        self.btn_confirm.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_confirm.setDefault(True)
        btn_row.addWidget(self.btn_confirm)
        card.addLayout(btn_row)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm.clicked.connect(self.accept)

        self._theme_connected = False
        try:
            get_theme_notifier().theme_changed.connect(self._on_dialog_theme_changed)
            self._theme_connected = True
        except Exception:
            self._theme_connected = False

    # ---------- 主题投影 ----------
    def _apply_shadow_color(self) -> None:
        theme = get_current_theme()
        shadow_hex = getattr(theme, "shadow", "") or "#000000"
        color = QColor(shadow_hex)
        if not color.isValid():
            color = QColor(0, 0, 0, 70)
        elif color.alpha() == 255:
            color.setAlpha(155 if _theme_is_dark(theme) else 125)
        self._shadow.setColor(color)

    def _on_dialog_theme_changed(self, _mode: str) -> None:
        try:
            theme = get_current_theme()
            self._apply_shadow_color()
            self.title_label.set_text_color(theme.text)
            if self._scrim is not None:
                self._scrim.update()
            self.update()
        except RuntimeError:
            pass

    def _disconnect_theme_signal(self) -> None:
        if getattr(self, "_theme_connected", False):
            self._theme_connected = False
            try:
                get_theme_notifier().theme_changed.disconnect(self._on_dialog_theme_changed)
            except (RuntimeError, TypeError):
                pass

    # ---------- 父窗烟熏遮罩（Modal Scrim） ----------
    def _resolve_scrim_host(self) -> QWidget | None:
        parent = self.parentWidget()
        if parent is None:
            return None
        try:
            host = parent.window()
        except RuntimeError:
            return None
        if host is None or host is self:
            return None
        return host

    def _attach_scrim(self) -> None:
        if self._scrim is not None:
            try:
                host = self._scrim.parentWidget()
                if host is not None:
                    self._scrim.setGeometry(host.rect())
                self._scrim.show()
                self._scrim.raise_()
                return
            except RuntimeError:
                self._scrim = None

        host = self._resolve_scrim_host()
        if host is None:
            return
        try:
            scrim = _ModalScrim(host)
            scrim.show()
            scrim.raise_()
            self._scrim = scrim
            self._scrim_ref[0] = scrim
        except RuntimeError:
            self._scrim = None
            self._scrim_ref[0] = None

    def _detach_scrim(self) -> None:
        scrim = getattr(self, "_scrim", None) or self._scrim_ref[0]
        self._scrim = None
        self._scrim_ref[0] = None
        _destroy_scrim(scrim)

    # ---------- 鼠标拖拽移动 ----------
    def _is_draggable_target(self, child: QWidget | None) -> bool:
        cur = child
        while cur is not None and cur is not self:
            if isinstance(cur, _NON_DRAGGABLE_TYPES):
                return False
            if isinstance(cur, QLabel):
                flags = cur.textInteractionFlags()
                if flags & (
                    Qt.TextInteractionFlag.TextSelectableByMouse
                    | Qt.TextInteractionFlag.LinksAccessibleByMouse
                ):
                    return False
            cur = cur.parentWidget()
        return True

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            local_pos = event.position().toPoint()
            child = self.childAt(local_pos)
            if self._is_draggable_target(child):
                self._drag_active = True
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_active and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._drag_active:
            self._drag_active = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ---------- 生命周期 ----------
    def showEvent(self, event) -> None:  # noqa: N802
        self._apply_shadow_color()
        self._attach_scrim()
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._drag_active = False
        self._detach_scrim()
        super().hideEvent(event)

    def done(self, result: int) -> None:  # noqa: N802
        self._drag_active = False
        self._detach_scrim()
        self._disconnect_theme_signal()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._drag_active = False
        self._detach_scrim()
        self._disconnect_theme_signal()
        super().closeEvent(event)

    def keyPressEvent(self, event: QKeyEvent):  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)


class PasswordInputDialog(ContentDialog):
    """解压密码输入框。"""

    def __init__(self, archive_name: str, is_retry: bool = False, parent: QWidget | None = None):
        if is_retry:
            title = "密码错误"
            message = f"「{archive_name}」的密码不正确，请重新输入。"
            confirm_text = "重试"
        else:
            title = "需要密码"
            message = f"「{archive_name}」已加密，请输入解压密码。"
            confirm_text = "解锁"

        super().__init__(title, message, width=DIALOG_WIDTH, parent=parent, confirm_text=confirm_text)
        self._archive_name = archive_name
        self._is_retry = is_retry
        self._show_plain = False

        self.pwd_edit = QLineEdit(self.card)
        self.pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd_edit.setPlaceholderText("输入密码")
        self.pwd_edit.setMinimumHeight(32)
        self.pwd_edit.setTextMargins(0, 0, 32, 0)
        self.pwd_edit.installEventFilter(self)
        self.body_layout.addWidget(self.pwd_edit)

        self.btn_toggle_eye = QPushButton("", self.pwd_edit)
        self.btn_toggle_eye.setObjectName("IconButton")
        self.btn_toggle_eye.setProperty("inLineEdit", "true")
        self.btn_toggle_eye.setCheckable(True)
        self.btn_toggle_eye.setFixedSize(24, 24)
        self.btn_toggle_eye.setIconSize(QSize(15, 15))
        self.btn_toggle_eye.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_toggle_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_eye.setToolTip("显示密码")
        self.btn_toggle_eye.setAccessibleName("显示密码")

        self.error_lbl = QLabel("", self.card)
        self.error_lbl.setObjectName("ErrorText")
        self.error_lbl.setVisible(False)
        self.body_layout.addWidget(self.error_lbl)

        self.btn_toggle_eye.toggled.connect(self._on_toggle_eye)
        self._refresh_icons()
        self._position_eye_button()

    def _position_eye_button(self) -> None:
        w = self.pwd_edit.width()
        h = self.pwd_edit.height()
        bw = self.btn_toggle_eye.width()
        bh = self.btn_toggle_eye.height()
        if w > bw + 6 and h > 0:
            self.btn_toggle_eye.move(w - bw - 5, max(0, (h - bh) // 2))
            self.btn_toggle_eye.raise_()

    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self.pwd_edit and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._position_eye_button()
        return super().eventFilter(obj, event)

    def _on_dialog_theme_changed(self, _mode: str) -> None:
        super()._on_dialog_theme_changed(_mode)
        try:
            self._refresh_icons()
        except RuntimeError:
            pass

    def _on_toggle_eye(self, checked: bool):
        self._show_plain = checked
        self.pwd_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        self.btn_toggle_eye.setToolTip("隐藏密码" if checked else "显示密码")
        self._refresh_icons()

    def _refresh_icons(self):
        theme = get_current_theme()
        if hasattr(self, "btn_toggle_eye"):
            glyph = ICON_EYE_HIDE if self._show_plain else ICON_EYE
            self.btn_toggle_eye.setIcon(glyph_icon(glyph, theme.text2, 15))

    def get_password(self) -> str:
        return self.pwd_edit.text().strip()

    def accept(self):  # noqa: N802
        if not self.get_password():
            self.error_lbl.setText("请输入密码")
            self.error_lbl.setVisible(True)
            self.pwd_edit.setProperty("error", "true")
            self.pwd_edit.style().unpolish(self.pwd_edit)
            self.pwd_edit.style().polish(self.pwd_edit)
            return
        super().accept()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._position_eye_button()
        self._refresh_icons()
        self.pwd_edit.setFocus()
        if self._is_retry:
            self.error_lbl.setText("上次输入的密码不正确")
            self.error_lbl.setVisible(True)


class ImportPreviewDialog(ContentDialog):
    """密码导入预览：显示前 5 条候选，确认后全部导入。"""

    PREVIEW_LIMIT = 5

    def __init__(self, candidates: list[str], source_name: str = "", parent: QWidget | None = None):
        self._candidates = list(candidates)
        count = len(self._candidates)
        preview_n = min(self.PREVIEW_LIMIT, count)
        message = (
            f"从 {source_name} 解析到 {count} 条候选密码。"
            f"确认后将全部导入，以下预览前 {preview_n} 条。"
        )
        super().__init__("导入密码", message, width=480, parent=parent, confirm_text="导入")

        preview = "\n".join(
            f"{i + 1}. {pwd}" for i, pwd in enumerate(self._candidates[: self.PREVIEW_LIMIT])
        )
        if count > self.PREVIEW_LIMIT:
            preview += f"\n… 另有 {count - self.PREVIEW_LIMIT} 条"

        self.preview_label = QLabel(preview, self.card)
        self.preview_label.setObjectName("MonoText")
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body_layout.addWidget(self.preview_label)

        if count == 0:
            self.btn_confirm.setEnabled(False)
            self.preview_label.setText("没有解析到可用的密码。")

    def result_passwords(self) -> list[str]:
        return list(self._candidates)
