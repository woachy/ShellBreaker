"""
沙箱管理器 — 铁律四：隔离沙箱防覆盖
每个解压任务在专属沙箱中执行，伪装包必须 shutil.copy() 实体重命名。
阶段 4.7：新增 deliver_to_target() 搬运交付 + cleanup_sandbox() 回收。
"""
import os
import json
import shutil
import logging
import re
import stat
import struct
import sys
import tempfile
import threading
import time
import ctypes
import zipfile
import zlib
from ctypes import wintypes
from pathlib import Path
from typing import Optional, Sequence, Union

from core.exceptions import SandboxError

logger = logging.getLogger("ShellBreaker.Sandbox")

# 沙箱根目录
if getattr(sys, "frozen", False):
    SANDBOX_ROOT = Path(sys.executable).parent / "logs" / "sandbox_temp"
else:
    SANDBOX_ROOT = Path(__file__).resolve().parent.parent / "logs" / "sandbox_temp"

# 同盘隐藏沙箱容器目录名与 Windows 隐藏属性常量
SANDBOX_CONTAINER_NAME = ".shellbreaker_sandbox"
FILE_ATTRIBUTE_HIDDEN = 0x02

# 伪装重命名事务日志路径及模块级并发锁
RENAME_JOURNAL_PATH = SANDBOX_ROOT.parent / "rename_journal.json"
_JOURNAL_LOCK = threading.RLock()

# 已知的压缩包后缀（无需重命名的合法后缀）
KNOWN_ARCHIVE_EXTS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".lz4", ".zst",
    ".arj", ".lzh", ".cab", ".iso", ".uue", ".z", ".001",
}

# 受保护的终点程序白名单：无论内部结构为何，绝对禁止当作压缩包拆解
PROTECTED_ENDPOINT_EXTS = frozenset({".apk", ".exe", ".msi"})

# 系统元数据目录白名单（如 macOS 压缩包附带的 __MACOSX，不视为业务原生目录且提权时自动清理）
SYSTEM_METADATA_DIRS = frozenset({"__MACOSX"})

# 常见伪装后缀白名单（不含 .iso：独立镜像保留在 KNOWN_ARCHIVE_EXTS 中，不在嵌套层被当作伪装包改名拆毁）
POTENTIAL_DISGUISE_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp",
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv",
    ".pdf", ".bin", ".dat", ".bak",
})

# 说明与元数据配件文件后缀（允许附带在大文件旁，不破坏孤儿形态）
ACCESSORY_EXTS = frozenset({".txt", ".url", ".nfo", ".html", ".htm", ".md"})

# 分卷正则
PART_PATTERN = re.compile(r"^(.*)\.part(\d+)\.rar$", re.IGNORECASE)


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", wintypes.WORD),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", wintypes.LPVOID),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


FO_DELETE = 0x0003
# 标志位：移至回收站 (0x0040) | 不弹确认框 (0x0010) | 静默无进度条 (0x0004) | 不弹系统报错窗 (0x0400)
FOF_RECYCLE_SILENT = 0x0040 | 0x0010 | 0x0004 | 0x0400


def send_to_recycle_bin(file_path: Path | str) -> bool:
    """将文件静默安全移至 Windows 回收站（要求双 Null 结尾宽字符缓冲区）。"""
    p = Path(file_path).resolve()
    if not p.is_file():
        return False
    buffer = f"{str(p)}\0\0"
    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = buffer
    op.pTo = None
    op.fFlags = FOF_RECYCLE_SILENT
    try:
        ret = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        return ret == 0 and not op.fAnyOperationsAborted
    except Exception as e:
        logger.warning(f"SHFileOperationW 移入回收站失败 ({p}): {e}")
        return False


def _safe_entry_is_file(entry: Union[os.DirEntry, Path]) -> bool:
    """兼容 os.DirEntry 与 Path 的文件判断，异常安全。"""
    try:
        return entry.is_file()
    except OSError:
        return False


def _has_primary_numeric_volume(
    stem: str,
    width: int,
    parent: Optional[Path] = None,
    siblings: Optional[Sequence[Union[os.DirEntry, Path]]] = None,
) -> bool:
    """检查同目录或 siblings 中是否存在与纯数字后缀等宽的首卷（如 stem.001，忽略大小写）。"""
    if width < 1:
        return False
    expected_name = f"{stem}.{'0' * (width - 1)}1"
    expected_lower = expected_name.lower()

    if siblings is not None:
        for entry in siblings:
            if not _safe_entry_is_file(entry):
                continue
            if entry.name.lower() == expected_lower:
                return True
        return False

    if parent is None:
        return False
    try:
        if not parent.is_dir():
            return False
        if (parent / expected_name).is_file():
            return True
        if os.name != "nt":
            with os.scandir(parent) as it:
                for entry in it:
                    if _safe_entry_is_file(entry) and entry.name.lower() == expected_lower:
                        return True
    except OSError:
        return False
    return False


def is_primary_part(filename: str) -> bool:
    """判断文件是否为主/首卷分卷（part1/part01 或 .001 / .7z.001 / .zip.001 / .rar.001 / .tar.001）。"""
    m_rar = re.search(r"\.part(\d+)\.rar$", filename, re.IGNORECASE)
    if m_rar:
        return int(m_rar.group(1)) == 1
    m_split = re.search(r"\.(?:7z|zip|rar|tar)\.(\d+)$", filename, re.IGNORECASE)
    if m_split:
        return int(m_split.group(1)) == 1
    m_gen = re.search(r"\.(\d{3,})$", filename, re.IGNORECASE)
    if m_gen:
        return int(m_gen.group(1)) == 1
    return False


def is_secondary_volume(
    filename: Union[str, Path],
    siblings: Optional[Sequence[Union[os.DirEntry, Path]]] = None,
) -> bool:
    """
    判断文件是否为非首卷分卷（part02+ / .7z.002+ / .zip.002+ / .rar.002+ / .tar.002+ / .r00+ / .z01+ / 纯数字 .002+）。
    - 显式复合分卷始终返回 True；
    - 无 .7z/.zip/.rar/.tar 前导的纯数字后缀：
      * 无目录上下文的纯文件名字符串且未传 siblings 时，保持旧行为 int(digits) > 1；
      * 传入 Path / 含父目录路径 / 提供 siblings 时，仅当同目录存在等宽首卷 (.00...1) 时才返回 True，
        避免误把独立数字伪装包（如 福利.666、合集.2025）当作次卷跳过。
    """
    name = filename.name if isinstance(filename, Path) else os.path.basename(filename)

    m_part = re.search(r"\.part(\d+)\.rar$", name, re.IGNORECASE)
    if m_part:
        return int(m_part.group(1)) > 1
    m_num = re.search(r"\.(?:7z|zip|rar|tar)\.(\d+)$", name, re.IGNORECASE)
    if m_num:
        return int(m_num.group(1)) > 1
    m_classic = re.search(r"\.[rz]\d{2,}$", name, re.IGNORECASE)
    if m_classic:
        return True

    m_gen = re.match(r"^(.*)\.(\d{3,})$", name, re.IGNORECASE)
    if m_gen:
        stem, digits = m_gen.group(1), m_gen.group(2)
        if int(digits) <= 1:
            return False
        if isinstance(filename, str) and not os.path.dirname(filename) and siblings is None:
            return True
        parent = (
            filename.parent
            if isinstance(filename, Path)
            else (Path(filename).parent if os.path.dirname(filename) else None)
        )
        return _has_primary_numeric_volume(stem, len(digits), parent=parent, siblings=siblings)

    return False


