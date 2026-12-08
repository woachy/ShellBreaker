"""P3 UI 细节打磨 (U15–U20) 专项回归测试。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from PySide6.QtCore import QEvent, QPoint, QRect, Qt
from PySide6.QtGui import QFontMetrics, QGuiApplication, QHelpEvent, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStyleOptionViewItem,
    QTableWidgetItem,
    QToolTip,
)

import core.sandbox as sb_mod
import data.config_manager as cfg_mod
import data.history_manager as hist_mod
from data.config_manager import ConfigManager, DEFAULT_CONFIG
from data.history_manager import HistoryManager
from data.password_manager import PasswordManager
from ui.main_window import MainWindow
from ui.pages.history_page import HistoryPage
from ui.pages.passwords_page import AddPasswordDialog, PasswordsPage
from ui.pages.settings_page import SettingsPage
from ui.pages.tasks_page import TasksPage
from ui.theme.monet import _contrast_ratio
from ui.theme.qss import build_qss
from ui.theme.theme_manager import ensure_theme, set_theme
from ui.theme.tokens import (
    CARD_RADIUS,
    DARK,
    LIGHT,
    V2_DARK,
    V2_LIGHT,
    VALID_THEME_IDS,
    tokens_for,
)
from ui.widgets.content_dialog import ImportPreviewDialog, PasswordInputDialog
from ui.widgets.status_pill import SecondaryTextDelegate, status_palette


@pytest.fixture()
def isolated_p3_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离 config.json / passwords.json / history.json 与沙箱目录，绝不污染真实工作区。"""
    cfg_file = tmp_path / "data" / "config.json"
    pwd_file = tmp_path / "data" / "passwords.json"
    hist_file = tmp_path / "data" / "history.json"
    sb_root = tmp_path / "sandbox"
    journal_file = tmp_path / "logs" / "rename_journal.json"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    journal_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False), encoding="utf-8")
    pwd_file.write_text("[]", encoding="utf-8")
    hist_file.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", cfg_file)
    monkeypatch.setattr(hist_mod, "HISTORY_PATH", hist_file)
    monkeypatch.setattr(sb_mod, "SANDBOX_ROOT", sb_root)
    monkeypatch.setattr(sb_mod, "RENAME_JOURNAL_PATH", journal_file)
    monkeypatch.setattr(sb_mod.SandboxManager, "_active_sandboxes", {})
    monkeypatch.setattr(sb_mod.SandboxManager, "_used_containers", set())

    ConfigManager._instance = None
    PasswordManager._instance = None
    cfg = ConfigManager()
    cfg.load()

    pwd = PasswordManager()
    monkeypatch.setattr(pwd, "_file", pwd_file)
    monkeypatch.setattr(pwd, "_file_stat", None)
    pwd._loaded = False
    pwd.reload()

    hist = HistoryManager()

    yield tmp_path, cfg, pwd, hist

    set_theme("light")
    ConfigManager._instance = None
    PasswordManager._instance = None


def test_u15_card_radius_unified_8px(isolated_p3_env) -> None:
    """U15：全部主题卡片圆角统一为 8px，按钮与输入框保持 4px。"""
    assert CARD_RADIUS == 8
    assert LIGHT.card_radius == 8
    assert DARK.card_radius == 8
    assert V2_LIGHT.card_radius == 8
    assert V2_DARK.card_radius == 8

    for tid in VALID_THEME_IDS:
        t = tokens_for(tid)
        assert t.card_radius == 8, f"{tid} card_radius 应为 8，实际: {t.card_radius}"
        qss = build_qss(t)
        assert "rgba(" not in qss.lower()
        assert "@" not in qss
        assert "QFrame#Card,\nQFrame#GroupCard {\n    background: " in qss
        # 卡片、拖放卡、对话框卡、菜单圆角均应替换为 8px
        for selector in (
            "QFrame#HeaderPlate[plated=\"true\"]",
            "QFrame#Card,\nQFrame#GroupCard",
            "QFrame#DropCard",
            "QComboBox QAbstractItemView",
            "QMenu",
            "QFrame#DialogCard",
        ):
            pos = qss.find(selector)
            assert pos >= 0, f"{tid} QSS 缺少选择器 {selector}"
            block = qss[pos : qss.find("}", pos) + 1]
            assert "border-radius: 8px;" in block, f"{tid} {selector} 圆角非 8px: {block}"

        # 按钮与输入框保持 4px
        for ctrl_sel in ("QPushButton {", "QLineEdit,\nQComboBox,\nQSpinBox {"):
            pos = qss.find(ctrl_sel)
            assert pos >= 0
            block = qss[pos : qss.find("}", pos) + 1]
            assert "border-radius: 4px;" in block

    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")
    sp = SettingsPage()
    sp.resize(900, 720)
    sp.show()
    app.processEvents()
    try:
        for mode in ("light", "dark"):
            set_theme(mode)
            app.processEvents()
            pix = sp.theme_cards[mode].grab()
            assert not pix.isNull()
    finally:
        sp.close()
        sp.deleteLater()
        app.processEvents()


