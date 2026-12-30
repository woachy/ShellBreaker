from pathlib import Path
from functools import wraps
import subprocess
import time
from zipfile import ZipFile
import pytest
from PySide6.QtWidgets import QApplication
from core.task_queue import TaskQueue
from core.continuation import Answer
from data.config_manager import ConfigManager
from ui.main_window import MainWindow
from ui.batch import BatchReport

SEVEN = Path("assets/bin/7z.exe").resolve()
SECRET = "sample-X37"


def wait_for(predicate):
    end = time.monotonic() + 30
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("timed out waiting for transition")


def setup_files(tmp_path, workers=1):
    cfg = ConfigManager()
    cfg.set("max_workers", workers)
    cfg.set("default_engine", "7zip")
    cfg.set("sevenzip_path", str(SEVEN))
    cfg.set("auto_confirm_extract", True)
    cfg.set("output_mode", "source_directory")
    (tmp_path / "ok.txt").write_text("ok")
    subprocess.run([str(SEVEN), "a", "-p" + SECRET, "-mhe=on", "inner.7z", "ok.txt"],
                   cwd=tmp_path, check=True, capture_output=True)
    for item in ["a", "b", "c", "plain"]:
        with ZipFile(tmp_path / (item + ".zip"), "w") as z:
            name = "ok.txt" if item == "plain" else "inner.7z"
            z.write(tmp_path / name, name)


@pytest.mark.parametrize("workers,save,share", [(1, False, True), (2, True, True),
                                                (1, False, False), (2, True, False)])
def test_resume(tmp_path, workers, save, share, monkeypatch, caplog):
    setup_files(tmp_path, workers)
    q = TaskQueue()
    q.start()
    calls = []
    extract = q._engine.extract

    @wraps(extract)
    def track(archive, *args, **kwargs):
        calls.append(Path(archive))
        return extract(archive, *args, **kwargs)

    monkeypatch.setattr(q._engine, "extract", track)
    caplog.set_level("DEBUG")
    try:
        with q.batch():
            for t in ("a", "b", "plain"):
                q.submit_existing(t, str(tmp_path / (t + ".zip")))
        q.submit_existing("c", str(tmp_path / "c.zip"))
        wait_for(lambda: len(q.requests()) == 3 and "plain" not in q.unfinished_ids())
        assert (tmp_path / "plain/ok.txt").exists()
        req = q.requests()["a"]
        assert req.layer == 2 and req.archive.endswith("inner.7z")
        assert q.has_unfinished_work()
        assert q.resume("a", req.token, Answer("wrong"))
        wait_for(lambda: "a" in q.requests())
        assert q.requests()["a"].wrong
        assert not q.resume("a", req.token, Answer(SECRET))
        assert q.resume("a", q.requests()["a"].token, Answer(SECRET, save, share))
        wait_for(lambda: "a" not in q.unfinished_ids() and (not share or "b" not in q.unfinished_ids()))
        assert (tmp_path / "a/ok.txt").read_text() == "ok"
        assert calls.count(tmp_path / "a.zip") == 1
        assert q.traces["a"].count("第 1 层解压成功") == 1
        assert SECRET not in caplog.text
        if not save:
            for file in (tmp_path / "data").glob("*.json"):
                assert SECRET not in file.read_text(encoding="utf8")
        assert ("b" in q.requests()) != share
        assert "c" in q.requests()
        assert any(x["password"] == SECRET for x in q._pwd_mgr.get_all()) == save
        assert SECRET not in str(q.traces)
    finally:
        q.shutdown()
    assert not q.requests() and not q._sharing
    assert (tmp_path / "c.zip").exists()


def test_nested_pause_and_replace(tmp_path):
    setup_files(tmp_path)
    ConfigManager().set("nested_confirm_limit", 1)
    q = TaskQueue()
    q.start()
    try:
        for t in ("a", "b", "plain"):
            q.submit_existing(t, str(tmp_path / (t + ".zip")))
        wait_for(lambda: len(q.requests()) == 2 and "plain" not in q.unfinished_ids())
        assert q.requests()["a"].kind == "待嵌套确认"
        (tmp_path / "a.zip").write_bytes(b"replacement")
        q.supply_nested_confirm("a", "continue")
        q.supply_nested_confirm("b", "stop_keep")
        wait_for(lambda: not q.has_unfinished_work())
        assert (tmp_path / "a.zip").read_bytes() == b"replacement"
        assert not (tmp_path / "a").exists()
        assert (tmp_path / "b/inner.7z").is_file()
    finally:
        q.shutdown()