def get_part_group(src_path: str | Path) -> list[Path]:
    """
    查找与给定分卷文件同组的所有分卷文件（支持 .partN.rar 任意补零、.7z.001 / .zip.001 / .rar.001 / .tar.001、
    通用等宽纯数字分卷 .001 / .002（需同目录确有 00...1 首卷），以及经典分卷 .rar/.r00 / .zip/.z01）。
    """
    src = Path(src_path).resolve()
    if not src.parent.exists():
        return [src]

    # 1. 匹配 .partN.rar 格式（兼容任意补零位数）
    m_rar = re.match(r"^(.*)\.part\d+\.rar$", src.name, re.IGNORECASE)
    if m_rar:
        base = re.escape(m_rar.group(1))
        pattern = re.compile(rf"^{base}\.part\d+\.rar$", re.IGNORECASE)
        try:
            parts = sorted([p for p in src.parent.iterdir() if p.is_file() and pattern.match(p.name)])
            return parts if parts else [src]
        except OSError:
            return [src]

    # 2. 匹配 .7z.001 / .zip.001 / .rar.001 / .tar.001 分卷
    m_split = re.match(r"^(.*)\.(7z|zip|rar|tar)\.\d+$", src.name, re.IGNORECASE)
    if m_split:
        base = re.escape(m_split.group(1))
        ext = re.escape(m_split.group(2))
        pattern = re.compile(rf"^{base}\.{ext}\.\d+$", re.IGNORECASE)
        try:
            parts = sorted([p for p in src.parent.iterdir() if p.is_file() and pattern.match(p.name)])
            return parts if parts else [src]
        except OSError:
            return [src]

    # 3. 匹配通用纯数字分卷 .001, .002 等（严格等宽且同目录存在 00...1 首卷，绝不误伤 backup.1 / backup.2024）
    m_gen = re.match(r"^(.*)\.(\d{3,})$", src.name, re.IGNORECASE)
    if m_gen:
        base_raw, digits = m_gen.group(1), m_gen.group(2)
        width = len(digits)
        if not _has_primary_numeric_volume(base_raw, width, parent=src.parent):
            return [src]
        base = re.escape(base_raw)
        pattern = re.compile(rf"^{base}\.\d{{{width}}}$", re.IGNORECASE)
        try:
            parts = sorted([p for p in src.parent.iterdir() if p.is_file() and pattern.match(p.name)])
            return parts if parts else [src]
        except OSError:
            return [src]

    # 4. 匹配经典 RAR 分卷 (.rar, .r00, .r01...)
    m_classic_rar = re.match(r"^(.*)\.(?:rar|r\d{2,})$", src.name, re.IGNORECASE)
    if m_classic_rar:
        base = re.escape(m_classic_rar.group(1))
        pattern = re.compile(rf"^{base}\.(?:rar|r\d+)$", re.IGNORECASE)
        try:
            parts = sorted([p for p in src.parent.iterdir() if p.is_file() and pattern.match(p.name)])
            if len(parts) > 1:
                return parts
        except OSError:
            pass

    # 5. 匹配经典 ZIP 分卷 (.zip, .z01, .z02...)
    m_classic_zip = re.match(r"^(.*)\.(?:zip|z\d{2,})$", src.name, re.IGNORECASE)
    if m_classic_zip:
        base = re.escape(m_classic_zip.group(1))
        pattern = re.compile(rf"^{base}\.(?:zip|z\d+)$", re.IGNORECASE)
        try:
            parts = sorted([p for p in src.parent.iterdir() if p.is_file() and pattern.match(p.name)])
            if len(parts) > 1:
                return parts
        except OSError:
            pass

    return [src]


_EMBEDDED_CHUNK_SIZE = 1024 * 1024  # 1MB
_EMBEDDED_OVERLAP = 32
_EMBEDDED_TAIL_SCAN_BYTES = 8 * 1024 * 1024  # 8MB
_RAR4_MAX_HEAD_SIZE = 65535
_RAR5_MAX_HEAD_SIZE = 1024 * 1024
_EMBEDDED_ARCHIVE_MAGICS: tuple[tuple[bytes, str, str], ...] = (
    (b"Rar!\x1a\x07\x00", ".rar", "rar4"),      # RAR4
    (b"Rar!\x1a\x07\x01\x00", ".rar", "rar5"),  # RAR5
    (b"\x37\x7a\xbc\xaf\x27\x1c", ".7z", "7z"),  # 7z
)


def _is_media_carrier_header(header: bytes) -> bool:
    """判断文件头部是否属于常见图种/媒体载体格式（JPEG/PNG/GIF/BMP/WebP/MP4/MOV）。"""
    if header.startswith(b"\xff\xd8\xff"):
        return True  # JPEG
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return True  # PNG
    if header.startswith((b"GIF87a", b"GIF89a")):
        return True  # GIF
    if header.startswith(b"BM"):
        return True  # BMP
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return True  # WebP
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return True  # MP4 / MOV
    return False


def _verify_7z_header(file_obj, offset: int, file_size: int) -> bool:
    """
    强校验偏移 offset 处的 7z 32 字节 StartHeader：
    - 校验偏移边界 offset + 32 <= file_size；
    - 校验 6 字节签名 + 主版本号 major == 0；
    - 校验 StartHeaderCRC == crc32(hdr[12:32])；
    - 校验 next_offset / next_size 不越界（防整数溢出与伪魔数误报）。
    """
    if offset < 0 or offset + 32 > file_size:
        return False
    cur_pos = file_obj.tell()
    try:
        file_obj.seek(offset)
        hdr = file_obj.read(32)
        if len(hdr) != 32:
            return False
        if hdr[:6] != b"\x37\x7a\xbc\xaf\x27\x1c":
            return False
        if hdr[6] != 0:
            return False
        start_hdr_crc = struct.unpack("<I", hdr[8:12])[0]
        if start_hdr_crc != (zlib.crc32(hdr[12:32]) & 0xFFFFFFFF):
            return False
        next_offset, next_size = struct.unpack("<QQ", hdr[12:28])
        if next_offset > file_size or next_size > file_size:
            return False
        if offset + 32 + next_offset + next_size > file_size:
            return False
        return True
    except (OSError, struct.error):
        return False
    finally:
        try:
            file_obj.seek(cur_pos)
        except OSError:
            pass


def _read_rar5_vint(data: bytes, pos: int) -> tuple[Optional[int], int]:
    """读取 RAR5 小端 7-bit 变长整数 (vint)，返回 (value, bytes_consumed)。"""
    val = 0
    shift = 0
    start = pos
    limit = min(len(data), pos + 10)
    while pos < limit:
        byte_val = data[pos]
        pos += 1
        val |= (byte_val & 0x7F) << shift
        if not (byte_val & 0x80):
            return val, pos - start
        shift += 7
    return None, 0


