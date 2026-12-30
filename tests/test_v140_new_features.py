"""v1.4.0 全新 6 项核心特性集成与回归测试套件（完全隔离，支持 offscreen 离屏运行）：
1. 窗口尺寸记忆恢复、多屏越界夹紧与侧边栏 < 1008 阈值联动状态机
2. 4 页导航与「历史记录」页面（终态入库、跳过拒收、过滤、单删、清空、再次解压直通与缺源提示）
3. 第 7 主题「自定义壁纸」（选图缩放导入、浅色 OKLCH 锁定、遮罩滑块像素实测、原生弹窗防黑底）
4. 「确认开始」主按钮与「拖入后自动开始解压」开关（待开始入队、监听/CLI 直通、右键菜单校验、跳过项纳入待解压端到端）
5. 单任务切换引擎与单独修改输出目录覆写（待开始预设 + 终态原地重启投递至独立目录 + 行尾 ⋯ 悬停触发）
6. .lz4 魔数探测与 .apk 白名单防回归
"""
from __future__ import annotations

import json
import sys
import time
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from PySide6.QtCore import QEvent, QEventLoop, QPoint, QPointF, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QImage, QMouseEvent
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMenu, QMessageBox

import core.engine as engine_mod
import core.sandbox as sb_mod
import data.config_manager as cfg_mod
import data.history_manager as history_mod
import ui.main_window as mw_mod
from core.engine import EngineType, get_engine_display_name, list_available_engines
from core.sandbox import detect_archive_type, detect_embedded_archive
from data.config_manager import ConfigManager, DEFAULT_CONFIG
from data.password_manager import PasswordManager
from ui.main_window import MainWindow
from ui.pages.settings_page import SettingsPage
from ui.pages.tasks_page import TasksPage
from ui.theme.monet import invalidate_wallpaper_cache, resolve_custom_wallpaper_path
from ui.theme.theme_manager import ensure_theme, get_current_theme, set_theme
from ui.widgets.status_pill import status_palette


def _pump_events(duration_ms: int = 30) -> None:
    app = QApplication.instance()
    if app is None:
        return
    loop = QEventLoop()
    QTimer.singleShot(max(1, int(duration_ms)), loop.quit)
    loop.exec()
    app.processEvents()


def _wait_until(predicate, timeout_s: float = 15.0, step_ms: int = 35) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        _pump_events(step_ms)
    return bool(predicate())


@pytest.fixture()
def isolated_v140_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """严格隔离 config.json / passwords.json / history.json / 沙箱与事务日志。"""
    cfg_file = tmp_path / "data" / "config.json"
    pwd_file = tmp_path / "data" / "passwords.json"
    hist_file = tmp_path / "data" / "history.json"
    sb_root = tmp_path / "sandbox"
    journal_file = tmp_path / "logs" / "rename_journal.json"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    journal_file.parent.mkdir(parents=True, exist_ok=True)

    cfg_file.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False), encoding="utf-8")
    pwd_file.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", cfg_file)
    monkeypatch.setattr(history_mod, "HISTORY_PATH", hist_file)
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

    yield tmp_path, cfg, pwd, hist_file

    invalidate_wallpaper_cache()
    set_theme("light")
    ConfigManager._instance = None
    PasswordManager._instance = None


def _make_mock_screen(width: int, height: int):
    mock_screen = MagicMock()
    mock_screen.availableGeometry.return_value = QRect(0, 0, width, height)
    return mock_screen


def _install_qmenu_interceptor(
    monkeypatch: pytest.MonkeyPatch,
    *,
    choose_text: list[str | None] | None = None,
    choose_sub_item: list[tuple[str, str] | None] | None = None,
    captured_top: dict[str, object] | None = None,
    captured_sub: dict[str, dict[str, object]] | None = None,
):
    """拦截 ui.main_window.QMenu.exec，收集顶级菜单项与子菜单项。"""
    top_map = captured_top if captured_top is not None else {}
    sub_map = captured_sub if captured_sub is not None else {}

    def _custom_qmenu(*args, **kwargs):
        menu = QMenu(*args, **kwargs)

        def _fake_exec(*_a, **_kw):
            top_map.clear()
            sub_map.clear()
            for act in menu.actions():
                txt = act.text()
                if not txt:
                    continue
                top_map[txt] = act
                sub = act.menu()
                if sub is not None:
                    sub_map[txt] = {
                        sa.text(): sa for sa in sub.actions() if sa.text()
                    }
            if choose_sub_item and choose_sub_item[0] is not None:
                parent_txt, item_txt = choose_sub_item[0]
                return sub_map.get(parent_txt, {}).get(item_txt)
            if choose_text and choose_text[0] is not None:
                return top_map.get(choose_text[0])
            return None

        menu.exec = _fake_exec
        return menu

    monkeypatch.setattr(mw_mod, "QMenu", _custom_qmenu)
    return top_map, sub_map


# ==================== 1. 窗口尺寸记忆、屏幕夹紧与侧边栏状态机 ====================


