"""基于 QThreadPool 的可取消后台任务与 GUI 线程回调。"""

from __future__ import annotations

import importlib
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

logger = logging.getLogger(__name__)

TaskStatus = Literal["success", "error", "cancelled", "stale"]
JobWork = Callable[["JobContext"], object]
JobCallback = Callable[[Any], None]
ErrorCallback = Callable[[str], None]
FinishedCallback = Callable[[str], None]


class TaskCancelled(Exception):
    """后台工作主动停止时使用的领域异常。"""


class _JobEvent(threading.Event):
    """A one-shot cancellation shared with Rust while the GIL is released."""

    def __init__(self) -> None:
        super().__init__()
        try:
            native: Any = importlib.import_module("goh_mm_native")
            self.token: Any = native.CancelToken()
        except ModuleNotFoundError:
            self.token = None

    def set(self) -> None:
        if self.token is not None:
            self.token.cancel()
        super().set()


class JobContext:
    """传给后台工作的取消与节流进度接口。"""

    def __init__(
        self,
        key: str,
        cancel_event: threading.Event,
        progress_emit: Callable[[str, int, int], None],
        *,
        throttle_seconds: float = 0.033,
    ) -> None:
        self.key = key
        self.native_token = getattr(cancel_event, "token", None)
        self._cancel_event = cancel_event
        self._progress_emit = progress_emit
        self._throttle_seconds = throttle_seconds
        self._last_emit = 0.0
        self._progress_lock = threading.Lock()

    def cancelled(self) -> bool:
        """协作式检查任务是否被取消。"""
        return self._cancel_event.is_set()

    def raise_if_cancelled(self) -> None:
        """取消时抛出统一任务取消异常。"""
        if self.cancelled():
            raise TaskCancelled("后台任务已取消。")

    def progress(self, current: int, total: int) -> None:
        """发送节流进度；已知总量的末值不会被节流丢弃。"""
        now = time.monotonic()
        with self._progress_lock:
            should_emit = now - self._last_emit >= self._throttle_seconds or (
                total > 0 and current >= total
            )
            if not should_emit:
                return
            self._last_emit = now
        self._progress_emit(self.key, current, total)


class _TaskSignals(QObject):
    progress = Signal(str, str, int, int)
    result = Signal(str, str, object)
    error = Signal(str, str, str)
    finished = Signal(str, str, str)


class _TaskRunnable(QRunnable):
    def __init__(
        self,
        job_id: str,
        key: str,
        work: JobWork,
        cancel_event: threading.Event,
        *,
        mutating: bool,
    ) -> None:
        super().__init__()
        self.job_id = job_id
        self.key = key
        self.work = work
        self.cancel_event = cancel_event
        self.mutating = mutating
        self.signals = _TaskSignals()

    @Slot()
    def run(self) -> None:
        status: TaskStatus
        try:
            self.signals.progress.emit(self.job_id, self.key, 0, 0)
            context = JobContext(
                self.key,
                self.cancel_event,
                lambda key, current, total: self.signals.progress.emit(
                    self.job_id,
                    key,
                    current,
                    total,
                ),
            )
            if context.cancelled():
                raise TaskCancelled("后台任务已取消。")
            result = self.work(context)
            if not self.mutating and context.cancelled():
                status = "cancelled"
            else:
                self.signals.result.emit(self.job_id, self.key, result)
                status = "success"
        except TaskCancelled:
            status = "cancelled"
        except Exception as exc:
            if not self.mutating and self.cancel_event.is_set():
                status = "cancelled"
            else:
                detail = str(exc).strip() or exc.__class__.__name__
                logger.exception("后台任务失败 [%s]: %s", self.key, detail)
                self.signals.error.emit(self.job_id, self.key, detail)
                status = "error"
        self.signals.finished.emit(self.job_id, self.key, status)


@dataclass(slots=True)
class _JobRecord:
    job_id: str
    key: str
    runnable: _TaskRunnable
    mutating: bool
    on_success: JobCallback | None
    on_error: ErrorCallback | None
    on_finished: FinishedCallback | None
    stale: bool = False
    finished_emitted: bool = False
    completed: bool = False


