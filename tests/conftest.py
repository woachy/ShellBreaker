"""
Pytest 全局配置与 Qt Application 固化。
确保整个测试套件生命周期使用 QApplication，支持 QWidget 与 QCore 信号，
并在每条用例结束后于主线程回收离屏 QWidget 循环引用，避免工作线程触发 GC 跨线程析构 Qt 对象。
"""
import gc
import os
import sys

import pytest

# 无头/CI 环境强制 offscreen 渲染，避免 C++ / Shiboken 崩溃
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

# 全局初始化 QApplication 实例
_app = QApplication.instance() or QApplication(sys.argv)


@pytest.fixture(scope="session", autouse=True)
def _isolate_session_repo_paths(tmp_path_factory):
    """会话级兜底隔离：确保包括 setUpClass 在内的任何测试都不触碰仓库真实 data/ 与 logs/。"""
    import core.sandbox as sb_mod
    import data.config_manager as cfg_mod
    import data.history_manager as history_mod
    from data.config_manager import ConfigManager
    from data.password_manager import PasswordManager
    import ui.theme.monet as monet_mod

    sess_root = tmp_path_factory.mktemp("sb_session_iso")
    orig_cfg = cfg_mod.CONFIG_PATH
    orig_hist = history_mod.HISTORY_PATH
    orig_sb = sb_mod.SANDBOX_ROOT
    orig_journal = sb_mod.RENAME_JOURNAL_PATH
    orig_app_root = monet_mod._app_root_dir

    cfg_mod.CONFIG_PATH = sess_root / "data" / "config.json"
    history_mod.HISTORY_PATH = sess_root / "data" / "history.json"
    sb_mod.SANDBOX_ROOT = sess_root / "logs" / "sandbox_temp"
    sb_mod.RENAME_JOURNAL_PATH = sess_root / "logs" / "rename_journal.json"
    monet_mod._app_root_dir = lambda: sess_root
    ConfigManager._instance = None
    PasswordManager._instance = None
    pm = PasswordManager()
    pm._file = sess_root / "data" / "passwords.json"
    pm._file_stat = None
    pm._loaded = False

    yield

    cfg_mod.CONFIG_PATH = orig_cfg
    history_mod.HISTORY_PATH = orig_hist
    sb_mod.SANDBOX_ROOT = orig_sb
    sb_mod.RENAME_JOURNAL_PATH = orig_journal
    monet_mod._app_root_dir = orig_app_root
    ConfigManager._instance = None
    PasswordManager._instance = None


@pytest.fixture(autouse=True)
def _isolate_runtime_paths(tmp_path, monkeypatch):
    """用例级严格隔离 config/passwords/history/sandbox/rename_journal/custom_wallpaper。"""
    import core.sandbox as sb_mod
    import data.config_manager as cfg_mod
    import data.history_manager as history_mod
    from data.config_manager import ConfigManager
    from data.password_manager import PasswordManager
    import ui.theme.monet as monet_mod

    data_dir = tmp_path / "data"
    logs_dir = tmp_path / "logs"
    data_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", data_dir / "config.json")
    monkeypatch.setattr(history_mod, "HISTORY_PATH", data_dir / "history.json")
    monkeypatch.setattr(sb_mod, "SANDBOX_ROOT", logs_dir / "sandbox_temp")
    monkeypatch.setattr(sb_mod, "RENAME_JOURNAL_PATH", logs_dir / "rename_journal.json")
    monkeypatch.setattr(sb_mod.SandboxManager, "_active_sandboxes", {})
    monkeypatch.setattr(sb_mod.SandboxManager, "_used_containers", set())
    monkeypatch.setattr(monet_mod, "_app_root_dir", lambda: tmp_path)

    ConfigManager._instance = None
    PasswordManager._instance = None
    pm = PasswordManager()
    monkeypatch.setattr(pm, "_file", data_dir / "passwords.json")
    monkeypatch.setattr(pm, "_file_stat", None)
    pm._loaded = False

    yield

    ConfigManager._instance = None
    PasswordManager._instance = None
    monet_mod.invalidate_wallpaper_cache()


@pytest.fixture(autouse=True)
def _collect_qt_garbage_on_gui_thread():
    yield
    gc.collect()
    app = QApplication.instance()
    if app is not None:
        app.processEvents()
