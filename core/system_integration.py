"""
系统集成服务模块 (单实例 IPC / 监听文件夹)
提供与操作系统集成的核心能力：
1. 基于 QLocalServer / QLocalSocket 的单实例本地 IPC 参数转发桥接；
2. 基于 QFileSystemWatcher + 定时稳定性检测的监听文件夹自动破壳服务。
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from core.volumes import VolumeIndex
from core.sandbox import (
    KNOWN_ARCHIVE_EXTS,
    POTENTIAL_DISGUISE_EXTS,
    SANDBOX_CONTAINER_NAME,
    check_volume_completeness,
    detect_embedded_archive,
    is_secondary_volume,
)

logger = logging.getLogger("ShellBreaker.SystemIntegration")

# --------------- 单实例 IPC 常量 ---------------
DEFAULT_IPC_SERVER_NAME = "ShellBreaker_SingleInstance_IPC_v1"

# --------------- 监听文件夹常量 ---------------
IGNORED_TEMP_EXTS = frozenset({
    ".crdownload",
    ".part",
    ".tmp",
    ".downloading",
    ".!ut",
    ".aria2",
    ".bc!",
    ".opdownload",
    ".partial",
    ".td",
})

_WATCH_CANDIDATE_EXTS = frozenset(KNOWN_ARCHIVE_EXTS) | frozenset(POTENTIAL_DISGUISE_EXTS)

_RE_VOL_PART_RAR = re.compile(r"^(.*)\.part(\d+)\.rar$", re.IGNORECASE)
_RE_VOL_NUM_SPLIT = re.compile(r"^(.*)\.(\d{3,})$", re.IGNORECASE)
_RE_VOL_CLASSIC_RAR = re.compile(r"^(.*)\.(?:rar|r\d{2,})$", re.IGNORECASE)
_RE_VOL_CLASSIC_ZIP = re.compile(r"^(.*)\.(?:zip|z\d{2,})$", re.IGNORECASE)
_RE_VOL_PART_INCOMPLETE = re.compile(r"^(.*)\.part\d+$", re.IGNORECASE)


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


def _is_temp_download_file(path: Path) -> bool:
    """判断文件是否为下载器临时文件（注意区分 .part2.rar 非临时后缀，.part2.rar.crdownload / xxx.rar.part 为临时后缀）。"""
    low_name = path.name.lower()
    if low_name.endswith(".td.cfg"):
        return True
    return path.suffix.lower() in IGNORED_TEMP_EXTS


def _strip_temp_suffixes(filename: str) -> str:
    """剥离末尾一层或多层下载临时后缀，还原真实目标文件名用于分卷族匹配。"""
    name = filename
    while True:
        low = name.lower()
        if low.endswith(".td.cfg"):
            name = name[:-7]
            continue
        suffix = Path(name).suffix.lower()
        if suffix and suffix in IGNORED_TEMP_EXTS:
            name = name[: -len(suffix)]
            continue
        break
    return name


def _get_volume_family(filename: str) -> Optional[tuple[str, str]]:
    """提取文件所属的分卷族标识 (family_kind, normalized_base)，非分卷命名返回 None。"""
    m = _RE_VOL_PART_RAR.match(filename)
    if m:
        return ("part_rar", m.group(1).lower())
    m = _RE_VOL_NUM_SPLIT.match(filename)
    if m:
        return ("num_split", m.group(1).lower())
    m = _RE_VOL_CLASSIC_RAR.match(filename)
    if m:
        return ("classic_rar", m.group(1).lower())
    m = _RE_VOL_CLASSIC_ZIP.match(filename)
    if m:
        return ("classic_zip", m.group(1).lower())
    return None


def _temp_file_matches_family(temp_path: Path, family: tuple[str, str]) -> bool:
    """判断一个临时下载文件是否属于指定分卷族。"""
    stripped = _strip_temp_suffixes(temp_path.name)
    if not stripped or stripped == temp_path.name:
        return False
    if _get_volume_family(stripped) == family:
        return True
    if family[0] == "part_rar":
        m = _RE_VOL_PART_INCOMPLETE.match(stripped)
        if m and m.group(1).lower() == family[1]:
            return True
    return False


# =====================================================================
# 1. 单实例 IPC 桥接（QLocalServer / QLocalSocket）
# =====================================================================

class SingleInstanceBridge(QObject):
    """基于本地命名管道/套接字的单实例检测与命令行路径转发桥接器。"""

    paths_received = Signal(list)

    def __init__(
        self,
        parent: Optional[QObject] = None,
        server_name: str = DEFAULT_IPC_SERVER_NAME,
    ) -> None:
        super().__init__(parent)
        self._server_name = server_name
        self._server: Optional[QLocalServer] = None
        self._client_buffers: dict[QLocalSocket, bytearray] = {}

    def try_forward_to_existing(
        self,
        paths: list[str],
        timeout_ms: int = 800,
    ) -> bool:
        """
        尝试连接已运行实例的本地 IPC 服务并转发路径列表。
        若连接成功并收到服务端应答 b"OK\\n"，返回 True；否则返回 False。
        """
        socket = QLocalSocket()
        try:
            socket.connectToServer(self._server_name)
            if not socket.waitForConnected(timeout_ms):
                socket.abort()
                return False

            payload = (
                json.dumps({"paths": [str(p) for p in paths]}, ensure_ascii=False)
                + "\n"
            ).encode("utf-8")
            socket.write(payload)
            socket.flush()
            if socket.bytesToWrite() > 0 and not socket.waitForBytesWritten(timeout_ms):
                socket.abort()
                return False

            deadline = time.monotonic() + (timeout_ms / 1000.0)
            ack = bytearray(bytes(socket.readAll()))
            while b"\n" not in ack:
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    break
                if not socket.waitForReadyRead(remaining_ms):
                    break
                ack.extend(bytes(socket.readAll()))

            socket.disconnectFromServer()
            if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
                socket.waitForDisconnected(min(timeout_ms, 200))
            return b"OK" in bytes(ack)
        finally:
            socket.close()

    def start_server(self) -> bool:
        """启动本地 IPC 服务端监听，清理可能遗留的陈旧命名管道。"""
        self.stop_server()
        QLocalServer.removeServer(self._server_name)

        server = QLocalServer(self)
        server.newConnection.connect(self._on_new_connection)
        if not server.listen(self._server_name):
            logger.error(
                f"SingleInstanceBridge 启动监听失败 ({self._server_name}): "
                f"{server.errorString()}"
            )
            server.deleteLater()
            return False

        self._server = server
        logger.info(f"SingleInstanceBridge 已启动监听: {self._server_name}")
        return True

    def stop_server(self) -> None:
        """安全关闭本地 IPC 服务端及所有活跃客户端连接。"""
        for client in list(self._client_buffers.keys()):
            try:
                client.close()
                client.deleteLater()
            except Exception:
                pass
        self._client_buffers.clear()

        if self._server is not None:
            try:
                self._server.close()
                self._server.deleteLater()
            except Exception:
                pass
            self._server = None

    def _on_new_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            client = self._server.nextPendingConnection()
            if client is None:
                continue
            self._client_buffers[client] = bytearray()
            client.readyRead.connect(
                lambda c=client: self._on_client_ready_read(c)
            )
            client.disconnected.connect(
                lambda c=client: self._cleanup_client(c)
            )
            if client.bytesAvailable() > 0:
                self._on_client_ready_read(client)

    def _on_client_ready_read(self, client: QLocalSocket) -> None:
        buf = self._client_buffers.get(client)
        if buf is None:
            return
        buf.extend(bytes(client.readAll()))
        if b"\n" not in buf:
            return

        line, _, rest = buf.partition(b"\n")
        self._client_buffers[client] = bytearray(rest)
        paths = self._parse_paths_payload(line)

        try:
            client.write(b"OK\n")
            client.flush()
        except Exception as e:
            logger.debug(f"IPC 写回确认失败: {e}")

        self.paths_received.emit(paths)

    def _cleanup_client(self, client: QLocalSocket) -> None:
        buf = self._client_buffers.pop(client, None)
        if buf:
            remaining = bytes(buf).strip()
            if remaining:
                paths = self._parse_paths_payload(remaining)
                self.paths_received.emit(paths)
        try:
            client.deleteLater()
        except Exception:
            pass

    @staticmethod
    def _parse_paths_payload(raw_line: bytes) -> list[str]:
        try:
            text = raw_line.decode("utf-8").strip()
            if not text:
                return []
            data = json.loads(text)
            if isinstance(data, dict):
                raw_paths = data.get("paths", [])
                if isinstance(raw_paths, list):
                    return [str(p) for p in raw_paths]
        except Exception as e:
            logger.warning(f"IPC 载荷解析失败: {e}")
        return []


# =====================================================================
# 2. 监听文件夹自动破壳服务（WatchFolderService）
# =====================================================================

class WatchFolderService(QObject):
    """
    监听指定目录新增压缩包/伪装包文件，待其写入体积稳定且解除独占锁后发射 file_ready 信号。
    """

    file_ready = Signal(str)

    def __init__(
        self,
        parent: Optional[QObject] = None,
        stable_seconds: float = 3.0,
        poll_interval_ms: int = 1000,
    ) -> None:
        super().__init__(parent)
        self._stable_seconds = max(0.0, float(stable_seconds))
        self._poll_interval_ms = max(20, int(poll_interval_ms))
        self._watch_dir: Optional[Path] = None
        self._running = False

        # path -> (st_size, st_mtime_ns)，支持同名重下/覆盖更新自动重新触发
        self._known_files: dict[Path, tuple[int, int]] = {}
        # path -> (size, mtime_ns, first_stable_monotonic)
        self._pending: dict[Path, tuple[int, int, float]] = {}
        # 分卷等待队列：已稳定但尚等待同族分卷齐全/临时文件落盘的首卷 path -> (size, mtime_ns)
        self._waiting_volumes: dict[Path, tuple[int, int]] = {}
        # 记录已按某分卷组指纹成功发射过 file_ready 的首卷，避免同组重复触发，同时支持后续新次卷补齐后重触发
        self._emitted_volume_groups: dict[Path, frozenset[tuple[str, Optional[tuple[int, int]]]]] = {}

        self._watcher: Optional[QFileSystemWatcher] = None

        self._timer = QTimer(self)
        self._timer.setInterval(self._poll_interval_ms)
        self._timer.timeout.connect(self._scan_once)

    def start(self, folder_path: str | Path) -> bool:
        """开始监听指定目录，预先记录已有旧文件指纹避免误触发。"""
        try:
            target = Path(folder_path).resolve()
        except OSError:
            return False

        if not target.exists() or not target.is_dir():
            return False

        self.stop()

        try:
            for entry in target.iterdir():
                try:
                    if not entry.is_symlink() and entry.is_file():
                        resolved = entry.absolute()
                        st = resolved.stat()
                        self._known_files[resolved] = (st.st_size, st.st_mtime_ns)
                except OSError:
                    continue
        except OSError as e:
            logger.warning(f"初始化监听目录快照失败 ({target}): {e}")
            return False

        self._watch_dir = target
        self._running = True
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._on_directory_changed)
        self._watcher.addPath(str(target))
        self._timer.start(self._poll_interval_ms)
        logger.info(
            f"WatchFolderService 已启动: {target} "
            f"(已有文件={len(self._known_files)}, 稳定阈值={self._stable_seconds}s)"
        )
        return True

    def stop(self) -> None:
        """停止监听并清理待检测状态。"""
        self._running = False
        self._timer.stop()
        if self._watcher is not None:
            watched_dirs = self._watcher.directories()
            if watched_dirs:
                self._watcher.removePaths(watched_dirs)
            try:
                self._watcher.directoryChanged.disconnect(self._on_directory_changed)
            except (RuntimeError, TypeError):
                pass
            self._watcher.deleteLater()
            self._watcher = None
        self._watch_dir = None
        self._known_files.clear()
        self._pending.clear()
        self._waiting_volumes.clear()
        self._emitted_volume_groups.clear()

    def is_running(self) -> bool:
        """返回服务是否处于运行状态。"""
        return self._running

    def has_pending_files(self) -> bool:
        """监听稳定期和等待后续分卷的首卷均属于待处理文件。"""
        return bool(self._running and (self._pending or self._waiting_volumes))

    def watch_dir(self) -> Optional[Path]:
        """返回当前正在监听的目录路径，未运行时返回 None。"""
        return self._watch_dir

    def _on_directory_changed(self, _path: str) -> None:
        if self._running:
            self._scan_once()

    @staticmethod
    def _is_candidate_file(path: Path, siblings: Optional[list[Path]] = None) -> bool:
        """判断直接子文件是否为需关注的新增压缩包/伪装包主候选文件。"""
        name = path.name
        if name == SANDBOX_CONTAINER_NAME or name.startswith("."):
            return False
        if _is_temp_download_file(path):
            return False
        ext = path.suffix.lower()
        if ext not in _WATCH_CANDIDATE_EXTS:
            return False
        if _call_is_secondary_volume(path, siblings=siblings):
            return False
        return True

    def _build_family_group_signature(
        self, family: tuple[str, str], dir_files: list[Path]
    ) -> frozenset[tuple[str, Optional[tuple[int, int]]]]:
        members: list[tuple[str, Optional[tuple[int, int]]]] = []
        for f in dir_files:
            if _get_volume_family(f.name) == family:
                members.append((f.name.lower(), self._known_files.get(f)))
        return frozenset(members)

    def _scan_once(self) -> None:
        if not self._running or self._watch_dir is None:
            return

        watch_root = self._watch_dir
        if not watch_root.is_dir():
            return

        now = time.monotonic()

        try:
            raw_entries = list(watch_root.iterdir())
        except OSError as e:
            logger.debug(f"扫描监听目录失败 ({watch_root}): {e}")
            return

        # Phase 1: 收集当前目录全部直接文件并自动清理已删除记录（解决同名文件删后重下失明）
        dir_files: list[Path] = []
        temp_entries: list[Path] = []
        for entry in raw_entries:
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                resolved = entry.absolute()
            except OSError:
                continue
            dir_files.append(resolved)
            if _is_temp_download_file(resolved):
                temp_entries.append(resolved)

        dir_files = VolumeIndex(dir_files)
        current_file_set = set(dir_files)
        for stale in [p for p in self._known_files if p not in current_file_set]:
            self._known_files.pop(stale, None)
        for stale in [p for p in self._pending if p not in current_file_set]:
            self._pending.pop(stale, None)
        for stale in [p for p in self._waiting_volumes if p not in current_file_set]:
            self._waiting_volumes.pop(stale, None)
        for stale in [p for p in self._emitted_volume_groups if p not in current_file_set]:
            self._emitted_volume_groups.pop(stale, None)

        # Phase 2: 稳定性检测（覆盖主候选文件与次卷分卷）
        seen_pending: set[Path] = set()
        stabilized_sec_families: set[tuple[str, str]] = set()

        for resolved in dir_files:
            name = resolved.name
            if name == SANDBOX_CONTAINER_NAME or name.startswith("."):
                continue
            if _is_temp_download_file(resolved):
                continue

            ext = resolved.suffix.lower()
            is_sec = _call_is_secondary_volume(resolved, siblings=dir_files)
            is_cand = (not is_sec) and (ext in _WATCH_CANDIDATE_EXTS)
            if not is_sec and not is_cand:
                continue

            try:
                st = resolved.stat()
            except OSError:
                continue

            size = st.st_size
            mtime_ns = st.st_mtime_ns
            fp = (size, mtime_ns)

            # 已在等待分卷队列中且指纹未变，无需重复进入 _pending
            if resolved in self._waiting_volumes:
                if self._waiting_volumes[resolved] == fp:
                    continue
                self._waiting_volumes.pop(resolved, None)

            # 已完成识别且指纹未变，直接跳过（若被覆盖更新则指纹变化会自动重入检测）
            if self._known_files.get(resolved) == fp:
                continue

            seen_pending.add(resolved)

            prev = self._pending.get(resolved)
            if prev is None:
                self._pending[resolved] = (size, mtime_ns, now)
                continue

            prev_size, prev_mtime_ns, first_stable = prev
            if size <= 0 or size != prev_size or mtime_ns != prev_mtime_ns:
                self._pending[resolved] = (size, mtime_ns, now)
                continue

            if (now - first_stable) < self._stable_seconds:
                continue

            # 尝试以只读二进制方式打开，确认未被浏览器等进程独占锁住
            try:
                with open(resolved, "rb"):
                    pass
            except OSError:
                self._pending[resolved] = (size, mtime_ns, now)
                continue

            # 文件已稳定且解锁
            self._pending.pop(resolved, None)

            if is_sec:
                # 记录次卷指纹，并通知 Phase 3 复查同族首卷
                self._known_files[resolved] = fp
                fam = _get_volume_family(name)
                if fam is not None:
                    stabilized_sec_families.add(fam)
                continue

            # 非标准归档后缀（POTENTIAL_DISGUISE_EXTS）：先校验真实内嵌魔数/图种，普通媒体静默忽略
            if ext not in KNOWN_ARCHIVE_EXTS:
                emb_ext, _ = detect_embedded_archive(resolved)
                if emb_ext is None:
                    self._known_files[resolved] = fp
                    logger.debug(
                        f"WatchFolderService 静默忽略普通非归档文件: {resolved.name}"
                    )
                    continue

            # 标准归档或确证伪装/图种：转入分卷协同就绪检查
            self._waiting_volumes[resolved] = fp

        # 清理稳定前已被删除或重命名消失的待检测记录
        for stale_path in list(self._pending.keys()):
            if stale_path not in seen_pending:
                self._pending.pop(stale_path, None)

        # Phase 3: 次卷落盘后唤醒同目录同族首卷（涵盖已在 _waiting_volumes 或尚未按最新分卷组入队的首卷）
        if stabilized_sec_families:
            for resolved in dir_files:
                if resolved in self._waiting_volumes or resolved in self._pending:
                    continue
                if _is_temp_download_file(resolved):
                    continue
                fam = _get_volume_family(resolved.name)
                if fam not in stabilized_sec_families:
                    continue
                if _call_is_secondary_volume(resolved, siblings=dir_files):
                    continue
                if resolved.suffix.lower() not in KNOWN_ARCHIVE_EXTS:
                    continue
                known_fp = self._known_files.get(resolved)
                if known_fp is None:
                    continue
                current_sig = self._build_family_group_signature(fam, dir_files)
                if self._emitted_volume_groups.get(resolved) != current_sig:
                    self._waiting_volumes[resolved] = known_fp

        # 评估所有待就绪首卷/候选文件
        for primary_path, expected_fp in list(self._waiting_volumes.items()):
            try:
                st = primary_path.stat()
                cur_fp = (st.st_size, st.st_mtime_ns)
            except OSError:
                self._waiting_volumes.pop(primary_path, None)
                continue

            if cur_fp != expected_fp:
                self._waiting_volumes.pop(primary_path, None)
                self._pending[primary_path] = (cur_fp[0], cur_fp[1], now)
                continue

            fam = _get_volume_family(primary_path.name)
            if fam is not None:
                # 1) 同目录存在同分卷族临时下载文件 -> 继续等待
                if any(_temp_file_matches_family(tp, fam) for tp in temp_entries):
                    logger.debug(
                        f"WatchFolderService 分卷协同等待（检测到同族临时下载文件）: {primary_path.name}"
                    )
                    continue
                # 2) 同族其他分卷仍在 _pending 稳定检测中 -> 继续等待
                if any(_get_volume_family(p.name) == fam for p in self._pending):
                    logger.debug(
                        f"WatchFolderService 分卷协同等待（同族分卷尚未稳定）: {primary_path.name}"
                    )
                    continue
                # 3) 分卷连续性预检不完整 -> 保持在 _waiting_volumes，不发射失败任务
                is_complete, missing = _call_check_volume_completeness(
                    primary_path, siblings=dir_files
                )
                if not is_complete:
                    logger.debug(
                        f"WatchFolderService 分卷尚未齐全，暂存等待: {primary_path.name} (缺少: {', '.join(missing)})"
                    )
                    continue

            # 全部条件满足：登记已完成指纹并发射 file_ready
            self._waiting_volumes.pop(primary_path, None)
            self._known_files[primary_path] = cur_fp
            if fam is not None:
                self._emitted_volume_groups[primary_path] = (
                    self._build_family_group_signature(fam, dir_files)
                )
            logger.info(f"WatchFolderService 检测到稳定新文件: {primary_path}")
            self.file_ready.emit(str(primary_path))


__all__ = [
    "DEFAULT_IPC_SERVER_NAME",
    "IGNORED_TEMP_EXTS",
    "SingleInstanceBridge",
    "WatchFolderService",
]