def test_u16_dark_warning_soft_and_wcag_aa() -> None:
    """U16：经典深色警告色柔和化（非刺眼荧光黄 #FCE100）且 WCAG AA 对比度 >= 4.5。"""
    assert DARK.warning.upper() != "#FCE100"
    assert V2_DARK.warning == DARK.warning
    assert V2_DARK.warning_bg == DARK.warning_bg

    assert _contrast_ratio(DARK.warning, DARK.warning_bg) >= 4.5
    assert _contrast_ratio(DARK.warning, DARK.card) >= 4.5
    assert _contrast_ratio(DARK.warning, DARK.window) >= 4.5

    assert status_palette(V2_DARK, "已跳过") == (V2_DARK.warning, V2_DARK.warning_bg)
    assert status_palette(V2_DARK, "待确认继续") == (V2_DARK.warning, V2_DARK.warning_bg)


def test_u17_password_input_dialog_embedded_eye_button() -> None:
    """U17：PasswordInputDialog 眼睛按钮内嵌于 pwd_edit 右侧，保留属性与明暗文切换。"""
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")

    dlg = PasswordInputDialog("secret.zip", is_retry=False)
    dlg.show()
    app.processEvents()
    try:
        assert hasattr(dlg, "btn_toggle_eye")
        assert dlg.btn_toggle_eye.parentWidget() is dlg.pwd_edit
        assert dlg.btn_toggle_eye.property("inLineEdit") == "true"
        assert dlg.pwd_edit.textMargins().right() >= 32

        eye_geo = dlg.btn_toggle_eye.geometry()
        edit_rect = dlg.pwd_edit.rect()
        assert edit_rect.contains(eye_geo)
        assert eye_geo.left() >= edit_rect.width() // 2

        assert dlg.pwd_edit.echoMode() == QLineEdit.EchoMode.Password
        dlg.btn_toggle_eye.click()
        app.processEvents()
        assert dlg.btn_toggle_eye.isChecked()
        assert dlg.pwd_edit.echoMode() == QLineEdit.EchoMode.Normal

        dlg.btn_toggle_eye.click()
        app.processEvents()
        assert not dlg.btn_toggle_eye.isChecked()
        assert dlg.pwd_edit.echoMode() == QLineEdit.EchoMode.Password

        assert not dlg.grab().isNull()
    finally:
        dlg.close()
        dlg.deleteLater()
        app.processEvents()


