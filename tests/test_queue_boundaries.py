"""固定提交、同名复用和扫描关闭的交错，不访问真实更新或实例。"""
import threading
import time
from pathlib import Path
from zipfile import ZipFile

import pytest
from PySide6.QtWidgets import QApplication

import core.task_queue as tq
from core.sandbox import SandboxManager
from data.config_manager import ConfigManager
from ui.main_window import MainWindow


def wait_until(predicate):
    deadline = time.monotonic() + 10
    while not predicate():
        assert time.monotonic() < deadline
        QApplication.processEvents()
        time.sleep(0.01)


@pytest.mark.parametrize("confirm", [False, True])
def test_abort_sees_tasks_before_submission(tmp_path, monkeypatch, confirm):
    src = tmp_path / "task.zip"
    src.touch()
    q = tq.TaskQueue()
    q.start()
    entered, release = threading.Event(), threading.Event()
    scheduled = []
    errors = []
    monkeypatch.setattr(q, "_process_task", lambda *args: scheduled.append(args))
    if confirm:
        for tid in ("a", "b"):
            q.submit_existing(tid, str(src), defer_start=True)
        target, name = q, "_get_effective_engine_name"
    else:
        target, name = tq, "_call_check_volume_completeness"
    real = getattr(target, name)

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real(*args, **kwargs)

    def run():
        try:
            if confirm:
                q.confirm_pending_tasks()
            else:
                q.submit(str(src))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(target, name, pause)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(5)
        assert q.has_unfinished_work() and q.unfinished_ids()
        q.abort_all()
    finally:
        release.set()
        worker.join(5)
        q.shutdown()
    assert not worker.is_alive() and not errors
    assert not scheduled and not q.unfinished_ids()


@pytest.mark.skipif(not Path("assets/bin/7z.exe").exists(), reason="需要内置引擎")
def test_sandbox_reuse_is_not_a_cleanup_error(tmp_path, monkeypatch):
    cfg = ConfigManager()
    cfg.set("default_engine", "7zip")
    cfg.set("sevenzip_path", str(Path("assets/bin/7z.exe").resolve()))
    src = tmp_path / "reused.zip"
    with ZipFile(src, "w") as z:
        z.writestr("item.txt", "ok")
    q = tq.TaskQueue()
    q.start()
    other = SandboxManager()
    cleanup = q._sandbox.cleanup_sandbox
    reused = []

    def reallocate(path):
        result = cleanup(path)
        reused.append(other.create_sandbox(src))
        assert reused[-1] == path
        return result

    monkeypatch.setattr(q._sandbox, "cleanup_sandbox", reallocate)
    try:
        q.submit_existing("a", str(src))
        wait_until(lambda: not q.unfinished_ids())
        assert (tmp_path / "reused/item.txt").read_text() == "ok"
        assert len(reused) == 1 and reused[0].is_dir()
        assert not q.cleanup_errors
    finally:
        q.shutdown()
        for path in reused:
            other.cleanup_sandbox(path)


def test_close_defers_until_cancelled_reader_exits(tmp_path, monkeypatch):
    cfg = ConfigManager()
    cfg.set("auto_check_update", False)
    cfg.set("min_file_size_mb", 0)
    folder = tmp_path / "scan"
    folder.mkdir()
    (folder / "item.zip").touch()
    window = MainWindow()
    q = window.task_queue
    original = q.iter_directory
    entered, release = threading.Event(), threading.Event()

    def stall(*args):
        for item in original(*args):
            entered.set()
            release.wait(10)
            yield item

    monkeypatch.setattr(q, "iter_directory", stall)
    monkeypatch.setattr(window, "confirm_exit", lambda: True)
    try:
        window.show()
        window._handle_directory_drop(str(folder))
        wait_until(entered.is_set)
        assert not window.close()
        assert window._is_closing and window._has_active_work_for_update()
        assert window.isVisible() and not window._scanner.active
        release.set()
        wait_until(lambda: not window.isVisible())
        assert not window._scanner.reading and q._executor is None
        assert not q._leases and not window._task_data
    finally:
        release.set()
        window.close()
        window.deleteLater()
