"""仅守卫既有场景测试未直接覆盖的跨模块契约。"""
import json
import os
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from core.engine import SevenZipEngine
from core.exceptions import SandboxError
from core.pipeline import ExtractionPipeline
from core.sandbox import SandboxManager
from core.system_integration import WatchFolderService
from core.task_queue import TaskQueue
from data.config_manager import ConfigManager
from data.history_manager import HistoryManager
from ui.main_window import DropZone, MainWindow, Shell
from ui.settings_dialog import SettingsDialog
from ui.widgets.shell import Shell as WidgetShell


@pytest.fixture
def window():
    ConfigManager().update({"auto_check_update": False, "auto_confirm_extract": False})
    win = MainWindow()
    try:
        yield win
    finally:
        win.close()
        win.deleteLater()


def test_main_window_legacy_accessors(window, tmp_path):
    assert Shell is WidgetShell
    assert window.task_queue is window._task_queue
    assert window.drop_zone is window.tasks_page.drop_card
    path = tmp_path / "中文 file.zip"
    assert Path(DropZone.clean_path_from_url(path.as_uri())).resolve() == path.resolve()

    original = window.watch_service
    assert window._watch_service is original
    replacement = WatchFolderService(window)
    try:
        window._watch_service = replacement
        assert window.watch_service is replacement
    finally:
        window.watch_service = original
    assert window._watch_service is original


def test_legacy_settings_invalid_engine_cannot_accept(tmp_path):
    dialog = SettingsDialog()
    try:
        before = ConfigManager().get("winrar_path")
        dialog._edit_winrar_path.setText(str(tmp_path / "missing.exe"))
        assert dialog._on_save() is False
        assert dialog.result() == SettingsDialog.DialogCode.Rejected
        assert ConfigManager().get("winrar_path") == before
    finally:
        dialog.close()
        dialog.deleteLater()


def test_protected_retry_and_history_grant_only_for_selected_file(window, tmp_path, monkeypatch):
    submit = Mock()
    monkeypatch.setattr(window.task_queue, "submit_existing", submit)
    installer = tmp_path / "Setup.MSI"
    installer.touch()
    window._enqueue_single_path(str(installer))
    submit.assert_not_called()
    task_id, = window._task_rows
    assert window._retry_task(window._task_rows[task_id], task_id)
    assert submit.call_args.kwargs["allow_protected"] is True

    window.history_page.reextract_requested.emit(str(installer))
    assert submit.call_count == 2
    assert submit.call_args.kwargs["allow_protected"] is True
    assert not submit.call_args.kwargs.get("defer_start", False)

    window._enqueue_single_path(str(installer))
    assert submit.call_count == 2
    normal = tmp_path / "next.zip"
    normal.touch()
    window._enqueue_single_path(str(normal))
    assert submit.call_count == 3
    assert not submit.call_args.kwargs.get("allow_protected", False)
    assert submit.call_args.kwargs["defer_start"] is True


def test_delivery_failure_preserves_source_even_in_permanent_mode(tmp_path):
    exe = Path(__file__).resolve().parents[1] / "assets/bin/7z.exe"
    if os.name != "nt" or not exe.is_file():
        pytest.skip("需要内置 7-Zip")

    class FailedDelivery(SandboxManager):
        attempted = False

        def deliver_to_target(self, src_path, sandbox_dir, target_dir=None):
            self.attempted = True
            raise SandboxError("模拟交付失败")

    src = tmp_path / "sample.zip"
    with ZipFile(src, "w") as archive:
        archive.writestr("payload.txt", "ok")
    before = src.read_bytes()
    sandbox = FailedDelivery()
    engine = SevenZipEngine(exe)
    pipeline = ExtractionPipeline(
        engine=engine, sandbox=sandbox, config={"delete_source_mode": "permanent"}
    )
    assert not pipeline.process("failed-delivery", str(src))
    assert sandbox.attempted
    assert src.read_bytes() == before


def test_legacy_cleanup_protects_volumes_under_delivery_root(tmp_path):
    ConfigManager().set("delete_source_mode", "permanent")
    queue = TaskQueue()
    target = tmp_path / "result"
    nested = target / "nested"
    nested.mkdir(parents=True)
    first = nested / "sample.7z.001"
    second = nested / "sample.7z.002"
    first.write_bytes(b"first")
    second.write_bytes(b"second")

    queue._handle_delete_source("inside", first, final_path=target)
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"

    # 同一入口的正对照，避免委托失效或始终跳过清理时误通过。
    other = tmp_path / "result-other"
    other.mkdir()
    queue._handle_delete_source("outside", first, final_path=other)
    assert not first.exists() and not second.exists()


def test_corrupt_history_preserved_before_reset(tmp_path):
    path = tmp_path / "history.json"
    damaged = b'[{"id":"unfinished"'
    path.write_bytes(damaged)
    assert HistoryManager(path).get_records() == []
    backup, = tmp_path.glob("history.json.corrupt.*.bak")
    assert backup.read_bytes() == damaged
    assert json.loads(path.read_text(encoding="utf-8")) == []