def _verify_rar_header(file_obj, offset: int, file_size: int, is_rar5: bool) -> bool:
    """
    强校验偏移 offset 处的 RAR4 / RAR5 主归档头：
    - RAR4 (7B 签名)：校验紧随其后的 MAIN_HEAD (head_type=0x73, head_size>=13, 边界与 CRC16)；
    - RAR5 (8B 签名)：校验 4B head_crc + vint head_size + CRC32 + 块类型 vint ∈ {1(Main), 4(Encryption)}。
    """
    if offset < 0:
        return False
    cur_pos = file_obj.tell()
    try:
        if not is_rar5:
            if offset + 14 > file_size:
                return False
            file_obj.seek(offset)
            marker = file_obj.read(7)
            if marker != b"Rar!\x1a\x07\x00":
                return False
            base = file_obj.read(7)
            if len(base) != 7:
                return False
            head_crc, head_type, _head_flags, head_size = struct.unpack("<HBHH", base)
            if head_type != 0x73 or head_size < 13 or head_size > _RAR4_MAX_HEAD_SIZE:
                return False
            if offset + 7 + head_size > file_size:
                return False
            rest = file_obj.read(head_size - 7)
            if len(rest) != head_size - 7:
                return False
            main_hdr = base + rest
            return (zlib.crc32(main_hdr[2:head_size]) & 0xFFFF) == head_crc

        if offset + 16 > file_size:
            return False
        file_obj.seek(offset)
        marker = file_obj.read(8)
        if marker != b"Rar!\x1a\x07\x01\x00":
            return False
        prefix = file_obj.read(14)
        if len(prefix) < 5:
            return False
        head_crc = struct.unpack("<I", prefix[:4])[0]
        head_size, vint_len = _read_rar5_vint(prefix, 4)
        if head_size is None or vint_len <= 0:
            return False
        if head_size < 1 or head_size > _RAR5_MAX_HEAD_SIZE:
            return False
        body_start = offset + 8 + 4 + vint_len
        if body_start + head_size > file_size:
            return False
        vint_bytes = prefix[4 : 4 + vint_len]
        file_obj.seek(body_start)
        head_body = file_obj.read(head_size)
        if len(head_body) != head_size:
            return False
        if (zlib.crc32(vint_bytes + head_body) & 0xFFFFFFFF) != head_crc:
            return False
        head_type, type_len = _read_rar5_vint(head_body, 0)
        return type_len > 0 and head_type in (1, 4)
    except (OSError, struct.error):
        return False
    finally:
        try:
            file_obj.seek(cur_pos)
        except OSError:
            pass


def _find_zip_eocd_and_offset(file_path: Path, file_size: int) -> Optional[int]:
    """
    O(1) ZIP EOCD 探测与精确偏移反算（兼容标准 ZIP、ZIP64 与超大 MP4+ZIP 偏移图种）：
    - 从文件尾最多读取 min(file_size, 65536 + 22) 字节定位合法 EOCD (PK\\x05\\x06)；
    - 验证中央目录真实偏移处的 PK\\x01\\x02 签名，反算 zip_start_offset 并校验 PK\\x03\\x04；
    - 未命中合法 ZIP 结构返回 None。
    """
    if file_size < 22:
        return None
    try:
        with open(file_path, "rb") as f:
            tail_len = min(file_size, 65536 + 22)
            tail_start = file_size - tail_len
            f.seek(tail_start)
            tail = f.read(tail_len)

            search_end = len(tail)
            while search_end >= 4:
                idx = tail.rfind(b"PK\x05\x06", 0, search_end)
                if idx == -1:
                    break
                search_end = idx
                if idx + 22 > len(tail):
                    continue

                eocd_pos = tail_start + idx
                (
                    _disk_num,
                    _cd_disk,
                    _entries_disk,
                    entries_total,
                    cd_size,
                    cd_offset,
                    comment_len,
                ) = struct.unpack("<HHHHIIH", tail[idx + 4 : idx + 22])

                if eocd_pos + 22 + comment_len > file_size:
                    continue

                # 处理 ZIP64 EOCD Locator (PK\x06\x07) & ZIP64 EOCD (PK\x06\x06)
                is_zip64 = (
                    cd_size == 0xFFFFFFFF
                    or cd_offset == 0xFFFFFFFF
                    or entries_total == 0xFFFF
                )
                if is_zip64:
                    loc_pos = eocd_pos - 20
                    if loc_pos >= 0:
                        f.seek(loc_pos)
                        loc = f.read(20)
                        if len(loc) == 20 and loc[:4] == b"PK\x06\x07":
                            z64_eocd_rel_offset = struct.unpack("<Q", loc[8:16])[0]
                            win_len = min(loc_pos, 4096)
                            win_start = loc_pos - win_len
                            f.seek(win_start)
                            win = f.read(win_len)
                            z64_search = len(win)
                            while z64_search >= 4:
                                z_idx = win.rfind(b"PK\x06\x06", 0, z64_search)
                                if z_idx == -1:
                                    break
                                z64_search = z_idx
                                if z_idx + 56 > len(win):
                                    continue
                                z64_pos = win_start + z_idx
                                z64_rec_size = struct.unpack("<Q", win[z_idx + 4 : z_idx + 12])[0]
                                if z64_pos + 12 + z64_rec_size != loc_pos:
                                    continue
                                z64_cd_size, z64_cd_offset = struct.unpack(
                                    "<QQ", win[z_idx + 40 : z_idx + 56]
                                )
                                cd_actual_pos = z64_pos - z64_cd_size
                                if cd_actual_pos < 0:
                                    continue
                                if z64_cd_size == 0:
                                    if (
                                        z64_cd_offset == 0
                                        and eocd_pos + 22 + comment_len == file_size
                                    ):
                                        return z64_pos
                                    continue
                                f.seek(cd_actual_pos)
                                cd_hdr = f.read(46)
                                if len(cd_hdr) < 4 or cd_hdr[:4] != b"PK\x01\x02":
                                    continue
                                zip_start_offset = z64_pos - z64_eocd_rel_offset
                                if zip_start_offset < 0:
                                    zip_start_offset = cd_actual_pos - z64_cd_offset
                                if zip_start_offset >= 0:
                                    f.seek(zip_start_offset)
                                    start_sig = f.read(4)
                                    if start_sig in (b"PK\x03\x04", b"PK\x07\x08"):
                                        return zip_start_offset
                    continue

                # 标准 ZIP EOCD
                cd_actual_pos = eocd_pos - cd_size
                if cd_actual_pos < 0:
                    continue

                if cd_size == 0:
                    if (
                        entries_total == 0
                        and cd_offset == 0
                        and eocd_pos + 22 + comment_len == file_size
                    ):
                        return eocd_pos
                    continue

                f.seek(cd_actual_pos)
                cd_hdr = f.read(46)
                if len(cd_hdr) < 4 or cd_hdr[:4] != b"PK\x01\x02":
                    continue

                zip_start_offset = cd_actual_pos - cd_offset
                if zip_start_offset >= 0:
                    f.seek(zip_start_offset)
                    start_sig = f.read(4)
                    if start_sig in (b"PK\x03\x04", b"PK\x07\x08"):
                        return zip_start_offset
                    # 兼容 zip -A 已将 cd_offset 调整为文件绝对偏移的图种
                    if zip_start_offset == 0 and len(cd_hdr) == 46:
                        first_lh_offset = struct.unpack("<I", cd_hdr[42:46])[0]
                        if 0 < first_lh_offset < cd_actual_pos:
                            f.seek(first_lh_offset)
                            if f.read(4) == b"PK\x03\x04":
                                return first_lh_offset
    except (OSError, struct.error):
        return None
    return None