def test_u18_empty_state_action_buttons(isolated_p3_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """U18：任务页与密码库页空状态提供快捷操作按钮，筛选/搜索无结果时不显示创建按钮，历史页无按钮。"""
    _tmp_path, _cfg, pwd, _hist = isolated_p3_env
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")

    win = MainWindow()
    win.resize(1160, 760)
    win.show()
    app.processEvents()
    try:
        # 1. 任务页空状态「选择文件」可鼠标点击且触发与 drop_card.btn_select_files 相同链路
        tp: TasksPage = win.tasks_page
        assert tp.empty_widget.isVisible()
        assert not tp.empty_widget.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert tp.btn_empty_select_files.isVisible()
        assert tp.btn_empty_select_files.isEnabled()

        file_dialog_calls: list[str] = []
        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileNames",
            lambda *a, **kw: file_dialog_calls.append("opened") or ([], ""),
        )
        QTest.mouseClick(tp.btn_empty_select_files, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert file_dialog_calls == ["opened"]

        # 筛选无匹配态隐藏「选择文件」按钮
        win._on_task_status_changed("t_u18", "demo.zip", "成功", "7-Zip", "C:/out")
        tp.set_filter("running")
        app.processEvents()
        assert tp.empty_widget.isVisible()
        assert not tp.btn_empty_select_files.isVisible()

        # 2. 密码库页空状态「添加密码」和「从剪贴板导入」
        win.nav.set_current_index(2)
        win._on_nav_page_changed(2)
        app.processEvents()
        pp: PasswordsPage = win.passwords_page
        assert pp.empty_widget.isVisible()
        assert pp.btn_empty_add.isVisible()
        assert pp.btn_empty_import_clip.isVisible()

        def _fake_add_exec(self_dlg: AddPasswordDialog):
            self_dlg.pwd_edit.setText("u18_empty_added_pw")
            return AddPasswordDialog.DialogCode.Accepted

        monkeypatch.setattr(AddPasswordDialog, "exec", _fake_add_exec)
        QTest.mouseClick(pp.btn_empty_add, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert pp._table.rowCount() == 1
        assert not pp.empty_widget.isVisible()

        # 搜索无匹配态隐藏新建按钮
        pp.search_edit.setText("__no_such_password__")
        app.processEvents()
        assert pp.empty_widget.isVisible()
        assert not pp.btn_empty_add.isVisible()
        assert not pp.btn_empty_import_clip.isVisible()

        # 清空密码并验证「从剪贴板导入」空状态按钮
        pp.search_edit.setText("")
        pwd.clear_all()
        pp.refresh_table()
        app.processEvents()
        assert pp.empty_widget.isVisible()
        assert pp.btn_empty_import_clip.isVisible()

        QApplication.clipboard().setText("clip_empty_pw_2026")
        monkeypatch.setattr(ImportPreviewDialog, "exec", lambda _self: ImportPreviewDialog.DialogCode.Accepted)
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: QMessageBox.StandardButton.Ok)
        QTest.mouseClick(pp.btn_empty_import_clip, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert pp._table.rowCount() == 1

        # 3. 历史页空状态不加按钮
        win._execute_clear_all_history()
        win.nav.set_current_index(1)
        win._on_nav_page_changed(1)
        app.processEvents()
        hp: HistoryPage = win.history_page
        assert hp.empty_widget.isVisible()
        assert hp.empty_widget.findChildren(QPushButton) == []
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


def test_u19_path_elide_middle_tooltip_and_history_engine_width(isolated_p3_env) -> None:
    """U19：路径文本采用 ElideMiddle、非路径保持 ElideRight、兜底全文 Tooltip 与历史引擎列防截断。"""
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")

    long_win_path = r"E:\Downloads\旅行照片合集\非常长的中间子目录名称用于测试省略效果\最终目录"
    long_posix_path = "/Users/demo/Archives/very_long_middle_folder_name/final_output"
    plain_remark = "CRC 校验失败，压缩包可能已损坏"

    assert SecondaryTextDelegate.elide_mode_for_text(long_win_path) == Qt.TextElideMode.ElideMiddle
    assert SecondaryTextDelegate.elide_mode_for_text(long_posix_path) == Qt.TextElideMode.ElideMiddle
    assert SecondaryTextDelegate.elide_mode_for_text(plain_remark) == Qt.TextElideMode.ElideRight

    tp = TasksPage()
    tp.resize(900, 420)
    tp.table.insertRow(0)
    # 故意不调用 setToolTip，检验委托 helpEvent 兜底展示 DisplayRole 全文
    tp.table.setItem(0, TasksPage.COL_REMARK, QTableWidgetItem(long_win_path))
    tp.show()
    app.processEvents()
    try:
        delegate = tp.table.itemDelegateForColumn(TasksPage.COL_REMARK)
        assert isinstance(delegate, SecondaryTextDelegate)
        idx = tp.table.model().index(0, TasksPage.COL_REMARK)

        fm = QFontMetrics(tp.table.font())
        elided = fm.elidedText(long_win_path, delegate.elide_mode_for_text(long_win_path), 140)
        assert elided.startswith("E:") and elided.endswith("最终目录")

        img = QImage(160, 44, QImage.Format.Format_ARGB32)
        p = QPainter(img)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 160, 44)
        opt.font = tp.table.font()
        delegate.paint(p, opt, idx)
        p.end()

        QToolTip.hideText()
        global_pos = tp.table.viewport().mapToGlobal(QPoint(20, 20))
        help_ev = QHelpEvent(QEvent.Type.ToolTip, QPoint(20, 20), global_pos)
        assert delegate.helpEvent(help_ev, tp.table, opt, idx) is True
        assert QToolTip.text() == long_win_path
        QToolTip.hideText()

        # 掩码密码已有显式 ToolTipRole 时绝不泄密
        pp = PasswordsPage()
        pp._mgr.add("top_secret_pw", "[测试]")
        pp.refresh_table()
        pp.set_masked(True)
        pp_idx = pp._table.model().index(0, 0)
        pp_del = pp._table.itemDelegateForColumn(0)
        pp_help = QHelpEvent(QEvent.Type.ToolTip, QPoint(10, 10), pp._table.viewport().mapToGlobal(QPoint(10, 10)))
        assert pp_del.helpEvent(pp_help, pp._table, opt, pp_idx) is True
        assert "top_secret_pw" not in QToolTip.text()
        QToolTip.hideText()
        pp.close()
        pp.deleteLater()
    finally:
        tp.close()
        tp.deleteLater()
        app.processEvents()

    hp = HistoryPage()
    hp.resize(1160, 760)
    hp.show()
    app.processEvents()
    try:
        col_w = hp.table.columnWidth(HistoryPage.COL_ENGINE)
        assert col_w >= 148
        if (QGuiApplication.platformName() or "").lower() == "windows":
            fm = QFontMetrics(hp.table.font())
            assert fm.horizontalAdvance("Bandizip (bz.exe)") <= col_w - 20
    finally:
        hp.close()
        hp.deleteLater()
        app.processEvents()


def test_u20_history_row_actions_spacing_colors_and_disabled_tooltips(isolated_p3_env) -> None:
    """U20：历史页行内操作间距 >= 12px、正常/禁用色彩分化明确、禁用态悬停显示原因 Tooltip。"""
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")

    qss = build_qss(LIGHT)
    assert 'QPushButton#RowMoreButton[actionRole="link"]' in qss
    assert 'QPushButton#RowMoreButton[actionRole="link"]:disabled' in qss

    hp = HistoryPage()
    hp.resize(1160, 760)
    hp.set_records(
        [
            {
                "id": "r_ok",
                "filename": "ok.zip",
                "status": "成功",
                "engine": "Bandizip (bz.exe)",
                "dest_path": r"E:\out\ok",
                "src_path": "",
                "finished_at": "2026-12-08 12:00:00",
            },
            {
                "id": "r_fail",
                "filename": "bad.7z",
                "status": "失败",
                "engine": "7-Zip",
                "dest_path": "",
                "src_path": "",
                "remark": "损坏",
                "finished_at": "2026-12-08 12:01:00",
            },
        ]
    )
    hp.show()
    app.processEvents()
    try:
        assert hp.table.columnWidth(HistoryPage.COL_ACTIONS) >= 204

        w_ok = hp.table.cellWidget(0, HistoryPage.COL_ACTIONS)
        assert w_ok is not None
        buttons = w_ok.findChildren(QPushButton)
        by_text = {b.text(): b for b in buttons}
        btn_open = by_text["打开目录"]
        btn_re = by_text["再次解压"]
        btn_del = by_text["删除"]

        gap_1 = btn_re.x() - (btn_open.x() + btn_open.width())
        gap_2 = btn_del.x() - (btn_re.x() + btn_re.width())
        assert gap_1 >= 12, f"打开目录与再次解压间距不足 12px: {gap_1}"
        assert gap_2 >= 12, f"再次解压与删除间距不足 12px: {gap_2}"

        assert btn_open.isEnabled()
        assert btn_open.property("actionRole") == "link"
        assert not btn_re.isEnabled()
        assert btn_re.property("actionRole") == "link"
        assert "源文件不存在" in btn_re.toolTip()
        assert btn_del.isEnabled()
        assert btn_del.property("danger") == "true"

        w_fail = hp.table.cellWidget(1, HistoryPage.COL_ACTIONS)
        fail_by_text = {b.text(): b for b in w_fail.findChildren(QPushButton)}
        assert not fail_by_text["打开目录"].isEnabled()
        assert "输出目录不存在" in fail_by_text["打开目录"].toolTip()

        # 验证禁用态按钮在父容器中拦截 ToolTip 事件并展示原因
        QToolTip.hideText()
        pos_in_container = btn_re.geometry().center()
        ev = QHelpEvent(
            QEvent.Type.ToolTip,
            pos_in_container,
            w_ok.mapToGlobal(pos_in_container),
        )
        assert w_ok.event(ev) is True
        assert QToolTip.text() == btn_re.toolTip()
        QToolTip.hideText()
    finally:
        hp.close()
        hp.deleteLater()
        app.processEvents()
