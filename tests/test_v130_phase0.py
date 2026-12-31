"""
v1.3.0 Phase 0 专项回归与实机引擎端到端冒烟测试套件。

严格隔离临时 config.json、passwords.json、SANDBOX_ROOT、rename_journal.json 与类级沙箱视图，
严禁污染工作区真实 data/ 或 logs/ 目录。

覆盖清单：
- [H-01] / [L-01] 混合加密包（明文小 .txt + 加密主文件）三大引擎预检、`-`/`@` 成员名防护及管线兜底；
- [H-02] 手动单文件 <50MB 正常入队、scan_directory 仍过滤、WatchFolderService 忽略普通媒体但放行图种与归档；
- [H-03] WatchFolderService 分卷异步到达（含 .crdownload、单卷独立 .part1.rar 防死锁、缺卷等待、次卷唤醒首卷）及删后重下；
- [H-04] 密码跨线程先发信号无丢唤醒、abort_task <1s 秒级解除等待、MainWindow 统一 FIFO 模态队列串行防重入与中止关窗；
- [H-05] 移除任务防幽灵行诈尸、多 SandboxManager 实例共享活跃集合保护运行中沙箱并支持清理跨盘非活跃残留；
- [H-06] 单层及多层含 __MACOSX 的套娃包/伪装包正常下钻破壳且交付产物无 __MACOSX/__MACOSX_1 残留；
- [H-07] / [L-05] 独立 .666/.888 数字伪装包正常提取、真分卷 .001/.002 归组且不误伤 .2024、.iso 移出伪装白名单；
- [M-01] / [M-02] / [M-05] / [M-07] 及 core.version.__version__ + main.py --version 零日志锁副作用；
- 实机真实引擎（assets/bin/7z.exe，以及本机已安装时的 WinRAR.exe / bz.exe）端到端冒烟验证。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.pipeline as pipeline_mod
import core.sandbox as sandbox_mod
import data.config_manager as cfg_mod
import data.password_manager as pwd_mod
from core.engine import (
    BandizipEngine,
    BaseEngine,
    SevenZipEngine,
    WinRAREngine,
    discover_engine,
)
from core.exceptions import (
    ExtractionAbortedError,
    ExtractionFailedError,
    PasswordRequiredError,
    WrongPasswordError,
)
from core.pipeline import ExtractionPipeline
from core.sandbox import (
    KNOWN_ARCHIVE_EXTS,
    POTENTIAL_DISGUISE_EXTS,
    SANDBOX_CONTAINER_NAME,
    SandboxManager,
    check_volume_completeness,
    get_part_group,
    is_secondary_volume,
)
from core.system_integration import WatchFolderService
from core.task_queue import TaskQueue
from core.version import APP_NAME, DISPLAY_NAME, GITHUB_REPO, __version__
from data.config_manager import ConfigManager
from data.password_manager import PasswordManager
from ui.main_window import MainWindow
from ui.pages.settings_page import SettingsPage
from ui.pages.tasks_page import TasksPage

BUNDLED_7Z = PROJECT_ROOT / "assets" / "bin" / "7z.exe"


# =====================================================================
# 严格隔离辅助函数
# =====================================================================


def _isolate_runtime(tmp_path: Path, monkeypatch, config_overrides: dict | None = None, passwords: list[dict] | None = None):
    """隔离全部持久化路径与类级共享沙箱状态，确保不污染工作区 data/ 或 logs/。"""
    sandbox_root = tmp_path / "sandbox_root"
    journal_path = tmp_path / "rename_journal.json"
    monkeypatch.setattr(sandbox_mod, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(sandbox_mod, "RENAME_JOURNAL_PATH", journal_path)
    monkeypatch.setattr(SandboxManager, "_active_sandboxes", {})
    monkeypatch.setattr(SandboxManager, "_used_containers", set())

    cfg_file = tmp_path / "config.json"
    base_cfg = dict(cfg_mod.DEFAULT_CONFIG)
    if config_overrides:
        base_cfg.update(config_overrides)
    cfg_file.write_text(json.dumps(base_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", cfg_file)
    cfg = ConfigManager()
    cfg.load()

    pwd_file = tmp_path / "passwords.json"
    pwd_items = passwords if passwords is not None else []
    pwd_file.write_text(json.dumps(pwd_items, ensure_ascii=False, indent=2), encoding="utf-8")
    pm = PasswordManager()
    monkeypatch.setattr(pm, "_file", pwd_file)
    monkeypatch.setattr(pm, "_file_stat", None)
    pm.reload()

    return cfg, pm, sandbox_root


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    """在内存临时构造标准 ZIP 字节流。"""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _build_mixed_encrypted_zip_with_7z(
    dest_zip: Path,
    work_dir: Path,
    password: str,
    plain_name: str = "readme.txt",
    secret_name: str = "secret_payload.bin",
    secret_size: int = 32768,
) -> Path:
    """使用内置真实 7z.exe 构造包含明文小文件 + 加密主文件的混合加密 ZIP。"""
    plain_file = work_dir / plain_name
    secret_file = work_dir / secret_name
    plain_file.write_text("plaintext readme", encoding="utf-8")
    secret_file.write_bytes(b"SECRET_DATA_" * (secret_size // 12 + 1))

    subprocess.run(
        [str(BUNDLED_7Z), "a", "-tzip", str(dest_zip), str(plain_file)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [str(BUNDLED_7Z), "a", "-tzip", f"-p{password}", str(dest_zip), str(secret_file)],
        check=True,
        capture_output=True,
    )
    return dest_zip


# =====================================================================
# 1. [H-01] & [L-01] 混合加密包三大引擎预检、-/@ 成员名防护与管线兜底
# =====================================================================


class TestH01MixedEncryptedAndMemberSafety:
    def test_sevenzip_ignores_plaintext_member_and_guards_dash_member(self, tmp_path):
        fake_7z = tmp_path / "7z.exe"
        fake_7z.write_bytes(b"7z")
        arch = tmp_path / "mixed.7z"
        arch.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 64)

        slt_mixed = (
            "Path = mixed.7z\n"
            "Type = 7z\n"
            "----------\n"
            "Path = readme.txt\n"
            "Folder = -\n"
            "Size = 12\n"
            "Encrypted = -\n"
            "\n"
            "Path = -secret.bin\n"
            "Folder = -\n"
            "Size = 4096\n"
            "Encrypted = +\n"
        )
        assert SevenZipEngine._parse_slt_smallest_member(slt_mixed) == "-secret.bin"

        # 全部明文时返回 None（回退整包 t）
        slt_plain_only = (
            "----------\n"
            "Path = readme.txt\n"
            "Folder = -\n"
            "Size = 12\n"
            "Encrypted = -\n"
        )
        assert SevenZipEngine._parse_slt_smallest_member(slt_plain_only) is None

        # 验证 7z test_password 在 archive 前放置 "--" 防止 -secret.bin 开关注入
        engine = SevenZipEngine(fake_7z)
        cmds: list[list[str]] = []

        def _fake_run(cmd, timeout=60, task_id=None, **kwargs):
            cmds.append(list(cmd))
            if cmd[1] == "l":
                return subprocess.CompletedProcess(cmd, 0, slt_mixed, "")
            if cmd[1] == "t" and "-pwrong" in cmd:
                return subprocess.CompletedProcess(cmd, 2, "", "ERROR: Wrong password?")
            if cmd[1] == "t" and "-pright" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "Everything is Ok", "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with patch.object(engine, "_run_command", side_effect=_fake_run):
            assert engine.test_password(arch, "wrong") is False
            assert engine.test_password(arch, "right") is True

        t_cmds = [c for c in cmds if c[1] == "t"]
        assert len(t_cmds) == 2
        for c in t_cmds:
            assert "--" in c
            dash_idx = c.index("--")
            assert c[dash_idx + 1] == str(arch.resolve())
            assert c[dash_idx + 2] == "-secret.bin"

    def test_winrar_parses_en_zh_l_encrypted_markers_and_handles_mixed_zip_rc1(self, tmp_path):
        # 1) 英文 lt 忽略明文小文件，仅选 Flags: encrypted
        lt_en = (
            "Name: readme.txt\nType: File\nSize: 10\n\n"
            "Name: payload.dat\nType: File\nSize: 50000\nFlags: encrypted\n\n"
        )
        assert WinRAREngine._parse_smallest_member(lt_en) == "payload.dat"

        # 2) 简体中文 UnRAR 7.x lt 输出 `旗标: 已加密`
        lt_zh = (
            "          名称: readme.txt\n"
            "          类型: 文件\n"
            "          大小: 5\n\n"
            "          名称: secret.bin\n"
            "          类型: 文件\n"
            "          大小: 50000\n"
            "          旗标: 已加密 \n\n"
        )
        assert WinRAREngine._parse_smallest_member(lt_zh) == "secret.bin"

        # 3) l 模式仅选带 `*` 加密标记的成员，忽略无 `*` 明文小文件
        l_out = (
            "  ..A....        12  2026-01-01 10:00  readme.txt\n"
            " *..A....     40960  2026-01-01 10:00  vault.bin\n"
        )
        assert WinRAREngine._parse_smallest_member(l_out) == "vault.bin"

        # 4) `-` 或 `@` 开头成员名直接回退 None（走整包 t，规避 UnRAR 开关歧义）
        lt_dash = "Name: -evil.txt\nType: File\nSize: 20\nFlags: encrypted\n\n"
        lt_at = "Name: @list.txt\nType: File\nSize: 20\nFlags: encrypted\n\n"
        assert WinRAREngine._parse_smallest_member(lt_dash) is None
        assert WinRAREngine._parse_smallest_member(lt_at) is None

        # 5) 混合加密 ZIP 在 WinRAR 下错密/无密返回 exit=1：严禁误判为成功！
        mixed_zip = _build_mixed_encrypted_zip_with_7z(
            tmp_path / "mixed_rc1.zip", tmp_path, password="RightPwd", secret_size=1024
        )
        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"wr")
        engine = WinRAREngine(wr_exe)

        with pytest.raises(WrongPasswordError):
            WinRAREngine._classify_exit_code(
                subprocess.CompletedProcess(["winrar"], 1, "", ""),
                str(mixed_zip),
                pw_provided=True,
                password_used="WrongPwd",
            )
        with pytest.raises(PasswordRequiredError):
            WinRAREngine._classify_exit_code(
                subprocess.CompletedProcess(["winrar"], 1, "", ""),
                str(mixed_zip),
                pw_provided=False,
                password_used="",
            )

        def _fake_wr_run(cmd, timeout=60, task_id=None, **kwargs):
            if cmd[1] == "lt":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1] == "t" and "-pWrongPwd" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "")
            if cmd[1] == "t" and "-pRightPwd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with patch.object(engine, "_run_command", side_effect=_fake_wr_run):
            assert engine.test_password(mixed_zip, "WrongPwd") is False
            assert engine.test_password(mixed_zip, "RightPwd") is True

    def test_bandizip_empty_probe_rejects_plaintext_and_guards_dash_without_double_dash(self, tmp_path):
        bz_exe = tmp_path / "bz.exe"
        bz_exe.write_bytes(b"bz")
        arch = tmp_path / "mixed.zip"
        arch.write_bytes(b"PK\x03\x04dummy")

        engine = BandizipEngine(bz_exe)
        list_stdout = (
            "2026-01-01 10:00:00 ....A        8        8 readme.txt\n"
            "2026-01-01 10:00:00 ....A   500000   200000 secret.bin\n"
        )
        cmds: list[list[str]] = []

        def _fake_run(cmd, timeout=60, task_id=None, **kwargs):
            assert "--" not in cmd, "bz.exe 不支持 `--` 开关终止符"
            cmds.append(list(cmd))
            if cmd[1] == "l":
                return subprocess.CompletedProcess(cmd, 0, list_stdout, "")
            # 空密码探针命中明文 readme.txt -> rc=0 -> 回退整包 bz t
            if cmd[1] == "t" and "-p:" in cmd and cmd[-1] == "readme.txt":
                return subprocess.CompletedProcess(cmd, 0, "All OK", "")
            if cmd[1] == "t" and "-p:wrong" in cmd and cmd[-1] == str(arch.resolve()):
                return subprocess.CompletedProcess(cmd, 2, "", "Wrong password")
            if cmd[1] == "t" and "-p:right" in cmd and cmd[-1] == str(arch.resolve()):
                return subprocess.CompletedProcess(cmd, 0, "All OK", "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with patch.object(engine, "_run_command", side_effect=_fake_run):
            assert engine.test_password(arch, "wrong") is False
            assert engine.test_password(arch, "right") is True

        # 验证确实执行了空密码探针，且后续全部走整包验证（不含 readme.txt）
        assert any(c[1] == "t" and "-p:" in c and c[-1] == "readme.txt" for c in cmds)
        assert any(c[1] == "t" and "-p:wrong" in c and c[-1] == str(arch.resolve()) for c in cmds)
        assert any(c[1] == "t" and "-p:right" in c and c[-1] == str(arch.resolve()) for c in cmds)

        # `-` 开头成员名直接跳过定向测试并走整包 t
        arch_dash = tmp_path / "dash.zip"
        arch_dash.write_bytes(b"PK\x03\x04dash")
        dash_list = "2026-01-01 10:00:00 ....A       16       16 -flag.txt\n"
        dash_cmds: list[list[str]] = []

        def _fake_dash_run(cmd, timeout=60, task_id=None, **kwargs):
            assert "--" not in cmd
            dash_cmds.append(list(cmd))
            if cmd[1] == "l":
                return subprocess.CompletedProcess(cmd, 0, dash_list, "")
            if cmd[1] == "t" and cmd[-1] == str(arch_dash.resolve()):
                return subprocess.CompletedProcess(cmd, 0, "All OK", "")
            raise AssertionError(f"Unexpected dash cmd: {cmd}")

        with patch.object(engine, "_run_command", side_effect=_fake_dash_run):
            assert engine.test_password(arch_dash, "right") is True
        assert all("-flag.txt" not in c for c in dash_cmds)

    def test_pipeline_fast_precheck_false_positive_fallback_tries_remaining_passwords(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pipeline_mod, "FAST_PRECHECK_MIN_SIZE_BYTES", 10)
        cfg, pm, _ = _isolate_runtime(
            tmp_path,
            monkeypatch,
            {"output_mode": "source_directory"},
            passwords=[
                {"password": "p1_false_pos", "tag": "t", "count": 5, "last_used": 5.0},
                {"password": "p2_wrong", "tag": "t", "count": 4, "last_used": 4.0},
                {"password": "p3_real", "tag": "t", "count": 3, "last_used": 3.0},
                {"password": "p4_tail", "tag": "t", "count": 2, "last_used": 2.0},
            ],
        )
        arch = tmp_path / "multi_pwd.zip"
        arch.write_bytes(b"PK\x03\x04" + b"X" * 100)
        dest = tmp_path / "out"
        dest.mkdir()

        extract_calls: list[str | None] = []

        fake_exe = tmp_path / "fake.exe"
        fake_exe.write_bytes(b"fake")

        class _FakeEngine(BaseEngine):
            supports_fast_test = True

            def __init__(self):
                super().__init__(str(fake_exe))

            def test_password(self, archive, password=None, timeout=60, task_id=None):
                # 模拟混合加密/多密包预检对 p1 假阳性命中
                return password == "p1_false_pos"

            def extract(self, archive, dest_dir, password=None, timeout=300, task_id=None, on_progress=None):
                extract_calls.append(password)
                dp = Path(dest_dir)
                dp.mkdir(parents=True, exist_ok=True)
                if password is None:
                    (dp / "half_plain.txt").write_text("leftover", encoding="utf-8")
                    raise PasswordRequiredError(str(archive), "need pwd")
                if password == "p1_false_pos":
                    (dp / "corrupt_debris.bin").write_bytes(b"junk")
                    raise WrongPasswordError(str(archive), password, "bad on main file")
                if password == "p3_real":
                    (dp / "clean_result.txt").write_text("ok", encoding="utf-8")
                    return dp
                raise WrongPasswordError(str(archive), password, "bad")

            def repair_extract(self, *args, **kwargs):
                raise ExtractionFailedError("no", 1)

        pipe = ExtractionPipeline(
            engine=_FakeEngine(),
            engine_name="Fake",
            sandbox=SandboxManager(),
            password_manager=pm,
            config=cfg,
        )
        pipe.extract_with_smart_passwords(
            "t_fp",
            arch,
            str(dest),
            ["p1_false_pos", "p2_wrong", "p3_real", "p4_tail"],
            "盲解",
        )
        # 确认：None -> p1_false_pos (假阳性) -> 继续试 p2_wrong -> p3_real 成功！
        assert extract_calls == [None, "p1_false_pos", "p2_wrong", "p3_real"]
        # 且 [M-02] 清除了前次失败残片，仅保留最终成功产物
        assert sorted(p.name for p in dest.iterdir()) == ["clean_result.txt"]


# =====================================================================
# 2. [H-02] & [H-03] 体积过滤口径与 WatchFolderService 分卷协同
# =====================================================================


class TestH02AndH03SizeFilterAndWatchFolder:
    def test_manual_single_file_under_50mb_enqueued_while_scan_directory_filters(self, tmp_path, monkeypatch):
        cfg, pm, _ = _isolate_runtime(
            tmp_path,
            monkeypatch,
            {"min_file_size_mb": 50, "enable_watch_folder": False},
        )
        small_zip = tmp_path / "small.zip"
        small_zip.write_bytes(_make_zip_bytes({"a.txt": b"tiny"}))

        win = MainWindow()
        try:
            submitted: list[tuple[str, str]] = []
            monkeypatch.setattr(
                win._task_queue,
                "submit_existing",
                lambda tid, path, **kw: submitted.append((tid, path)),
            )
            # 手动单文件拖入/添加 <50MB 必须正常入队，绝不跳过
            ok = win._enqueue_single_path(str(small_zip))
            assert ok is True
            assert len(submitted) == 1
            assert Path(submitted[0][1]).resolve() == small_zip.resolve()
            tid = submitted[0][0]
            assert win._task_data[tid]["status"] != "已跳过(文件过小)"

            # scan_directory 批量扫描仍遵循 min_file_size_mb=50 过滤
            scan_dir = tmp_path / "batch_dir"
            scan_dir.mkdir()
            (scan_dir / "tiny_batch.zip").write_bytes(_make_zip_bytes({"b.txt": b"123"}))
            statuses: list[tuple[str, str]] = []
            tq = TaskQueue()
            tq.task_status_changed.connect(lambda _t, fname, st, _e, _r: statuses.append((fname, st)))
            monkeypatch.setattr(tq, "submit_existing", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应提交过小文件")))
            tq.scan_directory(str(scan_dir))
            assert any(fname == "tiny_batch.zip" and st == "已跳过(文件过小)" for fname, st in statuses)
        finally:
            win.close()

    def test_watch_folder_ignores_normal_media_emits_polyglot_and_handles_delete_recreate(self, tmp_path):
        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()

        svc = WatchFolderService(stable_seconds=0.05, poll_interval_ms=30)
        emitted: list[str] = []
        svc.file_ready.connect(emitted.append)
        assert svc.start(watch_dir) is True
        try:
            # 1) 普通 JPG 与普通 PDF 应静默忽略
            plain_jpg = watch_dir / "photo.jpg"
            plain_jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 128 + b"\xff\xd9")
            plain_pdf = watch_dir / "doc.pdf"
            plain_pdf.write_bytes(b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF")

            # 2) 真实图种 JPG (JPEG + ZIP) 与标准 ZIP 应正常放行
            poly_jpg = watch_dir / "polyglot.jpg"
            poly_jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"\x11" * 64 + _make_zip_bytes({"in.txt": b"hi"}))
            std_zip = watch_dir / "normal.zip"
            std_zip.write_bytes(_make_zip_bytes({"n.txt": b"std"}))

            svc._scan_once()
            time.sleep(0.08)
            svc._scan_once()

            names = [Path(p).name for p in emitted]
            assert "photo.jpg" not in names
            assert "doc.pdf" not in names
            assert "polyglot.jpg" in names
            assert "normal.zip" in names

            # 3) 删除 normal.zip 后重新写入同名文件，必须再次触发 file_ready
            emitted.clear()
            std_zip.unlink()
            svc._scan_once()  # 清理已删文件缓存
            std_zip.write_bytes(_make_zip_bytes({"n2.txt": b"recreated"}))
            svc._scan_once()
            time.sleep(0.08)
            svc._scan_once()
            assert [Path(p).name for p in emitted] == ["normal.zip"]
        finally:
            svc.stop()

    def test_watch_folder_volume_coordination_temp_gap_single_and_late_wakeup(self, tmp_path):
        watch_dir = tmp_path / "watch_vol"
        watch_dir.mkdir()

        svc = WatchFolderService(stable_seconds=0.05, poll_interval_ms=30)
        emitted: list[str] = []
        svc.file_ready.connect(emitted.append)
        assert svc.start(watch_dir) is True
        try:
            # 场景 A: part1 已完成，但 part2 仍在 .crdownload 下载 -> 等待直到 part2 落盘稳定
            p1 = watch_dir / "pack.part1.rar"
            p2_tmp = watch_dir / "pack.part2.rar.crdownload"
            p2 = watch_dir / "pack.part2.rar"
            p1.write_bytes(b"Rar!\x1a\x07\x01\x00part1")
            p2_tmp.write_bytes(b"downloading...")

            svc._scan_once()
            time.sleep(0.08)
            svc._scan_once()
            assert emitted == [], "存在同族 .crdownload 临时文件时不应提前发射首卷"
            assert p1.resolve() in svc._waiting_volumes

            # part2 下载完成重命名
            p2_tmp.replace(p2)
            svc._scan_once()
            assert emitted == [], "part2 尚未稳定时不应发射首卷"
            time.sleep(0.08)
            svc._scan_once()
            assert [Path(p).name for p in emitted] == ["pack.part1.rar"]

            # 场景 B: 真正只有单卷的独立 single.part1.rar（无临时文件、无后续分卷）不得被永久卡死
            emitted.clear()
            single_p1 = watch_dir / "single.part1.rar"
            single_p1.write_bytes(b"Rar!\x1a\x07\x01\x00onlyone")
            svc._scan_once()
            time.sleep(0.08)
            svc._scan_once()
            assert [Path(p).name for p in emitted] == ["single.part1.rar"]

            # 若后续晚到了 single.part2.rar，次卷稳定后应唤醒首卷补救重触发
            emitted.clear()
            single_p2 = watch_dir / "single.part2.rar"
            single_p2.write_bytes(b"part2_late")
            svc._scan_once()
            time.sleep(0.08)
            svc._scan_once()
            assert [Path(p).name for p in emitted] == ["single.part1.rar"]

            # 场景 C: 断号到达 gap.part1.rar + gap.part3.rar -> 暂存等待，gap.part2.rar 到达后触发
            emitted.clear()
            g1 = watch_dir / "gap.part1.rar"
            g3 = watch_dir / "gap.part3.rar"
            g2 = watch_dir / "gap.part2.rar"
            g1.write_bytes(b"Rar!\x1a\x07\x01\x00g1")
            g3.write_bytes(b"g3")
            svc._scan_once()
            time.sleep(0.08)
            svc._scan_once()
            assert emitted == [], "缺少 part2 时应暂存等待而非提前发射"

            g2.write_bytes(b"g2")
            svc._scan_once()
            time.sleep(0.08)
            svc._scan_once()
            assert [Path(p).name for p in emitted] == ["gap.part1.rar"]
        finally:
            svc.stop()


# =====================================================================
# 3. [H-04] 跨线程密码防竞态、秒级中止唤醒、统一 FIFO 模态弹窗队列
# =====================================================================


class TestH04PasswordSyncAndUnifiedModalQueue:
    def test_password_signal_before_wait_no_lost_wakeup_and_fast_abort(self, tmp_path, monkeypatch):
        _isolate_runtime(tmp_path, monkeypatch)
        tq = TaskQueue()

        # 1) 信号发出瞬间槽函数同步调用 supply_password -> 随后调用 _wait_for_user_password 绝不丢失唤醒
        def _sync_reply(tid: str, _name: str):
            tq.supply_password(tid, "instant_pwd")

        tq.password_needed.connect(_sync_reply)
        tq._emit_password_needed("t_race", "secret.zip")
        t0 = time.monotonic()
        got = tq._wait_for_user_password("t_race", timeout=5.0)
        assert got == "instant_pwd"
        assert (time.monotonic() - t0) < 0.5

        # 2) 工作线程阻塞等待密码期间调用 abort_task -> <1s 秒级解除等待并返回 None
        tq2 = TaskQueue()
        result_box: dict[str, object] = {}
        started = threading.Event()

        def _worker():
            started.set()
            w0 = time.monotonic()
            result_box["pwd"] = tq2._wait_for_user_password("t_abort", timeout=60.0)
            result_box["elapsed"] = time.monotonic() - w0

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        assert started.wait(timeout=2.0)
        time.sleep(0.05)
        tq2.abort_task("t_abort")
        th.join(timeout=2.0)
        assert not th.is_alive()
        assert result_box["pwd"] is None
        assert float(result_box["elapsed"]) < 1.0

    def test_mainwindow_unified_modal_queue_fifo_no_reentrancy_and_abort_auto_reject(self, tmp_path, monkeypatch):
        _isolate_runtime(tmp_path, monkeypatch, {"enable_watch_folder": False})
        win = MainWindow()
        try:
            supplied: list[tuple[str, str | None]] = []
            monkeypatch.setattr(win._task_queue, "supply_password", lambda tid, pwd: supplied.append((tid, pwd)))

            active_count = 0
            max_concurrent = 0
            open_order: list[str] = []
            rejected_flag = {"called": False}

            class _FakePwdDialog(QDialog):
                def __init__(self, archive_name, is_retry=False, parent=None):
                    super().__init__(parent)
                    self._archive_name = archive_name
                    self._pwd = f"pwd_for_{archive_name}"
                    self._rejected = False

                def get_password(self):
                    return self._pwd

                def reject(self):
                    self._rejected = True
                    rejected_flag["called"] = True
                    super().reject()

                def exec(self):
                    nonlocal active_count, max_concurrent
                    active_count += 1
                    max_concurrent = max(max_concurrent, active_count)
                    open_order.append(self._archive_name)
                    try:
                        if self._archive_name == "a.zip":
                            # 弹窗 1 打开期间并发到来任务 2 的密码请求，随后任务 1 被中止触发自动 reject()
                            QTimer.singleShot(10, lambda: win._on_password_needed("t2", "b.zip"))
                            QTimer.singleShot(25, lambda: win._abort_task("t1"))
                        elif self._archive_name == "b.zip":
                            QTimer.singleShot(15, self.accept)
                        return super().exec()
                    finally:
                        active_count -= 1

            monkeypatch.setattr("ui.main_window.PasswordInputDialog", _FakePwdDialog)

            win._task_data["t1"] = {"filename": "a.zip", "status": "验证密码"}
            win._task_data["t2"] = {"filename": "b.zip", "status": "验证密码"}

            win._on_password_needed("t1", "a.zip")

            assert max_concurrent == 1, "模态弹窗严禁并发重入 exec()"
            assert open_order == ["a.zip", "b.zip"]
            assert rejected_flag["called"] is True
            assert ("t1", None) in supplied
            assert ("t2", "pwd_for_b.zip") in supplied
        finally:
            win.close()


# =====================================================================
# 4. [H-05] 移除任务防幽灵行 & 多实例共享活跃沙箱保护与跨盘清理
# =====================================================================


class TestH05RemoveGhostAndSharedSandboxProtection:
    def test_remove_task_row_blocks_ghost_resurrection_and_aborts_active(self, tmp_path, monkeypatch):
        _isolate_runtime(tmp_path, monkeypatch, {"enable_watch_folder": False})
        win = MainWindow()
        try:
            aborted: list[str] = []
            monkeypatch.setattr(win._task_queue, "abort_task", lambda tid: aborted.append(tid) or True)

            win._on_task_status_changed("t_ghost", "ghost.zip", "正在提取", "7-Zip", "")
            assert win._table.rowCount() == 1

            # 直接调用 _remove_task_row 移除运行中任务 -> 防御性先中止并记录 _removed_task_ids
            win._remove_task_row(0, "t_ghost")
            assert aborted == ["t_ghost"]
            assert win._table.rowCount() == 0
            assert "t_ghost" in win._removed_task_ids

            # 后续工作线程迟到信号绝不可复活幽灵行
            win._on_task_registered("t_ghost", str(tmp_path / "ghost.zip"))
            win._on_task_status_changed("t_ghost", "ghost.zip", "成功", "7-Zip", "out")
            win._on_task_progress("t_ghost", "50%")
            win._on_task_layer_progress("t_ghost", 80, 1, "提取中")
            assert win._table.rowCount() == 0
            assert "t_ghost" not in win._task_rows
        finally:
            win.close()

    def test_shared_sandbox_manager_protects_active_and_cleans_cross_drive_stale(self, tmp_path, monkeypatch):
        _, _, fallback_root = _isolate_runtime(tmp_path, monkeypatch, {"enable_watch_folder": False})

        mgr_worker = SandboxManager()
        mgr_ui = SandboxManager()
        assert mgr_ui.has_active_sandboxes() is False

        cross_target = tmp_path / "other_drive_sim" / "downloads"
        cross_target.mkdir(parents=True)
        cross_container = cross_target.parent / SANDBOX_CONTAINER_NAME

        active_sb = mgr_worker.create_sandbox("running_task", target_dir=cross_target)
        (active_sb / "work.tmp").write_text("busy", encoding="utf-8")
        # 同跨盘容器内的陈旧残留沙箱 + 默认 SANDBOX_ROOT 内的陈旧残留沙箱
        stale_cross = cross_container / "crashed_old_task"
        stale_cross.mkdir(parents=True, exist_ok=True)
        (stale_cross / "junk.dat").write_bytes(b"123")
        stale_default = fallback_root / "old_default_task"
        stale_default.mkdir(parents=True, exist_ok=True)
        (stale_default / "junk2.dat").write_bytes(b"456")

        # 另一实例必须实时感知活跃沙箱
        assert mgr_ui.has_active_sandboxes() is True

        # UI 实例调用 clean_all()：必须跳过 running_task，仅清理两个非活跃残留
        removed = mgr_ui.clean_all()
        assert removed == 2
        assert active_sb.exists()
        assert not stale_cross.exists()
        assert not stale_default.exists()
        assert cross_container.is_dir()

        # SettingsPage 与 MainWindow 在有活跃沙箱时必须弹窗阻断清空缓存
        warnings: list[str] = []
        monkeypatch.setattr(QMessageBox, "warning", lambda _p, title, _msg: warnings.append(title))
        settings_page = SettingsPage()
        win = MainWindow()
        try:
            settings_page._on_clean_cache_clicked()
            win._on_clear_cache_clicked()
            assert warnings == ["无法清空缓存", "无法清空缓存"]
            assert active_sb.exists()
        finally:
            settings_page.close()
            win.close()

        # 释放活跃沙箱后自动回收空跨盘容器
        mgr_worker.cleanup_sandbox(active_sb)
        assert mgr_ui.has_active_sandboxes() is False
        assert not cross_container.exists()


# =====================================================================
# 5. [H-06] & [H-07] & [L-05] __MACOSX 与独立数字伪装包 / 真分卷 / .iso
# =====================================================================


class TestH06AndH07MacOSXAndNumericVolumes:
    def test_numeric_disguise_vs_real_split_and_iso_protection(self, tmp_path):
        # .iso 已从 POTENTIAL_DISGUISE_EXTS 移除但仍保留在 KNOWN_ARCHIVE_EXTS
        assert ".iso" not in POTENTIAL_DISGUISE_EXTS
        assert ".iso" in KNOWN_ARCHIVE_EXTS

        # 1) 独立数字伪装包 .666 / .888：无等宽 .001 首卷时绝不误判为次卷或缺失分卷
        solo_dir = tmp_path / "solo"
        solo_dir.mkdir()
        f666 = solo_dir / "福利.666"
        f888 = solo_dir / "资源.888"
        f666.write_bytes(_make_zip_bytes({"ok.txt": b"666"}))
        f888.write_bytes(_make_zip_bytes({"ok.txt": b"888"}))

        assert is_secondary_volume(f666) is False
        assert is_secondary_volume(f888) is False
        assert check_volume_completeness(f666) == (True, [])
        assert check_volume_completeness(f888) == (True, [])
        assert get_part_group(f666) == [f666.resolve()]

        # 2) 无目录上下文纯字符串向后兼容
        assert is_secondary_volume("backup.002") is True

        # 3) 真分卷 backup.001/.002 正常归组，且绝不误伤 4 位数字 backup.2024
        split_dir = tmp_path / "split"
        split_dir.mkdir()
        b001 = split_dir / "backup.001"
        b002 = split_dir / "backup.002"
        b2024 = split_dir / "backup.2024"
        for p in (b001, b002, b2024):
            p.write_bytes(b"data")

        assert is_secondary_volume(b001) is False
        assert is_secondary_volume(b002) is True
        assert is_secondary_volume(b2024) is False
        assert check_volume_completeness(b001) == (True, [])
        assert get_part_group(b001) == sorted([b001.resolve(), b002.resolve()])
        assert b2024.resolve() not in get_part_group(b001)


# =====================================================================
# 6. [M-01] / [M-02] / [M-05] / [M-07] & version / --version
# =====================================================================


class TestMediumHardeningAndVersion:
    def test_m01_winrar_supports_repair_for_blocks_media_polyglot_and_7z_keeps_damaged_rar_zip(self, tmp_path):
        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"wr")
        engine = WinRAREngine(wr_exe)

        # 链 ② 改名为 _renamed.zip 的真 MP4/JPEG/MKV 载体 -> 拦截
        fake_mp4_zip = tmp_path / "video_renamed.zip"
        fake_mp4_zip.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isom")
        assert engine.supports_repair_for(fake_mp4_zip) is False

        fake_mkv_zip = tmp_path / "clip_renamed.zip"
        fake_mkv_zip.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        assert engine.supports_repair_for(fake_mkv_zip) is False

        # 偏移 > 0 图种即使后缀 .zip -> 拦截
        poly_zip = tmp_path / "poly_renamed.zip"
        poly_zip.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32 + _make_zip_bytes({"x.txt": b"1"}))
        assert engine.supports_repair_for(poly_zip) is False

        # 7z 魔数 -> 拦截
        sz_file = tmp_path / "arch.7z"
        sz_file.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32)
        assert engine.supports_repair_for(sz_file) is False

        # 头部轻微损坏的 .rar / .zip（非媒体头、非其他魔数）-> 仍允许 repair 抢救
        damaged_rar = tmp_path / "damaged.rar"
        damaged_rar.write_bytes(b"\x00\x01\x02damaged_rar_body" * 4)
        damaged_zip = tmp_path / "damaged.zip"
        damaged_zip.write_bytes(b"\x00\x01\x02damaged_zip_body" * 4)
        assert engine.supports_repair_for(damaged_rar) is True
        assert engine.supports_repair_for(damaged_zip) is True

    def test_m05_abort_task_terminates_inflight_old_engine_after_reload_config(self, tmp_path, monkeypatch):
        _isolate_runtime(tmp_path, monkeypatch)
        tq = TaskQueue()

        old_engine = MagicMock(spec=BaseEngine)
        new_engine = MagicMock(spec=BaseEngine)
        tq._engine = new_engine
        tq._active_task_engines["t_inflight"] = old_engine

        assert tq.abort_task("t_inflight") is True
        old_engine.terminate_process.assert_called_once_with("t_inflight")
        new_engine.terminate_process.assert_called_once_with("t_inflight")

    def test_m07_config_pwd_corrupt_backup_stat_cache_dir_limit_and_settings_debounce(self, tmp_path, monkeypatch):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text("{invalid json", encoding="utf-8")
        monkeypatch.setattr(cfg_mod, "CONFIG_PATH", cfg_file)
        cfg = ConfigManager()
        cfg.load()
        assert list(tmp_path.glob("config.json.corrupt.*.bak")), "损坏的 config.json 应自动备份"

        # 废弃键 disguise_min_size_mb 自动剔除
        cfg_file.write_text(json.dumps({"min_file_size_mb": 20, "disguise_min_size_mb": 99}), encoding="utf-8")
        cfg.load()
        assert cfg.get("min_file_size_mb") == 20
        assert "disguise_min_size_mb" not in cfg.get_all()

        # PasswordManager 损坏备份 + mtime/size 未变跳过重解析
        pwd_file = tmp_path / "passwords.json"
        pwd_file.write_text("{broken", encoding="utf-8")
        pm = PasswordManager()
        monkeypatch.setattr(pm, "_file", pwd_file)
        monkeypatch.setattr(pm, "_file_stat", None)
        pm.reload()
        assert list(tmp_path.glob("passwords.json.corrupt.*.bak"))

        pwd_file.write_text(json.dumps([{"password": "abc", "tag": "t", "count": 1, "last_used": 1.0}]), encoding="utf-8")
        pm._file_stat = None
        pm.reload()
        assert len(pm.get_all()) == 1
        with patch("data.password_manager.json.load", side_effect=AssertionError("未变化文件不应重解析")):
            pm.reload()

        # BaseEngine._calc_dir_size_with_stats 文件数上限中断
        many_dir = tmp_path / "many"
        many_dir.mkdir()
        for i in range(10):
            (many_dir / f"f{i}.txt").write_bytes(b"abcd")
        _, cnt, exceeded = BaseEngine._calc_dir_size_with_stats(many_dir, max_files=5)
        assert exceeded is True
        assert cnt == 6

        # SettingsPage NumberBox 内存立即生效，磁盘 save 走 200ms 防抖并在 hideEvent/flush 落盘
        _isolate_runtime(tmp_path, monkeypatch, {"min_file_size_mb": 50})
        page = SettingsPage()
        save_calls = {"n": 0}
        orig_save = page._config.save

        def _counting_save():
            save_calls["n"] += 1
            return orig_save()

        monkeypatch.setattr(page._config, "save", _counting_save)
        try:
            page.spin_min_size.setValue(30)
            page.spin_min_size.setValue(15)
            # 内存立即生效，磁盘尚未立即写入 2 次
            assert page._config.get("min_file_size_mb") == 15
            assert save_calls["n"] == 0
            # hideEvent 立即刷盘
            page.hide()
            QApplication.processEvents()
            page._flush_pending_save()
            assert save_calls["n"] == 1
        finally:
            page.close()

    def test_version_single_source_and_cli_version_zero_log_side_effect(self, tmp_path):
        assert __version__ == "1.4.1"
        assert APP_NAME == "ShellBreaker"
        assert DISPLAY_NAME == "便捷解压"
        assert GITHUB_REPO == "woachy/ShellBreaker"

        # 验证子进程运行 main.py --version 输出版本号且不创建任何 logs/app.log
        probe_script = (
            "import sys, pathlib\n"
            f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
            "import main\n"
            f"main.LOG_DIR = pathlib.Path({str(tmp_path / 'isolated_logs')!r})\n"
            "main.LOG_FILE = main.LOG_DIR / 'app.log'\n"
            "rc = main.main(['main.py', '--version'])\n"
            "assert not {'PySide6.QtWidgets', 'core.pipeline', 'core.task_queue'} & sys.modules.keys()\n"
            "from core import ExtractionPipeline, TaskQueue\n"
            "assert ExtractionPipeline is sys.modules['core.pipeline'].ExtractionPipeline\n"
            "assert TaskQueue is sys.modules['core.task_queue'].TaskQueue\n"
            "sys.exit(rc)\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", probe_script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0
        assert res.stdout.strip() == __version__
        assert not (tmp_path / "isolated_logs").exists(), "--version 快路径不得创建日志目录或持有日志锁"


# =====================================================================
# 7. 实机真实引擎端到端冒烟验证（7z.exe + 本机已安装 WinRAR / Bandizip）
# =====================================================================


class TestRealEngineEndToEndSmoke:
    def test_real_7z_mixed_encrypted_pipeline_e2e(self, tmp_path, monkeypatch):
        assert BUNDLED_7Z.is_file(), f"缺少内置 7z.exe: {BUNDLED_7Z}"
        monkeypatch.setattr(pipeline_mod, "FAST_PRECHECK_MIN_SIZE_BYTES", 10)
        cfg, pm, _ = _isolate_runtime(
            tmp_path,
            monkeypatch,
            {"output_mode": "source_directory", "enable_ad_filter": False},
            passwords=[
                {"password": "wrong_1", "tag": "t", "count": 5, "last_used": 5.0},
                {"password": "wrong_2", "tag": "t", "count": 4, "last_used": 4.0},
                {"password": "RealPass2026", "tag": "t", "count": 3, "last_used": 3.0},
                {"password": "wrong_3", "tag": "t", "count": 2, "last_used": 2.0},
            ],
        )

        src_dir = tmp_path / "src_mixed"
        src_dir.mkdir()
        work_dir = tmp_path / "build_mixed"
        work_dir.mkdir()
        mixed_zip = _build_mixed_encrypted_zip_with_7z(
            src_dir / "mixed_pkg.zip", work_dir, password="RealPass2026"
        )

        engine = SevenZipEngine(BUNDLED_7Z)
        pipe = ExtractionPipeline(
            engine=engine,
            engine_name="7-Zip",
            sandbox=SandboxManager(),
            password_manager=pm,
            config=cfg,
        )
        assert pipe.process("e2e_mixed_7z", str(mixed_zip)) is True

        delivered = src_dir / "mixed_pkg"
        assert (delivered / "readme.txt").is_file()
        assert (delivered / "secret_payload.bin").is_file()
        assert (delivered / "secret_payload.bin").stat().st_size > 30000

    def test_real_7z_multilayer_macosx_nested_and_disguised_e2e(self, tmp_path, monkeypatch):
        assert BUNDLED_7Z.is_file()
        cfg, pm, _ = _isolate_runtime(
            tmp_path,
            monkeypatch,
            {"output_mode": "source_directory", "min_file_size_mb": 0, "enable_ad_filter": False},
        )

        # 构造两层均带 __MACOSX 的套娃 + 伪装 .jpg 包，验证不会误熔断、不会生成 __MACOSX_1 且交付无残留
        innermost_bytes = _make_zip_bytes(
            {
                "__MACOSX/._final_game.txt": b"appledouble",
                "final_game.txt": b"REAL_PAYLOAD_OK",
            }
        )
        layer2_bytes = _make_zip_bytes(
            {
                "__MACOSX/._cover.jpg": b"appledouble2",
                "cover.jpg": innermost_bytes,
            }
        )
        src_dir = tmp_path / "src_mac"
        src_dir.mkdir()
        outer_zip = src_dir / "mac_nested.zip"
        outer_zip.write_bytes(
            _make_zip_bytes(
                {
                    "__MACOSX/._layer2.zip": b"appledouble1",
                    "layer2.zip": layer2_bytes,
                }
            )
        )

        pipe = ExtractionPipeline(
            engine=SevenZipEngine(BUNDLED_7Z),
            engine_name="7-Zip",
            sandbox=SandboxManager(),
            password_manager=pm,
            config=cfg,
        )
        assert pipe.process("e2e_mac_7z", str(outer_zip)) is True

        delivered = src_dir / "mac_nested"
        assert (delivered / "final_game.txt").read_bytes() == b"REAL_PAYLOAD_OK"
        all_names = [p.name for p in delivered.rglob("*")]
        assert not any(name.startswith("__MACOSX") for name in all_names), f"交付目录残留 __MACOSX: {all_names}"

    def test_real_7z_standalone_666_numeric_disguise_e2e(self, tmp_path, monkeypatch):
        assert BUNDLED_7Z.is_file()
        cfg, pm, _ = _isolate_runtime(
            tmp_path,
            monkeypatch,
            {"output_mode": "source_directory", "enable_ad_filter": False},
        )

        src_dir = tmp_path / "src_666"
        src_dir.mkdir()
        disguised_666 = src_dir / "resource.666"
        disguised_666.write_bytes(_make_zip_bytes({"hello_666.txt": b"numeric_disguise_ok"}))

        pipe = ExtractionPipeline(
            engine=SevenZipEngine(BUNDLED_7Z),
            engine_name="7-Zip",
            sandbox=SandboxManager(),
            password_manager=pm,
            config=cfg,
        )
        assert pipe.process("e2e_666_7z", str(disguised_666)) is True
        delivered = src_dir / "resource"
        assert (delivered / "hello_666.txt").read_bytes() == b"numeric_disguise_ok"

    def test_real_installed_winrar_and_bandizip_mixed_encrypted_e2e(self, tmp_path, monkeypatch):
        """若本机安装了真实 WinRAR / Bandizip，同步验证混合加密 ZIP 端到端正确破密。"""
        monkeypatch.setattr(pipeline_mod, "FAST_PRECHECK_MIN_SIZE_BYTES", 10)
        _, wr_exe = discover_engine({"default_engine": "winrar"})
        _, bz_exe = discover_engine({"default_engine": "bandizip"})

        engines_to_test: list[tuple[str, BaseEngine]] = []
        if wr_exe and Path(wr_exe).name.lower() in {"winrar.exe", "unrar.exe"}:
            engines_to_test.append(("winrar", WinRAREngine(wr_exe)))
        if bz_exe and Path(bz_exe).name.lower() in {"bz.exe", "bc.exe"}:
            engines_to_test.append(("bandizip", BandizipEngine(bz_exe)))

        if not engines_to_test:
            pytest.skip("本机未安装 WinRAR/Bandizip，跳过可选第三方引擎冒烟")

        for tag, engine in engines_to_test:
            sub = tmp_path / f"e2e_{tag}"
            sub.mkdir()
            cfg, pm, _ = _isolate_runtime(
                sub,
                monkeypatch,
                {"output_mode": "source_directory", "enable_ad_filter": False},
                passwords=[
                    {"password": "bad_1", "tag": "t", "count": 5, "last_used": 5.0},
                    {"password": "bad_2", "tag": "t", "count": 4, "last_used": 4.0},
                    {"password": "RealPass2026", "tag": "t", "count": 3, "last_used": 3.0},
                    {"password": "bad_3", "tag": "t", "count": 2, "last_used": 2.0},
                ],
            )
            src_dir = sub / "src"
            work_dir = sub / "work"
            src_dir.mkdir()
            work_dir.mkdir()
            mixed_zip = _build_mixed_encrypted_zip_with_7z(
                src_dir / f"mixed_{tag}.zip", work_dir, password="RealPass2026"
            )

            pipe = ExtractionPipeline(
                engine=engine,
                engine_name=tag,
                sandbox=SandboxManager(),
                password_manager=pm,
                config=cfg,
            )
            assert pipe.process(f"e2e_{tag}", str(mixed_zip)) is True
            delivered = src_dir / f"mixed_{tag}"
            assert (delivered / "readme.txt").is_file()
            assert (delivered / "secret_payload.bin").is_file()
            assert (delivered / "secret_payload.bin").stat().st_size > 30000
