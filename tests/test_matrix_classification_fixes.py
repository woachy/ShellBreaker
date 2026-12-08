"""
全矩阵审计方案 A 回归测试（覆盖全部 P0 / P1 / P2 修复项）：
- P0-1: 消除路径/文件名中的「无密码/密码/encrypted」回显污染（BaseEngine / SevenZipEngine / BandizipEngine）
- P0-2: SevenZipEngine 识别 RAR5 偏移图种 -trar5 并在加密报错时触发 -t 重试
- P0-3: _is_encrypted_zip 支持 7z 风格数字分卷 .zip.001 / 纯 .001 ZIP 及防脏缓存与纯 Python 回退
- P0-4: WinRAREngine.extract 堵死混合 Store (-mx=0) 加密 7z 静默丢文件（同时放行纯 .001 合卷）
- P0-5 & P1-2: find_and_convert_disguised_archive 支持纯 .001 合卷无后缀魔数包 + 魔数确认偏移 0 包免体积门槛
- P0-6 & P1-4 & P2-2: _is_header_encrypted_rar 支持偏移图种 + BandizipEngine._classify_bandizip_result 补齐 0xa0000003 / rc=14,15 / 加密 ZIP/RAR
- P0-7: WinRAREngine._is_rar_archive 排除 .rar.001 等数字字节切分卷
- P1-1: WinRAREngine._probe_archive_for_test 跳过 GUI WinRAR.exe lt 消除 10s 挂死
- P1-3: fast_precheck 在 had_password_issue=True 下遇 ExtractionFailedError 优雅降级常规密码库循环
- P1-5: BaseEngine._run_command 刷屏提前终止 + BandizipEngine 传参
- P2-1: check_volume_completeness 校验 .zip/.rar 主卷缺失与 >= 100 卷 (.z100 / .r100)
- P2-3: SevenZipEngine._probe_archive_for_test 与 extract 补齐 "--" 开关终止符
"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import time
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.engine as engine_mod
import core.pipeline as pipeline_mod
from core.engine import (
    BandizipEngine,
    BaseEngine,
    SevenZipEngine,
    WinRAREngine,
    _7Z_ENC_STATE_CACHE,
    _7Z_ENC_STATE_LOCK,
    _7Z_SMALLEST_MEMBER_CACHE,
    _RAR_HDR_ENC_CACHE,
    _RAR_HDR_ENC_LOCK,
    _SPLIT_ZIP_ENC_CACHE,
    _SPLIT_ZIP_ENC_LOCK,
    _find_bundled_sevenzip,
    _is_encrypted_zip,
    _is_header_encrypted_rar,
)
from core.exceptions import (
    ExtractionFailedError,
    PasswordRequiredError,
    WrongPasswordError,
)
from core.pipeline import ExtractionPipeline
from core.sandbox import SandboxManager, check_volume_completeness
from data.config_manager import ConfigManager
from data.password_manager import PasswordManager


def _get_real_7z_exe() -> str:
    exe = _find_bundled_sevenzip()
    if not exe or not os.path.isfile(exe):
        pytest.skip("内置 assets/bin/7z.exe 不可用")
    return exe


def _clear_all_probe_caches() -> None:
    with _7Z_ENC_STATE_LOCK:
        _7Z_ENC_STATE_CACHE.clear()
        _7Z_SMALLEST_MEMBER_CACHE.clear()
    with _SPLIT_ZIP_ENC_LOCK:
        _SPLIT_ZIP_ENC_CACHE.clear()
    with _RAR_HDR_ENC_LOCK:
        _RAR_HDR_ENC_CACHE.clear()


def _make_rar5_header_bytes(*, encrypted_header: bool) -> bytes:
    """构造可通过 _verify_rar_header CRC32 校验的合法 RAR5 头部字节。"""
    head_type = 4 if encrypted_header else 1
    body = bytes([head_type, 0x00, 0x00])
    size_vint = bytes([len(body)])
    crc = zlib.crc32(size_vint + body) & 0xFFFFFFFF
    return b"Rar!\x1a\x07\x01\x00" + struct.pack("<I", crc) + size_vint + body + b"\x00" * 32


def _make_rar4_header_bytes(*, encrypted_header: bool) -> bytes:
    """构造可通过 _verify_rar_header CRC16 校验的合法 RAR4 MAIN_HEAD 字节。"""
    flags = 0x0080 if encrypted_header else 0x0000
    head_size = 13
    body = struct.pack("<BHH", 0x73, flags, head_size) + b"\x00" * (head_size - 7)
    crc = zlib.crc32(body) & 0xFFFF
    return b"Rar!\x1a\x07\x00" + struct.pack("<H", crc) + body + b"\x00" * 16


def _make_jpeg_prefix(pad: int = 256) -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\xaa" * pad + b"\xff\xd9"


# ==================== P0-1: 消除路径/文件名关键词污染 ====================


class TestP01PathEchoSanitization:
    def test_strip_archive_path_echo_preserves_real_error_after_colon(self):
        arch = r"C:\资料\无密码测试\encrypted archive test.zip"
        corrupt_out = (
            f"Scanning the drive for archives:\n"
            f"Extracting archive: {arch}\n"
            f"ERROR: {arch} : Cannot open the file as archive\n"
        )
        cleaned = BaseEngine._strip_archive_path_echo(corrupt_out, arch).lower()
        assert "encrypted" not in cleaned
        assert "无密码" not in cleaned
        assert "cannot open the file as archive" in cleaned

        # 真实加密归档即使文件名含 encrypted，冒号后的真实密码错误必须完整保留
        real_enc_arch = r"C:\资料\encrypted.zip"
        real_enc_out = (
            f"Extracting archive: {real_enc_arch}\n"
            f"ERROR: {real_enc_arch} : Cannot open encrypted archive. Wrong password?\n"
        )
        cleaned_enc = BaseEngine._strip_archive_path_echo(real_enc_out, real_enc_arch).lower()
        assert "cannot open encrypted archive" in cleaned_enc
        assert "wrong password" in cleaned_enc

    def test_corrupt_archive_with_password_words_in_path_raises_extraction_failed(self, tmp_path: Path):
        bz_exe = tmp_path / "bz.exe"
        bz_exe.write_bytes(b"MZ")
        bz = BandizipEngine(bz_exe)

        sz_exe = _get_real_7z_exe()
        sz = SevenZipEngine(sz_exe)

        for folder_name, file_name in (
            ("无密码合集", "坏包_无密码.zip"),
            ("密码123目录", "corrupt_密码123.zip"),
            ("encrypted archive dir", "encrypted archive broken.zip"),
        ):
            sub = tmp_path / folder_name
            sub.mkdir(parents=True, exist_ok=True)
            bad_zip = sub / file_name
            bad_zip.write_bytes(b"NOT_A_VALID_ARCHIVE_" + b"\x00" * 128)

            # 1) Bandizip 路径回显含关键词 -> 仍抛 ExtractionFailedError，绝不误判 PasswordRequiredError
            bz_res = subprocess.CompletedProcess(
                [str(bz_exe), "x"],
                2,
                f"Extracting archive: {bad_zip}\nERROR: {bad_zip} : Can't open archive\n",
                "",
            )
            with patch.object(bz, "_run_command", return_value=bz_res):
                with pytest.raises(ExtractionFailedError):
                    bz.extract(bad_zip, tmp_path / f"out_bz_{file_name}", password=None)

            # 2) 真实内置 7-Zip 提取 -> 同样抛 ExtractionFailedError，绝不误判 PasswordRequiredError
            with pytest.raises(ExtractionFailedError):
                sz.extract(bad_zip, tmp_path / f"out_sz_{file_name}", password=None)


# ==================== P0-2: SevenZipEngine RAR5 偏移图种 -trar5 ====================


class TestP02SevenZipRar5Polyglot:
    def test_detect_polyglot_type_flag_distinguishes_rar5_and_rar4(self, tmp_path: Path):
        jpg_rar5 = tmp_path / "poly_rar5.rar"
        jpg_rar5.write_bytes(_make_jpeg_prefix() + _make_rar5_header_bytes(encrypted_header=True))
        assert SevenZipEngine._detect_polyglot_type_flag(jpg_rar5) == "-trar5"

        jpg_rar4 = tmp_path / "poly_rar4.rar"
        jpg_rar4.write_bytes(_make_jpeg_prefix() + _make_rar4_header_bytes(encrypted_header=True))
        assert SevenZipEngine._detect_polyglot_type_flag(jpg_rar4) == "-trar"

        # 偏移 0 正常 RAR5 返回 None，确保普通包零额外重试开销
        normal_rar5 = tmp_path / "normal_rar5.rar"
        normal_rar5.write_bytes(_make_rar5_header_bytes(encrypted_header=True))
        assert SevenZipEngine._detect_polyglot_type_flag(normal_rar5) is None

    def test_sevenzip_retries_with_trar5_on_encrypted_error_in_probe_test_and_extract(self, tmp_path: Path):
        fake_7z = tmp_path / "7z.exe"
        fake_7z.write_bytes(b"MZ")
        engine = SevenZipEngine(fake_7z)

        poly_rar5 = tmp_path / "renamed_poly.rar"
        poly_rar5.write_bytes(_make_jpeg_prefix() + _make_rar5_header_bytes(encrypted_header=True))

        seen_cmds: list[list[str]] = []

        def _fake_run(cmd, timeout=60, task_id=None, **kwargs):
            seen_cmds.append(list(cmd))
            # 模拟真实 7z 对 JPEG+RAR5 -hp 改名 .rar：无 -trar5 恒报 Cannot open encrypted archive
            if "-trar5" not in cmd:
                return subprocess.CompletedProcess(
                    cmd, 2, "", f"ERROR: {poly_rar5} : Cannot open encrypted archive. Wrong password?"
                )
            if "-pGood1120" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "Everything is Ok\n", "")
            return subprocess.CompletedProcess(
                cmd, 2, "", f"ERROR: {poly_rar5} : Cannot open encrypted archive. Wrong password?"
            )

        with patch.object(engine, "_run_command", side_effect=_fake_run):
            assert engine.test_password(poly_rar5, "BadPwd") is False
            assert engine.test_password(poly_rar5, "Good1120") is True
            out_dir = tmp_path / "out_poly"
            assert engine.extract(poly_rar5, out_dir, password="Good1120") == out_dir.resolve()

        assert any(c[1] == "l" and "-trar5" in c for c in seen_cmds)
        assert any(c[1] == "x" and "-trar5" in c and "-pGood1120" in c for c in seen_cmds)


# ==================== P0-3: _is_encrypted_zip 支持 .zip.001 / 纯 .001 ====================


class TestP03SplitZipEncryptionDetection:
    def _create_split_zip(
        self,
        sz_exe: str,
        work_dir: Path,
        base_name: str,
        *,
        password: str | None = None,
        aes: bool = False,
        mixed: bool = False,
        rename_plain_001: bool = False,
    ) -> Path:
        work_dir.mkdir(parents=True, exist_ok=True)
        payload = work_dir / "secret.bin"
        payload.write_bytes(bytes((i * 97 + (i // 7) * 13) % 251 for i in range(10 * 1024)))

        if mixed:
            # 先无密写入明文 readme.txt，再追加加密 secret.bin，最后整体切卷
            readme = work_dir / "readme.txt"
            readme.write_text("plain readme", encoding="utf-8")
            single_zip = work_dir / f"{base_name}_tmp.zip"
            subprocess.run([sz_exe, "a", "-tzip", "-mx=0", str(single_zip), str(readme)], check=True, capture_output=True)
            cmd_add = [sz_exe, "a", "-tzip", "-mx=0", f"-p{password}"]
            if aes:
                cmd_add.append("-mem=AES256")
            cmd_add.extend([str(single_zip), str(payload)])
            subprocess.run(cmd_add, check=True, capture_output=True)
            raw = single_zip.read_bytes()
            single_zip.unlink()
            readme.unlink()
            payload.unlink()
            half = len(raw) // 2
            ext_prefix = f"{base_name}" if rename_plain_001 else f"{base_name}.zip"
            v1 = work_dir / f"{ext_prefix}.001"
            v2 = work_dir / f"{ext_prefix}.002"
            v1.write_bytes(raw[:half])
            v2.write_bytes(raw[half:])
            return v1

        arc_base = work_dir / f"{base_name}.zip"
        cmd = [sz_exe, "a", "-tzip", "-mx=0", "-v4k"]
        if password:
            cmd.append(f"-p{password}")
            if aes:
                cmd.append("-mem=AES256")
        cmd.extend([str(arc_base), str(payload)])
        subprocess.run(cmd, check=True, capture_output=True)
        payload.unlink()

        if rename_plain_001:
            for p in sorted(work_dir.glob(f"{base_name}.zip.00*")):
                p.rename(work_dir / p.name.replace(".zip.", "."))
            return work_dir / f"{base_name}.001"
        return work_dir / f"{base_name}.zip.001"

    def test_split_zip_crypto_aes_mixed_corrupt_and_dirty_cache_guard(self, tmp_path: Path, monkeypatch):
        sz_exe = _get_real_7z_exe()
        _clear_all_probe_caches()

        # 1) ZipCrypto .zip.001
        v1_crypto = self._create_split_zip(sz_exe, tmp_path / "zc", "zc", password="Pwd1", aes=False)
        assert _is_encrypted_zip(v1_crypto) is True

        # 2) AES-256 .zip.001
        v1_aes = self._create_split_zip(sz_exe, tmp_path / "za", "za", password="Pwd1", aes=True)
        assert _is_encrypted_zip(v1_aes) is True

        # 3) 混合加密（首文件明文 + 次文件加密）.zip.001
        v1_mixed = self._create_split_zip(sz_exe, tmp_path / "zm", "zm", password="Pwd1", aes=True, mixed=True)
        assert _is_encrypted_zip(v1_mixed) is True

        # 4) 纯 .001 AES-256 ZIP
        v1_plain001 = self._create_split_zip(
            sz_exe, tmp_path / "zp", "game", password="Pwd1", aes=True, rename_plain_001=True
        )
        assert _is_encrypted_zip(v1_plain001) is True

        # 5) 未加密损坏 .zip.001 -> False
        v1_corrupt = self._create_split_zip(sz_exe, tmp_path / "zbad", "zbad", password=None)
        raw = bytearray(v1_corrupt.read_bytes())
        for i in range(64, min(len(raw), 512)):
            raw[i] ^= 0xFF
        v1_corrupt.write_bytes(bytes(raw))
        assert _is_encrypted_zip(v1_corrupt) is False

        # 6) WinRAR rc=1/10 分类：加密 .zip.001 -> 密码异常；未加密损坏 .zip.001 -> ExtractionFailedError
        for rc in (1, 10):
            res = subprocess.CompletedProcess(["WinRAR", "x"], rc, "", "")
            with pytest.raises(PasswordRequiredError):
                WinRAREngine._classify_exit_code(res, str(v1_aes), pw_provided=False)
            with pytest.raises(WrongPasswordError):
                WinRAREngine._classify_exit_code(res, str(v1_aes), pw_provided=True, password_used="Bad")
        with pytest.raises(ExtractionFailedError):
            WinRAREngine._classify_exit_code(
                subprocess.CompletedProcess(["WinRAR", "x"], 10, "", ""),
                str(v1_corrupt),
                pw_provided=False,
            )

        # 7) 缺尾卷不写脏缓存：删除 .002 返回 False，补回 .002 后立刻恢复 True
        _clear_all_probe_caches()
        tails = [p for p in (tmp_path / "za").glob("za.zip.00*") if p.name != v1_aes.name]
        backup = {p: p.read_bytes() for p in tails}
        for p in tails:
            p.unlink()
        assert _is_encrypted_zip(v1_aes) is False
        for p, data in backup.items():
            p.write_bytes(data)
        assert _is_encrypted_zip(v1_aes) is True

        # 8) 无 7z.exe 时回退解析首个 Local File Header
        _clear_all_probe_caches()
        monkeypatch.setattr(engine_mod, "_find_sevenzip_cli", lambda: None)
        assert _is_encrypted_zip(v1_crypto) is True
        assert _is_encrypted_zip(v1_corrupt) is False


# ==================== P0-4: WinRAREngine 混合 Store 加密 7z 守卫 ====================


class TestP04WinRARMixedStoreEncrypted7z:
    def test_mixed_store_7z_silent_drop_caught_for_nopwd_wrongpwd_and_ok_for_rightpwd(self, tmp_path: Path):
        sz_exe = _get_real_7z_exe()
        _clear_all_probe_caches()

        # 构造混合 Store (-mx=0) 加密 7z：明文 readme.txt + 加密 secret.bin (-mhe=off)
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        readme = src_dir / "readme.txt"
        secret = src_dir / "secret.bin"
        readme.write_text("public readme", encoding="utf-8")
        secret.write_bytes(b"TOP_SECRET_STORE_DATA_" * 64)

        mixed_7z = tmp_path / "mixed_store.7z"
        subprocess.run([sz_exe, "a", "-t7z", "-mx=0", str(mixed_7z), str(readme)], check=True, capture_output=True)
        subprocess.run(
            [sz_exe, "a", "-t7z", "-mx=0", "-pRight7z", "-mhe=off", str(mixed_7z), str(secret)],
            check=True,
            capture_output=True,
        )

        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"MZ")
        engine = WinRAREngine(wr_exe)

        # 模拟 WinRAR 返回 rc=0/1 且只解出明文 readme.txt（静默丢弃 secret.bin）
        for rc in (0, 1):
            def _only_plain_out(cmd, timeout=300, _rc=rc, **kwargs):
                dest_arg = Path(cmd[-1])
                dest_arg.mkdir(parents=True, exist_ok=True)
                (dest_arg / "readme.txt").write_text("public readme", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, _rc, "", "")

            with patch.object(engine, "_run_command", side_effect=_only_plain_out):
                with pytest.raises(PasswordRequiredError):
                    engine.extract(mixed_7z, tmp_path / f"out_nopw_{rc}", password=None)
                with pytest.raises(WrongPasswordError) as wp_exc:
                    engine.extract(mixed_7z, tmp_path / f"out_badpw_{rc}", password="Wrong7z")
                assert wp_exc.value.password_used == "Wrong7z"

        # 正确密码完整落盘 secret.bin -> 零额外 7z 复核子进程直接成功
        def _full_out(cmd, timeout=300, **kwargs):
            dest_arg = Path(cmd[-1])
            dest_arg.mkdir(parents=True, exist_ok=True)
            (dest_arg / "readme.txt").write_text("public readme", encoding="utf-8")
            (dest_arg / "secret.bin").write_bytes(b"TOP_SECRET_STORE_DATA_" * 64)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        out_ok = tmp_path / "out_ok"
        with patch.object(engine, "_run_command", side_effect=_full_out), patch.object(
            engine_mod,
            "_test_7z_content_password",
            side_effect=AssertionError("成员已有效落盘时不应触发额外 7z 复核子进程"),
        ):
            assert engine.extract(mixed_7z, out_ok, password="Right7z") == out_ok.resolve()
        assert (out_ok / "secret.bin").is_file()


# ==================== P0-5 & P1-2: 无后缀魔数包与小体积偏移 0 伪装包 ====================


class TestP05AndP12NestedDisguiseAndPlain001:
    def test_plain001_merged_extensionless_7z_and_small_off0_disguise_and_readme_guard(self, tmp_path: Path):
        sz_exe = _get_real_7z_exe()
        cfg = ConfigManager()
        cfg.set("output_mode", "custom")
        out_dir = tmp_path / "delivered"
        out_dir.mkdir()
        cfg.set("custom_output_path", str(out_dir))
        cfg.set("min_file_size_mb", 50)  # 保持默认 50MB 阈值验证豁免逻辑
        cfg.set("enable_ad_filter", False)
        cfg.set("enable_nested_limit_confirm", False)

        pm = PasswordManager()
        pm.add("Nested7zPwd", tag="test")

        # 1) 构造纯 .001/.002 切分的头加密 7z（game.001 + game.002）
        payload_file = tmp_path / "final_secret.txt"
        payload_file.write_text("C2_PLAIN001_DECRYPTED_OK", encoding="utf-8")
        raw_7z = tmp_path / "inner_hp.7z"
        subprocess.run(
            [sz_exe, "a", "-t7z", "-pNested7zPwd", "-mhe=on", "-y", str(raw_7z), str(payload_file)],
            check=True,
            capture_output=True,
        )
        payload_file.unlink()
        raw_bytes = raw_7z.read_bytes()
        raw_7z.unlink()

        split_dir = tmp_path / "c2_split"
        split_dir.mkdir()
        half = len(raw_bytes) // 2
        g001 = split_dir / "game.001"
        g002 = split_dir / "game.002"
        g001.write_bytes(raw_bytes[:half])
        g002.write_bytes(raw_bytes[half:])

        pipe = ExtractionPipeline(
            engine=SevenZipEngine(sz_exe),
            engine_name="7-Zip",
            sandbox=SandboxManager(),
            password_manager=pm,
            config=cfg,
        )
        assert pipe.process("t_c2_plain001", str(g001)) is True
        delivered_secret = out_dir / "game" / "final_secret.txt"
        assert delivered_secret.is_file()
        assert delivered_secret.read_text(encoding="utf-8") == "C2_PLAIN001_DECRYPTED_OK"

        # 2) <50MB 偏移 0 魔数伪装包（外层 ZIP 内含小体积 small_video.mp4 实为加密 ZIP）在 min_file_size_mb=50 下自动解密
        small_src = tmp_path / "small_data.txt"
        small_src.write_text("OFF0_SMALL_DISGUISE_OK", encoding="utf-8")
        small_enc_zip = tmp_path / "small_enc.zip"
        subprocess.run(
            [sz_exe, "a", "-tzip", "-pNested7zPwd", "-y", str(small_enc_zip), str(small_src)],
            check=True,
            capture_output=True,
        )
        small_src.unlink()

        outer_zip = tmp_path / "outer_small_disguise.zip"
        with zipfile.ZipFile(outer_zip, "w") as zf:
            zf.write(small_enc_zip, arcname="small_video.mp4")
        small_enc_zip.unlink()

        assert pipe.process("t_small_off0", str(outer_zip)) is True
        delivered_small = out_dir / "outer_small_disguise" / "small_data.txt"
        assert delivered_small.is_file()
        assert delivered_small.read_text(encoding="utf-8") == "OFF0_SMALL_DISGUISE_OK"

        # 3) 无后缀纯文本 README 绝不被误拆或改名
        readme_dir = tmp_path / "readme_only"
        readme_dir.mkdir()
        readme = readme_dir / "README"
        readme.write_text("Just plain documentation without extension", encoding="utf-8")
        assert pipe.find_and_convert_disguised_archive(readme_dir, set(), task_id="t_readme", passwords=[]) is False
        assert readme.is_file()
        assert [p.name for p in readme_dir.iterdir()] == ["README"]


# ==================== P0-6 & P1-4 & P2-2: Bandizip 加密头 RAR/ZIP/rc=14,15 ====================


class TestP06P14P22BandizipClassification:
    def test_is_header_encrypted_rar_supports_offset_polyglot(self, tmp_path: Path):
        rar5_hp_poly = tmp_path / "poly_hp.jpg"
        rar5_hp_poly.write_bytes(_make_jpeg_prefix() + _make_rar5_header_bytes(encrypted_header=True))
        assert _is_header_encrypted_rar(rar5_hp_poly) is True

        rar5_plain_poly = tmp_path / "poly_plain.jpg"
        rar5_plain_poly.write_bytes(_make_jpeg_prefix() + _make_rar5_header_bytes(encrypted_header=False))
        assert _is_header_encrypted_rar(rar5_plain_poly) is False

        corrupt_rar = tmp_path / "corrupt.rar"
        corrupt_rar.write_bytes(b"NOT_RAR_HEADER" * 10)
        assert _is_header_encrypted_rar(corrupt_rar) is False

    def test_bandizip_classify_0xa0000003_rc14_15_and_corrupt_distinction(self, tmp_path: Path):
        # 1) bz 7.06 对 RAR5 -hp（含偏移图种）错密返回 rc=2 + 0xA0000003
        rar5_hp_poly = tmp_path / "b10_poly.jpg"
        rar5_hp_poly.write_bytes(_make_jpeg_prefix() + _make_rar5_header_bytes(encrypted_header=True))

        res_bz706 = subprocess.CompletedProcess(
            ["bz.exe", "x"], 2, "Error 0xA0000003: Can't open archive", ""
        )
        with pytest.raises(WrongPasswordError) as wp_exc:
            BandizipEngine._classify_bandizip_result(
                res_bz706, str(rar5_hp_poly), pw_provided=True, password_used="BadPwd"
            )
        assert wp_exc.value.password_used == "BadPwd"
        with pytest.raises(PasswordRequiredError):
            BandizipEngine._classify_bandizip_result(
                res_bz706, str(rar5_hp_poly), pw_provided=False, password_used=""
            )

        # 2) Bandizip rc=14 / 15 密码退出码
        dummy_file = tmp_path / "any.bin"
        dummy_file.write_bytes(b"opaque")
        for rc in (14, 15):
            res_rc = subprocess.CompletedProcess(["bz.exe", "x"], rc, "", "")
            with pytest.raises(WrongPasswordError):
                BandizipEngine._classify_bandizip_result(res_rc, str(dummy_file), pw_provided=True, password_used="Bad")
            with pytest.raises(PasswordRequiredError):
                BandizipEngine._classify_bandizip_result(res_rc, str(dummy_file), pw_provided=False)

        # 3) 老版 bc.exe 对加密 ZIP 返回裸错码 -> 精准识别密码异常
        sz_exe = _get_real_7z_exe()
        src = tmp_path / "a.txt"
        src.write_text("enc zip", encoding="utf-8")
        enc_zip = tmp_path / "enc.zip"
        subprocess.run([sz_exe, "a", "-tzip", "-pZipPwd", "-y", str(enc_zip), str(src)], check=True, capture_output=True)
        bc_err = subprocess.CompletedProcess(["bc.exe", "x"], 1, "err at SetOperationResult() - 2", "")
        with pytest.raises(WrongPasswordError):
            BandizipEngine._classify_bandizip_result(bc_err, str(enc_zip), pw_provided=True, password_used="Bad")

        # 4) 未加密真损坏包 -> 保持 ExtractionFailedError
        corrupt = tmp_path / "corrupt.zip"
        corrupt.write_bytes(b"PK\x03\x04BROKEN")
        with pytest.raises(ExtractionFailedError):
            BandizipEngine._classify_bandizip_result(res_bz706, str(corrupt), pw_provided=False)


# ==================== P0-7 & P1-1: WinRAR _is_rar_archive 与跳过 GUI lt ====================


class TestP07AndP11WinRARRoutingAndProbe:
    def test_is_rar_archive_excludes_numeric_split_001_but_keeps_part_and_rar(self, tmp_path: Path):
        rar_001 = tmp_path / "pack.rar.001"
        rar_001.write_bytes(_make_rar5_header_bytes(encrypted_header=True))
        assert WinRAREngine._is_rar_archive(rar_001) is False

        plain_001 = tmp_path / "game.001"
        plain_001.write_bytes(_make_rar5_header_bytes(encrypted_header=False))
        assert WinRAREngine._is_rar_archive(plain_001) is False

        part1 = tmp_path / "pack.part1.rar"
        part1.write_bytes(_make_rar5_header_bytes(encrypted_header=False))
        assert WinRAREngine._is_rar_archive(part1) is True

        normal_rar = tmp_path / "pack.rar"
        normal_rar.write_bytes(_make_rar5_header_bytes(encrypted_header=False))
        assert WinRAREngine._is_rar_archive(normal_rar) is True

        disguised_rar = tmp_path / "movie.mp4"
        disguised_rar.write_bytes(_make_rar5_header_bytes(encrypted_header=False))
        assert WinRAREngine._is_rar_archive(disguised_rar) is True

    def test_probe_archive_for_test_skips_gui_winrar_lt_for_zip(self, tmp_path: Path):
        wr_exe = tmp_path / "WinRAR.exe"
        wr_exe.write_bytes(b"MZ")
        engine = WinRAREngine(wr_exe)

        sample_zip = tmp_path / "big.zip"
        with zipfile.ZipFile(sample_zip, "w") as zf:
            zf.writestr("a.txt", "hello")

        with patch.object(
            engine,
            "_run_command",
            side_effect=AssertionError("非 RAR 归档不应调用 GUI WinRAR.exe lt"),
        ):
            assert engine._probe_archive_for_test(sample_zip) == (None, False)


# ==================== P1-3: fast_precheck 容错降级 ====================


class TestP13FastPrecheckGracefulFallback:
    def test_fast_precheck_degrades_to_extract_loop_on_extraction_failed_when_pwd_known(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(pipeline_mod, "FAST_PRECHECK_MIN_SIZE_BYTES", 10)
        cfg = ConfigManager()
        pm = PasswordManager()

        arch = tmp_path / "locked_quirky.zip"
        arch.write_bytes(b"PK\x03\x04" + b"X" * 128)
        dest = tmp_path / "out"
        dest.mkdir()

        fake_exe = tmp_path / "fake.exe"
        fake_exe.write_bytes(b"MZ")

        class _QuirkyEngine(BaseEngine):
            supports_fast_test = True

            def __init__(self):
                super().__init__(fake_exe)
                self.test_calls: list[str | None] = []
                self.extract_calls: list[str | None] = []

            def test_password(self, archive, password=None, timeout=60, task_id=None) -> bool:
                self.test_calls.append(password)
                raise ExtractionFailedError(str(archive), 2, "t subcommand unsupported on quirky format")

            def extract(self, archive, dest_dir, password=None, timeout=300, task_id=None, on_progress=None):
                self.extract_calls.append(password)
                if password is None:
                    raise PasswordRequiredError(str(archive), "need password")
                if password == "p3_ok":
                    dp = Path(dest_dir)
                    dp.mkdir(parents=True, exist_ok=True)
                    (dp / "ok.txt").write_text("recovered!", encoding="utf-8")
                    return dp
                raise WrongPasswordError(str(archive), password, "wrong")

        eng = _QuirkyEngine()
        pipe = ExtractionPipeline(engine=eng, engine_name="Quirky", password_manager=pm, config=cfg)
        pipe.extract_with_smart_passwords("t_p13", arch, str(dest), ["p1", "p2", "p3_ok", "p4"], label="测试")

        assert eng.test_calls == ["p1"]
        assert eng.extract_calls == [None, "p1", "p2", "p3_ok"]
        assert (dest / "ok.txt").read_text(encoding="utf-8") == "recovered!"

    def test_fast_precheck_matched_extract_failed_also_tries_remaining_passwords(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(pipeline_mod, "FAST_PRECHECK_MIN_SIZE_BYTES", 10)
        cfg = ConfigManager()
        pm = PasswordManager()

        arch = tmp_path / "matched_quirky.zip"
        arch.write_bytes(b"PK\x03\x04" + b"X" * 128)
        dest = tmp_path / "out2"
        dest.mkdir()

        fake_exe = tmp_path / "fake.exe"
        fake_exe.write_bytes(b"MZ")

        class _MatchedFailEngine(BaseEngine):
            supports_fast_test = True

            def __init__(self):
                super().__init__(fake_exe)
                self.extract_calls: list[str | None] = []

            def test_password(self, archive, password=None, timeout=60, task_id=None) -> bool:
                return password == "p1"

            def extract(self, archive, dest_dir, password=None, timeout=300, task_id=None, on_progress=None):
                self.extract_calls.append(password)
                if password is None:
                    raise PasswordRequiredError(str(archive), "need password")
                if password == "p1":
                    raise ExtractionFailedError(str(archive), 2, "unexpected rc on false positive match")
                if password == "p3_real":
                    dp = Path(dest_dir)
                    dp.mkdir(parents=True, exist_ok=True)
                    (dp / "ok.txt").write_text("matched fallback ok", encoding="utf-8")
                    return dp
                raise WrongPasswordError(str(archive), password, "wrong")

        eng = _MatchedFailEngine()
        pipe = ExtractionPipeline(engine=eng, engine_name="MatchedFail", password_manager=pm, config=cfg)
        pipe.extract_with_smart_passwords("t_p13_2", arch, str(dest), ["p1", "p2", "p3_real", "p4"], label="测试")

        assert eng.extract_calls == [None, "p1", "p2", "p3_real"]
        assert (dest / "ok.txt").read_text(encoding="utf-8") == "matched fallback ok"


# ==================== P1-5: 刷屏提前终止与 Bandizip -p: ====================


class TestP15EarlyAbortRepeatToken:
    def test_run_command_aborts_early_on_repeated_password_prompt_spam(self, tmp_path: Path):
        engine = BaseEngine(sys.executable)
        script = (
            "import sys, time\n"
            "for _ in range(500):\n"
            "    sys.stdout.write('Enter password:')\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.02)\n"
        )
        t0 = time.monotonic()
        res = engine._run_command(
            [sys.executable, "-c", script],
            timeout=15,
            early_abort_repeat_token="enter password:",
            early_abort_repeat_threshold=8,
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"应提前终止刷屏子进程，实际耗时 {elapsed:.2f}s"
        assert res.returncode != 0
        assert "enter password:" in res.stdout.lower()


# ==================== P2-1: 分卷完整性校验主卷缺失与 >=100 卷 ====================


class TestP21VolumeCompletenessMainAndOver99:
    def test_missing_main_zip_and_rar_volumes_and_over_99_volumes(self, tmp_path: Path):
        # 1) 缺少主卷 .zip（仅存在 .z01/.z02）
        dz = tmp_path / "miss_main_zip"
        dz.mkdir()
        z01 = dz / "pack.z01"
        z01.write_bytes(b"1")
        (dz / "pack.z02").write_bytes(b"2")
        assert check_volume_completeness(z01) == (False, ["zip"])

        # 补上主卷后完整
        (dz / "pack.zip").write_bytes(b"0")
        assert check_volume_completeness(z01) == (True, [])

        # 2) 缺少主卷 .rar（仅存在 .r00/.r01）
        dr = tmp_path / "miss_main_rar"
        dr.mkdir()
        r00 = dr / "old.r00"
        r00.write_bytes(b"0")
        (dr / "old.r01").write_bytes(b"1")
        assert check_volume_completeness(r00) == (False, ["rar"])
        (dr / "old.rar").write_bytes(b"m")
        assert check_volume_completeness(r00) == (True, [])

        # 3) 超过 99 卷：.z01..z99 + .z101（缺 z100）
        dz100 = tmp_path / "z_over_99"
        dz100.mkdir()
        main_z = dz100 / "huge.zip"
        main_z.write_bytes(b"m")
        for i in range(1, 100):
            (dz100 / f"huge.z{i:02d}").write_bytes(b"x")
        (dz100 / "huge.z101").write_bytes(b"x")
        assert check_volume_completeness(main_z) == (False, ["z100"])
        (dz100 / "huge.z100").write_bytes(b"x")
        assert check_volume_completeness(dz100 / "huge.z100") == (True, [])

        # 4) 超过 99 卷：.r00..r99 + .r101（缺 r100）
        dr100 = tmp_path / "r_over_99"
        dr100.mkdir()
        main_r = dr100 / "huge.rar"
        main_r.write_bytes(b"m")
        for i in range(0, 100):
            (dr100 / f"huge.r{i:02d}").write_bytes(b"x")
        (dr100 / "huge.r101").write_bytes(b"x")
        assert check_volume_completeness(main_r) == (False, ["r100"])
        (dr100 / "huge.r100").write_bytes(b"x")
        assert check_volume_completeness(dr100 / "huge.r100") == (True, [])


# ==================== P2-3: SevenZipEngine "--" 开关终止符 ====================


class TestP23SevenZipDoubleDashTerminator:
    def test_probe_and_extract_always_place_double_dash_before_archive(self, tmp_path: Path):
        fake_7z = tmp_path / "7z.exe"
        fake_7z.write_bytes(b"MZ")
        engine = SevenZipEngine(fake_7z)

        dash_arch = tmp_path / "-weird_archive.zip"
        dash_arch.write_bytes(b"PK\x03\x04dummy")

        seen_cmds: list[list[str]] = []

        def _fake_run(cmd, timeout=60, task_id=None, **kwargs):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "Everything is Ok\n", "")

        with patch.object(engine, "_run_command", side_effect=_fake_run):
            engine._probe_archive_for_test(dash_arch)
            engine.extract(dash_arch, tmp_path / "out_dash", password=None)

        assert len(seen_cmds) == 2
        for cmd in seen_cmds:
            assert "--" in cmd
            idx = cmd.index("--")
            assert cmd[idx + 1] == str(dash_arch.resolve())


# ==================== 对抗探针 P2 收口回归 ====================


class TestAdversarialP2Closures:
    def test_short_extensionless_archive_name_never_corrupts_error_text(self):
        """P2-1：E:\\a 或 E:\\password 等驱动器根/无后缀短名不得误剥离 ERROR: Invalid password。"""
        for arch_str in (r"E:\a", r"E:\password", r"E:\a.zip"):
            proc = subprocess.CompletedProcess(["bz.exe", "x"], 2, "ERROR: Invalid password\n", "")
            with pytest.raises(WrongPasswordError):
                BaseEngine._classify_result(proc, arch_str, password_was_provided=True, password_used="wrong1")
            with pytest.raises(PasswordRequiredError):
                BaseEngine._classify_result(proc, arch_str, password_was_provided=False, password_used="")

    def test_is_header_encrypted_rar_caches_non_offset0_scan_to_avoid_rescanning_large_media(
        self, tmp_path: Path
    ):
        """P2-2：非偏移 0 大媒体文件调用 _is_header_encrypted_rar 走有界缓存，只扫盘一次。"""
        import core.sandbox as sb_mod

        _clear_all_probe_caches()
        fake_mp4 = tmp_path / "large_fake.mp4"
        fake_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x11" * 65536)

        real_detect = sb_mod.detect_embedded_archive
        calls = 0

        def _counting_detect(path, *args, **kwargs):
            nonlocal calls
            calls += 1
            return real_detect(path, *args, **kwargs)

        with patch.object(sb_mod, "detect_embedded_archive", side_effect=_counting_detect):
            for _ in range(6):
                assert _is_header_encrypted_rar(fake_mp4) is False
        assert calls == 1

        # 偏移 0 RAR 文件走 O(1) 快速路径，绝不调用 detect_embedded_archive 且不写缓存
        rar_hp = tmp_path / "direct_hp.rar"
        rar_hp.write_bytes(_make_rar5_header_bytes(encrypted_header=True))
        with patch.object(
            sb_mod,
            "detect_embedded_archive",
            side_effect=AssertionError("偏移 0 RAR 不应调用 detect_embedded_archive"),
        ):
            assert _is_header_encrypted_rar(rar_hp) is True

    def test_corrupt_archive_with_password_keyword_in_internal_member_name_raises_extraction_failed(
        self, tmp_path: Path
    ):
        """P2-3：未加密损坏包内部成员名含「密码说明.txt」「需要密码.txt」时绝不误报 PasswordRequiredError。"""
        bad_zip = tmp_path / "normal_corrupt.zip"
        bad_zip.write_bytes(b"PK\x03\x04BROKEN")

        for line in (
            "Error - 密码说明.txt (Data error)\n",
            "Error - 需要密码.txt (CRC error)\n",
            "Error - wrong password.txt (Data error)\n",
        ):
            proc = subprocess.CompletedProcess(["bz.exe", "x"], 2, line, "")
            with pytest.raises(ExtractionFailedError):
                BandizipEngine._classify_bandizip_result(proc, str(bad_zip), pw_provided=False)
            with pytest.raises(ExtractionFailedError):
                BandizipEngine._classify_bandizip_result(
                    proc, str(bad_zip), pw_provided=True, password_used="any"
                )

        # 但括号内真实密码错误仍必须精准识别
        proc_real = subprocess.CompletedProcess(
            ["bz.exe", "x"], 2, "Error - secret.bin (Invalid password)\n", ""
        )
        with pytest.raises(WrongPasswordError):
            BandizipEngine._classify_bandizip_result(
                proc_real, str(bad_zip), pw_provided=True, password_used="bad"
            )
        with pytest.raises(PasswordRequiredError):
            BandizipEngine._classify_bandizip_result(proc_real, str(bad_zip), pw_provided=False)
