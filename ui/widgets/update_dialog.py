"""在线更新弹窗（100% 纯 PySide6，继承 ContentDialog）。

展示新版本信息、只读更新日志、后台流式下载与四重校验进度，
支持中途取消、源码模式安全提示、忽略版本与浏览器手动下载引导。
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import QObject, QThread, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.version import GITHUB_REPO, __version__
from data.config_manager import ConfigManager
from ui.theme.icons import ICON_CHECK, ICON_WARNING, glyph_pixmap
from ui.theme.theme_manager import get_current_theme, get_theme_notifier, repolish
from ui.widgets.action_button import SpacedPushButton
from ui.widgets.content_dialog import ContentDialog

if TYPE_CHECKING:  # pragma: no cover
    from core.updater import ReleaseInfo

logger = logging.getLogger("ShellBreaker.UpdateDialog")


def _format_mb(num_bytes: int) -> str:
    return f"{max(0, int(num_bytes)) / (1024 * 1024):.1f} MB"


def _format_published_date(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "T" in text:
        return text.split("T", 1)[0].strip()
    return text[:10]


class _DownloadWorker(QObject):
    """后台下载与四重校验工作器，运行在独立 QThread 中。"""

    progress = Signal(int, int)
    verifying = Signal()
    finished = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        info: "ReleaseInfo",
        mirror_prefix: str = "",
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self._info = info
        self._mirror_prefix = str(mirror_prefix or "").strip()
        self._cancel_event = threading.Event()
        self._verifying_emitted = False

    def cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _on_progress(self, downloaded: int, total: int) -> None:
        self.progress.emit(int(downloaded), int(total))
        effective_total = int(total) if int(total) > 0 else int(getattr(self._info, "exe_size", 0) or 0)
        if effective_total > 0 and int(downloaded) >= effective_total and not self._verifying_emitted:
            self._verifying_emitted = True
            self.verifying.emit()

    def run(self) -> None:
        import core.updater as updater_mod

        try:
            staged_path = updater_mod.download_and_verify_update(
                self._info,
                mirror_prefix=self._mirror_prefix,
                progress_cb=self._on_progress,
                cancel_check=self._cancel_event.is_set,
            )
            if self._cancel_event.is_set():
                self.cancelled.emit()
                return
            self.finished.emit(str(staged_path))
        except Exception as exc:
            if self._cancel_event.is_set():
                self.cancelled.emit()
                return
            logger.warning(f"下载或校验更新失败: {exc}")
            self.failed.emit(str(exc) or "下载或校验过程中发生未知错误")


class UpdateDialog(ContentDialog):
    """V2 Fluent 风格在线更新弹窗。"""

    # 持有独立 QThread 强引用直至 finished，严防弹窗关闭/GC 触发 "QThread: Destroyed while thread is still running"
    _ACTIVE_THREADS: set[QThread] = set()

    def __init__(
        self,
        info: "ReleaseInfo",
        mirror_prefix: str = "",
        parent: QWidget | None = None,
    ):
        self._info = info
        self._mirror_prefix = str(mirror_prefix or "").strip()
        self._config = ConfigManager()

        self.staged_exe_path: Optional[Path] = None
        self.ignored_version: bool = False

        self._downloading: bool = False
        self._thread: Optional[QThread] = None
        self._worker: Optional[_DownloadWorker] = None

        subtitle_parts = [f"当前版本 v{__version__}"]
        pub_date = _format_published_date(getattr(info, "published_at", ""))
        if pub_date:
            subtitle_parts.append(f"发布日期 {pub_date}")
        exe_size = int(getattr(info, "exe_size", 0) or 0)
        if exe_size > 0:
            subtitle_parts.append(f"文件大小 {_format_mb(exe_size)}")

        super().__init__(
            title=f"发现新版本 v{info.version}",
            message=" · ".join(subtitle_parts),
            width=580,
            parent=parent,
            confirm_text="立即下载并更新",
            cancel_text="稍后提醒",
        )

        # ---- 只读更新日志框 ----
        changelog_text = (getattr(info, "changelog", "") or "").strip()
        if not changelog_text:
            changelog_text = "暂无更新日志说明，可点击「浏览器手动下载」在 GitHub Release 页面查看详情。"

        self.changelog_edit = QPlainTextEdit(self.card)
        self.changelog_edit.setObjectName("UpdateChangelog")
        self.changelog_edit.setReadOnly(True)
        self.changelog_edit.setPlainText(changelog_text)
        self.changelog_edit.setMinimumHeight(156)
        self.changelog_edit.setMaximumHeight(240)
        self.body_layout.addWidget(self.changelog_edit)

        # ---- 下载进度区（默认隐藏） ----
        self.progress_widget = QWidget(self.card)
        self.progress_widget.setVisible(False)
        prog_lay = QVBoxLayout(self.progress_widget)
        prog_lay.setContentsMargins(0, 4, 0, 0)
        prog_lay.setSpacing(6)

        prog_text_row = QHBoxLayout()
        prog_text_row.setContentsMargins(0, 0, 0, 0)
        prog_text_row.setSpacing(8)
        self.lbl_progress_status = QLabel("正在准备下载…", self.progress_widget)
        self.lbl_progress_bytes = QLabel("", self.progress_widget)
        self.lbl_progress_bytes.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        prog_text_row.addWidget(self.lbl_progress_status, 1)
        prog_text_row.addWidget(self.lbl_progress_bytes, 0)
        prog_lay.addLayout(prog_text_row)

        self.progress_bar = QProgressBar(self.progress_widget)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        prog_lay.addWidget(self.progress_bar)
        self.body_layout.addWidget(self.progress_widget)

        # ---- 提示/错误条（默认隐藏） ----
        self.info_bar = QFrame(self.card)
        self.info_bar.setObjectName("InfoBar")
        self.info_bar.setProperty("severity", "info")
        self.info_bar.setVisible(False)
        info_lay = QHBoxLayout(self.info_bar)
        info_lay.setContentsMargins(12, 8, 12, 8)
        info_lay.setSpacing(8)
        self.lbl_info_bar = QLabel("", self.info_bar)
        self.lbl_info_bar.setWordWrap(True)
        info_lay.addWidget(self.lbl_info_bar, 1)
        self.body_layout.addWidget(self.info_bar)

        # ---- 底部操作按钮区 ----
        self.btn_download = self.btn_confirm
        self.btn_later = self.btn_cancel
        self.btn_download.setMinimumWidth(124)

        self.btn_ignore = SpacedPushButton("忽略此版本", self.card)
        self.btn_ignore.setObjectName("Subtle")
        self.btn_ignore.setCursor(Qt.CursorShape.PointingHandCursor)

        self.btn_manual = SpacedPushButton("浏览器手动下载", self.card)
        self.btn_manual.setObjectName("Secondary")
        self.btn_manual.setCursor(Qt.CursorShape.PointingHandCursor)

        self.btn_open_folder = SpacedPushButton("打开所在文件夹", self.card)
        self.btn_open_folder.setObjectName("Primary")
        self.btn_open_folder.setMinimumWidth(124)
        self.btn_open_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_folder.setVisible(False)

        card_layout = self.card.layout()
        if card_layout is not None and card_layout.count() > 0:
            btn_row_item = card_layout.itemAt(card_layout.count() - 1)
            btn_row = btn_row_item.layout() if btn_row_item is not None else None
            if btn_row is not None:
                btn_row.insertWidget(0, self.btn_ignore)
                btn_row.insertWidget(1, self.btn_manual)
                btn_row.addWidget(self.btn_open_folder)

        # 重绑按钮信号
        self.btn_download.clicked.disconnect()
        self.btn_later.clicked.disconnect()
        self.btn_download.clicked.connect(self._on_download_clicked)
        self.btn_later.clicked.connect(self._on_later_or_cancel_clicked)
        self.btn_ignore.clicked.connect(self._on_ignore_clicked)
        self.btn_manual.clicked.connect(self._on_manual_download_clicked)
        self.btn_open_folder.clicked.connect(self._on_open_folder_clicked)

        self._apply_theme_styles()
        self._update_theme_connected = True
        get_theme_notifier().theme_changed.connect(self._on_theme_changed)

    # ---------------------------------------------------------------- 主题
    def _apply_theme_styles(self) -> None:
        theme = get_current_theme()
        self.title_label.set_text_color(theme.text)
        self.changelog_edit.setStyleSheet(
            f"QPlainTextEdit#UpdateChangelog {{"
            f" background: {theme.header_bg};"
            f" color: {theme.text};"
            f" border: 1px solid {theme.card_border};"
            f" border-radius: 6px;"
            f" padding: 10px;"
            f" selection-background-color: {theme.accent};"
            f" selection-color: {theme.accent_text};"
            f"}}"
        )
        self.lbl_progress_status.setStyleSheet(f"color: {theme.text2}; font-size: 12px;")
        self.lbl_progress_bytes.setStyleSheet(f"color: {theme.text3}; font-size: 12px;")
        self.progress_bar.setStyleSheet(
            f"QProgressBar {{"
            f" background: {theme.neutral_bg};"
            f" border: none;"
            f" border-radius: 4px;"
            f"}}"
            f"QProgressBar::chunk {{"
            f" background: {theme.accent};"
            f" border-radius: 4px;"
            f"}}"
        )
        self.lbl_info_bar.setStyleSheet(f"color: {theme.text}; font-size: 12px;")

    def _on_theme_changed(self, _mode: str) -> None:
        try:
            self._apply_theme_styles()
            repolish(self)
            self.update()
        except RuntimeError:
            pass

    # ---------------------------------------------------------------- 状态展示
    def _show_info_bar(self, text: str, severity: str) -> None:
        self.lbl_info_bar.setText(text)
        self.info_bar.setProperty("severity", severity)
        repolish(self.info_bar)
        self.info_bar.setVisible(True)

    def _highlight_manual_download(self, highlight: bool) -> None:
        if highlight:
            self.btn_manual.setObjectName("Primary")
            self.btn_download.setObjectName("Secondary")
            self.btn_manual.setDefault(True)
            self.btn_download.setDefault(False)
        else:
            self.btn_manual.setObjectName("Secondary")
            self.btn_download.setObjectName("Primary")
            self.btn_download.setDefault(True)
            self.btn_manual.setDefault(False)
        repolish(self.btn_manual)
        repolish(self.btn_download)

    # ---------------------------------------------------------------- 交互动作
    def _on_download_clicked(self) -> None:
        if self._downloading:
            return
        self._downloading = True
        self._highlight_manual_download(False)
        self.info_bar.setVisible(False)
        self.progress_widget.setVisible(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.lbl_progress_status.setText("正在连接并下载更新包…")
        total_hint = int(getattr(self._info, "exe_size", 0) or 0)
        self.lbl_progress_bytes.setText(f"0.0 MB / {_format_mb(total_hint)}" if total_hint > 0 else "0.0 MB")

        self.btn_download.setEnabled(False)
        self.btn_download.setText("下载中…")
        self.btn_ignore.setEnabled(False)
        self.btn_later.setText("取消下载")

        thread = QThread()
        worker = _DownloadWorker(self._info, mirror_prefix=self._mirror_prefix)
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.progress.connect(self._on_download_progress)
        worker.verifying.connect(self._on_verifying_started)
        worker.finished.connect(self._on_download_finished)
        worker.failed.connect(self._on_download_failed)
        worker.cancelled.connect(self._on_download_cancelled)

        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.cancelled.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        dlg_ref = weakref.ref(self)

        def _cleanup_thread(t: QThread = thread, ref=dlg_ref) -> None:
            UpdateDialog._ACTIVE_THREADS.discard(t)
            dlg = ref()
            if dlg is not None and dlg._thread is t:
                dlg._thread = None
                dlg._worker = None
            t.deleteLater()

        thread.finished.connect(_cleanup_thread)

        self._ACTIVE_THREADS.add(thread)
        self._thread = thread
        self._worker = worker
        thread.start()

    def _on_download_progress(self, downloaded: int, total: int) -> None:
        if not self._downloading:
            return
        effective_total = total if total > 0 else int(getattr(self._info, "exe_size", 0) or 0)
        dl_str = _format_mb(downloaded)
        if effective_total > 0:
            total_str = _format_mb(effective_total)
            if downloaded >= effective_total:
                self.progress_bar.setRange(0, 0)
                self.lbl_progress_status.setText("正在校验 SHA-256 与安装包完整性...")
                self.lbl_progress_bytes.setText(f"{dl_str} / {total_str}")
            else:
                pct = min(99, int(downloaded * 100 / effective_total))
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(pct)
                self.lbl_progress_status.setText("正在下载更新包…")
                self.lbl_progress_bytes.setText(f"{dl_str} / {total_str} ({pct}%)")
        else:
            self.progress_bar.setRange(0, 0)
            self.lbl_progress_status.setText("正在下载更新包…")
            self.lbl_progress_bytes.setText(dl_str)

    def _on_verifying_started(self) -> None:
        if not self._downloading:
            return
        self.progress_bar.setRange(0, 0)
        self.lbl_progress_status.setText("正在校验 SHA-256 与安装包完整性...")

    def _on_download_finished(self, staged_path_str: str) -> None:
        import core.updater as updater_mod

        self._downloading = False
        self.staged_exe_path = Path(staged_path_str)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)

        can_apply, _reason = updater_mod.can_apply_self_update()
        if can_apply:
            self.lbl_progress_status.setText("校验通过，准备重启更新…")
            self.accept()
            return

        # 源码运行模式：友好提示并提供打开目录按钮，绝不自动覆盖 python.exe
        self.lbl_progress_status.setText("下载并校验完成")
        self._show_info_bar(
            "已下载并通过 SHA-256 校验（当前为源码运行模式，不自动覆盖 python.exe）",
            "success",
        )
        self.btn_download.setVisible(False)
        self.btn_open_folder.setVisible(True)
        self.btn_open_folder.setDefault(True)
        self.btn_ignore.setEnabled(True)
        self.btn_later.setEnabled(True)
        self.btn_later.setText("关闭")

    def _on_download_failed(self, err_msg: str) -> None:
        self._downloading = False
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.lbl_progress_status.setText("下载或校验失败")
        self._show_info_bar(
            f"更新失败：{err_msg}\n请点击「浏览器手动下载」前往发布页获取安装包。",
            "error",
        )
        self.btn_download.setEnabled(True)
        self.btn_download.setText("重试下载")
        self.btn_ignore.setEnabled(True)
        self.btn_later.setEnabled(True)
        self.btn_later.setText("稍后提醒")
        self._highlight_manual_download(True)

    def _on_download_cancelled(self) -> None:
        self._downloading = False
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.lbl_progress_status.setText("已取消下载")
        self.btn_download.setEnabled(True)
        self.btn_download.setText("立即下载并更新")
        self.btn_ignore.setEnabled(True)
        self.btn_later.setEnabled(True)
        self.btn_later.setText("稍后提醒")

    def _cancel_active_download(self, wait_ms: int = 0, detach: bool = False) -> None:
        worker = self._worker
        thread = self._thread
        if worker is not None:
            worker.cancel()
            if detach:
                for sig, slot in (
                    (worker.progress, self._on_download_progress),
                    (worker.verifying, self._on_verifying_started),
                    (worker.finished, self._on_download_finished),
                    (worker.failed, self._on_download_failed),
                    (worker.cancelled, self._on_download_cancelled),
                ):
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass
        if wait_ms > 0 and thread is not None:
            if thread.isRunning():
                thread.quit()
                finished = thread.wait(wait_ms)
                if finished:
                    self._ACTIVE_THREADS.discard(thread)
                    thread.deleteLater()
            else:
                self._ACTIVE_THREADS.discard(thread)
                thread.deleteLater()
            if detach and self._thread is thread:
                self._thread = None
                self._worker = None

    def _on_later_or_cancel_clicked(self) -> None:
        if self._downloading:
            self.lbl_progress_status.setText("正在取消下载…")
            self.btn_later.setEnabled(False)
            self._cancel_active_download(wait_ms=0)
            return
        self.reject()

    def _on_ignore_clicked(self) -> None:
        if self._downloading:
            return
        self._config.set("ignored_update_version", str(self._info.version))
        self._config.save()
        self.ignored_version = True
        self.reject()

    def _on_manual_download_clicked(self) -> None:
        url = str(getattr(self._info, "html_url", "") or "").strip()
        if not url:
            url = f"https://github.com/{GITHUB_REPO}/releases/latest"
        QDesktopServices.openUrl(QUrl(url))

    def _on_open_folder_clicked(self) -> None:
        if self.staged_exe_path is None:
            return
        target = Path(self.staged_exe_path)
        try:
            if os.name == "nt" and target.exists():
                subprocess.Popen(["explorer", f"/select,{os.path.normpath(str(target))}"])
            elif target.parent.exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(target.parent)))
        except Exception as exc:
            logger.warning(f"打开安装包目录失败: {exc}")
            if target.parent.exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(target.parent)))

    def _cleanup_on_exit(self) -> None:
        self._downloading = False
        self._cancel_active_download(wait_ms=3000, detach=True)
        if getattr(self, "_update_theme_connected", False):
            self._update_theme_connected = False
            try:
                get_theme_notifier().theme_changed.disconnect(self._on_theme_changed)
            except (RuntimeError, TypeError):
                pass

    def reject(self) -> None:  # noqa: N802
        self._cleanup_on_exit()
        super().reject()

    def accept(self) -> None:  # noqa: N802
        self._cleanup_on_exit()
        super().accept()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._cleanup_on_exit()
        super().closeEvent(event)


class UpdateNoticeDialog(ContentDialog):
    """无边框轻量更新提示弹窗（继承 ContentDialog，带父窗烟熏遮罩与拖拽移动）。

    支持两种模式：
    - mode="up_to_date"：提示「当前已是最新版本 (vX.Y.Z)」与单一「确定」主按钮；
    - mode="error"：展示友好的失败原因说明，提供「打开 GitHub Release 页」主按钮与「关闭」按钮。
    """

    def __init__(
        self,
        *,
        mode: str = "up_to_date",
        detail: str = "",
        release_url: str = "",
        parent: QWidget | None = None,
    ):
        self.mode = "error" if mode == "error" else "up_to_date"
        self.detail = str(detail or "").strip()
        self.release_url = (
            str(release_url or "").strip()
            or f"https://github.com/{GITHUB_REPO}/releases/latest"
        )
        self.opened_release_page: bool = False

        if self.mode == "error":
            title = "检查更新失败"
            message = "无法获取最新版本信息，请检查网络或代理设置后重试。"
            confirm_text = "打开 GitHub Release 页"
            cancel_text: Optional[str] = "关闭"
            width = 460
        else:
            title = "检查更新"
            message = ""
            confirm_text = "确定"
            cancel_text = None
            width = 410

        super().__init__(
            title=title,
            message=message,
            width=width,
            parent=parent,
            confirm_text=confirm_text,
            cancel_text=cancel_text,
        )

        # ---- 莫奈主题语义提示条 ----
        self.notice_bar = QFrame(self.card)
        self.notice_bar.setObjectName("InfoBar")
        self.notice_bar.setProperty(
            "severity", "error" if self.mode == "error" else "success"
        )
        bar_lay = QHBoxLayout(self.notice_bar)
        bar_lay.setContentsMargins(12, 10, 12, 10)
        bar_lay.setSpacing(10)

        self.icon_label = QLabel(self.notice_bar)
        self.icon_label.setFixedSize(20, 20)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bar_lay.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignTop)

        notice_text = (
            (self.detail or "网络请求超时或远端服务暂时不可用。")
            if self.mode == "error"
            else (self.detail or f"当前已是最新版本 (v{__version__})")
        )
        self.notice_label = QLabel(notice_text, self.notice_bar)
        self.notice_label.setWordWrap(True)
        bar_lay.addWidget(self.notice_label, 1)
        self.body_layout.addWidget(self.notice_bar)

        if self.mode == "error":
            self.btn_confirm.setMinimumWidth(152)
            self.btn_confirm.clicked.disconnect()
            self.btn_confirm.clicked.connect(self._on_open_release_clicked)
            self.btn_open_release = self.btn_confirm
            self.btn_close = self.btn_cancel
        else:
            self.btn_confirm.setMinimumWidth(96)
            self.btn_open_release = None
            self.btn_close = self.btn_confirm

        self._apply_notice_theme()
        self._notice_theme_connected = True
        get_theme_notifier().theme_changed.connect(self._on_notice_theme_changed)

    def _apply_notice_theme(self) -> None:
        theme = get_current_theme()
        self.title_label.set_text_color(theme.text)
        if self.mode == "error":
            glyph = ICON_WARNING
            icon_color = theme.danger
        else:
            glyph = ICON_CHECK
            icon_color = theme.success
        self.icon_label.setPixmap(glyph_pixmap(glyph, icon_color, 18))
        self.notice_label.setStyleSheet(f"color: {theme.text}; font-size: 13px;")

    def _on_notice_theme_changed(self, _mode: str) -> None:
        try:
            self._apply_notice_theme()
            repolish(self)
            self.update()
        except RuntimeError:
            pass

    def _on_open_release_clicked(self) -> None:
        self.opened_release_page = True
        QDesktopServices.openUrl(QUrl(self.release_url))
        self.accept()

    def _disconnect_notice_theme(self) -> None:
        if getattr(self, "_notice_theme_connected", False):
            self._notice_theme_connected = False
            try:
                get_theme_notifier().theme_changed.disconnect(
                    self._on_notice_theme_changed
                )
            except (RuntimeError, TypeError):
                pass

    def done(self, result: int) -> None:  # noqa: N802
        self._disconnect_notice_theme()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._disconnect_notice_theme()
        super().closeEvent(event)
