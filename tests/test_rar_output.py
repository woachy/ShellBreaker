"""CORE-004/005/007 — WinRAR 落盘失败不能变成错密或残包交付。"""
import logging
import subprocess
from pathlib import Path

import pytest

from core.engine import WinRAREngine
from core.exceptions import ExtractionFailedError, PasswordRequiredError
from core.pipeline import ExtractionPipeline
from data.password_manager import PasswordManager


def fake_engine(tmp_path):
    exe = tmp_path / "WinRAR.exe"
    exe.touch()
    return WinRAREngine(str(exe))


@pytest.mark.parametrize("legacy", [False, True])
def test_unrar_quoted_destination(tmp_path, monkeypatch, legacy):
    engine = fake_engine(tmp_path)
    monkeypatch.setattr(engine, "_resolve_unrar_exe", lambda: "UnRAR.exe")
    dest = tmp_path / "with space"
    calls = []

    def run(cmd, *args, **kwargs):
        calls.append(cmd)
        if legacy and len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 7, "", "unknown switch")
        (dest / "payload").touch()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(engine, "_run_command", run)
    engine.extract(tmp_path / "inner.rar", dest)
    assert "-op" + str(dest.resolve()) in calls[0]
    assert not any(arg.endswith("\\") for arg in calls[0])
    if legacy:
        assert len(calls) == 2 and Path(calls[1][-1]) == dest.resolve()
    else:
        assert len(calls) == 1


@pytest.mark.parametrize("scenario", [
    "short", "backup", "failed", "write", "corrupt", "abort", "warning", "empty", "sidecar",
])
def test_nested_output(tmp_path, monkeypatch, scenario):
    src = tmp_path / "outer.zip"
    src.write_bytes(b"PK\x03\x04original")
    target = tmp_path / "delivered"
    pm = PasswordManager()
    monkeypatch.setattr(pm, "get_all", lambda: [{"password": "fixture"}])
    engine = fake_engine(tmp_path)
    monkeypatch.setattr(engine, "_resolve_unrar_exe", lambda: "UnRAR.exe")
    monkeypatch.setattr("core.engine._find_bundled_sevenzip", lambda: "7z.exe")
    prompts, events, attempts = [], [], []

    def run(cmd, *args, **kwargs):
        dest = kwargs["monitor_dest"]
        if Path(cmd[0]).name == "WinRAR.exe":
            (dest / "inner.rar").write_bytes(b"Rar!\x1a\x07\x00test")
            (dest / "readme.txt").touch()
            if scenario == "sidecar":
                (dest / "actual.bin").touch()
        elif "-p-" in cmd:
            if scenario in ("corrupt", "sidecar"):
                raise ExtractionFailedError("inner.rar", 13)
            raise PasswordRequiredError("inner.rar")
        else:
            assert "-pfixture" in cmd
            assert not list(dest.iterdir())
            attempts.append(cmd[0])
            if scenario == "abort":
                engine.terminate_process("case")
            if scenario == "write":
                return subprocess.CompletedProcess(cmd, 5, "", "write failure")
            if scenario == "empty" and cmd[0] == "7z.exe":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if scenario == "warning" and len(attempts) > 1:
                (dest / "partial.bin").touch()
                return subprocess.CompletedProcess(cmd, 1, "", "warning")
            if (scenario == "short" and len(attempts) == 2) or (
                scenario == "backup" and cmd[0] == "7z.exe"
            ):
                (dest / "game").mkdir()
                (dest / "game" / "complete.bin").touch()
            else:
                (dest / "partial.bin").touch()
                return subprocess.CompletedProcess(cmd, 9, "", "cannot create file")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(engine, "_run_command", run)
    pipeline = ExtractionPipeline(
        engine=engine, engine_name="WinRAR", password_manager=pm,
        config={"delete_source_mode": "permanent"}, output_dir_override=str(target),
        on_password_needed=lambda *args: prompts.append(args),
        wait_for_password=lambda tid: None,
        on_status_changed=lambda *args: events.append(args),
    )
    ok = pipeline.process("case", str(src))
    assert not prompts
    if scenario == "sidecar":
        assert ok and list(target.rglob("actual.bin")) and list(target.rglob("inner.rar"))
    elif scenario in ("short", "backup"):
        assert ok and list(target.rglob("complete.bin"))
        assert not list(target.rglob("partial.bin"))
        assert attempts == ["UnRAR.exe"] * 2 + (["7z.exe"] if scenario == "backup" else [])
    else:
        assert not ok and src.is_file() and not list(target.rglob("*"))
        assert len(attempts) == {"corrupt": 0, "write": 1, "abort": 1}.get(scenario, 3)
        if scenario != "abort":
            assert "inner.rar" in events[-1][-1]


def test_command_log_hides_password(caplog, monkeypatch, tmp_path):
    def stop(*args, **kwargs):
        raise OSError("test stop")

    monkeypatch.setattr(subprocess, "Popen", stop)
    with caplog.at_level(logging.DEBUG, logger="ShellBreaker.Engine"), pytest.raises(OSError):
        fake_engine(tmp_path)._run_command(["unrar", "x", "-psecret", "-p:other"], 10)
    assert "-p***" in caplog.text
    assert "secret" not in caplog.text and "other" not in caplog.text
