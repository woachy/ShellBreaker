"""P2 UI 美化批次 (U07–U14) 回归测试。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication

from ui.main_window import MainWindow
from ui.pages.settings_page import SettingsPage
from ui.theme.qss import build_qss
from ui.theme.theme_manager import ensure_theme, get_current_theme, set_theme
from ui.theme.tokens import (
    LIGHT,
    NAV_COLLAPSED_WIDTH,
    NAV_COLLAPSE_THRESHOLD,
    NAV_WIDTH,
)
from ui.widgets.drop_card import (
    DEFAULT_SUBTITLE,
    DEFAULT_TITLE,
    DRAG_SUBTITLE,
    DRAG_TITLE,
    DropCard,
)
from ui.widgets.navigation import NavigationView


def test_u07_u08_nav_width_and_fluent_capsule_paint() -> None:
    """U07/U08：侧边栏宽度 216px、Win11 圆角胶囊背景与左侧 3×16px 强调色短指示条。"""
    assert NAV_WIDTH == 216
    assert NAV_COLLAPSED_WIDTH == 48
    assert NAV_COLLAPSE_THRESHOLD == 1008

    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")
    qss = build_qss(get_current_theme())
    assert "QPushButton#NavItem" in qss
    assert "border-left: 3px" not in qss

    t = get_current_theme()
    nav = NavigationView()
    nav.resize(NAV_WIDTH, 420)
    nav.show()
    app.processEvents()
    try:
        assert nav.width() == 216

        # 选中项（默认 btn_tasks）：左侧 3×16 短指示条 + 圆角胶囊底色
        img_task = nav.btn_tasks.grab().toImage()
        assert img_task.pixelColor(6, 20).name().lower() == t.accent.lower()
        assert img_task.pixelColor(12, 6).name().lower() == t.nav_checked.lower()

        # 悬停态：圆角胶囊 nav_hover
        nav.btn_history._hovered = True
        nav.btn_history.update()
        app.processEvents()
        img_hist = nav.btn_history.grab().toImage()
        assert img_hist.pixelColor(12, 6).name().lower() == t.nav_hover.lower()

        # 汉堡按钮悬停态：圆角胶囊 nav_hover
        nav.btn_toggle._hovered = True
        nav.btn_toggle.update()
        app.processEvents()
        img_tog = nav.btn_toggle.grab().toImage()
        assert img_tog.pixelColor(12, 6).name().lower() == t.nav_hover.lower()

        # 折叠态 48px 同样具备圆角胶囊与 3×16 短指示条，且展开后图标恢复左对齐
        nav.set_collapsed(True)
        nav.set_update_badge(True, "2.0.0")
        app.processEvents()
        assert nav.width() == 48
        img_col = nav.btn_tasks.grab().toImage()
        assert img_col.pixelColor(6, 20).name().lower() == t.accent.lower()
        assert img_col.pixelColor(12, 6).name().lower() == t.nav_checked.lower()
        _ = nav.btn_settings.grab()

        nav.set_collapsed(False)
        app.processEvents()
        assert nav.width() == 216
        lay = nav.brand_row.layout()
        idx = lay.indexOf(nav.app_icon_lbl)
        assert idx >= 0
        align = lay.itemAt(idx).alignment()
        assert bool(align & Qt.AlignmentFlag.AlignLeft)
        assert bool(align & Qt.AlignmentFlag.AlignVCenter)
    finally:
        nav.close()
        nav.deleteLater()
        app.processEvents()


def test_u09_drop_card_compact_mode_and_drag_feedback() -> None:
    """U09：拖放卡空列表 128px / 有任务自动收起 56px，两种形态均有拖拽高亮反馈且保留全部公开接口。"""
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")
    t = get_current_theme()

    dc = DropCard()
    dc.move(100, 100)
    for attr in (
        "icon_box",
        "title_label",
        "subtitle_label",
        "_hint_label",
        "btn_select_files",
        "btn_select_dir",
        "btn_select_folder",
        "set_drag_active",
        "_set_drag_active",
        "set_received_hint",
        "reset_hint",
        "set_compact",
        "is_compact",
    ):
        assert hasattr(dc, attr), f"DropCard missing attribute: {attr}"
    assert DEFAULT_TITLE and DEFAULT_SUBTITLE and DRAG_TITLE and DRAG_SUBTITLE

    dc.resize(800, 128)
    dc.show()
    app.processEvents()
    try:
        assert not dc.is_compact() and dc.height() == 128
        idle_px = dc.grab().toImage().pixelColor(400, 10).name().lower()
        assert idle_px != t.accent_tint.lower()

        dc.set_drag_active(True)
        app.processEvents()
        assert dc.property("drag") == "true"
        assert dc.grab().toImage().pixelColor(400, 10).name().lower() == t.accent_tint.lower()

        dc.set_drag_active(False)
        dc.set_compact(True)
        app.processEvents()
        assert dc.is_compact() and dc.height() == 56
        assert dc.icon_box.width() == 28 and dc.icon_box.height() == 28
        assert not dc.subtitle_label.isVisible()

        dc.set_drag_active(True)
        app.processEvents()
        assert dc.property("drag") == "true"
        assert dc.grab().toImage().pixelColor(400, 10).name().lower() == t.accent_tint.lower()
        dc.set_drag_active(False)

        dc.set_received_hint("已接收: demo.zip")
        assert dc.subtitle_label.text() == "已接收: demo.zip"
        dc.reset_hint()
        assert dc.subtitle_label.text() == DEFAULT_SUBTITLE
    finally:
        dc.close()
        dc.deleteLater()
        app.processEvents()

    # MainWindow 任务增减自动联动 compact 状态
    win = MainWindow()
    win.resize(1160, 760)
    win.show()
    app.processEvents()
    try:
        card = win.tasks_page.drop_card
        assert not card.is_compact() and card.height() == 128

        win._on_task_status_changed("t_u09", "demo.zip", "正在提取 25%", "7-Zip", "")
        app.processEvents()
        assert card.is_compact() and card.height() == 56

        win._on_task_status_changed("t_u09", "demo.zip", "成功", "7-Zip", "C:/out")
        win._on_clean_finished_clicked()
        app.processEvents()
        assert not card.is_compact() and card.height() == 128
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


def test_u10_u11_u12_u13_u14_layout_pickers_passwords_settings_and_slider() -> None:
    """U10–U14：四页标题左缘一致、密码库添加按钮归位、设置页对齐/隐藏下拉框/PathPicker/QSlider。"""
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")

    qss = build_qss(LIGHT)
    assert "rgba(" not in qss
    assert "QSlider:horizontal" in qss
    assert "QSlider::add-page:horizontal" in qss
    assert "border-radius: 9px;" in qss
    assert "margin: -7px 0px;" in qss

    win = MainWindow()
    win.resize(1160, 760)
    win.nav.set_collapsed(False)
    win.show()
    app.processEvents()
    try:
        def _collect_title_x() -> dict[str, int]:
            xs: dict[str, int] = {}
            for name, idx, page in (
                ("tasks", 0, win.tasks_page),
                ("history", 1, win.history_page),
                ("passwords", 2, win.passwords_page),
                ("settings", 3, win.settings_page),
            ):
                win.nav.set_current_index(idx)
                win._on_nav_page_changed(idx)
                app.processEvents()
                xs[name] = page.title_label.mapTo(win, QPoint(0, 0)).x()
            return xs

        # U11：1160x760 展开、1160x760 折叠、900x600 折叠、自定义壁纸下 4 页标题左缘一致
        for mode in ("light", "monet_custom_wallpaper"):
            set_theme(mode)
            win.resize(1160, 760)
            win.nav.set_collapsed(False)
            app.processEvents()
            xs_exp = _collect_title_x()
            assert len(set(xs_exp.values())) == 1, f"{mode} expanded X mismatch: {xs_exp}"

            win.nav.set_collapsed(True)
            app.processEvents()
            xs_col = _collect_title_x()
            assert len(set(xs_col.values())) == 1, f"{mode} collapsed X mismatch: {xs_col}"

            win.resize(900, 600)
            app.processEvents()
            xs_narrow = _collect_title_x()
            assert len(set(xs_narrow.values())) == 1, f"{mode} narrow X mismatch: {xs_narrow}"

        # 恢复 1160x760 展开检验 U10/U11/U12/U13
        set_theme("light")
        win.resize(1160, 760)
        win.nav.set_collapsed(False)
        app.processEvents()

        # U11：密码库「添加密码」移入全部密码卡片工具栏
        pp = win.passwords_page
        assert pp._btn_add.parentWidget() is not pp.header_plate
        assert pp._btn_add.parentWidget() is pp.table_card.layout().itemAt(0).widget()

        # U12 & U13：设置页保存提示居中于标题行、主题下拉框隐藏且与色卡双向同步
        win.nav.set_current_index(3)
        win._on_nav_page_changed(3)
        app.processEvents()
        sp: SettingsPage = win.settings_page
        assert not sp.combo_theme.isVisible()

        t_cy = sp.title_label.mapTo(win, QPoint(0, sp.title_label.height() // 2)).y()
        s_cy = sp.status_label.mapTo(win, QPoint(0, sp.status_label.height() // 2)).y()
        assert abs(t_cy - s_cy) <= 2

        idx_dark = sp.combo_theme.findData("dark")
        sp.combo_theme.setCurrentIndex(idx_dark)
        app.processEvents()
        assert sp.theme_cards["dark"].isChecked()
        assert not sp.combo_theme.isVisible()

        # U10：PathPicker 32x32 纯图标浏览、拉伸宽度完整展示占位文字、内嵌 × 清除
        for picker in (
            sp.picker_bandizip,
            sp.picker_winrar,
            sp.picker_sevenzip,
            sp.picker_custom,
            sp.picker_watch_folder,
        ):
            assert picker.line_edit.property("mono") == "true"
            assert picker.btn_browse.size().width() == 32
            assert picker.btn_browse.size().height() == 32
            assert picker.btn_browse.text() == ""
            ph_w = picker.line_edit.fontMetrics().horizontalAdvance(picker.line_edit.placeholderText())
            assert picker.line_edit.width() > ph_w + 24

        sp.picker_sevenzip.set_path("C:/fake/7z.exe")
        app.processEvents()
        assert sp.picker_sevenzip.btn_clear.isVisible()
        assert sp.picker_sevenzip.line_edit.textMargins().right() == 26
        emitted: list[str] = []
        sp.picker_sevenzip.path_changed.connect(emitted.append)
        sp.picker_sevenzip.btn_clear.click()
        app.processEvents()
        assert sp.picker_sevenzip.path() == ""
        assert emitted == [""]
        assert not sp.picker_sevenzip.btn_clear.isVisible()
        assert sp.picker_sevenzip.line_edit.textMargins().right() == 0
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()
