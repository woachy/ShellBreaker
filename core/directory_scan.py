"""目录遍历只产生扫描结果，由调用方决定何时提交。"""
import logging
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from core.sandbox import SANDBOX_CONTAINER_NAME, check_volume_completeness, is_secondary_volume
from core.volumes import VolumeIndex

logger = logging.getLogger("ShellBreaker.Scan")

# 递归扫描目标后缀：标准压缩包 + 常见伪装后缀（白名单）+ 分卷首卷
SCAN_TARGET_EXTS = frozenset({
    # 标准压缩包
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".lz4", ".zst", ".001",
    # 伪装后缀
    ".mp4", ".jpg", ".png", ".pdf",
})


@dataclass(frozen=True, slots=True)
class ScanResult:
    path: Path
    index: VolumeIndex
    status: str = ""
    remark: str = ""


def discover_files(
    directory: Path, remaining_depth: int, cancel: Event, too_small: Callable[[str], bool],
) -> Iterator[ScanResult]:
    if remaining_depth < 0 or cancel.is_set():
        return
    files, folders = [], []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if cancel.is_set():
                    return
                if entry.name == SANDBOX_CONTAINER_NAME:
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        files.append(Path(entry.path))
                    elif entry.is_dir(follow_symlinks=False):
                        folders.append(Path(entry.path))
                except OSError:
                    continue
    except OSError:
        logger.warning("无法读取目录 %s", directory, exc_info=True)
        return

    index = VolumeIndex(sorted(files, key=lambda p: p.name))
    for file in index:
        if cancel.is_set():
            return
        secondary = is_secondary_volume(file, siblings=index)
        if not secondary and file.suffix.lower() not in SCAN_TARGET_EXTS:
            continue
        try:
            path = file.absolute()
            if secondary:
                yield ScanResult(path, index, "已跳过(非首卷分卷)", "由首卷统一解压")
            elif too_small(str(path)):
                yield ScanResult(path, index, "已跳过(文件过小)")
            else:
                complete, missing = check_volume_completeness(file, siblings=index)
                if complete:
                    yield ScanResult(path, index)
                else:
                    labels = ", ".join(missing)
                    yield ScanResult(path, index, f"失败(缺失分卷: {labels})",
                                     f"检测到分卷不完整，缺少: {labels}")
        except (OSError, RuntimeError):
            logger.warning("无法读取文件 %s", file, exc_info=True)

    for folder in sorted(folders, key=lambda p: p.name):
        if cancel.is_set():
            return
        yield from discover_files(folder, remaining_depth - 1, cancel, too_small)
