"""
多线程任务调度器 — 阶段 4.5 / 5.0：解耦架构，委托管线处理解压
"""
import os
import logging
import time
import uuid
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, Future, wait as futures_wait
from typing import Any, Optional

from PySide6.QtCore import QObject, Signal

from core.exceptions import EngineNotFoundError
from core.sandbox import (
    SANDBOX_CONTAINER_NAME,
    SandboxManager,
    check_volume_completeness,
    is_primary_part,
    is_secondary_volume,
)
from core.engine import (
    EngineType,
    BaseEngine,
    discover_engine,
    create_engine,
    create_engine_by_type,
    get_engine_display_name,
)
from data.password_manager import PasswordManager
from data.config_manager import ConfigManager
from core.pipeline import (
    ExtractionPipeline,
    MAX_NEST_DEPTH,
    NESTED_ARCHIVE_EXTS,
    BLIND_EXTRACT_EXTS,
)

logger = logging.getLogger("ShellBreaker.TaskQueue")

# 递归扫描目标后缀：标准压缩包 + 常见伪装后缀（白名单）+ 分卷首卷
SCAN_TARGET_EXTS = frozenset({
    # 标准压缩包
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".lz4", ".zst", ".001",
    # 伪装后缀
    ".mp4", ".jpg", ".png", ".pdf",
})

_UNSET = object()


def _call_is_secondary_volume(path: Path, siblings: Optional[list[Path]] = None) -> bool:
    """兼容调用 is_secondary_volume(path_or_name, siblings=...)。"""
    try:
        if siblings is not None:
            return bool(is_secondary_volume(path, siblings=siblings))
        return bool(is_secondary_volume(path))
    except TypeError:
        return bool(is_secondary_volume(path.name))


def _call_check_volume_completeness(
    path: Path, siblings: Optional[list[Path]] = None
) -> tuple[bool, list[str]]:
    """兼容调用 check_volume_completeness(file_path, siblings=...)。"""
    if siblings is not None:
        try:
            return check_volume_completeness(path, siblings=siblings)
        except TypeError:
            pass
    return check_volume_completeness(path)