def _scan_range_for_embedded_magic(
    path: Path,
    file_obj,
    file_size: int,
    start_pos: int,
    end_pos: int,
) -> tuple[Optional[str], int]:
    """
    流式分块扫描指定区间 [start_pos, end_pos) 中的内嵌 7z / RAR4 / RAR5 魔数，
    保留 32 字节跨块重叠以防止魔数截断；对每个偏移 > 0 的命中点执行头部强校验，
    校验失败时从 pos + 1 继续扫描，绝不因假命中提前返回。
    """
    if start_pos >= end_pos:
        return None, -1

    file_obj.seek(start_pos)
    prev_tail = b""
    cursor = start_pos

    while cursor < end_pos:
        to_read = min(_EMBEDDED_CHUNK_SIZE, end_pos - cursor)
        chunk = file_obj.read(to_read)
        if not chunk:
            break

        buf = prev_tail + chunk
        buf_start = cursor - len(prev_tail)
        search_start = 1 if buf_start == 0 else 0

        candidates: list[tuple[int, str]] = []
        for magic, ext, kind in _EMBEDDED_ARCHIVE_MAGICS:
            pos = buf.find(magic, search_start)
            while pos != -1:
                abs_offset = buf_start + pos
                if abs_offset > 0:
                    if kind == "7z":
                        verified = _verify_7z_header(file_obj, abs_offset, file_size)
                    elif kind == "rar4":
                        verified = _verify_rar_header(file_obj, abs_offset, file_size, is_rar5=False)
                    else:
                        verified = _verify_rar_header(file_obj, abs_offset, file_size, is_rar5=True)
                    if verified:
                        candidates.append((pos, ext))
                        break
                pos = buf.find(magic, pos + 1)

        if candidates:
            best_pos, best_ext = min(candidates, key=lambda item: item[0])
            return best_ext, buf_start + best_pos

        cursor += len(chunk)
        prev_tail = buf[-_EMBEDDED_OVERLAP:] if len(buf) >= _EMBEDDED_OVERLAP else buf

    return None, -1


def detect_embedded_archive(
    file_path: Path | str,
    max_scan_bytes: int = 64 * 1024 * 1024,
) -> tuple[Optional[str], int]:
    """
    图种 / 复合伪装魔数偏移嗅探（全仓唯一真相源）：
    返回 (archive_ext, offset)，未命中或受保护终点文件返回 (None, -1)。
    """
    path = Path(file_path)
    if not path.is_file():
        return None, -1

    # 0. 终点白名单最先拦截：.apk/.exe/.msi 绝不可被任何魔数或 ZIP EOCD 误放行
    ext = path.suffix.lower()
    if ext in PROTECTED_ENDPOINT_EXTS:
        return None, -1

    try:
        file_size = path.stat().st_size
        with open(path, "rb") as f:
            header = f.read(16)
            if not header:
                return None, -1

            # 1. 检测偏移 0 的传统压缩包魔数（偏移 0 保持宽容，避免误伤头部受损待修包）
            if header.startswith(b"\x37\x7a\xbc\xaf\x27\x1c"):
                return ".7z", 0
            if header.startswith(b"Rar!\x1a\x07"):
                return ".rar", 0
            if header.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
                return ".zip", 0
            if header.startswith(b"\x1f\x8b"):
                return ".gz", 0
            if header.startswith(b"BZh"):
                return ".bz2", 0
            if header.startswith(b"\xfd7zXZ\x00"):
                return ".xz", 0
            if header[:4] in (b"\x04\x22\x4d\x18", b"\x02\x21\x4c\x18"):
                return ".lz4", 0
            if header[:4] == b"\x28\xb5\x2f\xfd":
                return ".zst", 0

            # 2. 若属于常见媒体载体头：优先 O(1) ZIP EOCD 探测，其次强校验流式扫描 7z/RAR4/RAR5
            if _is_media_carrier_header(header):
                zip_offset = _find_zip_eocd_and_offset(path, file_size)
                if zip_offset is not None:
                    return ".zip", zip_offset

                scan_limit = max(0, int(max_scan_bytes))
                head_end = min(file_size, scan_limit)
                found_ext, found_offset = _scan_range_for_embedded_magic(
                    path, f, file_size, 0, head_end
                )
                if found_ext is not None:
                    return found_ext, found_offset

                if file_size > scan_limit:
                    tail_start = max(
                        max(0, scan_limit - _EMBEDDED_OVERLAP),
                        file_size - _EMBEDDED_TAIL_SCAN_BYTES,
                    )
                    found_ext, found_offset = _scan_range_for_embedded_magic(
                        path, f, file_size, tail_start, file_size
                    )
                    if found_ext is not None:
                        return found_ext, found_offset

                return None, -1
    except OSError as e:
        logger.warning(f"无法读取文件头部魔数 ({path}): {e}")
        return None, -1

    # 3. 非媒体文件 O(1) ZIP EOCD / zipfile.is_zipfile() 兜底检测（无体积上限截断）
    zip_offset = _find_zip_eocd_and_offset(path, file_size)
    if zip_offset is not None:
        return ".zip", zip_offset
    try:
        if zipfile.is_zipfile(path):
            return ".zip", 0
    except Exception:
        pass

    return None, -1


def detect_archive_type(file_path: Path | str) -> Optional[str]:
    """
    通过魔数与图种偏移嗅探检测真实压缩包类型。
    若非压缩包（如真正的图片、视频）返回 None。
    保护白名单 (.apk, .exe, .msi) 无论内部结构为何，绝不识别为压缩包。
    """
    ext, _ = detect_embedded_archive(file_path)
    return ext


