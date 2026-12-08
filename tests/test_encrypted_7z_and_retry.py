"""
回归测试：
1. 轻量 7z 加密状态探测 (_get_7z_encryption_state / _is_encrypted_7z / _test_7z_header_password)
   覆盖单卷与分卷 .7z.001 的五种形态（未加密、内容加密 -mhe=off、头加密 -mhe=on、真损坏未加密、缺卷截断）及缓存与纯 Python 兜底。
2. WinRAREngine 加密 7z 精准分流（exit=3 内容加密、exit=0 空产出头加密、真损坏不盲跑密码库、test_password 跳过 lt 10s 超时陷阱）。
3. BandizipEngine 兼容老版 bc.exe 无密码关键词报错（`err at SetOperationResult() - 2 `）对加密 7z 与真损坏 7z 的精确分类及 test_password 适配。
4. MainWindow 重试链路继承单任务 engine_override 与 output_dir_override（含「待开始」set_task_overrides 启动失败后重试）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from PySide6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.engine as engine_mod
from core.engine import (
    BandizipEngine,
    EngineType,
    WinRAREngine,
    _7Z_ENC_STATE_CACHE,
    _7Z_ENC_STATE_LOCK,
    _7Z_SMALLEST_MEMBER_CACHE,
    _find_bundled_sevenzip,
    _get_7z_encryption_state,
    _is_encrypted_7z,
    _test_7z_header_password,
)
from core.exceptions import (
    ExtractionFailedError,
    PasswordRequiredError,
    WrongPasswordError,
)
from data.config_manager import ConfigManager
from ui.main_window import MainWindow
from ui.pages.tasks_page import TasksPage


def _get_real_7z_exe() -> str:
    exe = _find_bundled_sevenzip()
    if not exe or not os.path.isfile(exe):
        pytest.skip("内置 assets/bin/7z.exe 不可用")
    return exe


def _clear_7z_probe_cache() -> None:
    with _7Z_ENC_STATE_LOCK:
        _7Z_ENC_STATE_CACHE.clear()
        _7Z_SMALLEST_MEMBER_CACHE.clear()


def _create_split_7z(
    sevenzip_exe: str,
    work_dir: Path,
    base_name: str,
    *,
    password: str | None = None,
    encrypt_headers: bool = False,
    split_volume: str = "4k",
    payload_bytes: bytes | None = None,
) -> Path:
    """使用真实 7z.exe 生成多卷 .7z.001/.002（或单卷 .7z）。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    src = work_dir / "payload.bin"
    # 使用不可高度压缩的伪随机/混合字节，确保分卷拆出 .001 与 .002
    if payload_bytes is None:
        payload_bytes = bytes((i * 73 + (i // 13) * 19) % 251 for i in range(10 * 1024))
    src.write_bytes(payload_bytes)

    archive_base = work_dir / f"{base_name}.7z"
    cmd = [sevenzip_exe, "a", "-t7z", "-mx=0"]
    if split_volume:
        cmd.append(f"-v{split_volume}")
    if password is not None:
        cmd.append(f"-p{password}")
        cmd.append("-mhe=on" if encrypt_headers else "-mhe=off")
    cmd.extend([str(archive_base), str(src)])

    subprocess.run(
        cmd,
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    src.unlink(missing_ok=True)
    if split_volume:
        vol1 = work_dir / f"{base_name}.7z.001"
        vol2 = work_dir / f"{base_name}.7z.002"
        assert vol1.is_file() and vol2.is_file(), f"未成功生成分卷: {list(work_dir.iterdir())}"
        return vol1
    assert archive_base.is_file()
    return archive_base


def _pump_events(ms: int = 20) -> None:
    app = QApplication.instance()
    if app is None:
        return
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()


# ==================== 1. 轻量 7z 加密状态探测与缓存 ====================


class TestSevenZipEncryptionStateProbe:
    def test_five_split_7z_states_and_cache_and_o1_gate(self, tmp_path: Path):
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        # 1) 未加密 .7z.001/.002
        plain_v1 = _create_split_7z(sevenzip_exe, tmp_path / "plain", "plain")
        assert _get_7z_encryption_state(plain_v1) == "none"
        assert _is_encrypted_7z(plain_v1) is False

        # 2) 内容加密 (-mhe=off) .7z.001/.002
        content_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "content_enc",
            "content_enc",
            password="Secret123",
            encrypt_headers=False,
        )
        assert _get_7z_encryption_state(content_v1) == "content"
        assert _is_encrypted_7z(content_v1) is True

        # 3) 头加密 (-mhe=on) .7z.001/.002
        header_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "header_enc",
            "header_enc",
            password="Secret123",
            encrypt_headers=True,
        )
        assert _get_7z_encryption_state(header_v1) == "header"
        assert _is_encrypted_7z(header_v1) is True

        # 4) 真损坏（篡改主体字节）未加密 .7z.001/.002 -> 仍为 "none"
        corrupt_v1 = _create_split_7z(sevenzip_exe, tmp_path / "corrupt", "corrupt")
        raw = bytearray(corrupt_v1.read_bytes())
        for i in range(64, min(len(raw), 512)):
            raw[i] ^= 0xFF
        corrupt_v1.write_bytes(bytes(raw))
        assert _get_7z_encryption_state(corrupt_v1) == "none"
        assert _is_encrypted_7z(corrupt_v1) is False

        # 5) 缺卷截断 .7z.001（删除 .002 及后续分卷）-> 仍为 "none"
        missing_dir = tmp_path / "missing_vol"
        missing_v1 = _create_split_7z(sevenzip_exe, missing_dir, "missing_vol")
        for extra in missing_dir.glob("missing_vol.7z.00*"):
            if extra.name != missing_v1.name:
                extra.unlink()
        assert _get_7z_encryption_state(missing_v1) == "none"
        assert _is_encrypted_7z(missing_v1) is False

        # 6) 缓存生效：对同一归档重复探测只调用一次 subprocess.run
        _clear_7z_probe_cache()
        real_run = subprocess.run
        call_count = 0

        def _counting_run(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return real_run(*args, **kwargs)

        with patch.object(engine_mod.subprocess, "run", side_effect=_counting_run):
            assert _get_7z_encryption_state(header_v1) == "header"
            assert _get_7z_encryption_state(header_v1) == "header"
            assert _is_encrypted_7z(header_v1) is True
        assert call_count == 1

        # 7) O(1) 快速门控：非 7z 文件绝不触发子进程调用
        non_7z = tmp_path / "plain.zip"
        with zipfile.ZipFile(non_7z, "w") as zf:
            zf.writestr("a.txt", "hello")
        with patch.object(
            engine_mod.subprocess,
            "run",
            side_effect=AssertionError("非 7z 文件不应触发 7z 子进程探测"),
        ):
            assert _get_7z_encryption_state(non_7z) == "none"
            assert _is_encrypted_7z(non_7z) is False

    def test_pure_python_fallback_when_no_7z_exe(self, tmp_path: Path, monkeypatch):
        sevenzip_exe = _get_real_7z_exe()
        single_header = _create_split_7z(
            sevenzip_exe,
            tmp_path / "py_fb_hdr",
            "single_hdr",
            password="MyPwd",
            encrypt_headers=True,
            split_volume="",
        )
        single_plain = _create_split_7z(
            sevenzip_exe,
            tmp_path / "py_fb_plain",
            "single_plain",
            split_volume="",
        )
        _clear_7z_probe_cache()
        monkeypatch.setattr(engine_mod, "_find_sevenzip_cli", lambda: None)

        assert _get_7z_encryption_state(single_header) == "header"
        assert _get_7z_encryption_state(single_plain) == "none"
        assert _test_7z_header_password(single_header, "MyPwd") is None

    def test_missing_tail_volume_and_timeout_never_write_dirty_cache(
        self, tmp_path: Path
    ):
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        # 1) 分卷先缺 .002 再补回 .002（首卷 .001 的 path/size/mtime_ns 完全不变），绝不命中脏缓存
        for label, encrypt_headers, expected_state in (
            ("restore_hdr", True, "header"),
            ("restore_cnt", False, "content"),
        ):
            arc_dir = tmp_path / label
            vol1 = _create_split_7z(
                sevenzip_exe,
                arc_dir,
                label,
                password="RestorePwd",
                encrypt_headers=encrypt_headers,
            )
            tail_vols = sorted(
                p for p in arc_dir.glob(f"{label}.7z.00*") if p.name != vol1.name
            )
            assert tail_vols
            backup_bytes = {p: p.read_bytes() for p in tail_vols}
            for p in tail_vols:
                p.unlink()

            # 缺尾卷时返回 "none"，且不能写入缓存
            assert _get_7z_encryption_state(vol1) == "none"
            assert _is_encrypted_7z(vol1) is False

            # 补回尾卷后立即探测，应准确命中真实加密态
            for p, data in backup_bytes.items():
                p.write_bytes(data)
            assert _get_7z_encryption_state(vol1) == expected_state
            assert _is_encrypted_7z(vol1) is True

        # 2) 子进程超时回退也不得写入脏 "none" 缓存
        timeout_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "timeout_case",
            "timeout_case",
            password="TimeoutPwd",
            encrypt_headers=True,
        )
        _clear_7z_probe_cache()
        with patch.object(
            engine_mod.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["7z"], timeout=15),
        ):
            assert _get_7z_encryption_state(timeout_v1) == "none"
        # 恢复正常后不被脏缓存污染，正确识别为 "header"
        assert _get_7z_encryption_state(timeout_v1) == "header"


# ==================== 2. WinRAREngine 加密 7z 适配 ====================


class TestWinRAREncryptedSevenZip:
    def test_exit3_content_encrypted_vs_corrupt_unencrypted_7z(self, tmp_path: Path):
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"MZ")
        engine = WinRAREngine(wr_exe)

        content_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "wr_content",
            "wr_content",
            password="RightPwd",
            encrypt_headers=False,
        )
        corrupt_v1 = _create_split_7z(sevenzip_exe, tmp_path / "wr_corrupt", "wr_corrupt")
        raw = bytearray(corrupt_v1.read_bytes())
        for i in range(64, min(len(raw), 512)):
            raw[i] ^= 0xAA
        corrupt_v1.write_bytes(bytes(raw))

        rc3 = subprocess.CompletedProcess(["WinRAR.exe", "x"], 3, "", "CRC error")
        with patch.object(engine, "_run_command", return_value=rc3):
            # 内容加密 7z.001：无密 -> PasswordRequiredError，错密 -> WrongPasswordError
            with pytest.raises(PasswordRequiredError):
                engine.extract(content_v1, tmp_path / "out_c1", password=None)
            with pytest.raises(WrongPasswordError) as wp_exc:
                engine.extract(content_v1, tmp_path / "out_c2", password="BadPwd")
            assert wp_exc.value.password_used == "BadPwd"

            # 真损坏未加密 7z.001：仍抛 ExtractionFailedError，绝不误走密码库
            with pytest.raises(ExtractionFailedError) as err_no_pw:
                engine.extract(corrupt_v1, tmp_path / "out_b1", password=None)
            assert err_no_pw.value.returncode == 3
            with pytest.raises(ExtractionFailedError) as err_with_pw:
                engine.extract(corrupt_v1, tmp_path / "out_b2", password="BadPwd")
            assert err_with_pw.value.returncode == 3

    def test_exit0_empty_output_header_encrypted_7z(self, tmp_path: Path):
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"MZ")
        engine = WinRAREngine(wr_exe)

        header_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "wr_hdr",
            "wr_hdr",
            password="HeaderPwd",
            encrypt_headers=True,
        )

        # 模拟 WinRAR.exe 面对 -mhe=on 静默返回 exit=0 且空目录产出
        rc0_empty = subprocess.CompletedProcess(["WinRAR.exe", "x"], 0, "", "")
        with patch.object(engine, "_run_command", return_value=rc0_empty):
            with pytest.raises(PasswordRequiredError):
                engine.extract(header_v1, tmp_path / "out_h1", password=None)
            with pytest.raises(WrongPasswordError) as wp_exc:
                engine.extract(header_v1, tmp_path / "out_h2", password="WrongHeaderPwd")
            assert wp_exc.value.password_used == "WrongHeaderPwd"

        # 当正确密码真实产出了文件时，正常返回成功
        def _write_ok(cmd, timeout=300, **kwargs):
            dest_arg = Path(cmd[-1])
            dest_arg.mkdir(parents=True, exist_ok=True)
            (dest_arg / "payload.bin").write_bytes(b"ok")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        out_ok = tmp_path / "out_h_ok"
        with patch.object(engine, "_run_command", side_effect=_write_ok):
            res_dest = engine.extract(header_v1, out_ok, password="HeaderPwd")
        assert (res_dest / "payload.bin").is_file()

    def test_winrar_test_password_header_and_content_7z(self, tmp_path: Path, monkeypatch):
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"MZ")
        engine = WinRAREngine(wr_exe)

        header_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "wr_tp_hdr",
            "wr_tp_hdr",
            password="HdrSecret",
            encrypt_headers=True,
        )
        content_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "wr_tp_cnt",
            "wr_tp_cnt",
            password="CntSecret",
            encrypt_headers=False,
        )

        # 1) 头加密 7z：直接由 _test_7z_header_password 验证，绝不调 WinRAR lt/lb
        with patch.object(
            engine,
            "_run_command",
            side_effect=AssertionError("头加密 7z 不应执行 WinRAR lt/lb"),
        ):
            assert engine.test_password(header_v1, "WrongPwd") is False
            assert engine.test_password(header_v1, None) is False
            assert engine.test_password(header_v1, "HdrSecret") is True

        # 当缺少 7z.exe 时绝不误返回 True
        with patch.object(engine_mod, "_test_7z_header_password", return_value=None):
            assert engine.test_password(header_v1, "HdrSecret") is False

        # 2) 内容加密 7z (-mhe=off -mx=0 Store 模式)：优先走内置 7z 精准验密，错密绝不假阳性返回 True
        with patch.object(
            engine,
            "_run_command",
            side_effect=AssertionError("存在可用 7z.exe 时内容加密 7z 应直接走 7z t 精准验密"),
        ):
            assert engine.test_password(content_v1, "WrongPwd") is False
            assert engine.test_password(content_v1, None) is False
            assert engine.test_password(content_v1, "CntSecret") is True

        # 3) 无 7z.exe 时回退 WinRAR t（仍跳过 lt 10s 超时陷阱，且 rc=1 对加密 7z 不误放行 True）
        seen_cmds: list[list[str]] = []

        def _fake_wr_t(cmd, timeout=60, task_id=None, **kwargs):
            seen_cmds.append(list(cmd))
            assert cmd[1] == "t", f"内容加密 7z 应跳过 lt 直接走 t，实际收到: {cmd}"
            if "-pCntSecret" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "-pWarnPwd" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "Warning")
            return subprocess.CompletedProcess(cmd, 3, "", "")

        with patch.object(engine_mod, "_test_7z_content_password", return_value=None), patch.object(
            engine, "_run_command", side_effect=_fake_wr_t
        ):
            assert engine.test_password(content_v1, "WrongPwd") is False
            assert engine.test_password(content_v1, "WarnPwd") is False
            assert engine.test_password(content_v1, "CntSecret") is True
        assert len(seen_cmds) == 3
        assert all(c[1] == "t" for c in seen_cmds)

    def test_extract_empty_subdir_only_output_rc0_and_rc1_raises_password_error(
        self, tmp_path: Path
    ):
        """P0 回归：-mhe=off -mx=0 含子目录的加密 7z，WinRAR 仅建空子目录返回 rc=0/1 时准确抛密码异常。"""
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"MZ")
        engine = WinRAREngine(wr_exe)

        # 构造含子目录 sub/payload.bin 的 -mhe=off -mx=0 分卷 7z
        src_root = tmp_path / "subdir_src"
        sub_dir = src_root / "sub"
        sub_dir.mkdir(parents=True)
        (sub_dir / "payload.bin").write_bytes(
            bytes((i * 73 + (i // 13) * 19) % 251 for i in range(10 * 1024))
        )
        arc_dir = tmp_path / "subdir_arc"
        arc_dir.mkdir()
        subprocess.run(
            [
                sevenzip_exe,
                "a",
                "-t7z",
                "-mx=0",
                "-v4k",
                "-pSubPwd",
                "-mhe=off",
                str(arc_dir / "sub_store.7z"),
                str(sub_dir),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        store_v1 = arc_dir / "sub_store.7z.001"
        assert _get_7z_encryption_state(store_v1) == "content"

        # 模拟 WinRAR 建出空子目录 sub/ 并分别返回 rc=0 与 rc=1
        for rc in (0, 1):
            def _make_empty_subdir(cmd, timeout=300, _rc=rc, **kwargs):
                dest_arg = Path(cmd[-1])
                (dest_arg / "sub").mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(cmd, _rc, "", "")

            with patch.object(engine, "_run_command", side_effect=_make_empty_subdir):
                with pytest.raises(PasswordRequiredError):
                    engine.extract(store_v1, tmp_path / f"out_sub_nopw_{rc}", password=None)
                with pytest.raises(WrongPasswordError) as wp_exc:
                    engine.extract(store_v1, tmp_path / f"out_sub_badpw_{rc}", password="BadSub")
                assert wp_exc.value.password_used == "BadSub"

        # 同步验证 test_password 面对含子目录的真实 -mx=0 -mhe=off 分卷绝不返回假阳性
        assert engine.test_password(store_v1, "WrongSub") is False
        assert engine.test_password(store_v1, None) is False
        assert engine.test_password(store_v1, "SubPwd") is True

    def test_extract_polyglot_offset_gt0_empty_output_raises_extraction_failed(
        self, tmp_path: Path
    ):
        """P1-1 回归：偏移 > 0 的 JPEG+7z (-mhe=on) 图种在 WinRAR 返回 rc=0 空产出时抛 ExtractionFailedError 放行链 ④。"""
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"MZ")
        engine = WinRAREngine(wr_exe)

        single_hdr = _create_split_7z(
            sevenzip_exe,
            tmp_path / "poly_src",
            "inner_hdr",
            password="Poly7zPwd",
            encrypt_headers=True,
            split_volume="",
        )
        jpeg_prefix = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\xab" * 1024 + b"\xff\xd9"
        poly_jpg = tmp_path / "polyglot_7z.jpg"
        poly_jpg.write_bytes(jpeg_prefix + single_hdr.read_bytes())

        assert _is_encrypted_7z(poly_jpg) is False
        assert engine._is_embedded_polyglot(poly_jpg) is True

        rc0_empty = subprocess.CompletedProcess(["WinRAR.exe", "x"], 0, "", "")
        with patch.object(engine, "_run_command", return_value=rc0_empty):
            with pytest.raises(ExtractionFailedError) as exc_info:
                engine.extract(poly_jpg, tmp_path / "out_poly_empty", password=None)
            assert "切片" in exc_info.value.stderr or "图种" in exc_info.value.stderr


# ==================== 3. BandizipEngine 加密 7z 适配 ====================


class TestBandizipEncryptedSevenZip:
    def test_bc6_no_keyword_output_encrypted_vs_corrupt_7z(self, tmp_path: Path):
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        bc_exe = tmp_path / "bc.exe"
        bc_exe.write_bytes(b"MZ")
        engine = BandizipEngine(bc_exe)
        assert engine.supports_repair_for(tmp_path / "any.7z") is False

        content_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "bz_content",
            "bz_content",
            password="BzPwd",
            encrypt_headers=False,
        )
        corrupt_v1 = _create_split_7z(sevenzip_exe, tmp_path / "bz_corrupt", "bz_corrupt")
        raw = bytearray(corrupt_v1.read_bytes())
        for i in range(64, min(len(raw), 512)):
            raw[i] ^= 0x55
        corrupt_v1.write_bytes(bytes(raw))

        # 模拟老版 Bandizip 6.x bc.exe 无密码关键词输出
        bc6_err = subprocess.CompletedProcess(
            [str(bc_exe), "x"], 1, "err at SetOperationResult() - 2 ", ""
        )
        with patch.object(engine, "_run_command", return_value=bc6_err):
            with pytest.raises(PasswordRequiredError):
                engine.extract(content_v1, tmp_path / "out_bz1", password=None)
            with pytest.raises(WrongPasswordError) as wp_exc:
                engine.extract(content_v1, tmp_path / "out_bz2", password="WrongBz")
            assert wp_exc.value.password_used == "WrongBz"

            # 真损坏未加密 7z：原样抛出 ExtractionFailedError
            with pytest.raises(ExtractionFailedError):
                engine.extract(corrupt_v1, tmp_path / "out_bz3", password=None)
            with pytest.raises(ExtractionFailedError):
                engine.extract(corrupt_v1, tmp_path / "out_bz4", password="WrongBz")

    def test_bandizip_test_password_header_and_content_7z_without_keywords(self, tmp_path: Path):
        sevenzip_exe = _get_real_7z_exe()
        _clear_7z_probe_cache()

        bc_exe = tmp_path / "bc.exe"
        bc_exe.write_bytes(b"MZ")
        engine = BandizipEngine(bc_exe)

        header_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "bz_hdr",
            "bz_hdr",
            password="BzHdrPwd",
            encrypt_headers=True,
        )
        content_v1 = _create_split_7z(
            sevenzip_exe,
            tmp_path / "bz_cnt",
            "bz_cnt",
            password="BzCntPwd",
            encrypt_headers=False,
        )

        # 1) 头加密 7z：bc.exe 非 0 且无关键词 -> 正确识别 header_encrypted 并在 test_password 正确返回
        hdr_cmds: list[list[str]] = []

        def _fake_bc_hdr(cmd, timeout=60, task_id=None, **kwargs):
            hdr_cmds.append(list(cmd))
            if cmd[1] == "l" and "-p:BzHdrPwd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "payload.bin\n", "")
            return subprocess.CompletedProcess(cmd, 1, "err at SetOperationResult() - 2 ", "")

        with patch.object(engine, "_run_command", side_effect=_fake_bc_hdr):
            assert engine.test_password(header_v1, "WrongPwd") is False
            assert engine.test_password(header_v1, "BzHdrPwd") is True
        assert hdr_cmds[0][1:3] == ["l", "-p:"]
        assert hdr_cmds[1][1:3] == ["l", "-p:WrongPwd"]
        assert hdr_cmds[2][1:3] == ["l", "-p:BzHdrPwd"]

        # 2) 内容加密 7z：即使 l 探测意外非 0，也不误标 header_encrypted，仍走 t 验密
        cnt_cmds: list[list[str]] = []

        def _fake_bc_cnt(cmd, timeout=60, task_id=None, **kwargs):
            cnt_cmds.append(list(cmd))
            if cmd[1] == "l":
                return subprocess.CompletedProcess(cmd, 1, "err at SetOperationResult() - 2 ", "")
            if cmd[1] == "t" and "-p:BzCntPwd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "OK", "")
            return subprocess.CompletedProcess(cmd, 1, "err at SetOperationResult() - 2 ", "")

        with patch.object(engine, "_run_command", side_effect=_fake_bc_cnt):
            assert engine.test_password(content_v1, "WrongPwd") is False
            assert engine.test_password(content_v1, "BzCntPwd") is True
        assert any(c[1] == "t" and "-p:WrongPwd" in c for c in cnt_cmds)
        assert any(c[1] == "t" and "-p:BzCntPwd" in c for c in cnt_cmds)


# ==================== 4. MainWindow 重试覆写继承 ====================


class TestMainWindowRetryOverrideInheritance:
    def _make_sample_zip(self, path: Path) -> Path:
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("hello.txt", "world")
        return path

    def test_switch_engine_then_fail_retry_preserves_engine_override(self, tmp_path: Path):
        src = self._make_sample_zip(tmp_path / "pack1.zip")
        win = MainWindow()
        try:
            win._on_task_registered("t_init", str(src))
            win._on_task_status_changed("t_init", src.name, "失败", "WinRAR", "模拟首次失败")
            row = win._task_rows["t_init"]

            # 1) 切换引擎为 Bandizip 重试
            with patch.object(win._task_queue, "submit_existing") as mock_sub:
                ok = win._retry_task(row, "t_init", engine_override=EngineType.BANDIZIP)
                assert ok is True
                mock_sub.assert_called_once()
                assert mock_sub.call_args.kwargs["engine_override"] == EngineType.BANDIZIP
                assert mock_sub.call_args.kwargs["output_dir_override"] is None

            tid_after_switch = win._table.item(row, TasksPage.COL_FILENAME).data(256)
            assert tid_after_switch in win._task_data
            assert win._task_data[tid_after_switch]["engine_override"] == EngineType.BANDIZIP

            # 模拟该次 Bandizip 解压再次失败
            win._on_task_status_changed(
                tid_after_switch, src.name, "失败", "Bandizip (bz.exe)", "二次失败"
            )

            # 2) 点击顶部「重试失败」-> 必须仍携带 engine_override=BANDIZIP
            with patch.object(win._task_queue, "submit_existing") as mock_retry_all:
                win._on_retry_failed_clicked()
                mock_retry_all.assert_called_once()
                assert mock_retry_all.call_args.kwargs["engine_override"] == EngineType.BANDIZIP
                assert mock_retry_all.call_args.kwargs["output_dir_override"] is None

            tid_after_btn = win._table.item(row, TasksPage.COL_FILENAME).data(256)
            win._on_task_status_changed(
                tid_after_btn, src.name, "失败", "Bandizip (bz.exe)", "三次失败"
            )

            # 3) 右键「重新解压」(_retry_task 无覆写参数) -> 仍保留 engine_override=BANDIZIP
            with patch.object(win._task_queue, "submit_existing") as mock_retry_one:
                assert win._retry_task(row, tid_after_btn) is True
                mock_retry_one.assert_called_once()
                assert mock_retry_one.call_args.kwargs["engine_override"] == EngineType.BANDIZIP
                assert mock_retry_one.call_args.kwargs["output_dir_override"] is None
        finally:
            win.close()
            win.deleteLater()
            _pump_events(20)

    def test_output_override_and_switch_engine_both_preserved(self, tmp_path: Path):
        src = self._make_sample_zip(tmp_path / "pack2.zip")
        out_dir = tmp_path / "custom_out"
        out_dir.mkdir()

        win = MainWindow()
        try:
            win._on_task_registered("t_out", str(src))
            win._on_task_status_changed("t_out", src.name, "失败", "WinRAR", "模拟失败")
            row = win._task_rows["t_out"]

            # 先单独修改输出目录
            with patch.object(win._task_queue, "submit_existing") as mock_sub1:
                assert win._retry_task(row, "t_out", output_dir_override=str(out_dir)) is True
                mock_sub1.assert_called_once()
                assert mock_sub1.call_args.kwargs["engine_override"] is None
                assert mock_sub1.call_args.kwargs["output_dir_override"] == str(out_dir)

            tid1 = win._table.item(row, TasksPage.COL_FILENAME).data(256)
            win._on_task_status_changed(tid1, src.name, "失败", "WinRAR", "失败")

            # 再切换引擎为 7-Zip -> 两个覆写同时保留
            with patch.object(win._task_queue, "submit_existing") as mock_sub2:
                assert win._retry_task(row, tid1, engine_override=EngineType.SEVENZIP) is True
                mock_sub2.assert_called_once()
                assert mock_sub2.call_args.kwargs["engine_override"] == EngineType.SEVENZIP
                assert mock_sub2.call_args.kwargs["output_dir_override"] == str(out_dir)

            tid2 = win._table.item(row, TasksPage.COL_FILENAME).data(256)
            win._on_task_status_changed(tid2, src.name, "失败", "7-Zip", "再次失败")

            # 普通重试仍同时保留两者
            with patch.object(win._task_queue, "submit_existing") as mock_sub3:
                assert win._retry_task(row, tid2) is True
                mock_sub3.assert_called_once()
                assert mock_sub3.call_args.kwargs["engine_override"] == EngineType.SEVENZIP
                assert mock_sub3.call_args.kwargs["output_dir_override"] == str(out_dir)
        finally:
            win.close()
            win.deleteLater()
            _pump_events(20)

    def test_plain_row_retry_keeps_default_submit_existing_signature(self, tmp_path: Path):
        src = self._make_sample_zip(tmp_path / "plain_retry.zip")
        win = MainWindow()
        try:
            win._on_task_registered("t_plain", str(src))
            win._on_task_status_changed("t_plain", src.name, "失败", "WinRAR", "失败")
            row = win._task_rows["t_plain"]

            with patch.object(win._task_queue, "submit_existing") as mock_sub:
                assert win._retry_task(row, "t_plain") is True
                mock_sub.assert_called_once()
                assert mock_sub.call_args.kwargs == {}
                assert mock_sub.call_args.args[1] == str(src)
        finally:
            win.close()
            win.deleteLater()
            _pump_events(20)

    def test_pending_set_task_overrides_preserved_after_start_and_failure_retry(
        self, tmp_path: Path
    ):
        cfg = ConfigManager()
        cfg.set("auto_confirm_extract", False)
        cfg.save()

        src = self._make_sample_zip(tmp_path / "pending_ov.zip")
        out_dir = tmp_path / "pending_out"
        out_dir.mkdir()

        win = MainWindow()
        try:
            assert win._enqueue_single_path(str(src), silent=True) is True
            _pump_events(20)
            assert win._table.rowCount() == 1
            tid = win._table.item(0, TasksPage.COL_FILENAME).data(256)
            assert win._get_cell_text(0, TasksPage.COL_STATUS) == "待开始"

            # 待开始态通过 TaskQueue.set_task_overrides 设置引擎与输出目录覆写
            win._task_queue.set_task_overrides(
                tid,
                engine_override=EngineType.BANDIZIP,
                output_dir_override=str(out_dir),
            )
            _pump_events(20)
            assert win._task_data[tid]["engine_override"] == EngineType.BANDIZIP
            assert win._task_data[tid]["output_dir_override"] == str(out_dir)

            # 模拟确认启动进入运行、TaskQueue finally 清理覆写并回传终态「失败」
            win._task_queue.remove_pending_task(tid)
            win._on_task_status_changed(tid, src.name, "排队中", "Bandizip (bz.exe)", "")
            win._on_task_status_changed(tid, src.name, "失败", "Bandizip (bz.exe)", "运行失败")

            # TaskQueue 内部覆写已清空，但 MainWindow._task_data 完整保留，重试不丢覆写
            assert win._task_queue.get_task_overrides(tid) == (None, None)
            with patch.object(win._task_queue, "submit_existing") as mock_retry:
                win._on_retry_failed_clicked()
                mock_retry.assert_called_once()
                assert mock_retry.call_args.kwargs["engine_override"] == EngineType.BANDIZIP
                assert mock_retry.call_args.kwargs["output_dir_override"] == str(out_dir)
        finally:
            win.close()
            win.deleteLater()
            _pump_events(20)