def test_window_geometry_memory_clamping_and_nav_collapse_state_machine(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, cfg, _pwd, _hist = isolated_v140_env
    cfg_file = tmp_path / "data" / "config.json"

    # 1) 多屏越界夹紧：目标 3000x2000 超过屏幕 1280x720 -> 夹紧到 1280x720
    cfg.set("window_width", 3000)
    cfg.set("window_height", 2000)
    cfg.set("nav_collapsed", False)
    cfg.save()

    monkeypatch.setattr(
        QGuiApplication, "primaryScreen", staticmethod(lambda: _make_mock_screen(1280, 720))
    )
    win = MainWindow()
    win.show()
    _pump_events(20)
    try:
        assert win.size() == QSize(1280, 720)
        assert not win.nav.is_collapsed()
        assert win._user_nav_collapsed is False

        # 2) 跨过 1008 阈值自动折叠，但不覆写 _user_nav_collapsed
        win.resize(960, 680)
        _pump_events(20)
        assert win.nav.is_collapsed() is True
        assert win._user_nav_collapsed is False

        # 3) 窄窗下手动点击 btn_toggle 立即展开，并更新 _user_nav_collapsed 与磁盘配置
        win.nav.btn_toggle.click()
        _pump_events(20)
        assert win.nav.is_collapsed() is False
        assert win._user_nav_collapsed is False
        assert cfg.get("nav_collapsed") is False

        # 窄窗下再次点击收起，记录偏好 True
        win.nav.btn_toggle.click()
        _pump_events(20)
        assert win.nav.is_collapsed() is True
        assert win._user_nav_collapsed is True

        # 展开偏好设为 False，切回宽窗 >= 1008 自动恢复展开
        win.nav.btn_toggle.click()
        _pump_events(20)
        win.resize(1120, 700)
        _pump_events(20)
        assert win.nav.is_collapsed() is False

        # 宽窗下手动折叠 -> 窄窗 -> 宽窗：保持用户折叠偏好 True
        win.nav.btn_toggle.click()
        _pump_events(20)
        assert win.nav.is_collapsed() is True
        assert win._user_nav_collapsed is True
        win.resize(950, 700)
        _pump_events(20)
        assert win.nav.is_collapsed() is True
        win.resize(1180, 710)
        _pump_events(20)
        assert win.nav.is_collapsed() is True
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)

    # 验证 closeEvent 持久化
    disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert disk["window_width"] == 1180
    assert disk["window_height"] == 710
    assert disk["window_maximized"] is False
    assert disk["nav_collapsed"] is True

    # 4) 过小尺寸夹紧到最小 900x600，最大化标记恢复
    cfg.set("window_width", 500)
    cfg.set("window_height", 400)
    cfg.set("window_maximized", True)
    cfg.set("nav_collapsed", False)
    cfg.save()
    monkeypatch.setattr(
        QGuiApplication, "primaryScreen", staticmethod(lambda: _make_mock_screen(1920, 1080))
    )
    win2 = MainWindow()
    try:
        assert win2._last_normal_size == QSize(900, 600)
        # 初始窄窗 (< 1008) 自动收起，但不破坏保存的 nav_collapsed=False
        assert win2.nav.is_collapsed() is True
        assert win2._user_nav_collapsed is False
        assert win2._restore_maximized_on_show is True
        win2.show()
        _pump_events(30)
        assert win2._restore_maximized_on_show is False
    finally:
        win2.close()
        win2.deleteLater()
        _pump_events(20)


# ==================== 2. 4 页导航与「历史记录」页面联动 ====================


def test_history_page_navigation_recording_filtering_and_reextract(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, cfg, _pwd, hist_file = isolated_v140_env
    cfg.set("min_file_size_mb", 0)
    cfg.set("auto_confirm_extract", False)
    cfg.set("output_mode", "custom")
    out_dir = tmp_path / "hist_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg.set("custom_output_path", str(out_dir))
    cfg.save()

    src_zip = tmp_path / "history_sample.zip"
    with zipfile.ZipFile(src_zip, "w") as zf:
        zf.writestr("hello.txt", "history payload ok")

    win = MainWindow()
    win.show()
    _pump_events(20)
    try:
        # 4 页动态索引精确对齐
        assert win.stack.count() == 4
        assert win.stack.indexOf(win.tasks_page) == 0
        assert win.stack.indexOf(win.history_page) == 1
        assert win.stack.indexOf(win.passwords_page) == 2
        assert win.stack.indexOf(win.settings_page) == 3

        win.nav.btn_history.click()
        assert win.stack.currentWidget() is win.history_page
        win.btn_password_mgr.click()
        assert win.stack.currentWidget() is win.passwords_page
        win.btn_settings.click()
        assert win.stack.currentWidget() is win.settings_page
        win.nav.btn_tasks.click()
        assert win.stack.currentWidget() is win.tasks_page

        # 成功 / 失败 / 中止写入历史（含去重），跳过项绝不写入
        win._on_task_registered("t_ok", str(src_zip))
        win._on_task_status_changed("t_ok", "history_sample.zip", "正在提取", "7-Zip", "")
        win._on_task_layer_progress("t_ok", 100, 2, "已完成第 2 次解压")
        win._on_task_status_changed("t_ok", "history_sample.zip", "成功", "7-Zip", str(out_dir))
        # 重复信号不重复写入
        win._on_task_status_changed("t_ok", "history_sample.zip", "成功", "7-Zip", str(out_dir))

        win._on_task_registered("t_fail", str(tmp_path / "broken.rar"))
        win._on_task_status_changed(
            "t_fail", "broken.rar", "失败(缺失分卷: part2)", "WinRAR", "缺少 part2"
        )

        win._on_task_registered("t_abort", str(tmp_path / "cancelled.7z"))
        win._on_task_status_changed("t_abort", "cancelled.7z", "已中止", "7-Zip", "用户手动中止")

        win._on_task_registered("t_skip", str(tmp_path / "app.apk"))
        win._on_task_status_changed("t_skip", "app.apk", "已跳过", "", "受保护终点程序 (.apk)")

        win._on_task_registered("t_skip_small", str(tmp_path / "tiny.zip"))
        win._on_task_status_changed("t_skip_small", "tiny.zip", "已跳过(文件过小)", "7-Zip", "")

        assert hist_file.is_file()
        recs = win.history_manager.get_records()
        assert len(recs) == 3
        assert [r["filename"] for r in recs] == [
            "cancelled.7z",
            "broken.rar",
            "history_sample.zip",
        ]
        assert recs[2]["layers"] == 2
        assert recs[2]["dest_path"] == str(out_dir)

        # 切换到历史页验证列表渲染与搜索过滤
        win.nav.btn_history.click()
        _pump_events(20)
        hp = win.history_page
        assert hp.table.rowCount() == 3
        hp.search_input.setText("broken")
        _pump_events(20)
        visible_rows = [r for r in range(hp.table.rowCount()) if not hp.table.isRowHidden(r)]
        assert len(visible_rows) == 1
        assert hp.table.item(visible_rows[0], hp.COL_FILENAME).text() == "broken.rar"
        hp.search_input.setText("")
        _pump_events(20)

        # 单条删除
        win._on_history_delete_requested(recs[0]["id"])
        assert len(win.history_manager.get_records()) == 2
        assert hp.table.rowCount() == 2

        # 再次解压：在 auto_confirm_extract=False 下依然切回任务页并 force_auto_start=True 直接解压
        win.history_page.reextract_requested.emit(str(src_zip))
        assert win.stack.currentIndex() == 0
        assert _wait_until(
            lambda: (out_dir / "history_sample" / "hello.txt").is_file()
            and len(win.history_manager.get_records()) == 3,
            timeout_s=15.0,
        )
        assert (out_dir / "history_sample" / "hello.txt").read_text(encoding="utf-8") == "history payload ok"

        # 源文件被删后点「再次解压」弹出友好提示
        missing_src = tmp_path / "deleted_archive.zip"
        info_calls: list[tuple] = []
        monkeypatch.setattr(
            QMessageBox,
            "information",
            lambda parent, title, msg, *a, **kw: info_calls.append((title, msg)),
        )
        win.history_page.reextract_requested.emit(str(missing_src))
        assert len(info_calls) == 1
        assert "源文件不存在" in info_calls[0][1]

        # 一键清空（弹窗取消保留记录，弹窗确认则清空）
        monkeypatch.setattr(mw_mod.ContentDialog, "exec", lambda self_dlg: mw_mod.QDialog.DialogCode.Rejected)
        win.history_page.clear_all_requested.emit()
        assert len(win.history_manager.get_records()) == 3

        monkeypatch.setattr(mw_mod.ContentDialog, "exec", lambda self_dlg: mw_mod.QDialog.DialogCode.Accepted)
        win.history_page.clear_all_requested.emit()
        assert win.history_manager.get_records() == []
        assert hp.table.rowCount() == 0
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)