def check_volume_completeness(
    file_path: Union[str, Path],
    siblings: Optional[Sequence[Union[os.DirEntry, Path]]] = None,
) -> tuple[bool, list[str]]:
    """
    分卷连续性预检：扫描同目录下同前缀分卷是否连续（支持外部传入 siblings 避免重复目录扫描）。
    覆盖 4 种常见分卷族：
    1. .partN.rar / .part01.rar
    2. .7z.001 / .zip.001 / .rar.001 / .tar.001 及确有等宽 .001 首卷的通用纯数字分卷
    3. 经典 .rar + .r00, .r01, ...
    4. 经典 .zip + .z01, .z02, ...
    返回 (is_complete, missing_labels)。
    """
    path = Path(file_path)
    if not path.is_file():
        return True, []

    if siblings is not None:
        sibling_files = [entry for entry in siblings if _safe_entry_is_file(entry)]
    else:
        parent = path.parent
        try:
            with os.scandir(parent) as it:
                sibling_files = [entry for entry in it if _safe_entry_is_file(entry)]
        except OSError:
            return True, []

    name = path.name

    # 1. .partN.rar
    m_part = re.match(r"^(.*)\.part(\d+)\.rar$", name, re.IGNORECASE)
    if m_part:
        base = re.escape(m_part.group(1))
        pattern = re.compile(rf"^{base}\.part(\d+)\.rar$", re.IGNORECASE)
        nums: set[int] = set()
        digits_list: list[str] = []
        for entry in sibling_files:
            m = pattern.match(entry.name)
            if m:
                raw_digits = m.group(1)
                nums.add(int(raw_digits))
                digits_list.append(raw_digits)
        if not nums or max(nums) <= 1:
            return True, []
        padded_widths = [len(d) for d in digits_list if len(d) > 1 and d.startswith("0")]
        width = max(padded_widths) if padded_widths else 0
        missing = [
            f"part{k:0{width}d}" if width > 0 else f"part{k}"
            for k in range(1, max(nums) + 1)
            if k not in nums
        ]
        return (len(missing) == 0, missing)

    # 2a. 显式复合分卷 .7z.001 / .zip.001 / .rar.001 / .tar.001
    m_comp = re.match(r"^(.*)\.(7z|zip|rar|tar)\.(\d+)$", name, re.IGNORECASE)
    if m_comp:
        base = re.escape(m_comp.group(1))
        ext = re.escape(m_comp.group(2))
        pattern = re.compile(rf"^{base}\.{ext}\.(\d+)$", re.IGNORECASE)
        nums = set()
        digits_list = []
        for entry in sibling_files:
            m = pattern.match(entry.name)
            if m:
                raw_digits = m.group(1)
                nums.add(int(raw_digits))
                digits_list.append(raw_digits)
        if not nums:
            return True, []
        padded_widths = [len(d) for d in digits_list if len(d) >= 2 and d.startswith("0")]
        width = max(padded_widths) if padded_widths else len(m_comp.group(3))
        missing = [
            f"{k:0{width}d}"
            for k in range(1, max(nums) + 1)
            if k not in nums
        ]
        return (len(missing) == 0, missing)

    # 2b. 通用纯数字后缀 .001 / .002（无等宽 .00...1 首卷时视为独立伪装包，不误报缺失 001..N-1）
    m_split = re.match(r"^(.*)\.(\d{3,})$", name, re.IGNORECASE)
    if m_split:
        base_raw, raw_cur_digits = m_split.group(1), m_split.group(2)
        width = len(raw_cur_digits)
        base = re.escape(base_raw)
        pattern = re.compile(rf"^{base}\.(\d{{{width}}})$", re.IGNORECASE)
        nums = set()
        for entry in sibling_files:
            m = pattern.match(entry.name)
            if m:
                nums.add(int(m.group(1)))
        if not nums or 1 not in nums:
            return True, []
        missing = [
            f"{k:0{width}d}"
            for k in range(1, max(nums) + 1)
            if k not in nums
        ]
        return (len(missing) == 0, missing)

    # 3. 经典 .rar + .r00, .r01, ...（支持 >= 100 卷的 .r100+，并校验主卷 .rar 存在性）
    m_classic_rar = re.match(r"^(.*)\.(?:rar|r\d{2,})$", name, re.IGNORECASE)
    if m_classic_rar:
        base_raw = m_classic_rar.group(1)
        base = re.escape(base_raw)
        pattern = re.compile(rf"^{base}\.r(\d{{2,}})$", re.IGNORECASE)
        main_name_lower = f"{base_raw}.rar".lower()
        has_main = False
        r_nums: set[int] = set()
        for entry in sibling_files:
            if entry.name.lower() == main_name_lower:
                has_main = True
            m = pattern.match(entry.name)
            if m:
                r_nums.add(int(m.group(1)))
        if not r_nums:
            return True, []
        missing = []
        if not has_main:
            missing.append("rar")
        missing.extend(
            f"r{k:02d}"
            for k in range(0, max(r_nums) + 1)
            if k not in r_nums
        )
        return (len(missing) == 0, missing)

    # 4. 经典 .zip + .z01, .z02, ...（支持 >= 100 卷的 .z100+，并校验主卷 .zip 存在性）
    m_classic_zip = re.match(r"^(.*)\.(?:zip|z\d{2,})$", name, re.IGNORECASE)
    if m_classic_zip:
        base_raw = m_classic_zip.group(1)
        base = re.escape(base_raw)
        pattern = re.compile(rf"^{base}\.z(\d{{2,}})$", re.IGNORECASE)
        main_name_lower = f"{base_raw}.zip".lower()
        has_main = False
        z_nums: set[int] = set()
        for entry in sibling_files:
            if entry.name.lower() == main_name_lower:
                has_main = True
            m = pattern.match(entry.name)
            if m:
                z_nums.add(int(m.group(1)))
        if not z_nums:
            return True, []
        missing = []
        if not has_main:
            missing.append("zip")
        missing.extend(
            f"z{k:02d}"
            for k in range(1, max(z_nums) + 1)
            if k not in z_nums
        )
        return (len(missing) == 0, missing)

    return True, []


def ensure_unique_path(target: Path) -> Path:
    """若 target 已存在，自动追加 _1, _2 ... 序号直到找到空闲路径（保留文件扩展名）。"""
    if not target.exists():
        return target
    parent = target.parent
    counter = 1
    if target.is_dir() or not target.suffix:
        base_name = target.name
        while True:
            candidate = parent / f"{base_name}_{counter}"
            if not candidate.exists():
                return candidate
            counter += 1
    else:
        stem = target.stem
        suffix = target.suffix
        while True:
            candidate = parent / f"{stem}_{counter}{suffix}"
            if not candidate.exists():
                return candidate
            counter += 1


_ensure_unique_path = ensure_unique_path


def robust_rmtree(path: Path | str, max_retries: int = 4) -> bool:
    """
    健壮的目录递归删除工具：
    - 处理目录不存在直接返回 True；
    - 兼容 Python 3.10 ~ 3.12+ 的 onexc / onerror 回调，清除只读属性后重试删除；
    - 外层指数退避重试（0.1s, 0.2s, 0.4s, 0.8s），应对 Windows 强杀子进程后文件句柄延迟释放；
    - 最终目录不存在返回 True，全部重试失败记录 warning 并返回 False。
    """
    target = Path(path)
    if not target.exists():
        return True

    last_error: Exception | None = None

    def _handle_remove_error(func, target_path, exc_or_info):
        nonlocal last_error
        try:
            os.chmod(target_path, stat.S_IWRITE)
            func(target_path)
        except OSError as exc:
            last_error = exc

    rmtree_kwargs = (
        {"onexc": _handle_remove_error}
        if sys.version_info >= (3, 12)
        else {"onerror": _handle_remove_error}
    )

    attempts = max(0, int(max_retries)) + 1
    for attempt in range(attempts):
        if not target.exists():
            return True
        try:
            shutil.rmtree(target, **rmtree_kwargs)
        except OSError as e:
            last_error = e

        if not target.exists():
            return True

        if attempt < attempts - 1:
            delay = 0.1 * (2 ** attempt)
            logger.debug(
                f"robust_rmtree 第 {attempt + 1} 次删除未完成 ({target})，"
                f"{delay:.1f}s 后重试..."
            )
            time.sleep(delay)

    if not target.exists():
        return True

    logger.warning(
        f"robust_rmtree 经过 {max_retries} 次重试仍无法删除目录 ({target})"
        + (f": {last_error}" if last_error else "")
    )
    return False


def _cleanup_empty_sandbox_container(container: Path) -> None:
    """若给定目录为 .shellbreaker_sandbox 且已空，则自动删除以避免在用户磁盘留下空隐藏文件夹。"""
    try:
        if (
            container.name == SANDBOX_CONTAINER_NAME
            and container.exists()
            and container.is_dir()
            and not any(container.iterdir())
        ):
            container.rmdir()
            logger.debug(f"已清理空同盘沙箱容器: {container}")
    except OSError as e:
        logger.debug(f"清理空同盘沙箱容器跳过 ({container}): {e}")


