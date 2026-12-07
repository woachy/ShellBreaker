"""
解压历史记录管理器 — 读写 data/history.json。
仅收录真正执行过的终态记录，支持关键词过滤、容量上限截断与原子持久化。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("ShellBreaker.HistoryManager")

MAX_HISTORY_ENTRIES = 500

if getattr(sys, "frozen", False):
    HISTORY_PATH = Path(sys.executable).parent / "data" / "history.json"
else:
    HISTORY_PATH = Path(__file__).resolve().parent / "history.json"

_SEARCH_FIELDS = ("filename", "src_path", "dest_path", "engine", "status", "remark")


def _replace_with_retry(src: Path, dst: Path) -> None:
    """原子替换文件，带 3 次短退避重试 (0.02s, 0.05s) 以抵御 Windows 杀软瞬时占用锁。"""
    delays = (0.02, 0.05)
    for attempt in range(len(delays) + 1):
        try:
            os.replace(src, dst)
            return
        except OSError:
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def _normalize_record(raw: dict[str, Any]) -> dict[str, Any]:
    """归一化单条历史记录字典，确保所有预期键存在且类型合法。"""
    return {
        "id": str(raw.get("id", "") or ""),
        "timestamp": str(raw.get("timestamp", "") or ""),
        "filename": str(raw.get("filename", "") or ""),
        "src_path": str(raw.get("src_path", "") or ""),
        "dest_path": str(raw.get("dest_path", "") or ""),
        "engine": str(raw.get("engine", "") or ""),
        "status": str(raw.get("status", "") or ""),
        "remark": str(raw.get("remark", "") or ""),
        "layers": _safe_int(raw.get("layers", 0), 0),
    }


def _is_recordable_status(status: str) -> bool:
    """铁律守卫：仅允许真正执行过的终态入库（成功 / 失败* / 已中止），含跳过或非终态一律拒收。"""
    if not status or "跳过" in status:
        return False
    return status == "成功" or status.startswith("失败") or status == "已中止"


class HistoryManager:
    """解压历史记录管理器，提供线程安全读写、搜索与原子持久化。"""

    def __init__(self, history_path: Optional[Path | str] = None):
        self._custom_path: Optional[Path] = (
            Path(history_path) if history_path is not None else None
        )
        self._lock = threading.RLock()
        self._records: list[dict[str, Any]] = []
        self._loaded = False
        self._loaded_path: Optional[Path] = None
        self._file_stat: Optional[tuple[str, int, int]] = None

    def _get_path(self) -> Path:
        if self._custom_path is not None:
            return self._custom_path
        return HISTORY_PATH

    def _ensure_loaded(self) -> Path:
        """确保内存缓存与目标路径磁盘状态同步；未传自定义路径时动态跟随模块级 HISTORY_PATH。"""
        with self._lock:
            target = self._get_path()
            if not self._loaded or self._loaded_path != target:
                self._load_from_path(target)
                return target

            if target.exists():
                try:
                    st = target.stat()
                    cur_stat = (str(target), st.st_mtime_ns, st.st_size)
                except OSError:
                    cur_stat = None
                if cur_stat != self._file_stat:
                    self._load_from_path(target)
            elif self._file_stat is not None:
                self._records = []
                self._file_stat = None
            return target

    def _load_from_path(self, target: Path) -> None:
        """从指定路径加载历史记录，JSON 损坏时备份并自愈为空列表。"""
        self._loaded_path = target
        if not target.exists():
            self._records = []
            self._file_stat = None
            self._loaded = True
            return

        current_stat: Optional[tuple[str, int, int]] = None
        try:
            st = target.stat()
            current_stat = (str(target), st.st_mtime_ns, st.st_size)
        except OSError:
            current_stat = None

        try:
            with open(target, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, list):
                raise ValueError("history.json 顶层结构必须为 JSON 数组")
            self._records = [
                _normalize_record(item)
                for item in raw
                if isinstance(item, dict)
            ][:MAX_HISTORY_ENTRIES]
            self._file_stat = current_stat
            self._loaded = True
        except (json.JSONDecodeError, ValueError) as e:
            backup_path = target.with_name(
                f"{target.name}.corrupt.{int(time.time())}.bak"
            )
            try:
                shutil.copy2(target, backup_path)
                logger.warning(
                    f"history.json 损坏 ({e})，已备份原文件至 {backup_path} 并自愈为空列表"
                )
            except OSError as bak_err:
                logger.warning(
                    f"history.json 损坏 ({e})，备份失败 ({bak_err})，自愈为空列表"
                )
            self._records = []
            self._loaded = True
            try:
                self._save_records(target, self._records)
            except OSError as heal_err:
                logger.warning(f"history.json 自愈写盘失败: {heal_err}")
                self._file_stat = current_stat
        except OSError as e:
            logger.warning(f"history.json 读取异常 ({e})，降级为空列表")
            self._records = []
            self._file_stat = None
            self._loaded = True

    def _save_records(self, target: Path, records: list[dict[str, Any]]) -> None:
        """同目录临时文件 + fsync + 重试 os.replace 原子写盘（UTF-8 + ensure_ascii=False）。"""
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix=f"{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as f:
                tmp_path = Path(f.name)
                json.dump(records, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            _replace_with_retry(tmp_path, target)
            tmp_path = None
            try:
                st = target.stat()
                self._file_stat = (str(target), st.st_mtime_ns, st.st_size)
            except OSError:
                self._file_stat = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def add_record(
        self,
        *,
        filename: str,
        src_path: str,
        dest_path: str = "",
        engine: str = "",
        status: str,
        remark: str = "",
        layers: int = 0,
    ) -> Optional[dict]:
        """添加一条历史记录（仅限真正执行过的终态），头插截断并原子写盘。"""
        status_str = str(status or "")
        if not _is_recordable_status(status_str):
            return None

        record = {
            "id": uuid.uuid4().hex[:12],
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "filename": str(filename or ""),
            "src_path": str(src_path or ""),
            "dest_path": str(dest_path or ""),
            "engine": str(engine or ""),
            "status": status_str,
            "remark": str(remark or ""),
            "layers": _safe_int(layers, 0),
        }

        with self._lock:
            target = self._ensure_loaded()
            new_records = [record] + self._records
            if len(new_records) > MAX_HISTORY_ENTRIES:
                new_records = new_records[:MAX_HISTORY_ENTRIES]
            self._save_records(target, new_records)
            self._records = new_records
            self._loaded = True
            self._loaded_path = target
            return dict(record)

    def get_records(self, query: str = "") -> list[dict]:
        """获取历史记录副本列表；query 非空时按大小写不敏感子串匹配关键字段。"""
        q = str(query or "").strip().lower()
        with self._lock:
            self._ensure_loaded()
            if not q:
                return [dict(item) for item in self._records]
            return [
                dict(item)
                for item in self._records
                if any(q in str(item.get(field, "")).lower() for field in _SEARCH_FIELDS)
            ]

    def remove_record(self, record_id: str) -> bool:
        """按 id 删除单条历史记录并立即原子保存。"""
        rid = str(record_id or "")
        if not rid:
            return False
        with self._lock:
            target = self._ensure_loaded()
            new_records = [item for item in self._records if item.get("id") != rid]
            if len(new_records) == len(self._records):
                return False
            self._save_records(target, new_records)
            self._records = new_records
            return True

    def clear_all(self) -> None:
        """清空全部历史记录并原子保存。"""
        with self._lock:
            target = self._get_path()
            self._save_records(target, [])
            self._records = []
            self._loaded = True
            self._loaded_path = target