# ==================== 3. 第 7 主题「自定义壁纸」 ====================


def test_custom_wallpaper_theme_import_mask_slider_and_native_dialog(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, cfg, _pwd, _hist = isolated_v140_env
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")

    # 构造一张超大 (>2560) 鲜艳红色图片验证缩放、缓存、OKLCH 浅色拾色与遮罩像素变化
    src_img_path = tmp_path / "huge_red_wallpaper.png"
    big_img = QImage(3000, 1800, QImage.Format.Format_RGB32)
    big_img.fill(QColor("#E03030"))
    assert big_img.save(str(src_img_path))

    bad_img_path = tmp_path / "corrupt_wallpaper.png"
    bad_img_path.write_bytes(b"not an image")

    win = MainWindow()
    win.resize(1040, 680)
    win.show()
    _pump_events(20)
    try:
        win.nav.btn_settings.click()
        _pump_events(20)
        sp: SettingsPage = win.settings_page
        assert len(sp.theme_cards) == 7
        assert not sp.custom_wallpaper_panel.isVisible()

        # 切换到自定义壁纸主题
        sp.theme_cards["monet_custom_wallpaper"].click()
        _pump_events(20)
        assert cfg.get("theme") == "monet_custom_wallpaper"
        assert sp.custom_wallpaper_panel.isVisible()
        assert get_current_theme().is_dark is False
        assert not sp.btn_clear_wallpaper.isEnabled()

        # 坏图片校验返回 False
        warn_calls: list[str] = []
        monkeypatch.setattr(
            QMessageBox,
            "warning",
            lambda parent, title, text, *a, **kw: warn_calls.append(text),
        )
        assert sp.apply_custom_wallpaper_file(bad_img_path) is False
        assert len(warn_calls) == 1

        # 有效大图导入并缩放至 <= 2560，隔离落盘在 tmp_path/data/ 下（绝不污染仓库 data/）
        assert sp.apply_custom_wallpaper_file(src_img_path) is True
        resolved_wp = resolve_custom_wallpaper_path()
        assert resolved_wp is not None
        assert resolved_wp.parent == (tmp_path / "data").resolve()
        cached_img = QImage(str(resolved_wp))
        assert not cached_img.isNull()
        assert cached_img.width() <= 2560 and cached_img.height() <= 2560
        assert cached_img.width() == 2560 and cached_img.height() == 1536
        assert sp.btn_clear_wallpaper.isEnabled()
        assert sp.lbl_wallpaper_name.text() == resolved_wp.name

        # 必须保持浅色锁定，且 card/window 为 6 位不透明色
        t = get_current_theme()
        assert t.is_dark is False
        assert len(t.card) == 7 and len(t.window) == 7

        # 遮罩滑块改变后 Shell.grab() 像素真实变化
        sp.slider_wallpaper_mask.setValue(30)
        _pump_events(30)
        assert sp.lbl_wallpaper_mask_val.text() == "30%"
        assert cfg.get("custom_wallpaper_mask_opacity") == 30
        px_low_mask = win.shell.grab().toImage().pixelColor(520, 340)

        sp.slider_wallpaper_mask.setValue(92)
        _pump_events(30)
        assert sp.lbl_wallpaper_mask_val.text() == "92%"
        assert cfg.get("custom_wallpaper_mask_opacity") == 92
        px_high_mask = win.shell.grab().toImage().pixelColor(520, 340)

        # 低遮罩更透出红壁纸 (R 分量明显高于高遮罩趋向浅白底色)
        assert px_low_mask != px_high_mask
        assert px_low_mask.red() > px_high_mask.red() or px_low_mask.green() < px_high_mask.green()

        # 原生 QMessageBox / QInputDialog 在自定义壁纸主题下 100% 不透明 card 底色（防黑底）
        expected_card = QColor(t.card).name().lower()
        mb = QMessageBox(win)
        mb.setWindowTitle("测试")
        mb.setText("防黑底检查")
        mb.show()
        _pump_events(20)
        mb_px = mb.grab().toImage().pixelColor(8, 8)
        mb.close()
        assert mb_px.alpha() == 255
        assert mb_px.name().lower() == expected_card

        inp = QInputDialog(win)
        inp.setWindowTitle("输入")
        inp.setLabelText("值:")
        inp.show()
        _pump_events(20)
        inp_px = inp.grab().toImage().pixelColor(8, 8)
        inp.close()
        assert inp_px.alpha() == 255
        assert inp_px.name().lower() == expected_card

        # 设置页 reload_from_config 与 flush 双向同步验证
        sp.slider_wallpaper_mask.setValue(80)
        assert sp.flush() is True
        assert cfg.get("custom_wallpaper_mask_opacity") == 80
        cfg.set("custom_wallpaper_mask_opacity", 55)
        sp.reload_from_config()
        assert sp.slider_wallpaper_mask.value() == 55
        assert sp.lbl_wallpaper_mask_val.text() == "55%"

        # 清除壁纸后恢复默认状态并清理缓存文件
        sp.btn_clear_wallpaper.click()
        _pump_events(20)
        assert cfg.get("custom_wallpaper_path") == ""
        assert resolve_custom_wallpaper_path() is None
        assert not sp.btn_clear_wallpaper.isEnabled()
        assert "未选择图片" in sp.lbl_wallpaper_name.text()
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)


# ==================== 4. 确认开始、自动确认开关与跳过项纳入 ====================


