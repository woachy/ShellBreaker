"""单次目录扫描使用的分卷预检快照，不用于删除源文件。"""
import os
import re
from collections.abc import Iterable
from itertools import islice
from pathlib import Path


_PART = re.compile(r"(.*)\.part(\d+)\.rar", re.I)
_COMPOUND = re.compile(r"(.*\.(?:7z|zip|rar|tar))\.(\d+)", re.I)
_NUMERIC = re.compile(r"(.*)\.(\d{3,})")
_CLASSIC = re.compile(r"(.*)\.(?:([rz])(\d{2,})|(rar|zip))", re.I)
_MAX_MISSING_LABELS = 128


def parse_volume_name(name: str) -> tuple[str, str, str] | None:
    """返回卷族、文件名前缀及原始序号。通用数字卷仅同宽时归组。"""
    if match := _PART.fullmatch(name):
        return "part", match[1].lower(), match[2]
    if match := _COMPOUND.fullmatch(name):
        return "split", match[1].lower(), match[2]
    if match := _NUMERIC.fullmatch(name):
        return "numeric", match[1].lower(), match[2]
    if match := _CLASSIC.fullmatch(name):
        return (match[2] or match[4][0]).lower(), match[1].lower(), match[3] or ""
    return None


def has_duplicate_volume_number(parts: Iterable[Path]) -> bool:
    """仅供清理核验。编号可以自然进位，但同组不能有两个编号相同的文件。"""
    seen = set()
    for part in parts:
        parsed = parse_volume_name(part.name)
        if parsed is None or not parsed[2]:
            continue  # 经典 .zip/.rar 主文件不占用 .z01/.r00 的卷号
        kind, base, digits = parsed
        key = kind, base, int(digits)
        if key in seen:
            return True
        seen.add(key)
    return False


class VolumeIndex(list):
    """兼容 siblings 列表接口。只接收已确认的文件，构建后只读。"""

    def __init__(self, files: Iterable[Path | os.DirEntry]):
        super().__init__(files)
        self.names: set[str] = set()
        self._groups: dict[tuple[str, str, int], set[int]] = {}
        self._padding: dict[tuple[str, str, int], int] = {}
        for entry in self:
            self.names.add(entry.name.lower())
            parsed = parse_volume_name(entry.name)
            if parsed is None:
                continue
            kind, base, digits = parsed
            if digits:
                width = len(digits) if kind == "numeric" else 0
                key = kind, base, width
                self._groups.setdefault(key, set()).add(int(digits))
                if len(digits) > 1 and digits.startswith("0"):
                    self._padding[key] = max(self._padding.get(key, 0), len(digits))

    def check(self, name: str) -> tuple[bool, list[str]]:
        parsed = parse_volume_name(name)
        if parsed is None:
            return True, []
        kind, base, digits = parsed
        width = len(digits) if kind == "numeric" else 0
        key = kind, base, width
        numbers = self._groups.get(key)
        if not numbers:
            return True, []

        missing = []
        prefix = ""
        if kind == "numeric":
            primary = "1".zfill(width)
            if f"{base}.{primary}" not in self.names:
                return True, []
        elif kind in ("r", "z"):
            main = "rar" if kind == "r" else "zip"
            if f"{base}.{main}" not in self.names:
                missing.append(main)
            width = 2
            prefix = kind
        else:
            prefix = "part" if kind == "part" else ""
            width = self._padding.get(key, 0 if kind == "part" else len(digits))
        first = 0 if kind == "r" else 1
        # 异常长序号不应导致按最大序号分配内存或生成超长 UI 文案。
        gaps = (
            f"{prefix}{n:0{width}d}"
            for n in range(first, max(numbers) + 1)
            if n not in numbers
        )
        missing.extend(islice(gaps, _MAX_MISSING_LABELS - len(missing)))
        if next(gaps, None) is not None:
            missing.append("…")
        return not missing, missing