class TaskQueue(QObject):
    """
    多线程解压任务调度器。
    负责任务并发控制、线程池生命周期、目录递归扫描、用户密码交互协调。
    核心解压逻辑委托给 ExtractionPipeline 处理。
    """

    task_status_changed = Signal(str, str, str, str, str)  # (task_id, filename, status, engine, remark)
    task_progress = Signal(str, str)                        # (task_id, status_text)
    password_needed = Signal(str, str)                      # (task_id, archive_basename)
    password_wrong = Signal(str)                            # (task_id) — 密码错误，通知 UI 重新输入
    task_registered = Signal(str, str)                      # (task_id, src_path)
    task_layer_progress = Signal(str, int, int, str)        # (task_id, current_percent, completed_count, status_text)
    nested_limit_reached = Signal(str, str, int)            # (task_id, filename, total_extract_count)

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._config = ConfigManager()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._max_workers: int = 0
        self._futures: dict[Future, str] = {}
        self._running = False

        self._sandbox = SandboxManager()
        self._pwd_mgr = PasswordManager()
        self._engine: Optional[BaseEngine] = None
        self._engine_type: Optional[EngineType] = None
        self._engine_name: str = ""

        self._password_events: dict[str, threading.Event] = {}
        self._supplied_passwords: dict[str, Optional[str]] = {}
        self._nested_confirm_events: dict[str, threading.Event] = {}
        self._nested_confirm_choices: dict[str, str] = {}
        self._aborted_tasks: set[str] = set()
        self._active_task_engines: dict[str, BaseEngine] = {}
        self._task_filenames: dict[str, str] = {}
        self._task_src_paths: dict[str, str] = {}
        self._task_engine_overrides: dict[str, EngineType] = {}
        self._task_output_overrides: dict[str, str] = {}
        self._task_allow_protected: set[str] = set()
        self._pending_confirm_tasks: dict[str, dict] = {}
        self._lock = threading.RLock()

    # ---------- 生命周期 ----------

    def start(self):
        with self._lock:
            if self._running:
                return
            max_w = max(1, int(self._config.get("max_workers", 2)))
            self._executor = ThreadPoolExecutor(max_workers=max_w)
            self._max_workers = max_w
            self._running = True
        # 预热引擎
        self._ensure_engine()
        logger.info(f"任务调度器已启动，最大并发: {max_w}，引擎: {self._engine_name}")

    def shutdown(self, wait: bool = True, timeout: float = 1.5):
        with self._lock:
            self._running = False
            for tid, evt in list(self._password_events.items()):
                self._supplied_passwords[tid] = None
                evt.set()
            for tid, evt in list(self._nested_confirm_events.items()):
                self._nested_confirm_choices[tid] = "cancel"
                evt.set()
            executor = self._executor
            self._executor = None
            self._max_workers = 0
            active_futures = [f for f in self._futures.keys() if not f.done()]

        if executor:
            if wait:
                not_done: set[Future] = set()
                if active_futures:
                    _, not_done = futures_wait(
                        active_futures, timeout=max(0.0, float(timeout))
                    )
                if not_done:
                    logger.warning(
                        f"任务调度器关闭等待超时 ({timeout}s)，仍有 {len(not_done)} 个任务未退出，转为非阻塞关闭"
                    )
                    executor.shutdown(wait=False, cancel_futures=True)
                else:
                    executor.shutdown(wait=True, cancel_futures=False)
            else:
                executor.shutdown(wait=False, cancel_futures=True)
        logger.info("任务调度器已关闭")

    def reload_config(self):
        """从 config.json 重新读取并发数与引擎配置；仅在 max_workers 实际变化时温和替换线程池。"""
        max_w = max(1, int(self._config.get("max_workers", 2)))
        old_executor: Optional[ThreadPoolExecutor] = None
        with self._lock:
            self._engine = None  # 强制下次重新发现引擎
            self._engine_type = None
            self._engine_name = ""
            if self._executor is not None and max_w != self._max_workers:
                old_executor = self._executor
                self._executor = ThreadPoolExecutor(max_workers=max_w)
                self._max_workers = max_w
            elif self._executor is None and self._running:
                self._executor = ThreadPoolExecutor(max_workers=max_w)
                self._max_workers = max_w
        if old_executor is not None:
            # 不使用 cancel_futures=True，让旧队列中已排队的任务自然跑完，避免 UI 永久卡死在"排队中"
            old_executor.shutdown(wait=False)
        self._ensure_engine()
        logger.info(f"调度器已重载配置，并发: {max_w}，引擎: {self._engine_name}")

    def get_task_src_path(self, task_id: str) -> str:
        """获取任务对应的原始文件路径。"""
        with self._lock:
            return self._task_src_paths.get(task_id, "")

    # ---------- 引擎 ----------

    def _ensure_engine(self):
        """柔性引擎初始化：找不到引擎时不崩溃，仅记录警告。"""
        if self._engine is not None:
            return
        with self._lock:
            if self._engine is not None:
                return
            engine_type, exe_path = discover_engine()
            self._engine_type = engine_type
            self._engine_name = get_engine_display_name(engine_type)
            self._engine = create_engine(exe_path, engine_type)
            if self._engine is None:
                logger.warning("引擎未配置，任务将无法执行。请前往全局设置手动选择引擎路径。")

    # ---------- 任务提交 ----------

    def submit(self, src_path: str) -> Optional[str]:
        """提交单文件任务。返回 task_id 供 UI 层创建表格行。
        注意：不在此处发射"排队中"信号——由 UI 层在插入表格行时一并设置初始状态。"""
        if not self._running:
            self.start()
        file_path = Path(src_path)
        file_name = os.path.basename(src_path)
        from core.sandbox import PART_PATTERN
        if _call_is_secondary_volume(file_path):
            logger.info(f"跳过非主分卷: {src_path}")
            return None
        if not is_primary_part(file_name):
            if PART_PATTERN.match(file_name):
                logger.info(f"跳过非主分卷: {src_path}")
                return None

        task_id = str(uuid.uuid4())[:8]
        src_str = str(file_path)
        with self._lock:
            self._aborted_tasks.discard(task_id)
            self._task_filenames[task_id] = file_name
            self._task_src_paths[task_id] = src_str
            if self._engine:
                self._engine.reset_abort(task_id)
        self.task_registered.emit(task_id, src_str)

        # 分卷连续性入队预检：检测到断号直接终态失败，不提交线程池
        is_complete, missing = _call_check_volume_completeness(file_path)
        if not is_complete:
            missing_str = ", ".join(missing)
            logger.warning(f"分卷不完整，拒绝入队 [id={task_id}]: {src_str} (缺少: {missing_str})")
            self.task_status_changed.emit(
                task_id,
                file_path.name,
                f"失败(缺失分卷: {missing_str})",
                self._engine_name or "",
                f"检测到分卷不完整，缺少: {missing_str}",
            )
            return task_id

        logger.info(f"任务已提交 [id={task_id}]: {src_path}")
        with self._lock:
            future = self._executor.submit(self._process_task, task_id, src_str)
            self._futures[future] = task_id
        future.add_done_callback(self._on_task_done)
        return task_id

    def _get_effective_engine_name(self, task_id: str) -> str:
        """获取单任务生效引擎显示名（优先任务级引擎覆写，否则回退默认引擎）。"""
        with self._lock:
            override = self._task_engine_overrides.get(task_id)
        if override is not None:
            return get_engine_display_name(override)
        self._ensure_engine()
        with self._lock:
            return self._engine_name or ""

    @staticmethod
    def _normalize_output_override(output_dir_override: Optional[str]) -> Optional[str]:
        if output_dir_override is None:
            return None
        cleaned = str(output_dir_override).strip()
        return cleaned or None

    @staticmethod
    def _build_pending_remark(output_dir_override: Optional[str]) -> str:
        return f"预设输出至: {output_dir_override}" if output_dir_override else "等待确认开始"

    def submit_existing(
        self,
        task_id: str,
        src_path: str,
        *,
        siblings: Optional[list[Path]] = None,
        defer_start: bool = False,
        engine_override: Optional[EngineType] = None,
        output_dir_override: Optional[str] = None,
        allow_protected: bool = False,
    ) -> None:
        """使用已生成的 task_id 提交任务（支持单任务引擎/输出覆写、待开始延迟确认与显式放行）。"""
        if not defer_start and not self._running:
            self.start()
        file_path = Path(src_path)
        file_name = os.path.basename(src_path)
        src_str = str(file_path)
        clean_output = self._normalize_output_override(output_dir_override)

        with self._lock:
            prev_src = self._task_src_paths.get(task_id)
            self._aborted_tasks.discard(task_id)
            self._task_filenames[task_id] = file_name
            self._task_src_paths[task_id] = src_str
            if engine_override is not None:
                self._task_engine_overrides[task_id] = engine_override
            else:
                self._task_engine_overrides.pop(task_id, None)
            if clean_output is not None:
                self._task_output_overrides[task_id] = clean_output
            else:
                self._task_output_overrides.pop(task_id, None)
            if allow_protected:
                self._task_allow_protected.add(task_id)
            else:
                self._task_allow_protected.discard(task_id)
            if not defer_start:
                self._pending_confirm_tasks.pop(task_id, None)
            if self._engine:
                self._engine.reset_abort(task_id)
        if prev_src != src_str:
            self.task_registered.emit(task_id, src_str)

        effective_engine_name = self._get_effective_engine_name(task_id)

        # 分卷连续性入队预检：检测到断号直接终态失败，不提交线程池
        is_complete, missing = _call_check_volume_completeness(file_path, siblings=siblings)
        if not is_complete:
            with self._lock:
                self._pending_confirm_tasks.pop(task_id, None)
            missing_str = ", ".join(missing)
            logger.warning(f"分卷不完整，拒绝入队 [id={task_id}]: {src_str} (缺少: {missing_str})")
            self.task_status_changed.emit(
                task_id,
                file_path.name,
                f"失败(缺失分卷: {missing_str})",
                effective_engine_name,
                f"检测到分卷不完整，缺少: {missing_str}",
            )
            return

        if defer_start:
            with self._lock:
                self._pending_confirm_tasks[task_id] = {
                    "src_path": src_str,
                    "siblings": list(siblings) if siblings is not None else None,
                }
            remark = self._build_pending_remark(clean_output)
            logger.info(f"任务进入待开始队列 [id={task_id}]: {src_path}")
            self.task_status_changed.emit(
                task_id,
                file_name,
                "待开始",
                effective_engine_name,
                remark,
            )
            return

        logger.info(f"任务已提交 [id={task_id}]: {src_path}")
        with self._lock:
            future = self._executor.submit(self._process_task, task_id, src_str)
            self._futures[future] = task_id
        future.add_done_callback(self._on_task_done)

    # ---------- 待开始确认与单任务覆写管理 ----------

    def set_task_overrides(
        self,
        task_id: str,
        *,
        engine_override: Any = _UNSET,
        output_dir_override: Any = _UNSET,
    ) -> None:
        """设置或清除单任务引擎/输出路径覆写；若任务仍在待开始队列中则实时刷新其状态行。"""
        with self._lock:
            if engine_override is not _UNSET:
                if engine_override is None:
                    self._task_engine_overrides.pop(task_id, None)
                else:
                    self._task_engine_overrides[task_id] = engine_override
            if output_dir_override is not _UNSET:
                clean_out = self._normalize_output_override(output_dir_override)
                if clean_out is not None:
                    self._task_output_overrides[task_id] = clean_out
                else:
                    self._task_output_overrides.pop(task_id, None)
            is_pending = task_id in self._pending_confirm_tasks
            fname = self._task_filenames.get(task_id, "")
            cur_out = self._task_output_overrides.get(task_id)

        if is_pending:
            eff_eng = self._get_effective_engine_name(task_id)
            remark = self._build_pending_remark(cur_out)
            self.task_status_changed.emit(task_id, fname, "待开始", eff_eng, remark)

    def get_task_overrides(self, task_id: str) -> tuple[Optional[EngineType], Optional[str]]:
        """返回指定任务的 (engine_override, output_dir_override)。"""
        with self._lock:
            return (
                self._task_engine_overrides.get(task_id),
                self._task_output_overrides.get(task_id),
            )

    def is_pending_confirm(self, task_id: str) -> bool:
        """判断任务是否处于待开始确认队列。"""
        with self._lock:
            return task_id in self._pending_confirm_tasks

    def pending_confirm_count(self) -> int:
        """返回当前待开始确认队列中的任务数量。"""
        with self._lock:
            return len(self._pending_confirm_tasks)

    def remove_pending_task(self, task_id: str) -> bool:
        """从待开始队列及单任务覆写字典中移除指定任务。"""
        with self._lock:
            existed = self._pending_confirm_tasks.pop(task_id, None) is not None
            self._task_engine_overrides.pop(task_id, None)
            self._task_output_overrides.pop(task_id, None)
            self._task_allow_protected.discard(task_id)
            return existed

    def confirm_pending_tasks(self, task_ids: Optional[list[str]] = None) -> int:
        """按入队顺序弹出指定或全部待开始任务，发射'排队中'状态并提交到线程池执行。"""
        if not self._running:
            self.start()

        target_set = set(task_ids) if task_ids is not None else None
        to_start: list[tuple[str, dict, str, Optional[str]]] = []

        with self._lock:
            ordered_ids = list(self._pending_confirm_tasks.keys())
            for tid in ordered_ids:
                if target_set is not None and tid not in target_set:
                    continue
                info = self._pending_confirm_tasks.pop(tid)
                fname = self._task_filenames.get(tid) or os.path.basename(info["src_path"])
                cur_out = self._task_output_overrides.get(tid)
                to_start.append((tid, info, fname, cur_out))

        started = 0
        for tid, info, fname, cur_out in to_start:
            src_str = info["src_path"]
            eff_eng = self._get_effective_engine_name(tid)
            remark = f"预设输出至: {cur_out}" if cur_out else ""
            with self._lock:
                self._aborted_tasks.discard(tid)
                if self._engine:
                    self._engine.reset_abort(tid)
            self.task_status_changed.emit(tid, fname, "排队中", eff_eng, remark)
            with self._lock:
                future = self._executor.submit(self._process_task, tid, src_str)
                self._futures[future] = tid
            future.add_done_callback(self._on_task_done)
            started += 1
            logger.info(f"待开始任务已确认启动 [id={tid}]: {src_str}")

        return started

    # ---------- 递归扫描（阶段 4.9）----------

    def scan_directory(self, dir_path: str, *, defer_start: bool = False):
        """
        递归扫描文件夹，将符合条件的压缩包/伪装文件提交到解压队列。
        深度控制由 config.json 中的 max_scan_depth 决定。
        """
        max_depth = int(self._config.get("max_scan_depth", 4))
        logger.info(f"开始递归扫描文件夹（最大深度={max_depth}, defer_start={defer_start}）: {dir_path}")
        count = self._scan_dir_recursive(
            Path(dir_path), depth=0, max_depth=max_depth, defer_start=defer_start
        )
        logger.info(f"递归扫描完成，共发现 {count} 个目标文件")

    def _scan_dir_recursive(
        self,
        directory: Path,
        depth: int,
        max_depth: int,
        *,
        defer_start: bool = False,
    ) -> int:
        if depth > max_depth:
            logger.debug(f"深度 {depth} 超过上限 {max_depth}，跳过: {directory}")
            return 0

        if not directory.is_dir():
            return 0

        count = 0
        try:
            with os.scandir(directory) as it:
                dir_entries = sorted(list(it), key=lambda e: e.name)
        except (PermissionError, OSError):
            logger.warning(f"无访问权限，跳过目录: {directory}")
            return 0

        file_entries: list[Path] = []
        subdir_entries: list[Path] = []
        for de in dir_entries:
            if de.name == SANDBOX_CONTAINER_NAME:
                continue
            try:
                if de.is_file():
                    file_entries.append(Path(de.path))
                elif de.is_dir(follow_symlinks=False):
                    subdir_entries.append(Path(de.path))
            except OSError:
                continue

        for entry in file_entries:
            ext = entry.suffix.lower()
            is_sec = _call_is_secondary_volume(entry, siblings=file_entries)
            if ext in SCAN_TARGET_EXTS or is_sec:
                src_str = str(entry.resolve())
                # 分卷检查：若为非首卷分卷，直接跳过并展示状态
                if is_sec:
                    task_id = str(uuid.uuid4())[:8]
                    with self._lock:
                        self._task_filenames[task_id] = entry.name
                        self._task_src_paths[task_id] = src_str
                    self.task_registered.emit(task_id, src_str)
                    self.task_status_changed.emit(task_id, entry.name, "已跳过(非首卷分卷)", self._engine_name, "由首卷统一解压")
                    logger.info(f"[递归扫描] 非首卷分卷，跳过: {entry.name}")
                    count += 1
                    continue
                # 大小预检查
                if self._is_file_too_small(src_str):
                    task_id = str(uuid.uuid4())[:8]
                    with self._lock:
                        self._task_filenames[task_id] = entry.name
                        self._task_src_paths[task_id] = src_str
                    self.task_registered.emit(task_id, src_str)
                    self.task_status_changed.emit(task_id, entry.name, "已跳过(文件过小)", self._engine_name, "")
                    logger.info(f"[递归扫描] 文件过小，跳过: {entry.name} ({os.path.getsize(src_str)} bytes)")
                    count += 1
                    continue
                # 分卷连续性预检查（复用当前目录快照 siblings，O(N)）
                is_complete, missing = _call_check_volume_completeness(entry, siblings=file_entries)
                if not is_complete:
                    task_id = str(uuid.uuid4())[:8]
                    with self._lock:
                        self._task_filenames[task_id] = entry.name
                        self._task_src_paths[task_id] = src_str
                    self.task_registered.emit(task_id, src_str)
                    missing_str = ", ".join(missing)
                    self.task_status_changed.emit(
                        task_id,
                        entry.name,
                        f"失败(缺失分卷: {missing_str})",
                        self._engine_name or "",
                        f"检测到分卷不完整，缺少: {missing_str}",
                    )
                    logger.warning(f"[递归扫描] 分卷不完整，跳过入队: {entry.name} (缺少: {missing_str})")
                    count += 1
                    continue
                task_id = str(uuid.uuid4())[:8]
                with self._lock:
                    self._task_filenames[task_id] = entry.name
                    self._task_src_paths[task_id] = src_str
                self.task_registered.emit(task_id, src_str)
                # 通知 UI 插入新行（非延迟确认时立即置"排队中"；延迟确认由 submit_existing 发射"待开始"）
                if not defer_start:
                    self.task_status_changed.emit(task_id, entry.name, "排队中", self._engine_name, "")
                self.submit_existing(
                    task_id, src_str, siblings=file_entries, defer_start=defer_start
                )
                count += 1
                logger.info(f"[递归扫描] 发现目标文件 (深度={depth}): {entry.name}")

        for subdir in subdir_entries:
            count += self._scan_dir_recursive(
                subdir, depth + 1, max_depth, defer_start=defer_start
            )

        return count

    @staticmethod
    def _is_file_too_small(file_path: str) -> bool:
        """检查文件是否小于配置的 min_file_size_mb 阈值。"""
        from data.config_manager import ConfigManager
        cfg = ConfigManager()
        val = cfg.get("min_file_size_mb", 50)
        min_mb = int(50 if val is None else val)
        min_bytes = min_mb * 1024 * 1024
        try:
            size = os.path.getsize(file_path)
        except OSError:
            return True  # 无法读取大小，保守跳过
        return size < min_bytes

    # ---------- 密码自学习与用户交互 ----------

    def _prepare_password_wait(self, task_id: str) -> threading.Event:
        """在发射 password_needed / password_wrong 信号前预登记 Event 并清理旧缓存，消除竞态。"""
        evt = threading.Event()
        with self._lock:
            self._supplied_passwords.pop(task_id, None)
            self._password_events[task_id] = evt
        return evt

    def _emit_password_needed(self, task_id: str, archive_name: str) -> None:
        if self.is_aborted(task_id):
            return
        self._prepare_password_wait(task_id)
        self.password_needed.emit(task_id, archive_name)

    def _emit_password_wrong(self, task_id: str) -> None:
        if self.is_aborted(task_id):
            return
        self._prepare_password_wait(task_id)
        self.password_wrong.emit(task_id)

    def supply_password(self, task_id: str, password: Optional[str]):
        with self._lock:
            self._supplied_passwords[task_id] = password
            evt = self._password_events.get(task_id)
        if evt:
            evt.set()

    def _wait_for_user_password(self, task_id: str, timeout: float = 600.0) -> Optional[str]:
        if self.is_aborted(task_id):
            with self._lock:
                self._password_events.pop(task_id, None)
                self._supplied_passwords.pop(task_id, None)
            return None

        with self._lock:
            if task_id in self._aborted_tasks:
                self._password_events.pop(task_id, None)
                self._supplied_passwords.pop(task_id, None)
                return None
            if task_id in self._supplied_passwords:
                self._password_events.pop(task_id, None)
                return self._supplied_passwords.pop(task_id, None)
            evt = self._password_events.get(task_id)
            if evt is None:
                evt = threading.Event()
                self._password_events[task_id] = evt

        deadline = time.monotonic() + max(0.5, float(timeout))
        try:
            while not evt.wait(timeout=0.5):
                if self.is_aborted(task_id):
                    return None
                if time.monotonic() >= deadline:
                    logger.warning(f"[{task_id}] 等待用户输入密码超时 ({timeout}s)")
                    return None
        finally:
            with self._lock:
                if self._password_events.get(task_id) is evt:
                    self._password_events.pop(task_id, None)

        with self._lock:
            pwd = self._supplied_passwords.pop(task_id, None)
        if self.is_aborted(task_id):
            return None
        return pwd

    # ---------- 嵌套解压次数阈值确认（跨线程挂起/唤醒）----------

    def supply_nested_confirm(self, task_id: str, choice: str) -> None:
        """由 UI 线程回传用户对嵌套解压继续确认的选择 ('continue' | 'stop_keep' | 'cancel') 并唤醒工作线程。"""
        with self._lock:
            self._nested_confirm_choices[task_id] = choice
            evt = self._nested_confirm_events.get(task_id)
        if evt is not None:
            evt.set()

    def _wait_for_nested_confirm(self, task_id: str, filename: str, total_count: int) -> str:
        """工作线程达到连续解压阈值时挂起等待 UI 确认；支持中止与退出即时响应。"""
        if self.is_aborted(task_id):
            return "cancel"

        evt = threading.Event()
        with self._lock:
            if task_id in self._aborted_tasks:
                return "cancel"
            self._nested_confirm_events[task_id] = evt
            self._nested_confirm_choices.pop(task_id, None)

        display_name = os.path.basename(self.get_task_src_path(task_id)) or filename
        with self._lock:
            ov = self._task_engine_overrides.get(task_id)
        eff_eng = get_engine_display_name(ov) if ov is not None else (self._engine_name or "")
        self.task_status_changed.emit(
            task_id,
            display_name,
            "待确认继续",
            eff_eng,
            f"已连续解压 {total_count} 次，等待确认",
        )
        self.nested_limit_reached.emit(task_id, filename, total_count)

        try:
            while not evt.wait(timeout=0.5):
                if self.is_aborted(task_id):
                    return "cancel"
        finally:
            with self._lock:
                self._nested_confirm_events.pop(task_id, None)

        with self._lock:
            choice = self._nested_confirm_choices.pop(task_id, "cancel")
        if self.is_aborted(task_id):
            return "cancel"
        return choice

    # ---------- 中止与状态查询 ----------

    def has_unfinished_work(self) -> bool:
        """检查是否存在任何未完成的排队/运行任务，或挂起的密码/嵌套确认交互。"""
        with self._lock:
            if any(not f.done() for f in self._futures.keys()):
                return True
            if self._password_events:
                return True
            if self._nested_confirm_events:
                return True
            return False

    def is_aborted(self, task_id: str) -> bool:
        """检查指定任务是否已被用户中止。"""
        with self._lock:
            return task_id in self._aborted_tasks

    _is_task_aborted = is_aborted

    def abort_task(self, task_id: str) -> bool:
        """
        中止指定 task_id 的任务。
        若任务还在排队（Future 尚未运行）：调用 future.cancel()，从队列移除，并由调度器通知状态为 "已中止"，备注为 "排队中已中止"；
        若任务正在运行：标记 aborted，唤醒等待密码或嵌套确认的 threading.Event，并调用 self._engine.terminate_process(task_id)；
        pipeline 检查到 aborted 或捕获进程被杀异常后抛出 ExtractionAbortedError，在 finally 中自动回收沙箱目录，通知状态为 "已中止"，备注为 "用户手动中止"。
        返回是否成功触发中止。
        """
        logger.info(f"收到中止任务请求 [id={task_id}]")
        cancelled_fname: Optional[str] = None
        cancelled_remark = "排队中已中止"
        engine_name = ""
        engines_to_abort: list[BaseEngine] = []

        with self._lock:
            self._aborted_tasks.add(task_id)
            if task_id in self._pending_confirm_tasks:
                self._pending_confirm_tasks.pop(task_id, None)
                ov_eng = self._task_engine_overrides.pop(task_id, None)
                self._task_output_overrides.pop(task_id, None)
                self._task_allow_protected.discard(task_id)
                cancelled_fname = self._task_filenames.get(task_id, "")
                cancelled_remark = "待开始任务已中止"
                engine_name = (
                    get_engine_display_name(ov_eng)
                    if ov_eng is not None
                    else (self._engine_name or "")
                )
            else:
                target_future: Optional[Future] = None
                for fut, tid in list(self._futures.items()):
                    if tid == task_id:
                        target_future = fut
                        break

                if target_future is not None and target_future.cancel():
                    self._futures.pop(target_future, None)
                    ov_eng = self._task_engine_overrides.pop(task_id, None)
                    self._task_output_overrides.pop(task_id, None)
                    self._task_allow_protected.discard(task_id)
                    cancelled_fname = self._task_filenames.get(task_id, "")
                    engine_name = (
                        get_engine_display_name(ov_eng)
                        if ov_eng is not None
                        else self._engine_name
                    )
                    logger.info(f"[{task_id}] 任务尚未开始运行，已从线程池队列取消")
                else:
                    # 任务正在运行：唤醒可能挂起的密码等待与嵌套确认等待
                    self.supply_password(task_id, None)
                    self.supply_nested_confirm(task_id, "cancel")
                    seen_ids: set[int] = set()
                    for eng in (self._active_task_engines.get(task_id), self._engine):
                        if eng is not None and id(eng) not in seen_ids:
                            seen_ids.add(id(eng))
                            engines_to_abort.append(eng)

        if cancelled_fname is not None:
            self.task_status_changed.emit(task_id, cancelled_fname, "已中止", engine_name, cancelled_remark)
            return True

        for eng in engines_to_abort:
            eng.terminate_process(task_id)

        return True

    def abort_all(self) -> None:
        """中止所有进行中/排队中/待开始任务，唤醒全部等待线程，强杀所有引擎子进程并清理残留沙箱。"""
        logger.info("收到全部任务中止请求 (abort_all)")
        cancelled_items: list[tuple[str, str, str, str]] = []
        engines_to_terminate: list[BaseEngine] = []
        engine_name = ""

        with self._lock:
            all_tids = set(self._futures.values())
            all_tids.update(self._pending_confirm_tasks.keys())
            all_tids.update(self._password_events.keys())
            all_tids.update(self._nested_confirm_events.keys())
            all_tids.update(self._active_task_engines.keys())
            for tid in all_tids:
                self._aborted_tasks.add(tid)

            for tid in list(self._pending_confirm_tasks.keys()):
                self._pending_confirm_tasks.pop(tid, None)
                ov_eng = self._task_engine_overrides.pop(tid, None)
                self._task_output_overrides.pop(tid, None)
                self._task_allow_protected.discard(tid)
                fname = self._task_filenames.get(tid, "")
                eff_eng = (
                    get_engine_display_name(ov_eng)
                    if ov_eng is not None
                    else (self._engine_name or "")
                )
                cancelled_items.append((tid, fname, eff_eng, "待开始任务已中止"))

            for fut, tid in list(self._futures.items()):
                if fut.cancel():
                    self._futures.pop(fut, None)
                    ov_eng = self._task_engine_overrides.pop(tid, None)
                    self._task_output_overrides.pop(tid, None)
                    self._task_allow_protected.discard(tid)
                    fname = self._task_filenames.get(tid, "")
                    eff_eng = (
                        get_engine_display_name(ov_eng)
                        if ov_eng is not None
                        else self._engine_name
                    )
                    cancelled_items.append((tid, fname, eff_eng, "排队中已中止"))

            for tid, evt in list(self._password_events.items()):
                self._supplied_passwords[tid] = None
                evt.set()

            for tid, evt in list(self._nested_confirm_events.items()):
                self._nested_confirm_choices[tid] = "cancel"
                evt.set()

            seen_ids: set[int] = set()
            for eng in list(self._active_task_engines.values()) + [self._engine]:
                if eng is not None and id(eng) not in seen_ids:
                    seen_ids.add(id(eng))
                    engines_to_terminate.append(eng)
            engine_name = self._engine_name

        for tid, fname, eff_eng, remark in cancelled_items:
            self.task_status_changed.emit(tid, fname, "已中止", eff_eng or engine_name, remark)

        for eng in engines_to_terminate:
            try:
                eng.terminate_all()
            except Exception as e:
                logger.warning(f"abort_all 终止引擎子进程异常: {e}")

        try:
            self._sandbox.clean_all()
        except Exception as e:
            logger.warning(f"abort_all 清理残留沙箱异常: {e}")

    # ---------- 管线构建与单任务处理 ----------

    def _create_pipeline(
        self,
        engine: Optional[BaseEngine] = None,
        engine_name: Optional[str] = None,
        output_dir_override: Optional[str] = None,
        allow_protected: bool = False,
    ) -> ExtractionPipeline:
        """根据当前调度器状态或指定引擎快照构建 ExtractionPipeline 实例。"""
        if engine is None and engine_name is None:
            self._ensure_engine()
            engine = self._engine
            engine_name = self._engine_name
        return ExtractionPipeline(
            engine=engine,
            engine_name=engine_name or "",
            sandbox=self._sandbox,
            password_manager=self._pwd_mgr,
            config=self._config,
            on_status_changed=self.task_status_changed.emit,
            on_progress=self.task_progress.emit,
            on_password_needed=self._emit_password_needed,
            on_password_wrong=self._emit_password_wrong,
            wait_for_password=self._wait_for_user_password,
            is_aborted=self.is_aborted,
            on_layer_progress=lambda tid, pct, cnt, txt: self.task_layer_progress.emit(tid, pct, cnt, txt),
            wait_for_nested_confirm=self._wait_for_nested_confirm,
            output_dir_override=output_dir_override,
            allow_protected=allow_protected,
        )

    def _process_task(self, task_id: str, src_path: str):
        """单任务调度入口，委托 ExtractionPipeline 执行，并登记在途任务实际使用的引擎实例。"""
        with self._lock:
            self._task_src_paths.setdefault(task_id, str(src_path))
            file_name = self._task_filenames.setdefault(task_id, os.path.basename(src_path))
            engine_override = self._task_engine_overrides.get(task_id)
            output_override = self._task_output_overrides.get(task_id)
            allow_protected = task_id in self._task_allow_protected

        if self.is_aborted(task_id):
            eff_eng = (
                get_engine_display_name(engine_override)
                if engine_override is not None
                else (self._engine_name or "")
            )
            self.task_status_changed.emit(task_id, file_name, "已中止", eff_eng, "用户手动中止")
            with self._lock:
                self._task_engine_overrides.pop(task_id, None)
                self._task_output_overrides.pop(task_id, None)
                self._task_allow_protected.discard(task_id)
            return False

        if engine_override is not None:
            try:
                engine_snapshot, engine_name_snapshot = create_engine_by_type(
                    engine_override, self._config
                )
            except EngineNotFoundError as exc:
                err_engine_name = get_engine_display_name(engine_override)
                logger.error(f"[{task_id}] 专属引擎不可用 ({err_engine_name}): {exc}")
                self.task_status_changed.emit(
                    task_id,
                    file_name,
                    "失败",
                    err_engine_name,
                    str(exc),
                )
                with self._lock:
                    self._task_engine_overrides.pop(task_id, None)
                    self._task_output_overrides.pop(task_id, None)
                    self._task_allow_protected.discard(task_id)
                return False
        else:
            self._ensure_engine()
            with self._lock:
                engine_snapshot = self._engine
                engine_name_snapshot = self._engine_name

        with self._lock:
            if engine_snapshot is not None:
                self._active_task_engines[task_id] = engine_snapshot
        try:
            if self.is_aborted(task_id) and engine_snapshot is not None:
                engine_snapshot.terminate_process(task_id)
            pipeline = self._create_pipeline(
                engine=engine_snapshot,
                engine_name=engine_name_snapshot,
                output_dir_override=output_override,
                allow_protected=allow_protected,
            )
            return pipeline.process(task_id, src_path)
        finally:
            with self._lock:
                self._active_task_engines.pop(task_id, None)
                self._task_engine_overrides.pop(task_id, None)
                self._task_output_overrides.pop(task_id, None)
                self._task_allow_protected.discard(task_id)

    def _on_task_done(self, future: Future):
        with self._lock:
            task_id = self._futures.pop(future, None)
        if future.cancelled():
            logger.info(f"[{task_id}] Future 已取消")
            return
        exc = future.exception()
        if exc:
            logger.error(f"[{task_id}] 任务异常: {exc}")

    # ---------- 向后兼容委托代理 ----------

    def fallback_extract(self, *args, **kwargs):
        return self._create_pipeline().fallback_extract(*args, **kwargs)

    _fallback_extract = fallback_extract

    def try_extract_chain(self, *args, **kwargs):
        return self._create_pipeline().try_extract_chain(*args, **kwargs)

    _try_extract_chain = try_extract_chain

    def try_repair_chain(self, *args, **kwargs):
        return self._create_pipeline().try_repair_chain(*args, **kwargs)

    _try_repair_chain = try_repair_chain

    def extract_with_smart_passwords(self, *args, **kwargs):
        return self._create_pipeline().extract_with_smart_passwords(*args, **kwargs)

    _extract_with_smart_passwords = extract_with_smart_passwords

    def repair_with_smart_passwords(self, *args, **kwargs):
        return self._create_pipeline().repair_with_smart_passwords(*args, **kwargs)

    _repair_with_smart_passwords = repair_with_smart_passwords

    def extract_with_passwords(self, *args, **kwargs):
        return self._create_pipeline().extract_with_passwords(*args, **kwargs)

    _extract_with_passwords = extract_with_passwords

    def extract_nested(self, *args, **kwargs):
        return self._create_pipeline().extract_nested(*args, **kwargs)

    _extract_nested = extract_nested

    def find_and_convert_disguised_archive(self, *args, **kwargs):
        return self._create_pipeline().find_and_convert_disguised_archive(*args, **kwargs)

    _find_and_convert_disguised_archive = find_and_convert_disguised_archive

    def handle_delete_source(self, *args, **kwargs):
        return self._create_pipeline().handle_delete_source(*args, **kwargs)

    _handle_delete_source = handle_delete_source

    @staticmethod
    def cleanup_temp_files(files: list[Path]):
        ExtractionPipeline.cleanup_temp_files(files)

    _cleanup_temp_files = cleanup_temp_files

    @staticmethod
    def has_archives(dir_path: Path, exclude: Optional[set[Path]] = None) -> bool:
        return ExtractionPipeline.has_archives(dir_path, exclude)

    _has_archives = has_archives