def get_sandbox_dir_for_target(target_dir: Path | str, task_id: str) -> Path:
    """
    同盘隐藏沙箱动态路由：
    - 解析 target_dir，若其为文件或不存在则取其父目录；
    - 在同盘父目录下创建隐藏容器 `.shellbreaker_sandbox`（盘符根目录则直接在根下创建）；
    - Windows 下设置 FILE_ATTRIBUTE_HIDDEN (0x02)，失败仅记录 debug 日志不阻断；
    - 创建并验证 `container / task_id` 可写；
    - 遇到 OSError / PermissionError 时记录 warning 日志并自动回退到 `SANDBOX_ROOT / task_id`。
    """
    safe_task_id = SandboxManager._sanitize_name(str(task_id)) or "unnamed"
    container: Optional[Path] = None
    try:
        target_path = Path(target_dir).resolve()
        if target_path.is_file() or not target_path.exists():
            target_path = target_path.parent

        if target_path.parent != target_path:
            container = target_path.parent / SANDBOX_CONTAINER_NAME
        else:
            container = target_path / SANDBOX_CONTAINER_NAME

        container.mkdir(parents=True, exist_ok=True)

        if os.name == "nt":
            try:
                ret = ctypes.windll.kernel32.SetFileAttributesW(
                    str(container), FILE_ATTRIBUTE_HIDDEN
                )
                if ret == 0:
                    logger.debug(f"设置同盘沙箱隐藏属性返回 0 ({container})")
            except Exception as e:
                logger.debug(f"设置同盘沙箱隐藏属性失败 ({container}): {e}")

        sandbox = container / safe_task_id
        sandbox.mkdir(parents=True, exist_ok=True)

        # 探针写入验证可写性，及时捕获只读目录或 ACL 写权限拒绝
        probe = sandbox / f".sb_write_probe_{os.getpid()}_{threading.get_ident()}"
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        with SandboxManager._lock:
            SandboxManager._used_containers.add(container.resolve())
        return sandbox
    except OSError as e:
        if container is not None:
            _cleanup_empty_sandbox_container(container)
        logger.warning(
            f"同盘隐藏沙箱不可用 ({target_dir})，自动回退至默认沙箱目录 ({SANDBOX_ROOT}): {e}"
        )
        fallback = SANDBOX_ROOT / safe_task_id
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


# ---------- 伪装重命名事务日志与崩溃自愈 ----------

def _normalize_path_key(path_value: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path_value)))


def _is_pid_alive(pid: int) -> bool:
    """判断指定 PID 的进程是否在系统中存活（Windows 优先使用 OpenProcess + GetExitCodeProcess）。"""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False

    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                err = kernel32.GetLastError()
                # ERROR_ACCESS_DENIED (5) 表示目标进程存在但当前权限无法打开
                return err == 5
            try:
                exit_code = wintypes.DWORD()
                ok = kernel32.GetExitCodeProcess(
                    wintypes.HANDLE(handle), ctypes.byref(exit_code)
                )
                return bool(ok) and exit_code.value == 259
            finally:
                kernel32.CloseHandle(wintypes.HANDLE(handle))
        except Exception as e:
            logger.debug(f"Windows PID 存活检查异常 (pid={pid})，回退 os.kill: {e}")

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _load_journal_entries(jpath: Path) -> list[dict]:
    """容错读取事务日志条目列表；文件不存在或损坏时返回空列表。"""
    if not jpath.exists():
        return []
    try:
        raw = jpath.read_text(encoding="utf-8")
        if not raw.strip():
            return []
        data = json.loads(raw)
        if not isinstance(data, list):
            logger.warning(f"重命名事务日志格式异常（非列表），已忽略: {jpath}")
            return []
        return [item for item in data if isinstance(item, dict)]
    except (OSError, json.JSONDecodeError, ValueError) as e:
        logger.warning(f"读取重命名事务日志失败（已容错跳过）({jpath}): {e}")
        return []


def _save_journal_entries(jpath: Path, entries: list[dict]) -> None:
    """使用同目录临时文件 + os.replace 原子写盘（UTF-8，ensure_ascii=False）。"""
    jpath.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(jpath.parent),
            prefix=f".{jpath.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_name = tf.name
            json.dump(entries, tf, ensure_ascii=False, indent=2)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_name, jpath)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def record_rename_journal(
    task_id: str,
    original_path: Path | str,
    temp_path: Path | str,
    journal_path: Optional[Path | str] = None,
) -> None:
    """
    记录一条伪装包原位重命名事务日志（原子写盘），用于在进程异常崩溃后还原原文件名。
    """
    jpath = Path(journal_path) if journal_path is not None else RENAME_JOURNAL_PATH
    temp_key = _normalize_path_key(temp_path)
    task_id_str = str(task_id)

    with _JOURNAL_LOCK:
        entries = _load_journal_entries(jpath)
        entries = [
            e for e in entries
            if not (
                str(e.get("task_id", "")) == task_id_str
                and _normalize_path_key(e.get("temp_path", "")) == temp_key
            )
        ]
        entries.append(
            {
                "task_id": task_id_str,
                "original_path": str(original_path),
                "temp_path": str(temp_path),
                "pid": os.getpid(),
                "timestamp": time.time(),
            }
        )
        _save_journal_entries(jpath, entries)


def remove_rename_journal(
    task_id: str,
    temp_path: Optional[Path | str] = None,
    journal_path: Optional[Path | str] = None,
) -> None:
    """
    从事务日志中移除匹配 task_id（若提供 temp_path 则同时匹配 temp_path）的记录并原子写回。
    """
    jpath = Path(journal_path) if journal_path is not None else RENAME_JOURNAL_PATH
    task_id_str = str(task_id)
    temp_key = _normalize_path_key(temp_path) if temp_path is not None else None

    with _JOURNAL_LOCK:
        if not jpath.exists():
            return
        entries = _load_journal_entries(jpath)
        remaining: list[dict] = []
        for entry in entries:
            same_task = str(entry.get("task_id", "")) == task_id_str
            if not same_task:
                remaining.append(entry)
                continue
            if temp_key is not None and _normalize_path_key(entry.get("temp_path", "")) != temp_key:
                remaining.append(entry)
        _save_journal_entries(jpath, remaining)


def recover_interrupted_renames(
    journal_path: Optional[Path | str] = None,
    force: bool = False,
) -> int:
    """
    扫描伪装重命名事务日志并自愈异常中断遗留的临时文件名。
    - 日志不存在或损坏时容错返回 0；
    - 当 force=False 且记录属于其他仍在存活的进程时，跳过并保留该记录；
    - 若 temp_path 存在且 original_path 不存在，尝试 os.replace(temp_path, original_path) 还原；
    - 陈旧条目（temp_path 不存在或 original_path 已恢复）自动清理；
    - 原子写回剩余条目，返回成功恢复的文件数。
    """
    jpath = Path(journal_path) if journal_path is not None else RENAME_JOURNAL_PATH

    with _JOURNAL_LOCK:
        if not jpath.exists():
            return 0
        entries = _load_journal_entries(jpath)
        if not entries:
            return 0

        recovered = 0
        remaining: list[dict] = []
        current_pid = os.getpid()

        for entry in entries:
            orig_raw = entry.get("original_path")
            temp_raw = entry.get("temp_path")
            if not orig_raw or not temp_raw:
                continue

            pid = entry.get("pid")
            if (
                not force
                and isinstance(pid, int)
                and not isinstance(pid, bool)
                and pid != current_pid
                and _is_pid_alive(pid)
            ):
                remaining.append(entry)
                continue

            temp_p = Path(temp_raw)
            orig_p = Path(orig_raw)
            task_id = entry.get("task_id", "")

            if temp_p.exists() and not orig_p.exists():
                try:
                    os.replace(str(temp_p), str(orig_p))
                    recovered += 1
                    logger.info(
                        f"伪装重命名事务自愈成功 [{task_id}]: {temp_p} → {orig_p}"
                    )
                except OSError as e:
                    logger.warning(
                        f"伪装重命名事务自愈失败 [{task_id}] ({temp_p} → {orig_p}): {e}"
                    )
                    remaining.append(entry)
            else:
                logger.debug(
                    f"清理陈旧重命名事务条目 [{task_id}]: temp_exists={temp_p.exists()}, orig_exists={orig_p.exists()}"
                )

        _save_journal_entries(jpath, remaining)
        return recovered


