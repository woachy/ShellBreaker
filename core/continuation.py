"""In-memory extraction checkpoints. Only the queue owns suspended generators."""
from dataclasses import dataclass, field, replace
from contextlib import contextmanager
from uuid import uuid4
from concurrent.futures import wait
from functools import wraps
from pathlib import Path
import inspect
import shutil
import stat
import threading
import zipfile

from core.exceptions import SandboxError, ExtractionAbortedError
from core.sandbox import get_part_group


@dataclass(frozen=True)
class Request:
    kind: str
    archive: str
    layer: int
    target: str
    wrong: bool = False
    token: str = ""
    save: bool = True
    share: bool = False


@dataclass(frozen=True, repr=False)
class Answer:
    value: str
    save: bool = True
    share: bool = False
    automatic: bool = False


def resumable(method):
    """Keep the public synchronous API for direct callers and engine tests."""
    @wraps(method)
    def call(self, *args, **kwargs):
        steps = method(self, *args, **kwargs)
        if self.session is not None:
            return steps
        try:
            next(steps)
        except StopIteration as done:
            return done.value
        raise RuntimeError("unexpected interactive request outside queue")
    return call


def delegate(result):
    if inspect.isgenerator(result):
        return (yield from result)
    return result


def stamp(path):
    info = path.lstat()
    if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 1024:
        raise SandboxError("路径含链接，无法安全恢复")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode


def source_identity(path):
    files = set(get_part_group(path, strict=True)) | {path}
    return {item: stamp(item) for item in files}


def tree_identity(root):
    found = {}
    stack = [root]
    while stack:
        path = stack.pop()
        meta = found[path] = stamp(path)
        if stat.S_ISDIR(meta[-1]):
            stack.extend(path.iterdir())
    return found


class SpaceBudget:
    """Reserve estimated peak writes per volume across concurrently executing layers."""
    def __init__(self):
        self.lock = threading.Lock()
        self.claims = {}

    def reserve(self, tid, archive, sandbox, target):
        size = archive.stat().st_size
        if archive.suffix.lower() in {".001", ".rar", ".zip"}:
            size = max(size, sum(part.stat().st_size for part in get_part_group(archive)))
        if archive.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(archive) as z:
                    size = max(size, sum(i.file_size for i in z.infolist()))
            except (OSError, zipfile.BadZipFile, NotImplementedError, ValueError):
                pass
        with self.lock:
            claim = {}
            for folder in (sandbox, target):
                while not folder.exists() and folder != folder.parent:
                    folder = folder.parent
                volume = folder.stat().st_dev
                other = sum(v.get(volume, 0) for k, v in self.claims.items() if k != tid)
                if shutil.disk_usage(folder).free < size + other + 16 * 1024**2:
                    raise SandboxError(f"磁盘空间不足 · {folder.anchor}，释放空间后请重试")
                claim[volume] = size
            self.claims[tid] = claim

    def release(self, tid):
        with self.lock:
            self.claims.pop(tid, None)


@dataclass(repr=False)
class Session:
    queue: object
    tid: str
    source: Path
    trace: list
    temporary: set = field(default_factory=set)
    steps: object = None
    sandbox: Path = None
    target: Path = None
    tried: set = field(default_factory=set)
    options: tuple = (True, False)

    def begin(self, sandbox, target):
        self.sandbox, self.target = sandbox, target
        self.sandbox_id = stamp(sandbox)[:2]
        try:
            self.original = source_identity(self.source)
        except (OSError, SandboxError, RuntimeError):
            # Existing direct file inputs may be links. They cannot resume unverified.
            self.original = None
        self.safe_cleanup = True

    def verify_owner(self):
        try:
            self.safe_cleanup = stamp(self.sandbox)[:2] == self.sandbox_id
        except (OSError, SandboxError):
            self.safe_cleanup = False
        if not self.safe_cleanup:
            raise SandboxError("沙箱目录已替换，保留现场")

    def layer(self, archive, engine, count):
        self.trace.append(f"第 {count + 1} 层 · {engine} · {archive}")
        self.queue.space.reserve(self.tid, Path(archive), self.sandbox, self.target)

    def pause(self, kind, archive, count, wrong=False):
        self.queue.space.release(self.tid)
        self.trace.append(f"{kind} · {archive}" if not wrong else f"密码错误 · {archive}")
        if self.original is None:
            raise SandboxError("无法核验源文件，不能安全挂起")
        before = tree_identity(self.sandbox)
        save, share = self.options if wrong else (True, False)
        answer = yield Request(kind, str(archive), count, str(self.target), wrong, save=save, share=share)
        self.verify_owner()
        if self.queue.is_aborted(self.tid):
            raise ExtractionAbortedError(self.tid, "用户手动中止")
        try:
            consistent = self.original == source_identity(self.source) and before == tree_identity(self.sandbox)
        except (OSError, RuntimeError) as error:
            raise SandboxError("源包或中间产物无法核验，停止恢复") from error
        if not consistent:
            raise SandboxError("源文件、分卷或中间产物已改变，停止恢复并保留源包")
        if kind == "待输入密码" and answer:
            self.queue.space.reserve(self.tid, Path(archive), self.sandbox, self.target)
            self.tried.add((str(archive), answer.value))
            if not answer.automatic:
                self.options = answer.save, answer.share
        return answer

    def candidates(self, archive, passwords):
        shared = self.queue.shared_values(self.tid)
        self.temporary.update(a.value for a in shared if not a.save)
        self.tried.update((str(archive), a.value) for a in shared)
        return list(dict.fromkeys([a.value for a in shared] + passwords))