def test_drafts_and_close(tmp_path, monkeypatch):
    setup_files(tmp_path)
    w = MainWindow()
    monkeypatch.setattr(w, "confirm_exit", lambda: False)
    try:
        w.show()
        w._on_drop_paths_ready([str(tmp_path / (t + ".zip")) for t in ("a", "b", "plain")])
        wait_for(lambda: w.password_desk and len(w.password_requests()) == 2
                 and (tmp_path / "plain/ok.txt").exists())
        w.refresh_requests()
        d = w.password_desk
        assert d.next.isVisible()
        assert not d.grab().isNull()
        assert not w.tasks_page.grab().isNull()
        w.tasks_page.set_filter("pending")
        assert w.tasks_page.apply_status_filter() == 2
        w.tasks_page.set_filter("all")
        d.pwd_edit.insert("PrivateDraft-913")
        d.next.click()
        assert not d.pwd_edit.text()
        d.prev.click()
        assert d.pwd_edit.text() == "PrivateDraft-913"
        d.reject()
        assert w.password_desk is None
        assert not w.close()
        w.open_passwords()
        assert w.password_desk.pwd_edit.text() == "PrivateDraft-913"
        w.password_desk.abort_current()
        assert not w.password_desk.next.isVisible()
        w.password_desk.reject()
        report = BatchReport(w)
        assert "PrivateDraft-913" not in report.detail.toPlainText()
        report.close()
        report.timer.stop()
    finally:
        states = []
        flush = w.settings_page.flush

        def check_workers_before_save():
            states.append(w.task_queue.has_unfinished_work())
            return flush()

        monkeypatch.setattr(w.settings_page, "flush", check_workers_before_save)
        monkeypatch.setattr(w, "confirm_exit", lambda: True)
        w.close()
        w.deleteLater()
    assert states and not any(states)
    assert not w.drafts and not w.task_queue.has_unfinished_work()


def test_backlog_and_batches(tmp_path):
    setup_files(tmp_path, 2)
    q = TaskQueue()
    q.start()
    try:
        with q.batch():
            for tid in ("a", "b"):
                q.submit_existing(tid, str(tmp_path / (tid + ".zip")))
            for i in range(18):
                path = tmp_path / f"plain{i}.zip"
                path.write_bytes((tmp_path / "plain.zip").read_bytes())
                q.submit_existing(str(i), str(path))
        wait_for(lambda: q.unfinished_ids() == {"a", "b"} and len(q.requests()) == 2)
        assert all((tmp_path / f"plain{i}/ok.txt").is_file() for i in range(18))
        wait_for(lambda: not q._futures)
        assert not q._password_events
        assert not q._sandbox.clean_all()
        assert all(Path(r.archive).exists() for r in q.requests().values())
        token = q.requests()["b"].token
        q.set_editing("b", token, True)
        q.resume("a", q.requests()["a"].token, Answer(SECRET, False, True))
        wait_for(lambda: q.unfinished_ids() == {"b"})
        assert q.requests()["b"].token == token
        q.abort_task("b")
        assert not q.resume("b", token, Answer(SECRET))
        wait_for(lambda: not q.has_unfinished_work())
        assert not (tmp_path / "b").exists() and (tmp_path / "b.zip").is_file()
    finally:
        q.shutdown()


def test_low_space_and_reservations(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from core.continuation import SpaceBudget
    from core.exceptions import SandboxError
    path = tmp_path / "input.bin"
    path.write_bytes(b"12345")
    budget = SpaceBudget()
    monkeypatch.setattr("core.continuation.shutil.disk_usage",
                        lambda _: SimpleNamespace(free=16 * 1024**2 + 8))
    budget.reserve("first", path, tmp_path, tmp_path)
    with pytest.raises(SandboxError, match="空间不足"):
        budget.reserve("second", path, tmp_path, tmp_path)
    budget.release("first")
    budget.reserve("second", path, tmp_path, tmp_path)
    assert path.read_bytes() == b"12345"


def test_changed_inner_and_mode(tmp_path):
    setup_files(tmp_path)
    cfg = ConfigManager()
    cfg.set("delete_source_mode", "permanent")
    q = TaskQueue()
    q.start()
    try:
        for tid in ("a", "b"):
            q.submit_existing(tid, str(tmp_path / (tid + ".zip")))
        wait_for(lambda: len(q.requests()) == 2)
        Path(q.requests()["a"].archive).write_bytes(b"changed")
        cfg.set("delete_source_mode", "keep")
        for tid, r in q.requests().items():
            q.resume(tid, r.token, Answer(SECRET, False))
        wait_for(lambda: not q.has_unfinished_work())
        assert not (tmp_path / "a").exists()
        assert (tmp_path / "b/ok.txt").is_file()
        assert (tmp_path / "a.zip").is_file() and (tmp_path / "b.zip").is_file()
    finally:
        q.shutdown()


def test_waiting_volumes_block_update(tmp_path, monkeypatch):
    w = MainWindow()
    monkeypatch.setattr(w, "confirm_exit", lambda: True)
    try:
        watch = w.watch_service
        watch._running = True
        assert not w._has_active_work_for_update()
        watch._waiting_volumes[tmp_path / "set.001"] = (3, 1)
        assert w._has_active_work_for_update()
    finally:
        w.close()
        w.deleteLater()


def test_partial_scan_batch_lifetime(tmp_path):
    setup_files(tmp_path)
    q = TaskQueue()
    q.start()
    try:
        with q.batch() as batch:
            q.submit_existing("a", str(tmp_path / "a.zip"))
            wait_for(lambda: "a" in q.requests())
            q.resume("a", q.requests()["a"].token, Answer(SECRET, False, True))
            wait_for(lambda: not q.unfinished_ids())
            assert batch in q._sharing
            q.submit_existing("b", str(tmp_path / "b.zip"))
        wait_for(lambda: not q.unfinished_ids())
        assert (tmp_path / "b/ok.txt").is_file()
        assert not q._sharing and not q._pwd_mgr.get_all()
    finally:
        q.shutdown()