def test_auto_confirm_switch_pending_flow_watch_bypass_and_include_skipped(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, cfg, _pwd, hist_file = isolated_v140_env
    out_dir = tmp_path / "confirm_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg.set("output_mode", "custom")
    cfg.set("custom_output_path", str(out_dir))
    cfg.set("min_file_size_mb", 0)
    cfg.save()

    z_manual = tmp_path / "manual_wait.zip"
    with zipfile.ZipFile(z_manual, "w") as zf:
        zf.writestr("manual.txt", "manual wait ok")

    z_watch = tmp_path / "watch_auto.zip"
    with zipfile.ZipFile(z_watch, "w") as zf:
        zf.writestr("watch.txt", "watch bypass ok")

    scan_dir = tmp_path / "scan_folder"
    scan_dir.mkdir()
    z_small_skip = scan_dir / "small_skipped.zip"
    with zipfile.ZipFile(z_small_skip, "w") as zf:
        zf.writestr("small.txt", "included from skip ok")

    win = MainWindow()
    win.show()
    _pump_events(20)
    try:
        tp: TasksPage = win.tasks_page
        sp: SettingsPage = win.settings_page

        # 默认开启 auto_confirm_extract 且无待开始任务 -> 按钮隐藏
        assert cfg.get("auto_confirm_extract") is True
        assert sp.cb_auto_confirm.isChecked() is True
        assert not tp.btn_confirm_start.isVisible()

        # 关闭「拖入后自动开始解压」开关 -> 按钮显现但禁用
        sp.cb_auto_confirm.setChecked(False)
        _pump_events(20)
        assert cfg.get("auto_confirm_extract") is False
        assert tp.btn_confirm_start.isVisible()
        assert not tp.btn_confirm_start.isEnabled()
        assert tp.btn_confirm_start.text() == "确认开始"

        # 手动拖入单文件进入「待开始」
        win._on_drop_paths_ready([str(z_manual)])
        _pump_events(20)
        assert win._table.rowCount() == 1
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "待开始"
        assert tp.btn_confirm_start.isEnabled()
        assert tp.btn_confirm_start.text() == "确认开始 (1)"

        # 状态胶囊配色与筛选胶囊归类验证
        t = get_current_theme()
        assert status_palette(t, "待开始") == (t.accent, t.accent_tint)
        tp.filter_buttons["running"].click()
        assert not tp.table.isRowHidden(0)
        tp.filter_buttons["all"].click()

        # 点击「清空已完成」绝不可误删「待开始」行
        tp.btn_clean_finished.click()
        assert win._table.rowCount() == 1
        assert win._task_queue.pending_confirm_count() == 1

        # 监听文件夹直通自动解压，不受 auto_confirm_extract=False 拦截
        win._on_watch_file_ready(str(z_watch))
        assert _wait_until(
            lambda: (out_dir / "watch_auto" / "watch.txt").is_file(),
            timeout_s=15.0,
        )
        # 手动文件仍保持「待开始」，未偷跑
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "待开始"
        assert not (out_dir / "manual_wait").exists()

        # 校验「待开始」右键菜单可用/置灰项
        chosen_top: list[str | None] = [None]
        top_map, sub_map = _install_qmenu_interceptor(monkeypatch, choose_text=chosen_top)
        pos_pending = QPoint(10, win._table.rowViewportPosition(0) + 5)
        win._on_table_context_menu(pos_pending)

        assert top_map["确认开始此任务"].isEnabled()
        assert top_map["打开源路径"].isEnabled()
        assert top_map["切换引擎解压"].isEnabled()
        assert top_map["单独修改输出目录..."].isEnabled()
        assert top_map["从列表中移除"].isEnabled()
        assert not top_map["打开所在目录"].isEnabled()
        assert not top_map["复制输出路径"].isEnabled()
        assert not top_map["中止解压"].isEnabled()
        assert not top_map["重新解压"].isEnabled()

        # 从列表中移除「待开始」行 -> 清理待开始队列且不产生已中止历史记录
        hist_before = len(win.history_manager.get_records())
        chosen_top[0] = "从列表中移除"
        win._on_table_context_menu(pos_pending)
        assert win._task_queue.pending_confirm_count() == 0
        assert not tp.btn_confirm_start.isEnabled()
        assert len(win.history_manager.get_records()) == hist_before

        # 重新拖入 manual_wait.zip，并设置 min_file_size_mb=50 扫描文件夹产出「已跳过(文件过小)」
        win._on_drop_paths_ready([str(z_manual)])
        cfg.set("min_file_size_mb", 50)
        win._handle_directory_drop(str(scan_dir))
        _pump_events(20)

        skip_row = next(
            r
            for r in range(win._table.rowCount())
            if win._get_cell_text(r, TasksPage.COL_FILENAME) == "small_skipped.zip"
        )
        assert "跳过" in win._get_cell_text(skip_row, TasksPage.COL_STATUS)

        # 右键「纳入待解压」-> 原地翻转为「待开始」并点亮确认开始 (2)
        chosen_top[0] = "纳入待解压"
        pos_skip = QPoint(10, win._table.rowViewportPosition(skip_row) + 5)
        win._on_table_context_menu(pos_skip)
        assert "纳入待解压" in top_map
        assert win._get_cell_text(skip_row, TasksPage.COL_STATUS) == "待开始"
        assert win._task_queue.pending_confirm_count() == 2
        assert tp.btn_confirm_start.text() == "确认开始 (2)"

        # 点击右上角「确认开始 (2)」一次性全部真实解压成功
        tp.btn_confirm_start.click()
        assert _wait_until(
            lambda: (out_dir / "manual_wait" / "manual.txt").is_file()
            and (out_dir / "small_skipped" / "small.txt").is_file(),
            timeout_s=15.0,
        )
        assert win._task_queue.pending_confirm_count() == 0
        assert tp.btn_confirm_start.text() == "确认开始"
        assert not tp.btn_confirm_start.isEnabled()

        # 多选批量「纳入待解压」、批量「从列表中移除」与批量「确认开始」
        from PySide6.QtCore import QItemSelectionModel

        z_s1 = scan_dir / "batch_s1.zip"
        z_s2 = scan_dir / "batch_s2.zip"
        with zipfile.ZipFile(z_s1, "w") as zf:
            zf.writestr("s1.txt", "1")
        with zipfile.ZipFile(z_s2, "w") as zf:
            zf.writestr("s2.txt", "2")
        win._on_task_registered("bs1", str(z_s1))
        win._on_task_status_changed("bs1", "batch_s1.zip", "已跳过(文件过小)", "7-Zip", "")
        win._on_task_registered("bs2", str(z_s2))
        win._on_task_status_changed("bs2", "batch_s2.zip", "已跳过(文件过小)", "7-Zip", "")
        r_bs1 = win._task_rows["bs1"]
        r_bs2 = win._task_rows["bs2"]

        sel_model = win._table.selectionModel()
        win._table.clearSelection()
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        sel_model.select(win._table.model().index(r_bs1, 0), flags)
        sel_model.select(win._table.model().index(r_bs2, 0), flags)
        chosen_top[0] = "批量纳入待解压 (2)"
        win._on_table_context_menu(QPoint(10, win._table.rowViewportPosition(r_bs1) + 5))
        assert win._get_cell_text(r_bs1, TasksPage.COL_STATUS) == "待开始"
        assert win._get_cell_text(r_bs2, TasksPage.COL_STATUS) == "待开始"
        assert win._task_queue.pending_confirm_count() == 2

        win._table.clearSelection()
        sel_model.select(win._table.model().index(r_bs1, 0), flags)
        sel_model.select(win._table.model().index(r_bs2, 0), flags)
        chosen_top[0] = "批量确认开始 (2)"
        win._on_table_context_menu(QPoint(10, win._table.rowViewportPosition(r_bs1) + 5))
        assert _wait_until(
            lambda: (out_dir / "batch_s1" / "s1.txt").is_file()
            and (out_dir / "batch_s2" / "s2.txt").is_file(),
            timeout_s=15.0,
        )

        # 多选待开始行批量从列表中移除
        win._on_drop_paths_ready([str(z_manual), str(z_watch)])
        _pump_events(20)
        pending_rows = [
            r for r in range(win._table.rowCount()) if win._get_cell_text(r, TasksPage.COL_STATUS) == "待开始"
        ]
        assert len(pending_rows) == 2
        win._table.clearSelection()
        for pr in pending_rows:
            sel_model.select(win._table.model().index(pr, 0), flags)
        chosen_top[0] = "批量从列表中移除 (2)"
        win._on_table_context_menu(QPoint(10, win._table.rowViewportPosition(pending_rows[0]) + 5))
        assert win._task_queue.pending_confirm_count() == 0
    finally:
        # 即使断言在待开始阶段失败，离屏清理也不能停在退出询问中。
        with patch.object(win, "confirm_exit", return_value=True):
            win.close()
        win.deleteLater()
        _pump_events(20)


# ==================== 5. 单任务切换引擎、单独修改输出目录与行尾 ⋯ 按钮 ====================


def test_single_task_overrides_and_hover_row_more_button(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, cfg, _pwd, _hist = isolated_v140_env
    default_out = tmp_path / "default_out"
    override_out_1 = tmp_path / "override_out_pending"
    override_out_2 = tmp_path / "override_out_terminal"
    for d in (default_out, override_out_1, override_out_2):
        d.mkdir(parents=True, exist_ok=True)

    cfg.set("output_mode", "custom")
    cfg.set("custom_output_path", str(default_out))
    cfg.set("min_file_size_mb", 0)
    cfg.set("auto_confirm_extract", False)
    cfg.save()

    z_override = tmp_path / "override_pack.zip"
    with zipfile.ZipFile(z_override, "w") as zf:
        zf.writestr("payload.txt", "override directory ok")

    win = MainWindow()
    win.resize(1160, 720)
    win.show()
    _pump_events(20)
    try:
        tp: TasksPage = win.tasks_page
        # 保持 5 列结构
        assert tp.table.columnCount() == 5
        assert not tp.btn_row_more.isVisible()

        # 加入一个待开始任务
        win._on_drop_paths_ready([str(z_override)])
        _pump_events(20)
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "待开始"

        # 模拟鼠标悬停第 0 行 -> 显示 btn_row_more，离开后隐藏，点击发射 row_more_requested 并弹出菜单
        vp = tp.table.viewport()
        row_y = tp.table.rowViewportPosition(0) + tp.table.rowHeight(0) // 2
        pt = QPointF(40.0, float(row_y))
        move_ev = QMouseEvent(
            QEvent.Type.MouseMove,
            pt,
            QPointF(vp.mapToGlobal(pt.toPoint())),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(vp, move_ev)
        _pump_events(20)
        assert tp.btn_row_more.isVisible()

        emitted_more: list[tuple[int, QPoint]] = []
        tp.row_more_requested.connect(lambda r, p: emitted_more.append((r, p)))

        # 拦截菜单：先验证可用引擎列表，点击 7-Zip 预设引擎
        choose_sub: list[tuple[str, str] | None] = [None]
        choose_top: list[str | None] = [None]
        top_map, sub_map = _install_qmenu_interceptor(
            monkeypatch, choose_text=choose_top, choose_sub_item=choose_sub
        )
        avail = list_available_engines(cfg)
        assert len(avail) >= 1
        target_etype, _exe, target_disp = avail[-1]
        # 通过 btn_row_more 弹出菜单设置引擎覆写
        # 先找菜单里对应项文本（可能带"（当前）"后缀）
        tp.btn_row_more.click()
        eng_item_key = next(k for k in sub_map["切换引擎解压"] if k.startswith(target_disp))
        assert len(emitted_more) == 1 and emitted_more[0][0] == 0

        choose_sub[0] = ("切换引擎解压", eng_item_key)
        tp.btn_row_more.click()
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "待开始"
        assert win._get_cell_text(0, TasksPage.COL_ENGINE) == target_disp

        # 再通过 btn_row_more 设置「单独修改输出目录...」
        choose_sub[0] = None
        choose_top[0] = "单独修改输出目录..."
        monkeypatch.setattr(
            QFileDialog, "getExistingDirectory", lambda *a, **kw: str(override_out_1)
        )
        tp.btn_row_more.click()
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "待开始"
        assert f"预设输出至: {override_out_1}" in win._get_cell_text(0, TasksPage.COL_REMARK)

        # 鼠标离开 viewport 后隐藏 btn_row_more
        QApplication.sendEvent(vp, QEvent(QEvent.Type.Leave))
        _pump_events(20)
        assert not tp.btn_row_more.isVisible()

        # 点击「确认开始」-> 真实解压交付至 override_out_1 而非 default_out
        tp.btn_confirm_start.click()
        assert _wait_until(
            lambda: (override_out_1 / "override_pack" / "payload.txt").is_file()
            and win._get_cell_text(0, TasksPage.COL_STATUS) == "成功",
            timeout_s=15.0,
        )
        assert not (default_out / "override_pack").exists()

        # 在「成功」终态下，依然可通过右键/⋯菜单「单独修改输出目录...」重新解压至 override_out_2，
        # 同时保留兼容性断言：成功态下「重新解压」置灰禁用！
        choose_top[0] = "单独修改输出目录..."
        monkeypatch.setattr(
            QFileDialog, "getExistingDirectory", lambda *a, **kw: str(override_out_2)
        )
        pos0 = QPoint(10, win._table.rowViewportPosition(0) + 5)
        win._on_table_context_menu(pos0)
        assert not top_map["重新解压"].isEnabled()
        assert top_map["切换引擎解压"].isEnabled()
        assert top_map["单独修改输出目录..."].isEnabled()

        assert _wait_until(
            lambda: (override_out_2 / "override_pack" / "payload.txt").is_file()
            and win._get_cell_text(0, TasksPage.COL_STATUS) == "成功",
            timeout_s=15.0,
        )
        # 单任务引擎覆写在改输出目录重试后完整保留，因此当前引擎仍为 target_disp
        assert win._get_cell_text(0, TasksPage.COL_ENGINE) == target_disp

        # 在「成功」终态下点「切换引擎解压」也立即启动重解（刷新含"（当前）"后缀的最新菜单项文本）
        choose_top[0] = None
        eng_item_key_after_override = next(
            k for k in sub_map["切换引擎解压"] if k.startswith(target_disp)
        )
        choose_sub[0] = ("切换引擎解压", eng_item_key_after_override)
        with patch.object(win._task_queue, "submit_existing") as mock_sub:
            win._on_table_context_menu(pos0)
            mock_sub.assert_called_once()
            assert mock_sub.call_args.kwargs["engine_override"] == target_etype
            assert mock_sub.call_args.kwargs["output_dir_override"] == str(override_out_2)

        # 在「失败」终态下同样支持「切换引擎解压」原地使用 engine_override 重新启动
        win._on_task_registered("t_fail_sw", str(z_override))
        win._on_task_status_changed("t_fail_sw", "override_pack.zip", "失败", "WinRAR", "模拟失败")
        fail_row = win._task_rows["t_fail_sw"]
        pos_fail = QPoint(10, win._table.rowViewportPosition(fail_row) + 5)
        choose_top[0] = None
        choose_sub[0] = ("切换引擎解压", eng_item_key)
        with patch.object(win._task_queue, "submit_existing") as mock_sub_fail:
            win._on_table_context_menu(pos_fail)
            mock_sub_fail.assert_called_once()
            assert mock_sub_fail.call_args.kwargs["engine_override"] == target_etype

        # 运行中任务：切换引擎与改输出目录必须置灰禁用
        choose_sub[0] = None
        choose_top[0] = None
        win._on_task_registered("t_busy", str(z_override))
        win._on_task_status_changed("t_busy", "override_pack.zip", "正在提取", "7-Zip", "提取中...")
        busy_row = win._task_rows["t_busy"]
        pos_busy = QPoint(10, win._table.rowViewportPosition(busy_row) + 5)
        win._on_table_context_menu(pos_busy)
        assert not top_map["切换引擎解压"].isEnabled()
        assert not top_map["单独修改输出目录..."].isEnabled()
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)


# ==================== 6. .lz4 魔数探测与 .apk 白名单防回归 ====================


def test_lz4_magic_detection_and_apk_whitelist_regression(isolated_v140_env):
    tmp_path, _cfg, _pwd, _hist = isolated_v140_env

    # 1) .lz4 Frame 魔数探测（即使扩展名被伪装为 .bin）
    lz4_disguised = tmp_path / "archive_payload.bin"
    lz4_disguised.write_bytes(b"\x04\x22\x4D\x18\x60\x40\x82" + b"\x00" * 32)
    assert detect_embedded_archive(lz4_disguised) == (".lz4", 0)
    assert detect_archive_type(lz4_disguised) == ".lz4"

    # 2) .apk 内部虽包含合法 ZIP，但受终点白名单绝对拦截
    apk_path = tmp_path / "release_app.apk"
    with zipfile.ZipFile(apk_path, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"binary-manifest")
    assert detect_embedded_archive(apk_path) == (None, -1)
    assert detect_archive_type(apk_path) is None

    win = MainWindow()
    try:
        win._enqueue_single_path(str(apk_path), silent=True, force_auto_start=True)
        assert win._table.rowCount() == 1
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "已跳过"
        assert "受保护终点程序" in win._get_cell_text(0, TasksPage.COL_REMARK)
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)


# ==================== 7. 审计回归：未启动中止不污染历史、最小化关闭几何、白名单纳入放行、便携壁纸与强杀覆写引擎 ====================


def test_pending_abort_all_and_minimized_close_preserve_history_and_geometry(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, cfg, _pwd, _hist = isolated_v140_env
    cfg.set("auto_confirm_extract", False)
    cfg.set("window_width", 1240)
    cfg.set("window_height", 810)
    cfg.save()

    monkeypatch.setattr(
        QGuiApplication, "primaryScreen", staticmethod(lambda: _make_mock_screen(1920, 1080))
    )

    p1 = tmp_path / "pending_a.zip"
    p2 = tmp_path / "pending_b.zip"
    for p in (p1, p2):
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("a.txt", "1")

    win = MainWindow()
    win.show()
    _pump_events(20)

    win._on_drop_paths_ready([str(p1), str(p2)])
    _pump_events(20)
    assert win._task_queue.pending_confirm_count() == 2
    assert len(win.history_manager.get_records()) == 0

    # 点击「全部中止」作用于待开始行：清空待开始队列但不污染历史记录
    win._on_abort_all_clicked()
    _pump_events(20)
    assert win._task_queue.pending_confirm_count() == 0
    assert len(win.history_manager.get_records()) == 0

    # 再加一个待开始任务并在最小化状态下直接关闭窗口：
    # 1) 不把待开始任务写入历史记录；2) 保留 _last_normal_size (1240x810) 不被最小化尺寸覆盖
    win._on_drop_paths_ready([str(p1)])
    _pump_events(20)
    assert win._task_queue.pending_confirm_count() == 1

    win.resize(1240, 810)
    _pump_events(20)
    assert win._last_normal_size == QSize(1240, 810)

    monkeypatch.setattr(win, "isMinimized", lambda: True)
    monkeypatch.setattr(win, "size", lambda: QSize(160, 28))
    with patch.object(win, "confirm_exit", return_value=True) as confirm:
        win.close()
    confirm.assert_called_once()
    win.deleteLater()
    _pump_events(20)

    assert win._task_queue.pending_confirm_count() == 0
    assert len(win.history_manager.get_records()) == 0
    cfg_disk = json.loads((tmp_path / "data" / "config.json").read_text(encoding="utf-8"))
    assert cfg_disk["window_width"] == 1240
    assert cfg_disk["window_height"] == 810


def test_include_skipped_protected_apk_and_sfx_exe_extract_end_to_end(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, cfg, _pwd, _hist = isolated_v140_env
    out_dir = tmp_path / "protected_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg.set("output_mode", "custom")
    cfg.set("custom_output_path", str(out_dir))
    cfg.set("delete_source_mode", "permanent")
    cfg.set("auto_confirm_extract", False)
    cfg.save()

    apk_path = tmp_path / "manual_app.apk"
    with zipfile.ZipFile(apk_path, "w") as zf:
        zf.writestr("AndroidManifest.xml", "<manifest/>")

    sfx_exe = tmp_path / "manual_sfx.exe"
    tmp_zip = tmp_path / "_raw_sfx.zip"
    with zipfile.ZipFile(tmp_zip, "w") as zf:
        zf.writestr("payload/run.txt", "sfx ok")
    sfx_exe.write_bytes(b"MZ" + b"\x90" * 510 + tmp_zip.read_bytes())

    # 底层默认白名单守卫必须继续拦截未授权调用
    sb = sb_mod.SandboxManager()
    sb_dir = sb.create_sandbox("guard_test", target_dir=tmp_path)
    try:
        with pytest.raises(sb_mod.SandboxError):
            sb.prepare_file(apk_path, sb_dir)
    finally:
        sb.cleanup_sandbox(sb_dir)

    win = MainWindow()
    win.show()
    _pump_events(20)
    try:
        win._enqueue_single_path(str(apk_path))
        win._enqueue_single_path(str(sfx_exe))
        _pump_events(20)
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "已跳过"
        assert win._get_cell_text(1, TasksPage.COL_STATUS) == "已跳过"

        chosen_top: list[str | None] = ["纳入待解压"]
        _install_qmenu_interceptor(monkeypatch, choose_text=chosen_top)
        win._on_table_context_menu(QPoint(10, win._table.rowViewportPosition(0) + 5))
        win._on_table_context_menu(QPoint(10, win._table.rowViewportPosition(1) + 5))
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "待开始"
        assert win._get_cell_text(1, TasksPage.COL_STATUS) == "待开始"

        win.tasks_page.btn_confirm_start.click()
        assert _wait_until(
            lambda: (out_dir / "manual_app" / "AndroidManifest.xml").is_file()
            and (out_dir / "manual_sfx" / "payload" / "run.txt").is_file()
            and win._get_cell_text(0, TasksPage.COL_STATUS) == "成功"
            and win._get_cell_text(1, TasksPage.COL_STATUS) == "成功",
            timeout_s=20.0,
        )
        # 即使开启永久删除源文件，受保护后缀源文件仍严禁被自动删除
        assert apk_path.is_file() and sfx_exe.is_file()
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)


def test_custom_wallpaper_portable_relative_path_and_override_engine_abort(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    import subprocess
    import threading
    import ui.theme.monet as monet_mod
    from core.engine import BaseEngine

    tmp_path, cfg, _pwd, _hist = isolated_v140_env

    # 1) 便携相对路径与透明 PNG 防黑底
    portable_dir = tmp_path / "PortableShellBreaker"
    portable_data = portable_dir / "data"
    portable_data.mkdir(parents=True, exist_ok=True)
    portable_cfg = portable_data / "config.json"
    portable_cfg.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", portable_cfg)
    monkeypatch.setattr(monet_mod, "_app_root_dir", lambda: portable_dir)
    ConfigManager._instance = None
    cfg2 = ConfigManager()
    cfg2.load()

    alpha_png = tmp_path / "alpha_wp.png"
    alpha_img = QImage(640, 480, QImage.Format.Format_ARGB32)
    alpha_img.fill(QColor(255, 64, 64, 40))
    assert alpha_img.save(str(alpha_png))

    win = MainWindow()
    win.resize(1040, 680)
    win.show()
    _pump_events(20)
    try:
        win.settings_page.theme_cards["monet_custom_wallpaper"].click()
        _pump_events(20)
        assert win.settings_page.apply_custom_wallpaper_file(alpha_png) is True
        assert cfg2.get("custom_wallpaper_path") == "data/custom_wallpaper.png"
        assert resolve_custom_wallpaper_path() == (portable_data / "custom_wallpaper.png").resolve()

        # 透明 PNG 铺底后像素绝不发黑（保持浅色柔和基调）
        bg_px = win.shell.grab().toImage().pixelColor(600, 16)
        assert bg_px.red() > 180 and bg_px.green() > 140 and bg_px.blue() > 140

        # 2) 单任务 engine_override 中途 abort_task 精确强杀 _active_task_engines[task_id]
        started_evt = threading.Event()
        killed_procs: list[int] = []

        class _SlowOverrideEngine(BaseEngine):
            def __init__(self):
                super().__init__(sys.executable)

            def extract(self, archive, dest, password=None, timeout=300, task_id=None, on_progress=None):
                from core.exceptions import ExtractionAbortedError

                proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                with self._lock:
                    self._active_processes[task_id] = proc
                started_evt.set()
                try:
                    proc.wait(timeout=15)
                finally:
                    with self._lock:
                        self._active_processes.pop(task_id, None)
                    killed_procs.append(proc.returncode)
                if task_id and self.is_aborted(task_id):
                    raise ExtractionAbortedError(task_id, "任务已被用户中止")
                raise sb_mod.SandboxError("should abort")

        slow_eng = _SlowOverrideEngine()
        monkeypatch.setattr(
            "core.task_queue.create_engine_by_type",
            lambda etype, c: (slow_eng, get_engine_display_name(etype)),
        )
        dummy_zip = tmp_path / "abort_override.zip"
        with zipfile.ZipFile(dummy_zip, "w") as zf:
            zf.writestr("a.txt", "1")

        tid = "ov_abort_1"
        win._on_task_registered(tid, str(dummy_zip))
        win._on_task_status_changed(tid, dummy_zip.name, "排队中", "7-Zip", "")
        win._task_queue.submit_existing(
            tid,
            str(dummy_zip),
            defer_start=False,
            engine_override=EngineType.SEVENZIP,
        )
        assert started_evt.wait(timeout=5.0)
        assert win._task_queue.abort_task(tid) is True
        assert _wait_until(
            lambda: tid in win._task_rows
            and win._get_cell_text(win._task_rows[tid], TasksPage.COL_STATUS) == "已中止",
            timeout_s=5.0,
        )
        assert len(killed_procs) == 1 and killed_procs[0] != 0
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)


def test_pending_mode_missing_volume_still_records_history(isolated_v140_env):
    """手动确认模式 (auto_confirm_extract=False) 下，入队预检拦截的缺失分卷仍须写入历史记录。"""
    tmp_path, cfg, _pwd, _hist = isolated_v140_env
    cfg.set("auto_confirm_extract", False)
    cfg.set("min_file_size_mb", 0)
    cfg.save()

    part1 = tmp_path / "broken_manual.part1.rar"
    part3 = tmp_path / "broken_manual.part3.rar"
    part1.write_bytes(b"Rar!\x1a\x07\x01\x00")
    part3.write_bytes(b"Rar!\x1a\x07\x01\x00")

    win = MainWindow()
    try:
        win._on_drop_paths_ready([str(part1)])
        _pump_events(30)
        assert win._get_cell_text(0, TasksPage.COL_STATUS) == "失败(缺失分卷: part2)"
        recs = win.history_manager.get_records()
        assert len(recs) == 1
        assert recs[0]["filename"] == "broken_manual.part1.rar"
        assert recs[0]["status"] == "失败(缺失分卷: part2)"
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)


def test_secondary_volume_cannot_retry_single_or_batch(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    """非首卷分卷（已跳过）在单选与多选菜单中均禁止触发重新解压。"""
    from PySide6.QtCore import QItemSelectionModel

    tmp_path, cfg, _pwd, _hist = isolated_v140_env
    cfg.set("min_file_size_mb", 0)
    cfg.save()

    p2 = tmp_path / "pack.part2.rar"
    p3 = tmp_path / "pack.part3.rar"
    p2.write_bytes(b"vol2")
    p3.write_bytes(b"vol3")

    win = MainWindow()
    win.show()
    _pump_events(20)
    try:
        win._enqueue_single_path(str(p2))
        win._enqueue_single_path(str(p3))
        _pump_events(20)

        top_map, _ = _install_qmenu_interceptor(monkeypatch)
        win._on_table_context_menu(QPoint(10, win._table.rowViewportPosition(0) + 5))
        assert not top_map["重新解压"].isEnabled()
        assert "纳入待解压" not in top_map

        sel = win._table.selectionModel()
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        sel.select(win._table.model().index(0, 0), flags)
        sel.select(win._table.model().index(1, 0), flags)
        win._on_table_context_menu(QPoint(10, win._table.rowViewportPosition(0) + 5))
        assert not top_map["批量重新解压 (0)"].isEnabled()
    finally:
        win.close()
        win.deleteLater()
        _pump_events(20)


def test_settings_dialog_theme_disconnect_and_reset_removes_wallpaper(
    isolated_v140_env, monkeypatch: pytest.MonkeyPatch
):
    """SettingsDialog 关闭时释放 ThemeNotifier 连接，恢复默认设置同步清除磁盘自定义壁纸。"""
    from ui.settings_dialog import SettingsDialog
    from ui.theme.theme_manager import get_theme_notifier

    tmp_path, cfg, _pwd, _hist = isolated_v140_env
    wp_src = tmp_path / "wp_reset.png"
    img = QImage(320, 240, QImage.Format.Format_RGB32)
    img.fill(QColor("#336699"))
    assert img.save(str(wp_src))

    notifier = get_theme_notifier()
    theme_calls: list[str] = []

    dlg = SettingsDialog()
    orig_on_theme = dlg.page._on_theme_changed
    monkeypatch.setattr(
        dlg.page,
        "_on_theme_changed",
        lambda mode: (theme_calls.append(mode), orig_on_theme(mode)),
    )
    assert dlg.page.apply_custom_wallpaper_file(wp_src) is True
    cached_wp = tmp_path / "data" / "custom_wallpaper.png"
    assert cached_wp.is_file()

    # 恢复默认设置应清理磁盘壁纸文件
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *a, **kw: QMessageBox.StandardButton.Yes,
    )
    dlg.page._on_reset_defaults_clicked()
    assert not cached_wp.exists()
    assert cfg.get("custom_wallpaper_path") == ""

    theme_calls.clear()
    dlg.close()
    dlg.deleteLater()
    _pump_events(20)

    # 关闭后切换主题不应再回调已关闭的 SettingsPage
    set_theme("dark")
    assert theme_calls == []


def test_pipeline_aborted_sandbox_error_reports_aborted(isolated_v140_env):
    """当任务已被标记中止时，管线捕获 SandboxError / ExtractionFailedError 必须归类为「已中止」。"""
    from core.engine import BaseEngine
    from core.pipeline import ExtractionPipeline
    from core.sandbox import SandboxManager

    tmp_path, cfg, pwd, _hist = isolated_v140_env
    aborted_ids = {"t_race_abort"}

    class _RaceAbortEngine(BaseEngine):
        def __init__(self):
            super().__init__(sys.executable)

        def extract(self, archive, dest, password=None, timeout=300, task_id=None, on_progress=None):
            raise sb_mod.SandboxError("transient failure after abort")

    src_zip = tmp_path / "race_abort.zip"
    with zipfile.ZipFile(src_zip, "w") as zf:
        zf.writestr("a.txt", "1")

    statuses: list[tuple[str, str]] = []
    pipeline = ExtractionPipeline(
        engine=_RaceAbortEngine(),
        sandbox=SandboxManager(),
        password_manager=pwd,
        config=cfg,
        on_status_changed=lambda tid, _fn, st, _eng, rm: statuses.append((st, rm)),
        is_aborted=lambda tid: tid in aborted_ids,
        engine_name="TestEngine",
    )
    assert pipeline.process("t_race_abort", str(src_zip)) is False
    assert statuses[-1] == ("已中止", "用户手动中止")
