"""后台读取目录，Qt 主线程按批次消费。取消时丢弃本轮专用队列。"""
import logging
from collections import deque
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal

logger = logging.getLogger("ShellBreaker.Scan")


def _read_directory(results, cancel, out):
    def send(value):
        while not cancel.is_set():
            try:
                out.put(value, timeout=0.05)
                return
            except Full:
                continue

    try:
        for result in results:
            if cancel.is_set():
                return
            send(result)
    except Exception as error:
        logger.exception("扫描文件夹失败")
        send(str(error))
    finally:
        send(None)


class DirectoryScanner(QObject):
    """一次只读一个目录树，保留每个拖入目录各自的待确认策略。"""

    progress = Signal(str)
    finished = Signal(str)
    readers_stopped = Signal()

    def __init__(self, parent, queue):
        super().__init__(parent)
        self._queue = queue
        self._waiting = deque()
        self._readers: set[Thread] = set()
        self._reaper = QTimer(self)
        self._reaper.setInterval(50)
        self._reaper.timeout.connect(self._check_readers)
        self._timer = QTimer(self)
        self._timer.setInterval(5)
        self._timer.timeout.connect(self._drain)
        self._cancel = Event()
        self._out = None
        self._error = ""
        self.in_batch = False

    @property
    def active(self):
        return self._out is not None

    @property
    def reading(self):
        return any(thread.is_alive() for thread in self._readers)

    def _check_readers(self):
        self._readers = {thread for thread in self._readers if thread.is_alive()}
        if not self._readers:
            self._reaper.stop()
            self.readers_stopped.emit()

    def enqueue(self, path, defer):
        key = self._queue.current_batch()
        self._queue.hold_batch(key)
        self._waiting.append((path, defer, key))
        if not self.active:
            self._error = ""
            self._start_next()

    def _start_next(self):
        path, self._defer, self._key = self._waiting.popleft()
        self._count = 0
        self._cancel = Event()
        self._out = Queue(maxsize=64)
        results = self._queue.iter_directory(path, self._cancel)
        reader = Thread(target=_read_directory, args=(results, self._cancel, self._out),
                        daemon=True, name="ShellBreaker-DirectoryScan")
        reader.start()
        self._readers.add(reader)
        self._reaper.start()
        self._timer.start()
        self.progress.emit(f"正在扫描文件夹 · {path}")

    def cancel(self):
        if self.active:
            for _, _, key in self._waiting:
                self._queue.release_batch(key)
            self._queue.release_batch(self._key)
            self._waiting.clear()
            self._cancel.set()
            self._timer.stop()
            self._out = None
            self.finished.emit("")

    def _drain(self):
        if self.in_batch or not self.active:
            return
        deadline = monotonic() + 0.008
        before = self._count
        out = self._out
        done = False
        self.in_batch = True
        try:
            while out is self._out and monotonic() < deadline and self._count - before < 24:
                try:
                    result = out.get_nowait()
                except Empty:
                    break
                if result is None:
                    done = True
                    break
                if isinstance(result, str):
                    self._error = f"扫描失败 · {result}"
                    continue
                try:
                    with self._queue.batch(self._key):
                        self._queue.accept_scan_result(result, defer_start=self._defer)
                except Exception as error:
                    logger.exception("扫描结果入队失败")
                    self._error = f"部分文件未能入队 · {error}"
                self._count += 1
        finally:
            self.in_batch = False
        if out is not self._out:
            return
        if done:
            self._queue.release_batch(self._key)
            if self._waiting:
                self._start_next()
            else:
                self._timer.stop()
                self._out = None
                self.finished.emit(self._error)
        elif self._count != before:
            self.progress.emit(f"正在扫描 · 已发现 {self._count} 项")
