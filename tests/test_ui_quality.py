"""任务列表可读性与设置分组定位。"""
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QHelpEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem, QTableWidgetItem, QToolTip

from ui.pages.settings_page import SettingsPage
from ui.pages.tasks_page import TasksPage
from ui.theme.theme_manager import ensure_theme, get_current_theme, set_theme
from ui.theme.tokens import PAGE_MARGIN, VALID_THEME_IDS


def test_history_actions_follow_viewport_search_and_replacement():
    from PySide6.QtWidgets import QPushButton, QStackedWidget, QTableWidget, QWidget
    from ui.pages.history_page import HistoryPage

    page = HistoryPage()
    stack = QStackedWidget()
    stack.resize(1160, 600)
    stack.addWidget(QWidget())
    stack.addWidget(page)
    stack.show()
    QApplication.processEvents()
    table = page.table
    actions = page.COL_ACTIONS
    records = [dict(id=str(i), src_path=f"sample-{i}.zip") for i in range(500)]
    retried, deleted = [], []
    page.reextract_requested.connect(retried.append)
    page.delete_requested.connect(deleted.append)

    def rendered(row):
        # 调用 Qt 基类，避免直接读取的兼容路径代替真实的可见行加载。
        return QTableWidget.cellWidget(table, row, actions)

    def click(row, label):
        buttons = rendered(row).findChildren(QPushButton)
        next(b for b in buttons if b.text() == label).click()

    try:
        page.set_records(records)
        assert table.rowCount() == 500
        assert rendered(0) is None and rendered(499) is None
        assert table.cellWidget(300, actions) is not None
        stack.setCurrentWidget(page)
        QApplication.processEvents()
        first = rendered(0)
        assert first is not None and first.isVisible() and rendered(499) is None
        page.set_records(records)
        assert rendered(0) is first
        table.scrollToBottom()
        QApplication.processEvents()
        click(499, "再次解压")
        page.search_input.setText("sample-217.zip")
        QApplication.processEvents()
        click(217, "删除")
        page.set_records([dict(id="changed", src_path="new/sample-217.zip")])
        QApplication.processEvents()
        click(0, "再次解压")
        click(0, "删除")
        assert retried == ["sample-499.zip", "new/sample-217.zip"]
        assert deleted == ["217", "changed"]
        page.set_records([])
        assert table.rowCount() == 0 and not page.btn_clear_all.isEnabled()
    finally:
        stack.close()
        stack.deleteLater()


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
            assert page.jump_panel.isVisible()
    finally:
        page.close()
        set_theme(previous.name)


def test_repeat_group_jump_and_back_to_top():
    app = QApplication.instance()
    page = SettingsPage()
    page.resize(740, 540)
    page.show()
    try:
        app.processEvents()
        bar = page.scroll.verticalScrollBar()
        original_max = bar.maximum()
        assert not page.jump_panel.isVisible()
        for i in (-1, 2, 0, 5):
            button = page.btn_jump if not page.jump_panel.isVisible() else page.btn_jump_again
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            app.processEvents()
            menu = page.group_menu
            assert menu.isVisible()
            action = menu.actions()[i]
            QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())
            app.processEvents()
            assert not menu.isVisible()
            assert page.jump_panel.isVisible()
            assert page.jump_panel.geometry().bottom() < page.scroll.viewport().y()
            assert page.jump_panel.geometry().right() < page.width()
        page.resize(1024, 660)
        app.processEvents()
        assert page.width() - page.jump_panel.geometry().right() - 1 == PAGE_MARGIN
        QTest.mouseClick(page.btn_back_top, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert bar.value() == 0 and not page.jump_panel.isVisible()
        assert page.scroll.viewport().y() == 0
        page.resize(740, 540)
        app.processEvents()
        assert bar.maximum() == original_max
        bar.setValue(bar.maximum())
        assert page.jump_panel.isVisible() and bar.value() == bar.maximum()
        bar.setValue(0)
        assert not page.jump_panel.isVisible()
    finally:
        page.close()