class TaskManager(QObject):
    """线程池任务入口；GUI 回调保持线程安全并区分读写取消语义。"""

    job_progress = Signal(str, int, int)
    job_finished = Signal(str, str)
    busy_changed = Signal(bool)
    callback_error = Signal(str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        max_threads: int | None = None,
        thread_pool: QThreadPool | None = None,
    ) -> None:
        super().__init__(parent)
        self._pool = thread_pool or QThreadPool(self)
        if max_threads is not None:
            if max_threads <= 0:
                raise ValueError("线程池最大线程数必须大于 0。")
            self._pool.setMaxThreadCount(max_threads)
        elif thread_pool is None:
            self._pool.setMaxThreadCount(max(1, min(4, self._pool.maxThreadCount())))
        self._lock = threading.RLock()
        self._jobs: dict[str, _JobRecord] = {}
        self._key_to_id: dict[str, str] = {}
        self._accepting = True
        self._closed = False

    @property
    def busy(self) -> bool:
        """是否有仍未结束的业务变更任务。"""
        with self._lock:
            return any(job.mutating and not job.completed for job in self._jobs.values())

    @property
    def accepting(self) -> bool:
        """是否仍接受新任务。"""
        with self._lock:
            return self._accepting

    def submit(
        self,
        key: str,
        work: JobWork,
        *,
        on_success: JobCallback | None = None,
        on_error: ErrorCallback | None = None,
        on_finished: FinishedCallback | None = None,
        mutating: bool = False,
    ) -> bool:
        """提交任务；忙时拒绝变更任务，同一 key 淘汰旧回调。"""
        normalized_key = key.strip()
        if not normalized_key:
            raise ValueError("后台任务 key 不能为空。")
        with self._lock:
            if not self._accepting or self._closed:
                return False
            if mutating and self.busy:
                return False
            previous_id = self._key_to_id.get(normalized_key)
            previous = self._jobs.get(previous_id) if previous_id else None
            if previous is not None and not previous.finished_emitted:
                previous.stale = True
                previous.on_success = None
                previous.on_error = None
                previous.on_finished = None
                previous.runnable.cancel_event.set()
                previous.finished_emitted = True
            job_id = uuid.uuid4().hex
            cancel_event = _JobEvent()
            runnable = _TaskRunnable(
                job_id,
                normalized_key,
                work,
                cancel_event,
                mutating=mutating,
            )
            record = _JobRecord(
                job_id=job_id,
                key=normalized_key,
                runnable=runnable,
                mutating=mutating,
                on_success=on_success,
                on_error=on_error,
                on_finished=on_finished,
            )
            was_busy = self.busy
            self._jobs[job_id] = record
            self._key_to_id[normalized_key] = job_id
            runnable.signals.progress.connect(self._on_progress)
            runnable.signals.result.connect(self._on_result)
            runnable.signals.error.connect(self._on_error)
            runnable.signals.finished.connect(self._on_finished)
            now_busy = self.busy
        if previous is not None and previous.finished_emitted:
            self.job_finished.emit(previous.key, "stale")
        if was_busy != now_busy:
            self.busy_changed.emit(now_busy)
        self._pool.start(runnable)
        return True

    def cancel_job(self, key: str) -> bool:
        """设置取消令牌；不掩盖 mutating work 已正常返回的真实结果。"""
        normalized_key = key.strip()
        with self._lock:
            job_id = self._key_to_id.get(normalized_key)
            job = self._jobs.get(job_id) if job_id else None
            if job is None or job.finished_emitted:
                return False
            job.runnable.cancel_event.set()
            return True

    def cancel_all(self, *, discard_callbacks: bool = False) -> None:
        """设置全部任务取消令牌，可选择立即丢弃回调。"""
        with self._lock:
            for job in self._jobs.values():
                if job.finished_emitted:
                    continue
                job.runnable.cancel_event.set()
                if discard_callbacks:
                    job.on_success = None
                    job.on_error = None
                    job.on_finished = None

    def is_running(self, key: str) -> bool:
        """指定 key 是否仍有未完成且未被替换的任务。"""
        normalized_key = key.strip()
        with self._lock:
            job_id = self._key_to_id.get(normalized_key)
            job = self._jobs.get(job_id) if job_id else None
            return job is not None and not job.completed and not job.stale

    def shutdown(self) -> None:
        """停止接收任务、取消工作并立即丢弃 GUI 回调；不等待长任务。"""
        with self._lock:
            if self._closed:
                return
            self._accepting = False
            jobs = tuple(self._jobs.values())
            for job in jobs:
                job.runnable.cancel_event.set()
                job.on_success = None
                job.on_error = None
                job.on_finished = None
                job.stale = True
            self._pool.clear()
        for job in jobs:
            if not job.finished_emitted:
                job.finished_emitted = True
                self.job_finished.emit(job.key, "cancelled")
        with self._lock:
            self._closed = True
            self._jobs.clear()
            self._key_to_id.clear()
        self.busy_changed.emit(False)

    def wait_for_done(self, timeout_ms: int = -1) -> bool:
        """测试和受控关闭时可显式等待线程池完成。"""
        return self._pool.waitForDone(timeout_ms)

    @Slot(str, str, int, int)
    def _on_progress(
        self,
        job_id: str,
        key: str,
        current: int,
        total: int,
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.finished_emitted or job.stale:
                return
        self.job_progress.emit(key, current, total)

    @Slot(str, str, object)
    def _on_result(self, job_id: str, _key: str, result: object) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.finished_emitted or job.stale:
                return
            callback = job.on_success
            job.on_success = None
        if callback is not None:
            try:
                callback(result)
            except Exception as exc:
                detail = str(exc).strip() or exc.__class__.__name__
                logger.exception("后台任务成功回调异常: %s", detail)
                self.callback_error.emit(detail)

    @Slot(str, str, str)
    def _on_error(self, job_id: str, _key: str, message: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.finished_emitted or job.stale:
                return
            callback = job.on_error
            job.on_error = None
        if callback is not None:
            try:
                callback(message)
            except Exception as exc:
                detail = str(exc).strip() or exc.__class__.__name__
                logger.exception("后台任务错误回调异常: %s", detail)
                self.callback_error.emit(detail)

    @Slot(str, str, str)
    def _on_finished(self, job_id: str, _key: str, status: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            was_busy = self.busy
            callback = job.on_finished
            job.on_finished = None
            already_emitted = job.finished_emitted
            job.finished_emitted = True
            job.completed = True
            self._jobs.pop(job_id, None)
            if self._key_to_id.get(job.key) == job_id:
                self._key_to_id.pop(job.key, None)
            now_busy = self.busy
        if not already_emitted:
            if callback is not None:
                try:
                    callback(status)
                except Exception as exc:
                    self.callback_error.emit(str(exc).strip() or exc.__class__.__name__)
            self.job_finished.emit(job.key, status)
        if was_busy != now_busy:
            self.busy_changed.emit(now_busy)
