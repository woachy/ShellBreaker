"""CORE-004/008 — 密码、标签和验密命令不得随诊断信息写入日志。"""
import logging
import subprocess
import sys
from pathlib import Path

import pytest

import core.engine as engine
from core.exceptions import OutputWriteError
from data.password_manager import PasswordManager


def test_password_operations_keep_data_out_of_logs(caplog):
    caplog.set_level(logging.DEBUG, logger="ShellBreaker.PasswordManager")
    manager = PasswordManager()
    marker = "fixture-private-"
    first, second, tag = (marker + name for name in ("manual", "auto", "tag"))
    manager.add(first, tag)
    manager.record_hit(first)
    manager.record_success(second, tag)
    assert manager.batch_add([first, marker + "import"], tag) == (1, 1)
    assert manager.delete_by_password(first)
    assert not manager.delete_by_password(first)
    removed = manager.delete(0)
    assert removed["password"] == second and removed["tag"] == tag
    assert removed["count"] == 1
    assert "频次" in caplog.text and "删除失败" in caplog.text
    assert marker not in caplog.text


@pytest.mark.parametrize("probe, expected", [
    (engine._test_7z_header_password, False),
    (engine._test_7z_content_password, None),
])
def test_probe_timeout_does_not_log_command(probe, expected, tmp_path, monkeypatch, caplog):
    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(engine, "_find_sevenzip_cli", lambda: "7z.exe")
    monkeypatch.setattr(subprocess, "run", timeout)
    caplog.set_level(logging.DEBUG, logger="ShellBreaker.Engine")
    assert probe(tmp_path / "sample.7z", "fixture-timeout") is expected
    assert "验密" in caplog.text
    assert "fixture-timeout" not in caplog.text


@pytest.mark.parametrize("flag", ["-p", "-p:"])
def test_engine_echo_redacted_only_in_logs(flag, caplog):
    caplog.set_level(logging.DEBUG, logger="ShellBreaker.Engine")
    password = "fixture-echo"
    script = "import sys; print(sys.argv[1]); print(sys.argv[1].split(':')[-1], file=sys.stderr)"
    result = engine.BaseEngine(sys.executable)._run_command(
        [sys.executable, "-c", script, flag + password], timeout=10
    )
    assert result.returncode == 0
    assert password in result.stdout and password in result.stderr
    assert "退出码" in caplog.text and password not in caplog.text


def test_winrar_warning_and_write_failure_redact_password(caplog):
    password = "fixture-winrar"
    result = subprocess.CompletedProcess([], 1, "", "Cannot create " + password)
    engine.WinRAREngine._classify_exit_code(result, "sample.rar", True, password)
    result.returncode = 9
    with pytest.raises(OutputWriteError):
        engine.WinRAREngine._classify_exit_code(result, "sample.rar", True, password)
    assert "exit=9" in caplog.text and password not in caplog.text


def test_password_crossing_log_excerpt_boundary():
    text = "prefix " + "fixture-boundary" + " tail"
    assert engine._log_excerpt(text, 12, "fixture-boundary") == "prefix *** t"


def test_marked_passwords_in_paths_and_tracebacks(tmp_path):
    # 独立进程验证应用的真实文件和控制台处理器，不重置 pytest 的日志配置。
    script = """
import main, sys
from pathlib import Path
main.LOG_DIR = Path(sys.argv[1])
main.LOG_FILE = main.LOG_DIR / 'app.log'
main.setup_logging_and_hooks()
main.logger.info('扫描 %s', 'sample[解压密码=fixture-path].zip')
try:
    raise ValueError('PWD: fixture-error')
except ValueError:
    main.logger.exception('读取失败')
main.logger.info('扫描 normal.zip')
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script, str(tmp_path / "logs")],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=15, check=True,
    )
    for text in (result.stdout.decode("utf-8"), (tmp_path / "logs/app.log").read_text("utf-8")):
        assert "fixture-" not in text
        assert "normal.zip" in text and "ValueError" in text