class SandboxManager:
    """管理解压任务的沙箱目录及文件准备（类级共享活跃沙箱与跨盘容器视图）。"""

    _lock = threading.RLock()
    _active_sandboxes: dict[str, Path] = {}
    _used_containers: set[Path] = set()

    def __init__(self):
        SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)

    def has_active_sandboxes(self) -> bool:
        """检查当前是否存在正在运行中的活跃任务沙箱（跨实例共享视图）。"""
        with self._lock:
            return bool(self._active_sandboxes)

    # ---------- 沙箱创建 ----------

    def create_sandbox(
        self,
        task_id: str | Path,
        target_dir: Optional[Path | str] = None,
    ) -> Path:
        """
        创建任务专属沙箱目录：
        - 传入 target_dir 时，通过 get_sandbox_dir_for_target() 动态路由至目标同盘隐藏沙箱；
        - 未传 target_dir（默认 None）时，保持原有在 SANDBOX_ROOT 下创建的兼容行为。
        """
        raw_id = str(task_id)
        is_path_like = isinstance(task_id, Path) or (
            os.sep in raw_id
            or "/" in raw_id
            or "\\" in raw_id
            or (len(raw_id) >= 2 and raw_id[1] == ":")
        )
        base_name = Path(task_id).stem if is_path_like else raw_id
        safe_name = self._sanitize_name(base_name) or "unnamed"

        with self._lock:
            if target_dir is not None:
                sandbox = get_sandbox_dir_for_target(target_dir, safe_name)
                if sandbox.parent.name == SANDBOX_CONTAINER_NAME:
                    self._used_containers.add(sandbox.parent.resolve())
                track_key = raw_id
                if track_key in self._active_sandboxes and self._active_sandboxes[track_key] != sandbox:
                    key_counter = 1
                    while f"{track_key}#{key_counter}" in self._active_sandboxes:
                        key_counter += 1
                    track_key = f"{track_key}#{key_counter}"
                self._active_sandboxes[track_key] = sandbox
                logger.info(f"沙箱已创建（同盘路由）: {sandbox}")
                return sandbox

            SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
            sandbox = SANDBOX_ROOT / safe_name
            counter = 1
            while sandbox.exists():
                sandbox = SANDBOX_ROOT / f"{safe_name}_{counter}"
                counter += 1

            sandbox.mkdir(parents=True, exist_ok=False)
            track_key = raw_id
            if track_key in self._active_sandboxes:
                key_counter = 1
                while f"{track_key}#{key_counter}" in self._active_sandboxes:
                    key_counter += 1
                track_key = f"{track_key}#{key_counter}"
            self._active_sandboxes[track_key] = sandbox
            logger.info(f"沙箱已创建: {sandbox}")
            return sandbox

    @staticmethod
    def _sanitize_name(name: str) -> str:
        illegal = r'[<>:"/\\|?*]'
        cleaned = re.sub(illegal, "_", name)
        return cleaned.strip().rstrip(".")

    # ---------- 文件准备（铁律四）----------

    def prepare_file(
        self,
        src_path: str | Path,
        sandbox: Path,
        allow_protected: bool = False,
    ) -> Path:
        src = Path(src_path).resolve()
        if not src.exists():
            raise SandboxError(f"源文件不存在: {src}")

        ext = src.suffix.lower()

        # 终点白名单保护：.apk (及 .exe, .msi) 默认绝对禁止作为压缩包拆解；
        # 仅当用户在 UI 显式执行「纳入待解压」/「重新解压」强制放行时才允许直接尝试。
        if ext in PROTECTED_ENDPOINT_EXTS:
            if not allow_protected:
                raise SandboxError(f"受保护的终点程序文件 ({ext})，禁止作为压缩包解压: {src.name}")
            logger.info(f"用户显式放行受保护终点文件 ({ext}) 进入解压试探: {src.name}")
            return src

        is_known = ext in KNOWN_ARCHIVE_EXTS
        if PART_PATTERN.match(src.name) or is_primary_part(src.name) or is_secondary_volume(src):
            is_known = True

        if is_known:
            logger.debug(f"合法压缩包，无需重命名: {src}")
            return src

        # 伪装包处理：若魔数识别出具体格式则用对应后缀，
        # 若魔数未识别（例如各类图种），直接默认使用 .zip 后缀，保持第一层容错解压能力
        real_ext = detect_archive_type(src) or ".zip"

        dest = sandbox / (src.stem + real_ext)
        logger.info(f"检测到伪装包 ({ext} -> {real_ext})，准备进入沙箱 → {dest}")
        try:
            os.link(src, dest)
            logger.debug(f"通过硬链接准备文件: {dest}")
        except (OSError, AttributeError):
            shutil.copy(src, dest)
            logger.debug(f"通过复制准备文件: {dest}")
        return dest

    # ---------- 暂存目录解套与清理 ----------

    @staticmethod
    def unwrap_temp_dirs(root_dir: Path) -> None:
        """
        清理或解套所有残留的以 _tmp_ 开头的临时目录。
        自底向上（按路径层级由深到浅）遍历：
        - 若为空目录，直接删除；
        - 若非空，将其所有子项原子上移至其 parent 目录（重名追加序号），再删除该空目录。
        """
        if not root_dir.exists() or not root_dir.is_dir():
            return

        tmp_dirs = []
        for dirpath, dirnames, _ in os.walk(str(root_dir)):
            for d in dirnames:
                if d.startswith("_tmp_"):
                    tmp_dirs.append(Path(dirpath) / d)

        # 按层级深度从深到浅排序，优先处理最内层的 _tmp_
        tmp_dirs.sort(key=lambda p: len(p.parts), reverse=True)

        for tmp_dir in tmp_dirs:
            if not tmp_dir.exists() or not tmp_dir.is_dir():
                continue
            parent = tmp_dir.parent
            # 移动所有子项到 parent
            for item in list(tmp_dir.iterdir()):
                dest = ensure_unique_path(parent / item.name)
                try:
                    shutil.move(str(item), str(dest))
                    logger.debug(f"解套 _tmp_ 残留: {item} → {dest}")
                except Exception as e:
                    logger.warning(f"解套 _tmp_ 移动失败 ({item} → {dest}): {e}")
            # 删除空的 _tmp_ 目录
            try:
                shutil.rmtree(str(tmp_dir), ignore_errors=True)
                logger.info(f"提权：已清理暂存目录 '{tmp_dir.name}'")
            except OSError as e:
                logger.warning(f"清理暂存目录失败 ({tmp_dir}): {e}")

    # ---------- 搬运交付（阶段 4.7）----------

    @staticmethod
    def deliver_to_target(
        src_path: str | Path,
        sandbox_dir: Path | str,
        target_dir: Optional[Path | str] = None,
    ) -> str:
        """
        将沙箱 output 目录中的所有内容搬运到用户配置的目标路径。
        同分区优先使用 os.replace() 实现零拷贝原子重命名；跨分区或特殊情况回退 shutil.move。
        防覆盖：同名文件/文件夹自动追加 _1, _2 序号。
        支持传入任务启动时快照的 target_dir（默认 None 时回退实时读取 ConfigManager）。
        返回最终路径绝对字符串。
        """
        src = Path(src_path).resolve()
        sandbox_path = Path(sandbox_dir)
        output_dir = sandbox_path / "output"
        if not output_dir.exists() or not any(output_dir.iterdir()):
            raise SandboxError(f"沙箱 output 目录为空: {output_dir}")

        # 确保送入 deliver_to_target 的只有干净的业务内容（最后防线）
        SandboxManager.unwrap_temp_dirs(output_dir)

        if target_dir is not None:
            target_root = Path(target_dir)
        else:
            from data.config_manager import ConfigManager

            cfg = ConfigManager()
            output_mode = cfg.get("output_mode", "source_directory")
            custom_path = str(cfg.get("custom_output_path", "") or "").strip()
            target_root = (
                Path(custom_path)
                if (output_mode in ("custom", "custom_directory") and custom_path)
                else src.parent
            )
        target_base = target_root / src.stem

        final_target = ensure_unique_path(target_base)
        final_target.mkdir(parents=True, exist_ok=True)

        count = 0
        for item in list(output_dir.iterdir()):
            if item.name in SandboxManager._SYSTEM_FILES or item.name in SYSTEM_METADATA_DIRS:
                continue
            dest = ensure_unique_path(final_target / item.name)
            try:
                os.replace(str(item), str(dest))
                logger.debug(f"零拷贝原子搬运: {item.name} → {dest}")
            except OSError as e:
                logger.debug(f"os.replace 回退至 shutil.move ({item.name} → {dest}): {e}")
                shutil.move(str(item), str(dest))
                logger.debug(f"搬运: {item.name} → {dest}")
            count += 1

        logger.info(f"[交付成功] 文件已移动至: {final_target}（共 {count} 项）")
        return str(final_target.resolve())

    # ---------- 容器提权 ----------

    _SYSTEM_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini", ".localized", "._.DS_Store"})

    @staticmethod
    def promote_content(output_dir: Path) -> None:
        """
        【容器提权阶段】
        1. 清理或解套所有残留的 _tmp_ 目录，消除中间包装壳。
        2. 清理系统元数据目录（如 macOS 的 __MACOSX）与系统隐藏文件 (.DS_Store 等)。
        3. 回收空壳目录。
        """
        if not output_dir.exists() or not output_dir.is_dir():
            return

        # 第一步：解套并清理所有残留的 _tmp_ 目录
        SandboxManager.unwrap_temp_dirs(output_dir)

        # 第二步：清理系统元数据目录（如 __MACOSX）与系统隐藏文件
        for entry in list(output_dir.iterdir()):
            if entry.is_dir() and entry.name in SYSTEM_METADATA_DIRS:
                if robust_rmtree(entry):
                    logger.info(f"提权：已清理系统元数据目录 '{entry.name}'")
                else:
                    logger.warning(f"提权：清理系统元数据目录失败 '{entry.name}'")
            elif entry.name in SandboxManager._SYSTEM_FILES and entry.is_file():
                try:
                    entry.unlink()
                    logger.debug(f"提权：已删除系统文件 '{entry.name}'")
                except OSError:
                    pass

        # 第三步：回收空壳目录
        for entry in list(output_dir.iterdir()):
            if (entry.is_dir()
                    and entry.name not in SandboxManager._SYSTEM_FILES
                    and entry.name not in SYSTEM_METADATA_DIRS):
                try:
                    if not any(entry.iterdir()):
                        entry.rmdir()
                        logger.info(f"提权：已回收空壳目录 '{entry.name}'")
                except OSError as e:
                    logger.warning(f"提权：回收空壳失败 ({entry.name}): {e}")

    def cleanup_sandbox(self, sandbox_dir: Path | str):
        """
        删除整个沙箱目录（仅在搬运成功后或异常清理时调用）。
        若其父目录为 .shellbreaker_sandbox 且此时已空，自动清理该空容器目录。
        """
        sandbox_path = Path(sandbox_dir).resolve()
        if sandbox_path.exists():
            if robust_rmtree(sandbox_path):
                logger.info(f"沙箱已回收: {sandbox_path}")
            else:
                logger.warning(f"沙箱回收失败（存在残留）: {sandbox_path}")

        parent_container = sandbox_path.parent
        _cleanup_empty_sandbox_container(parent_container)

        with self._lock:
            to_remove = [
                k for k, v in self._active_sandboxes.items()
                if Path(v).resolve() == sandbox_path
            ]
            for k in to_remove:
                self._active_sandboxes.pop(k, None)
            if (
                parent_container.name == SANDBOX_CONTAINER_NAME
                and not parent_container.exists()
            ):
                self._used_containers.discard(parent_container.resolve())

    # ---------- 一键清空所有沙箱 ----------

    def clean_all(self) -> int:
        """
        清理所有非活跃残留沙箱（涵盖默认 SANDBOX_ROOT 及已使用的跨盘 .shellbreaker_sandbox 容器），
        严禁删除 _active_sandboxes 中正在运行的活跃任务沙箱，并在清理后回收空跨盘容器。
        """
        with self._lock:
            active_resolved = {
                Path(p).resolve() for p in self._active_sandboxes.values()
            }
            containers = list(self._used_containers)

        removed = 0
        cleaned_paths: set[Path] = set()

        # 1. 清理跨盘 .shellbreaker_sandbox 容器中的非活跃残留子项并回收空容器
        for container in containers:
            try:
                if container.exists() and container.is_dir():
                    for child in list(container.iterdir()):
                        resolved_child = child.resolve()
                        if resolved_child in active_resolved or resolved_child in cleaned_paths:
                            continue
                        if child.is_dir():
                            if robust_rmtree(child):
                                removed += 1
                                cleaned_paths.add(resolved_child)
                                logger.info(f"跨盘沙箱已清理: {child}")
                            else:
                                logger.warning(f"清理跨盘沙箱失败 ({child})")
                    _cleanup_empty_sandbox_container(container)
            except OSError as e:
                logger.warning(f"清理跨盘沙箱容器失败 ({container}): {e}")
            if not container.exists():
                with self._lock:
                    if not any(
                        Path(p).resolve().parent == container
                        for p in self._active_sandboxes.values()
                    ):
                        self._used_containers.discard(container)

        # 2. 清理默认 SANDBOX_ROOT 下的非活跃残留子项
        if SANDBOX_ROOT.exists():
            for child in list(SANDBOX_ROOT.iterdir()):
                resolved_child = child.resolve()
                if resolved_child in active_resolved or resolved_child in cleaned_paths:
                    continue
                try:
                    if child.is_dir():
                        if robust_rmtree(child):
                            removed += 1
                            cleaned_paths.add(resolved_child)
                            logger.info(f"沙箱已清理: {child}")
                        else:
                            logger.warning(f"清理沙箱失败 ({child})")
                except OSError as e:
                    logger.warning(f"清理沙箱失败 ({child}): {e}")
        return removed

    # ---------- 分卷分析与回收站 ----------

    @staticmethod
    def is_primary_part(filename: str) -> bool:
        return is_primary_part(filename)

    @staticmethod
    def is_secondary_volume(
        filename: Union[str, Path],
        siblings: Optional[Sequence[Union[os.DirEntry, Path]]] = None,
    ) -> bool:
        return is_secondary_volume(filename, siblings=siblings)

    @staticmethod
    def get_part_group(src_path: str | Path) -> list[Path]:
        return get_part_group(src_path)

    @staticmethod
    def check_volume_completeness(
        file_path: Union[str, Path],
        siblings: Optional[Sequence[Union[os.DirEntry, Path]]] = None,
    ) -> tuple[bool, list[str]]:
        return check_volume_completeness(file_path, siblings=siblings)

    @staticmethod
    def send_to_recycle_bin(file_path: Path | str) -> bool:
        return send_to_recycle_bin(file_path)