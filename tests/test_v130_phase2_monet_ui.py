"""Phase 2 专项回归测试：莫奈多主题引擎、壁纸 OKLCH 拾色、原生弹窗防黑底像素校验、高频交互升级与 7 项细节精修。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from PySide6.QtCore import QEvent, QItemSelectionModel, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QInputDialog,
    QMessageBox,
    QTableWidgetItem,
    QWidget,
)

import core.sandbox as sb_mod
import data.config_manager as cfg_mod
import ui.theme.monet as monet_mod
from data.config_manager import ConfigManager, DEFAULT_CONFIG
from data.password_manager import PasswordManager
from ui.main_window import MainWindow
from ui.pages.passwords_page import AddPasswordDialog, MASK_PLACEHOLDER, PasswordsPage
from ui.pages.settings_page import SettingsPage
from ui.pages.tasks_page import TaskDetailDialog, TasksPage
from ui.theme import THEME_REGISTRY, VALID_THEME_IDS
from ui.theme.monet import (
    _contrast_ratio,
    build_wallpaper_monet_tokens,
    invalidate_wallpaper_cache,
)
from ui.theme.qss import build_qss
from ui.theme.theme_manager import (
    ThemeManager,
    ensure_theme,
    get_current_theme,
    refresh_dynamic_theme,
    set_theme,
)
from ui.widgets.content_dialog import ContentDialog, _ModalScrim
from ui.widgets.navigation import NavigationView
from ui.widgets.path_picker import PathPicker
from ui.widgets.setting_row import SettingRow
from ui.widgets.smooth_label import SmoothLabel
from ui.widgets.toggle_switch import ToggleSwitch


_HEX6_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_HEX8_RE = re.compile(r"^#[0-9A-Fa-f]{8}$")
_LEFTOVER_TOKEN_RE = re.compile(r"@[a-zA-Z_][a-zA-Z0-9_]*")


@pytest.fixture()
def isolated_ui_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """严格隔离 config.json / passwords.json / 沙箱与事务日志，绝不污染真实工作区。"""
    cfg_file = tmp_path / "data" / "config.json"
    pwd_file = tmp_path / "data" / "passwords.json"
    sb_root = tmp_path / "sandbox"
    journal_file = tmp_path / "logs" / "rename_journal.json"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    journal_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False), encoding="utf-8")
    pwd_file.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", cfg_file)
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

    yield tmp_path, cfg, pwd

    invalidate_wallpaper_cache()
    set_theme("light")
    ConfigManager._instance = None
    PasswordManager._instance = None


def test_six_themes_tokens_and_native_dialog_anti_black_pixels(isolated_ui_env):
    """校验 7 套内置主题双轨令牌合法性、无残留 @token、双光晕缓存与铁律 D.1（QMessageBox/QInputDialog 绝不黑底）。"""
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")
    assert len(THEME_REGISTRY) == 7
    assert set(VALID_THEME_IDS) == {
        "light",
        "dark",
        "monet_waterlilies",
        "monet_giverny",
        "monet_twilight",
        "monet_wallpaper",
        "monet_custom_wallpaper",
    }

    win = MainWindow()
    win.resize(1160, 760)
    win.show()
    try:
        for tid, _label, _sub, _swatches in THEME_REGISTRY:
            applied = ThemeManager.instance().set_theme(tid)
            assert applied == tid
            app.processEvents()
            t = get_current_theme()

            # 铁律 D.1：card 与 window 必须是 6 位不透明 #RRGGBB
            assert _HEX6_RE.match(t.card), f"{tid}.card 必须为 6 位不透明 #RRGGBB: {t.card}"
            assert _HEX6_RE.match(t.window), f"{tid}.window 必须为 6 位不透明 #RRGGBB: {t.window}"

            # 半透令牌与进度令牌必须为合法 Qt 十六进制色值，严禁出现 rgba()
            for attr in (
                "card_surface",
                "nav_surface",
                "bloom_primary",
                "bloom_secondary",
                "progress_bar",
                "progress_cell",
                "progress_track",
            ):
                val = getattr(t, attr)
                assert "rgba" not in val.lower(), f"{tid}.{attr} 禁止使用 rgba(): {val}"
                assert QColor(val).isValid(), f"{tid}.{attr} 非法颜色: {val}"

            # 莫奈系半透令牌必须为 8 位 #AARRGGBB 且双光晕 alpha > 0
            if tid.startswith("monet_"):
                for semi_attr in ("card_surface", "nav_surface", "bloom_primary", "bloom_secondary"):
                    val = getattr(t, semi_attr)
                    assert _HEX8_RE.match(val), f"{tid}.{semi_attr} 必须为 8 位 #AARRGGBB: {val}"
                assert QColor(t.bloom_primary).alpha() > 0
                assert QColor(t.bloom_secondary).alpha() > 0

            # QSS 模板编译后零残留 @token 与零 rgba()
            qss = build_qss(t)
            assert not _LEFTOVER_TOKEN_RE.search(qss), f"{tid} QSS 存在未替换令牌"
            assert "rgba(" not in qss.lower(), f"{tid} QSS 禁止出现 rgba()"

            # Shell 离屏光晕画布渲染非纯黑且缓存命中
            shell_img = win.grab().toImage()
            assert shell_img.pixelColor(580, 380).name().lower() != "#000000"
            pm1 = win.shell._ensure_bg_cache()
            pm2 = win.shell._ensure_bg_cache()
            assert pm1 is not None and pm1 is pm2

            expected_card = QColor(t.card).name().lower()

            # 原生 QMessageBox 防黑底像素校验
            mb = QMessageBox(win)
            mb.setWindowTitle("测试")
            mb.setText("原生弹窗背景对比度检查")
            mb.show()
            app.processEvents()
            mb_px = mb.grab().toImage().pixelColor(8, 8).name().lower()
            mb.close()
            assert mb_px != "#000000", f"{tid} 下 QMessageBox 出现纯黑背景"
            assert mb_px == expected_card, f"{tid} 下 QMessageBox 底色 {mb_px} != card {expected_card}"

            # 原生 QInputDialog 防黑底像素校验
            inp = QInputDialog(win)
            inp.setWindowTitle("输入测试")
            inp.setLabelText("请输入测试值:")
            inp.show()
            app.processEvents()
            inp_px = inp.grab().toImage().pixelColor(8, 8).name().lower()
            inp.close()
            assert inp_px != "#000000", f"{tid} 下 QInputDialog 出现纯黑背景"
            assert inp_px == expected_card, f"{tid} 下 QInputDialog 底色 {inp_px} != card {expected_card}"

        refresh_dynamic_theme(app)
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


def _assert_monet_wcag_aa(tokens, case_name: str) -> None:
    """断言莫奈令牌满足双轨格式与 WCAG AA 正文/强调色/胶囊对比度 >= 4.5:1。"""
    assert _HEX6_RE.match(tokens.card), f"{case_name}: card 非 6 位不透明: {tokens.card}"
    assert _HEX6_RE.match(tokens.window), f"{case_name}: window 非 6 位不透明: {tokens.window}"
    assert _HEX8_RE.match(tokens.card_surface), f"{case_name}: card_surface 非 8 位: {tokens.card_surface}"
    assert _HEX8_RE.match(tokens.bloom_primary), f"{case_name}: bloom_primary 非 8 位: {tokens.bloom_primary}"
    assert _HEX8_RE.match(tokens.bloom_secondary), f"{case_name}: bloom_secondary 非 8 位: {tokens.bloom_secondary}"

    assert _contrast_ratio(tokens.text, tokens.card) >= 4.5, f"{case_name}: text/card 对比度不足"
    assert _contrast_ratio(tokens.text2, tokens.card) >= 4.5, f"{case_name}: text2/card 对比度不足"
    assert _contrast_ratio(tokens.accent, tokens.card) >= 4.5, f"{case_name}: accent/card 对比度不足"
    assert _contrast_ratio(tokens.accent_text, tokens.accent) >= 4.5, f"{case_name}: accent_text/accent 对比度不足"
    assert _contrast_ratio(tokens.success, tokens.success_bg) >= 4.5, f"{case_name}: success pill 对比度不足"
    assert _contrast_ratio(tokens.danger, tokens.danger_bg) >= 4.5, f"{case_name}: danger pill 对比度不足"
    assert _contrast_ratio(tokens.warning, tokens.warning_bg) >= 4.5, f"{case_name}: warning pill 对比度不足"
    assert _contrast_ratio(tokens.neutral, tokens.neutral_bg) >= 4.5, f"{case_name}: neutral pill 对比度不足"


def test_wallpaper_oklch_monet_generator_from_synthetic_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """验证 OKLCH 拾色器在高饱和/极暗/纯灰合成壁纸下均生成合规莫奈令牌并达标 WCAG AA。"""
    # 1) 极端高饱和双色壁纸（洋红 + 青色）
    neon_path = tmp_path / "neon_wallpaper.png"
    neon_img = QImage(120, 80, QImage.Format.Format_RGB32)
    neon_img.fill(QColor("#FF00CC"))
    for x in range(60, 120):
        for y in range(80):
            neon_img.setPixelColor(x, y, QColor("#00E5FF"))
    assert neon_img.save(str(neon_path))

    # 2) 暗夜壁纸（大面积极暗黑 + 局部低亮暗紫）
    dark_path = tmp_path / "dark_wallpaper.png"
    dark_img = QImage(120, 80, QImage.Format.Format_RGB32)
    dark_img.fill(QColor("#090B10"))
    for x in range(40, 80):
        for y in range(20, 60):
            dark_img.setPixelColor(x, y, QColor("#3B2860"))
    assert dark_img.save(str(dark_path))

    # 3) 纯灰无彩色壁纸（全部像素 C ≈ 0）
    gray_path = tmp_path / "gray_wallpaper.png"
    gray_img = QImage(120, 80, QImage.Format.Format_RGB32)
    gray_img.fill(QColor("#808080"))
    assert gray_img.save(str(gray_path))

    for case_name, img_path, dwm_fallback in (
        ("neon", neon_path, None),
        ("dark_night", dark_path, None),
        ("pure_gray_default_fallback", gray_path, None),
        ("pure_gray_dwm_fallback", gray_path, (36, 120, 210)),
    ):
        invalidate_wallpaper_cache()
        monkeypatch.setattr(monet_mod, "_get_windows_wallpaper_path", lambda p=img_path: p)
        monkeypatch.setattr(monet_mod, "_read_dwm_colorization_rgb", lambda d=dwm_fallback: d)

        light_tokens = build_wallpaper_monet_tokens(prefer_dark=False)
        dark_tokens = build_wallpaper_monet_tokens(prefer_dark=True)

        assert not light_tokens.is_dark
        assert dark_tokens.is_dark
        _assert_monet_wcag_aa(light_tokens, f"{case_name}_light")
        _assert_monet_wcag_aa(dark_tokens, f"{case_name}_dark")

    # 缓存命中校验：再次调用返回同一缓存对象，不重新解码
    invalidate_wallpaper_cache()
    monkeypatch.setattr(monet_mod, "_get_windows_wallpaper_path", lambda: neon_path)
    t1 = build_wallpaper_monet_tokens(prefer_dark=False)
    t2 = build_wallpaper_monet_tokens(prefer_dark=False)
    assert t1 is t2
    invalidate_wallpaper_cache()


def test_settings_page_3x2_swatches_bidirectional_sync_and_wallpaper_refresh(
    isolated_ui_env, monkeypatch: pytest.MonkeyPatch
):
    """验证 SettingsPage 3×3 主题色卡点击与 combo_theme 双向同步及壁纸重新拾色刷新。"""
    tmp_path, cfg, _pwd = isolated_ui_env
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")

    wp_a = tmp_path / "wp_red.png"
    img_a = QImage(64, 64, QImage.Format.Format_RGB32)
    img_a.fill(QColor("#D94A4A"))
    assert img_a.save(str(wp_a))

    wp_b = tmp_path / "wp_green.png"
    img_b = QImage(64, 64, QImage.Format.Format_RGB32)
    img_b.fill(QColor("#2FA866"))
    assert img_b.save(str(wp_b))

    current_wp = [wp_a]
    invalidate_wallpaper_cache()
    monkeypatch.setattr(monet_mod, "_get_windows_wallpaper_path", lambda: current_wp[0])
    monkeypatch.setattr(monet_mod, "_detect_system_prefer_dark", lambda: False)

    sp = SettingsPage()
    sp.resize(900, 720)
    sp.show()
    app.processEvents()
    try:
        # 7 张主题色卡齐备且为 3×3 网格排布，每张色卡完整高度 >= 64px（绝不裁切副标题）
        assert len(sp.theme_cards) == 7
        grid = sp.theme_swatch_panel.layout()
        assert grid.rowCount() == 3 and grid.columnCount() == 3
        for card in sp.theme_cards.values():
            assert card.height() >= 64, f"色卡 {card.theme_id} 高度异常被裁切: {card.height()}"

        # 方向 1：点击色卡 -> 下拉框、配置与当前主题同步
        sp.theme_cards["monet_waterlilies"].click()
        app.processEvents()
        assert cfg.get("theme") == "monet_waterlilies"
        assert sp.combo_theme.currentData() == "monet_waterlilies"
        assert sp.theme_cards["monet_waterlilies"].isChecked()
        assert get_current_theme().name == "monet_waterlilies"
        assert not sp.btn_refresh_wallpaper.isVisible()

        # 方向 2：切换 combo_theme -> 色卡同步
        giv_idx = sp.combo_theme.findData("monet_giverny")
        assert giv_idx >= 0
        sp.combo_theme.setCurrentIndex(giv_idx)
        app.processEvents()
        assert cfg.get("theme") == "monet_giverny"
        assert sp.theme_cards["monet_giverny"].isChecked()
        assert not sp.theme_cards["monet_waterlilies"].isChecked()
        assert get_current_theme().name == "monet_giverny"

        # 切到 monet_wallpaper -> [重新拾色] 按钮可见，更换壁纸点击后令牌实时刷新
        sp.theme_cards["monet_wallpaper"].click()
        app.processEvents()
        assert sp.btn_refresh_wallpaper.isVisible()
        accent_a = get_current_theme().accent

        current_wp[0] = wp_b
        sp.btn_refresh_wallpaper.click()
        app.processEvents()
        accent_b = get_current_theme().accent
        assert accent_a != accent_b
    finally:
        sp.close()


def test_content_dialog_scrim_lifecycle_and_mouse_drag(isolated_ui_env):
    """验证 ContentDialog 父窗烟熏遮罩挂载/随父窗缩放/关闭零残留、鼠标拖拽移动及无父窗安全。"""
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "monet_waterlilies")

    # 1) 无父窗独立构造不报错
    orphan = ContentDialog(title="无父窗对话框", message="独立测试", parent=None)
    orphan.show()
    app.processEvents()
    assert orphan._scrim is None
    orphan.close()
    app.processEvents()

    # 2) 有父窗时挂载 _ModalScrim、随父窗缩放贴合、左键拖拽移动、关闭零残留
    host = QWidget()
    host.resize(800, 600)
    host.show()
    app.processEvents()

    dlg = ContentDialog(title="可拖拽遮罩弹窗", message="拖动标题区域移动", parent=host)
    dlg.move(100, 100)
    dlg.show()
    app.processEvents()
    try:
        assert isinstance(dlg._scrim, _ModalScrim)
        assert dlg._scrim.isVisible()
        assert dlg._scrim.size() == host.size()

        # 父窗缩放时遮罩自动贴合
        host.resize(920, 680)
        app.processEvents()
        assert dlg._scrim.size() == host.size()

        # 鼠标在非交互空白/标题区左键按下并拖拽移动
        start_pos = dlg.pos()
        press_local = QPointF(36.0, 36.0)
        press_global = QPointF(dlg.mapToGlobal(press_local.toPoint()))
        move_global = press_global + QPointF(42.0, 28.0)

        ev_press = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            press_local,
            press_global,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        dlg.mousePressEvent(ev_press)
        assert dlg._drag_active

        ev_move = QMouseEvent(
            QEvent.Type.MouseMove,
            press_local + QPointF(42.0, 28.0),
            move_global,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        dlg.mouseMoveEvent(ev_move)

        ev_release = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            press_local + QPointF(42.0, 28.0),
            move_global,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        dlg.mouseReleaseEvent(ev_release)
        assert not dlg._drag_active
        assert dlg.pos() == start_pos + QPoint(42, 28)

        # 交互控件（确定按钮）上按下不触发拖拽
        assert not dlg._is_draggable_target(dlg.btn_confirm)
    finally:
        dlg.close()
        app.processEvents()
        assert dlg._scrim is None
        remaining_scrims = [
            c for c in host.findChildren(_ModalScrim) if c.isVisible()
        ]
        assert remaining_scrims == []
        host.close()


def test_tasks_page_filters_batch_actions_and_detail_dialog(
    isolated_ui_env, monkeypatch: pytest.MonkeyPatch
):
    """验证 TasksPage 4 态筛选胶囊、[重试失败]/[全部中止] 按钮与双击失败行弹出 TaskDetailDialog。"""
    tmp_path, _cfg, _pwd = isolated_ui_env
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "monet_giverny")

    failed_src = tmp_path / "broken_archive.rar"
    failed_src.write_bytes(b"Rar!\x1a\x07\x00" + b"\x00" * 32)

    win = MainWindow()
    win.show()
    app.processEvents()
    try:
        # 注入 4 种状态任务（不启动真实解压）
        win._on_task_registered("t_run", str(tmp_path / "working.zip"))
        win._on_task_status_changed("t_run", "working.zip", "正在提取", "7-Zip", "提取中 42%")
        win._on_task_layer_progress("t_run", 42, 1, "提取中 42%")

        win._on_task_registered("t_ok", str(tmp_path / "good.zip"))
        win._on_task_status_changed("t_ok", "good.zip", "成功", "7-Zip", str(tmp_path))

        win._on_task_registered("t_err", str(failed_src))
        win._on_task_status_changed(
            "t_err", "broken_archive.rar", "失败(缺失分卷: part2)", "7-Zip", "缺失分卷: part2"
        )

        win._on_task_registered("t_skip", str(tmp_path / "tiny.exe"))
        win._on_task_status_changed("t_skip", "tiny.exe", "已跳过", "", "受保护终点程序 (.exe)")
        app.processEvents()

        tp: TasksPage = win.tasks_page
        row_run = win._task_rows["t_run"]
        row_ok = win._task_rows["t_ok"]
        row_err = win._task_rows["t_err"]
        row_skip = win._task_rows["t_skip"]

        assert tp.btn_retry_failed.isEnabled()
        assert tp.btn_abort_all.isEnabled()

        # 1) 四态筛选胶囊精准显隐，绝不改动 _task_rows
        tp.filter_buttons["running"].click()
        app.processEvents()
        assert not tp.table.isRowHidden(row_run)
        assert tp.table.isRowHidden(row_ok)
        assert tp.table.isRowHidden(row_err)
        assert tp.table.isRowHidden(row_skip)

        tp.filter_buttons["success"].click()
        app.processEvents()
        assert tp.table.isRowHidden(row_run)
        assert not tp.table.isRowHidden(row_ok)
        assert tp.table.isRowHidden(row_err)
        assert tp.table.isRowHidden(row_skip)

        tp.filter_buttons["failed_skipped"].click()
        app.processEvents()
        assert tp.table.isRowHidden(row_run)
        assert tp.table.isRowHidden(row_ok)
        assert not tp.table.isRowHidden(row_err)
        assert not tp.table.isRowHidden(row_skip)

        tp.filter_buttons["all"].click()
        app.processEvents()
        assert all(not tp.table.isRowHidden(r) for r in (row_run, row_ok, row_err, row_skip))
        assert win._task_rows == {
            "t_run": row_run,
            "t_ok": row_ok,
            "t_err": row_err,
            "t_skip": row_skip,
        }

        # 2) 双击失败行弹出 TaskDetailDialog，并验证对话框内容与重试回调
        detail_dlg = TaskDetailDialog(
            filename="broken_archive.rar",
            status="失败(缺失分卷: part2)",
            src_path=str(failed_src),
            engine="7-Zip",
            remark="缺失分卷: part2",
            parent=win,
        )
        assert detail_dlg.btn_locate_source.isEnabled()
        assert detail_dlg.btn_retry.isEnabled()
        detail_dlg.close()

        # 源文件不存在时禁用定位与重试按钮
        missing_dlg = TaskDetailDialog(
            filename="gone.rar",
            status="失败",
            src_path=str(tmp_path / "does_not_exist.rar"),
            engine="7-Zip",
            remark="源文件已删除",
            parent=win,
        )
        assert not missing_dlg.btn_locate_source.isEnabled()
        assert not missing_dlg.btn_retry.isEnabled()
        missing_dlg.close()

        retried_calls: list[tuple[int, str]] = []
        monkeypatch.setattr(
            win,
            "_retry_task",
            lambda r, tid, silent_missing=False: retried_calls.append((r, tid)) or True,
        )
        captured_dialogs: list[TaskDetailDialog] = []

        def _fake_detail_exec(self_dlg: TaskDetailDialog):
            captured_dialogs.append(self_dlg)
            self_dlg.retry_requested = True
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(TaskDetailDialog, "exec", _fake_detail_exec)
        win._on_cell_double_clicked(row_err, TasksPage.COL_FILENAME)
        assert len(captured_dialogs) == 1
        assert retried_calls == [(row_err, "t_err")]

        # 3) [重试失败] 与 [全部中止] 按钮触发
        retried_calls.clear()
        tp.btn_retry_failed.click()
        assert retried_calls == [(row_err, "t_err")]

        aborted_all = []
        monkeypatch.setattr(win._task_queue, "abort_all", lambda: aborted_all.append(True))
        tp.btn_abort_all.click()
        assert aborted_all == [True]
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


def test_passwords_page_search_mask_add_dialog_and_multi_ops(
    isolated_ui_env, monkeypatch: pytest.MonkeyPatch
):
    """验证 PasswordsPage 搜索过滤、明文/掩码眼睛切换、AddPasswordDialog 与多选复制/删除。"""
    _tmp_path, _cfg, pwd = isolated_ui_env
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "monet_twilight")

    pwd.add("alpha_secret_123", "[游戏]")
    pwd.add("beta_code_999", "[动漫]")
    pwd.add("gamma_pass_777", "[工具]")

    pp = PasswordsPage()
    pp.refresh_table()
    pp.show()
    app.processEvents()
    try:
        assert pp._table.rowCount() == 3
        assert not pp.is_masked()
        plain_texts = {pp._table.item(r, 0).text() for r in range(3)}
        assert plain_texts == {"alpha_secret_123", "beta_code_999", "gamma_pass_777"}

        # 1) 切换掩码态：单元格变为掩码，UserRole 保留真实明文
        pp.btn_toggle_mask.click()
        app.processEvents()
        assert pp.is_masked()
        assert {pp._table.item(r, 0).text() for r in range(3)} == {MASK_PLACEHOLDER}
        assert {
            pp._table.item(r, 0).data(Qt.ItemDataRole.UserRole) for r in range(3)
        } == {"alpha_secret_123", "beta_code_999", "gamma_pass_777"}

        # 2) 掩码态下依然可按真实密码和标签精准搜索
        pp.search_edit.setText("beta")
        app.processEvents()
        visible_rows = [r for r in range(3) if not pp._table.isRowHidden(r)]
        assert len(visible_rows) == 1
        assert pp._table.item(visible_rows[0], 0).data(Qt.ItemDataRole.UserRole) == "beta_code_999"

        pp.search_edit.setText("工具")
        app.processEvents()
        visible_rows = [r for r in range(3) if not pp._table.isRowHidden(r)]
        assert len(visible_rows) == 1
        assert pp._table.item(visible_rows[0], 0).data(Qt.ItemDataRole.UserRole) == "gamma_pass_777"

        # 清空搜索并切回明文
        pp.search_edit.setText("")
        pp.btn_toggle_mask.click()
        app.processEvents()
        assert not pp.is_masked()

        # 3) AddPasswordDialog 空输入拦截与有效提交
        add_dlg = AddPasswordDialog(parent=pp)
        add_dlg.show()
        app.processEvents()
        add_dlg.pwd_edit.setText("   ")
        add_dlg.accept()
        assert add_dlg.error_lbl.isVisible()
        add_dlg.pwd_edit.setText("delta_new_2026")
        add_dlg.accept()
        assert add_dlg.result() == QDialog.DialogCode.Accepted
        assert add_dlg.get_password() == "delta_new_2026"
        add_dlg.close()

        # 通过 _on_add 完整走通添加流程
        def _fake_add_exec(self_dlg: AddPasswordDialog):
            self_dlg.pwd_edit.setText("delta_new_2026")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(AddPasswordDialog, "exec", _fake_add_exec)
        pp._on_add()
        assert pp._table.rowCount() == 4
        assert any(item["password"] == "delta_new_2026" for item in pwd.get_all())

        # 4) 多选复制（掩码态复制真实明文）与多选批量删除
        pp.set_masked(True)
        pp._table.clearSelection()
        sel_model = pp._table.selectionModel()
        sel_flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        sel_model.select(pp._table.model().index(0, 0), sel_flags)
        sel_model.select(pp._table.model().index(1, 0), sel_flags)
        expected_selected = [pp._password_at_row(0), pp._password_at_row(1)]
        assert pp._copy_selected_passwords() is True
        assert QApplication.clipboard().text() == "\n".join(expected_selected)

        monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
        pp._on_delete()
        assert pp._table.rowCount() == 2
        remaining = {item["password"] for item in pwd.get_all()}
        for deleted_pwd in expected_selected:
            assert deleted_pwd not in remaining
    finally:
        pp.close()
        pp.deleteLater()
        app.processEvents()


def test_seven_ui_detail_polish_fixes(isolated_ui_env):
    """验证 7 项 UI 细节精修：RowTitle muted、PathPicker mono、SettingRow 省略号、SmoothLabel 换色、StatusPill 整行悬停、ToggleSwitch 与 Nav 展开对齐。"""
    app = QApplication.instance() or QApplication([])
    ensure_theme(app, "light")

    # 1) RowTitle[muted="true"] + 3) SettingRow 窄窗省略号保留完整 .text() 并自动设 Tooltip
    long_desc = "这是一段非常非常长的设置行说明文本，用来验证在窄窗口下会自动右侧省略且绝不截断半个字符"
    picker = PathPicker("选择文件", PathPicker.FILE, "占位符")
    row = SettingRow("高级路径配置", long_desc, picker)
    row.resize(300, 64)
    row.show()
    app.processEvents()
    try:
        # 细节 1：RowTitle[muted="true"]
        row.set_muted(True)
        assert row.title_label.property("muted") == "true"
        assert row.desc_label.property("muted") == "true"
        assert not picker.isEnabled()
        qss_light = build_qss(get_current_theme())
        assert 'QLabel#RowTitle[muted="true"]' in qss_light
        row.set_muted(False)
        assert row.title_label.property("muted") == "false"

        # 细节 2：PathPicker line_edit mono="true"
        assert picker.line_edit.property("mono") == "true"
        assert 'QLineEdit[mono="true"]' in qss_light

        # 细节 3：SettingRow 窄窗省略号
        _ = row.grab()
        assert row.desc_label.text() == long_desc
        assert row.desc_label.toolTip() == long_desc
    finally:
        row.close()

    # 细节 4：SmoothLabel 未锁色时自动随主题切换变色，销毁后再换肤零异常
    lbl = SmoothLabel("动态主题标题")
    lbl.resize(180, 36)
    lbl.show()
    app.processEvents()
    assert lbl.text_color().name().lower() == get_current_theme().text.lower()
    set_theme("monet_twilight")
    app.processEvents()
    assert lbl.text_color().name().lower() == get_current_theme().text.lower()
    _ = lbl.grab()
    lbl.close()
    lbl.deleteLater()
    app.processEvents()
    set_theme("monet_waterlilies")
    app.processEvents()

    # 细节 5：StatusPillDelegate + RowTextDelegate 整行悬停不崩溃（无 option.widget 裸指针崩溃）
    tp = TasksPage()
    tp.resize(860, 420)
    tp.table.insertRow(0)
    tp.table.setItem(0, TasksPage.COL_FILENAME, QTableWidgetItem("archive.7z"))
    tp.table.setItem(0, TasksPage.COL_STATUS, QTableWidgetItem("正在提取"))
    tp.table.setItem(0, TasksPage.COL_PROGRESS, QTableWidgetItem(""))
    tp.table.setItem(0, TasksPage.COL_ENGINE, QTableWidgetItem("7-Zip"))
    tp.table.setItem(0, TasksPage.COL_REMARK, QTableWidgetItem("测试整行悬停"))
    tp.show()
    app.processEvents()
    try:
        vp = tp.table.viewport()
        pt = QPointF(24.0, 20.0)
        move_ev = QMouseEvent(
            QEvent.Type.MouseMove,
            pt,
            QPointF(vp.mapToGlobal(pt.toPoint())),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(vp, move_ev)
        app.processEvents()
        assert tp.table.property("_hovered_row") == 0
        _ = tp.table.grab()

        QApplication.sendEvent(vp, QEvent(QEvent.Type.Leave))
        app.processEvents()
        assert tp.table.property("_hovered_row") == -1
        _ = tp.table.grab()
    finally:
        tp.close()

    # 细节 6：ToggleSwitch offscreen 下瞬移到位
    sw = ToggleSwitch("测试开关")
    sw.show()
    sw.setChecked(True)
    assert sw.thumb_pos == 1.0
    sw.setChecked(False)
    assert sw.thumb_pos == 0.0
    sw.close()

    # 细节 7：NavigationView 折叠再展开后 app_icon_lbl 恢复左对齐
    nav = NavigationView()
    nav.show()
    app.processEvents()
    try:
        nav.set_collapsed(True)
        nav.set_collapsed(False)
        lay = nav.brand_row.layout()
        idx = lay.indexOf(nav.app_icon_lbl)
        assert idx >= 0
        align = lay.itemAt(idx).alignment()
        assert bool(align & Qt.AlignmentFlag.AlignLeft)
        assert bool(align & Qt.AlignmentFlag.AlignVCenter)
    finally:
        nav.close()
