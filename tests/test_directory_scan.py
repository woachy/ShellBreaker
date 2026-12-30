"""真实事件循环中检查后台目录扫描、待确认和取消行为。"""
import threading
import time
from zipfile import ZipFile
from unittest.mock import patch

from PySide6.QtCore import QEventLoop, QTimer

from data.config_manager import ConfigManager
from ui.main_window import MainWindow


def wait_for(predicate):
    end = time.monotonic() + 10
    while not predicate():
        assert time.monotonic() < end
        loop = QEventLoop()
        QTimer.singleShot(10, loop.quit)
        loop.exec()


def test_cancel_discards_old_results_and_next_scan_succeeds(tmp_path, monkeypatch):
    config = ConfigManager()
    config.set("auto_confirm_extract", False)
    config.set("min_file_size_mb", 0)
    for folder in ("old", "new"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / f"{folder}.zip").touch()
    window = MainWindow()
    entered, release, left = threading.Event(), threading.Event(), threading.Event()
    original = window._task_queue.iter_directory

    def stalled(path, cancel):
        for result in original(path, cancel):
            if result.path.name == "old.zip":
                entered.set()
                release.wait(5)
                left.set()
            yield result

    monkeypatch.setattr(window._task_queue, "iter_directory", stalled)
    try:
        window._handle_directory_drop(str(tmp_path / "old"))
        wait_for(entered.is_set)
        assert window._has_active_work_for_update()
        assert window.tasks_page.btn_abort_all.isEnabled()
        window._on_abort_all_clicked()
        assert not window._scanner.active
        window._handle_directory_drop(str(tmp_path / "new"))
        release.set()
        wait_for(lambda: left.is_set() and not window._scanner.active)
        assert [v["filename"] for v in window._task_data.values()] == ["new.zip"]
        assert window.tasks_page.btn_confirm_start.isEnabled()
        window._on_abort_all_clicked()
        assert not window.history_manager.get_records()
    finally:
        release.set()
        with patch.object(window, "confirm_exit", return_value=True):
            window.close()


def test_scan_error_recovery_and_real_extraction(tmp_path):
    config = ConfigManager()
    config.set("max_scan_depth", None)
    config.set("min_file_size_mb", 0)
    config.set("auto_confirm_extract", False)
    folder = tmp_path / "input"
    folder.mkdir()
    with ZipFile(folder / "test.zip", "w") as z:
        z.writestr("hello.txt", b"ok")
    window = MainWindow()
    try:
        window._handle_directory_drop(str(folder))
        wait_for(lambda: not window._scanner.active)
        assert "失败" in window.drop_zone._received_hint
        config.set("max_scan_depth", 3)
        window._handle_directory_drop(str(folder))
        wait_for(lambda: not window._scanner.active)
        assert window._task_queue.pending_confirm_count() == 1
        window._on_confirm_start_clicked()
        wait_for(lambda: any(t["status"] == "成功" for t in window._task_data.values()))
        assert (folder / "test/hello.txt").read_bytes() == b"ok"
        assert (folder / "test.zip").is_file()
    finally:
        with patch.object(window, "confirm_exit", return_value=True):
            window.close()