def batch_action(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._task_queue.batch():
            return method(self, *args, **kwargs)
    return wrapped


class ContinuationQueue:
    """All transitions into and out of the parked map hold TaskQueue._lock."""

    def init_sessions(self):
        self.sessions = {}
        self.parked = {}
        self.traces = {}
        self.batches = {}
        self._sharing = {}
        self._leases = {}
        self._batch = threading.local()
        self.space = SpaceBudget()
        self.cleanup_errors = set()
        self.editing = set()

    def current_batch(self):
        return getattr(self._batch, "key", None) or uuid4().hex

    @contextmanager
    def batch(self, key=None):
        previous = getattr(self._batch, "key", None)
        key = self._batch.key = key or uuid4().hex
        self.hold_batch(key)
        try:
            yield key
        finally:
            self._batch.key = previous
            self.release_batch(key)

    def hold_batch(self, key):
        with self._lock:
            self._leases[key] = self._leases.get(key, 0) + 1

    def release_batch(self, key):
        with self._lock:
            if self._leases.get(key, 0) > 1:
                self._leases[key] -= 1
            else:
                self._leases.pop(key, None)
                self.release_unused()

    def release_unused(self):
        with self._lock:
            if not self._sharing:
                return
            busy = set(self._futures.values()) | self.sessions.keys() | self._pending_confirm_tasks.keys()
            active = {self.batches.get(t) for t in busy} | self._leases.keys()
            for key in self._sharing.keys() - active:
                del self._sharing[key]

    def unfinished_ids(self):
        with self._lock:
            return (set(self._futures.values()) | self.sessions.keys() | self._pending_confirm_tasks.keys()
                    | self._password_events.keys() | self._nested_confirm_events.keys())

    def drain_workers(self):
        with self._lock:
            futures = list(self._futures)
        if futures:
            wait(futures)

    def requests(self):
        with self._lock:
            return dict(self.parked)

    def set_editing(self, tid, token, editing):
        with self._lock:
            request = self.parked.get(tid)
            if request and request.token == token:
                if editing:
                    self.editing.add(tid)
                else:
                    self.editing.discard(tid)

    def shared_values(self, tid):
        with self._lock:
            return list(self._sharing.get(self.batches.get(tid), ()))

    def broadcast(self, tid, answer):
        with self._lock:
            if self.is_aborted(tid):
                return
            key = self.batches[tid]
            values = self._sharing.setdefault(key, [])
            values[:] = [replace(answer, automatic=True, share=False)] + [
                a for a in values if a.value != answer.value]
            for other in list(self.parked):
                if self.batches.get(other) == key:
                    self._try_shared(other)

    def _try_shared(self, tid):
        request = self.parked.get(tid)
        if not request or request.kind != "待输入密码" or tid in self.editing:
            return False
        for candidate in self.shared_values(tid):
            if (request.archive, candidate.value) not in self.sessions[tid].tried:
                return self.resume(tid, request.token, candidate)
        return False

    def resume(self, tid, token, answer):
        with self._lock:
            request = self.parked.get(tid)
            if not request or request.token != token or not self._executor:
                return False
            if self.is_aborted(tid):
                answer = None
            elif request.kind == "待输入密码":
                if answer is not None and not isinstance(answer, Answer):
                    return False
            elif answer not in ("continue", "stop_keep", "cancel"):
                return False
            del self.parked[tid]
            self.editing.discard(tid)
            if not self.is_aborted(tid):
                self.task_status_changed.emit(tid, "", "验证密码" if answer and isinstance(answer, Answer)
                                              else "排队中", "", "正在恢复任务")
            future = self._executor.submit(self._advance, self.sessions[tid], answer)
            self._futures[future] = tid
            future.add_done_callback(self._on_task_done)
            self.requests_changed.emit()
            return True

    def _advance(self, session, answer=None):
        tid = session.tid
        parked = False
        try:
            request = replace(session.steps.send(answer), token=uuid4().hex)
            with self._lock:
                if self.is_aborted(tid) or not self._running:
                    self._aborted_tasks.add(tid)
                    cancel = True
                else:
                    cancel = False
                    parked = True
                    self.parked[tid] = request
                    if self._try_shared(tid):
                        return
                    note = "密码错误，请重试" if request.wrong else Path(request.archive).name
                    status = "待确认继续" if request.kind == "待嵌套确认" else request.kind
                    self.task_status_changed.emit(tid, "", status, "", note)
                    self.requests_changed.emit()
                    if request.kind == "待嵌套确认":
                        self.nested_limit_reached.emit(tid, request.archive, request.layer)
                    elif request.wrong:
                        self.password_wrong.emit(tid)
                    else:
                        self.password_needed.emit(tid, Path(request.archive).name)
            if cancel:
                session.steps.send(None)
        except StopIteration as done:
            return done.value
        finally:
            if not parked:
                self.space.release(tid)
                with self._lock:
                    self.sessions.pop(tid, None)
                    self.editing.discard(tid)
                    self._active_task_engines.pop(tid, None)
                    self._task_engine_overrides.pop(tid, None)
                    self._task_output_overrides.pop(tid, None)
                    self._task_allow_protected.discard(tid)
                self.requests_changed.emit()
