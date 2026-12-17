"""任务列表可读性与设置分组定位。"""
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QHelpEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem, QTableWidgetItem, QToolTip

from ui.pages.settings_page import SettingsPage
from ui.pages.tasks_page import TasksPage
from ui.theme.theme_manager import ensure_theme, get_current_theme, set_theme
from ui.theme.tokens import VALID_THEME_IDS


def test_task_display_preserves_engine_details_and_filename_suffix():
    page = TasksPage()
    page.resize(900, 540)
    page.show()
    try:
        table = page.table
        initial_hint = page.subtitle_label.text()
        table.insertRow(0)
        original = "Bandizip (bz.exe)"
        table.setItem(0, page.COL_ENGINE, QTableWidgetItem(original))
        page.update_empty_state()
        QApplication.processEvents()
        assert "双击成功" in page.subtitle_label.text()
        assert "失败" in page.subtitle_label.text()
        delegate = table.itemDelegateForColumn(page.COL_ENGINE)
        index = table.model().index(0, page.COL_ENGINE)
        assert delegate.cell_text(index) == "Bandizip"
        assert index.data() == original
        pos = table.visualRect(index).center()
        event = QHelpEvent(QEvent.Type.ToolTip, pos, table.viewport().mapToGlobal(pos))
        assert delegate.helpEvent(event, table, QStyleOptionViewItem(), index)
        assert QToolTip.text() == original
        filename = table.itemDelegateForColumn(page.COL_FILENAME)
        assert filename.elide_mode_for_text("压缩包.7z.001") == Qt.TextElideMode.ElideMiddle
        page._position_row_more_button(0)
        remark = table.itemDelegateForColumn(page.COL_REMARK)
        rect = table.visualRect(table.model().index(0, page.COL_REMARK))
        assert rect.right() - remark.RIGHT_PADDING < page.btn_row_more.x()
        table.setRowCount(0)
        page.update_empty_state()
        assert page.subtitle_label.text() == initial_hint
    finally:
        QToolTip.hideText()
        page.close()


def test_group_navigation_and_theme_geometry():
    app = QApplication.instance()
    previous = get_current_theme()
    ensure_theme(app, "light")
    page = SettingsPage()
    page.resize(900, 560)
    page.show()
    try:
        groups = [page.grp_engine, page.grp_output, page.grp_perf, page.grp_behavior,
                  page.grp_system, page.grp_appearance, page.grp_advanced, page.grp_about]
        actions = page.group_menu.actions()
        assert [a.text() for a in actions] == [g.title_label.text() for g in groups]
        geometries = set()
        pixels = set()
        for mode in VALID_THEME_IDS:
            set_theme(mode)
            app.processEvents()
            image = page.grp_engine.card.grab().toImage()
            assert not image.isNull()
            pixels.add(image.pixelColor(10, 16).name())
            geometries.add((page.btn_jump.geometry().getRect(), page.grp_engine.geometry().getRect()))
        assert len(geometries) == 1
        assert len(pixels) > 1
        page.btn_jump.click()
        app.processEvents()
        assert page.group_menu.isVisible()
        page.group_menu.hide()
        actions[-1].trigger()
        page.activateWindow()
        app.processEvents()
        QTest.keyClick(page.scroll, Qt.Key.Key_G, Qt.KeyboardModifier.ControlModifier)
        app.processEvents()
        assert page.group_menu.isVisible()
        page.group_menu.hide()
        for action, group in reversed(list(zip(actions, groups))):
            action.trigger()
            app.processEvents()
            y = group.mapTo(page.scroll.viewport(), QPoint()).y()
            assert 0 <= y < page.scroll.viewport().height()
    finally:
        page.close()
        set_theme(previous.name)
