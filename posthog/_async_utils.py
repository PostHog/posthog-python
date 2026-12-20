import asyncio
import concurrent.futures
import inspect
import queue
import sys
import threading
import time
from collections.abc import Awaitable
from contextvars import Context, ContextVar, copy_context
from typing import Any, Callable, List, Optional, Tuple


class _PlainExecutorCall:
    def __init__(self, func, args, kwargs) -> None:
        self._func = func
        self._args = args
        self._kwargs = kwargs

    def __call__(self):
        return self._func(*self._args, **self._kwargs)


class _InvocationWork:
    """Executor calls one runner invocation submitted that may still be running.

    Cancelling an awaitable doesn't stop executor work it started, such as
    ``asyncio.to_thread()``, so a timed-out invocation stays outstanding until
    that work ends too. A call cancelled before it starts never runs.
    """

    def __init__(self) -> None:
        self._idle = threading.Condition(threading.Lock())
        self._outstanding = 0

    def submit(self, submit_call: Callable[[Any], Any], func: Any):
        """Submit ``func`` to the loop's default executor, a thread pool, and
        track it until it ends."""
        call = _TrackedExecutorCall(func, self)
        with self._idle:
            self._outstanding += 1
        try:
            future = submit_call(call)
        except BaseException:
            self._settle()
            raise
        future.add_done_callback(lambda _: call.settle_if_not_started())
        return future

    def started(self, future: "concurrent.futures.Future[Any]") -> None:
        """Track work submitted to an explicit executor through the executor's
        own future. It settles only once the work has ended, even when the work
        runs in another process or its awaiter was cancelled while it ran."""
        with self._idle:
            self._outstanding += 1
        future.add_done_callback(lambda _: self._settle())

    def _settle(self) -> None:
        with self._idle:
            self._outstanding -= 1
            if self._outstanding == 0:
                self._idle.notify_all()

    def wait_idle(self, timeout: Optional[float]) -> bool:
        with self._idle:
            return self._idle.wait_for(lambda: self._outstanding == 0, timeout)


class _TrackedExecutor(concurrent.futures.Executor):
    """Passes submissions through to an explicit executor, tracking each."""

    def __init__(self, executor: concurrent.futures.Executor, work: _InvocationWork):
        self._executor = executor
        self._work = work

    def submit(self, fn, /, *args, **kwargs):
        future = self._executor.submit(fn, *args, **kwargs)
        self._work.started(future)
        return future


class _TrackedExecutorCall:
    """An executor call that settles its ``_InvocationWork`` once, when it ends."""

    def __init__(self, func: Any, work: _InvocationWork) -> None:
        self._func = func
        self._work = work
        self._lock = threading.Lock()
        self._state = "new"

    def __call__(self):
        with self._lock:
            if self._state != "new":
                raise asyncio.CancelledError()
            self._state = "running"
        try:
            return self._func()
        finally:
            self._work._settle()

    def settle_if_not_started(self) -> None:
        # A call cancelled before it started, or run in another process, settles
        # when its future does.
        with self._lock:
            if self._state != "new":
                return
            self._state = "settled"
        self._work._settle()

    def __reduce__(self):
        # Executors that serialize work run it elsewhere, so only the call travels.
        return self._func.__reduce__()


_invocation_work: "ContextVar[Optional[_InvocationWork]]" = ContextVar(
    "posthog_invocation_work", default=None
)


def _run_in_executor_tracked(loop, original_run_in_executor, executor, func, args):
    call = _ContextExecutorCall(copy_context(), func, args)
    work = _invocation_work.get()
    if work is None:
        return original_run_in_executor(executor, call)
    if executor is None:
        default = getattr(loop, "_default_executor", None)
        # A plain thread pool runs the call in this process, so the call itself
        # can report when it ends. Any other default, such as an
        # InterpreterPoolExecutor, may serialize it, so its future is tracked.
        if (
            default is not None
            and type(default) is not concurrent.futures.ThreadPoolExecutor
        ):
            # Passing the default explicitly skips asyncio's own check that it
            # hasn't been shut down, so run that check here.
            check = getattr(loop, "_check_default_executor", None)
            if check is not None:
                check()
            executor = default
    if executor is not None:
        return original_run_in_executor(_TrackedExecutor(executor, work), call)
    # Left to the loop, which keeps asyncio's own default executor handling.
    return work.submit(lambda wrapped: original_run_in_executor(None, wrapped), call)


class _ContextExecutorCall:
    """Carry context in-process while remaining safe for serializing executors."""

    def __init__(self, context: Context, func, args, kwargs=None) -> None:
        self._context = context
        self._func = func
        self._args = args
        self._kwargs = kwargs or {}

    def __call__(self):
        return self._context.run(self._func, *self._args, **self._kwargs)

    def __reduce__(self):
        # Context objects are not picklable and are process-local. Executors
        # that serialize work reconstruct a plain call instead.
        return (_PlainExecutorCall, (self._func, self._args, self._kwargs))


if sys.platform == "win32":
    from asyncio.windows_events import ProactorEventLoop as _PlatformEventLoop
else:
    _PlatformEventLoop = asyncio.SelectorEventLoop


class _ContextEventLoop(_PlatformEventLoop):
    def run_in_executor(self, executor, func, *args):  # type: ignore[override]
        return _run_in_executor_tracked(
            self, super().run_in_executor, executor, func, args
        )


class _LoopStartup:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.error: BaseException | None = None


class _BackgroundEventLoopRunner:
    """Run awaitables to completion on a reusable background event loop."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._closing_threads: set[threading.Thread] = set()
        self._startup: _LoopStartup | None = None
        self._close_requested = False
        self._lock = threading.Lock()
        # The loop and an event set once the last timed-out awaitable has finished
        # on it. Until then no more work is queued, so a stuck awaitable can't
        # make tasks pile up.
        # Every invocation that timed out and may still be running, with its loop,
        # an event set once its awaitable ends, and the executor work it started.
        self._abandoned: list[
            tuple[asyncio.AbstractEventLoop, threading.Event, _InvocationWork]
        ] = []
        self._abandoned_lock = threading.Lock()

    def run(self, awaitable: Awaitable[Any], timeout: Optional[float] = None) -> Any:
        """Return the awaitable's result.

        With ``timeout``, raise ``TimeoutError`` after that many seconds and
        cancel the awaitable on the loop.
        """
        if threading.current_thread() is self._thread:
            self._close_awaitable(awaitable)
            raise RuntimeError("cannot synchronously run from the runner thread")

        deadline = None if timeout is None else time.monotonic() + timeout
        # Within this call's own time budget, let an earlier awaitable that timed
        # out finish cancelling, along with executor work it started, so a call
        # right after a timeout still runs but stuck work can't pile up.
        if not self.wait_for_abandoned(timeout):
            self._close_awaitable(awaitable)
            raise TimeoutError("an earlier awaitable is still running")

        try:
            while True:
                loop = self._ensure_loop()
                with self._lock:
                    if loop is self._loop and not self._close_requested:
                        finished = threading.Event()
                        work = _InvocationWork()
                        future: "concurrent.futures.Future[Any]" = (
                            concurrent.futures.Future()
                        )
                        loop.call_soon_threadsafe(
                            self._start_task,
                            loop,
                            awaitable,
                            future,
                            finished,
                            deadline,
                            work,
                        )
                        break
        except BaseException:
            self._close_awaitable(awaitable)
            raise
        abandoned = False
        try:
            return future.result(
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
        except BaseException as error:
            if future.done():
                # The awaitable's own outcome, which on Python 3.11+ may be the
                # builtin TimeoutError.
                raise
            # The wait timed out or was interrupted, such as by KeyboardInterrupt,
            # while the awaitable may still be running: give up on it either way.
            abandoned = True
            # Cancels the task on the loop, which throws CancelledError into the
            # running awaitable, so it must not also be closed from this thread.
            with self._abandoned_lock:
                self._abandoned.append((loop, finished, work))
            future.cancel()
            if isinstance(error, concurrent.futures.TimeoutError):
                raise TimeoutError(
                    f"awaitable did not finish within {timeout} seconds"
                ) from None
            raise
        finally:
            if future.cancelled() and not abandoned:
                self._close_awaitable(awaitable)

    def wait_for_abandoned(self, timeout: Optional[float]) -> bool:
        """Wait up to ``timeout`` seconds, or forever with ``None``, for the last
        awaitable that timed out on the current loop to finish, together with the
        executor work it started, and report whether none of it is still running."""
        deadline = None if timeout is None else time.monotonic() + timeout

        def remaining() -> Optional[float]:
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        while True:
            # Read again on each pass: another call can time out while this one
            # is waiting for an earlier one.
            with self._abandoned_lock:
                # Invocations on an earlier loop can't hold this loop's work.
                self._abandoned = [a for a in self._abandoned if a[0] is self._loop]
                if not self._abandoned:
                    return True
                # Called from executor work of one of these invocations, which
                # would otherwise wait for itself.
                current = _invocation_work.get()
                if current is not None and any(
                    a[2] is current for a in self._abandoned
                ):
                    return False
                entry = self._abandoned[0]
            _loop, finished, work = entry
            if not finished.wait(remaining()) or not work.wait_idle(remaining()):
                return False
            with self._abandoned_lock:
                if entry in self._abandoned:
                    self._abandoned.remove(entry)

    def close(self, timeout: Optional[float] = None) -> None:
        """Stop the loop and wait for its thread.

        With ``timeout``, stop waiting after that many seconds. A loop blocked
        by its awaitables is then left to finish on its daemon thread.
        """
        current = threading.current_thread()
        with self._lock:
            loop = self._loop
            thread = self._thread
            if thread is None:
                return
            self._close_requested = True
            if loop is None:
                if self._startup is not None:
                    self._startup.error = RuntimeError("runner closed during startup")
            else:
                self._loop = None
                self._thread = None
                self._closing_threads.add(thread)

        if loop is None:
            if thread is not current:
                thread.join(timeout)
            return

        if loop.is_closed():
            with self._lock:
                self._closing_threads.discard(thread)
            return

        if thread is current:
            loop.call_soon(loop.stop)
            return

        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout)

    def owns_thread(self, thread: threading.Thread) -> bool:
        with self._lock:
            return thread is self._thread or thread in self._closing_threads

    @staticmethod
    def _close_awaitable(awaitable: Awaitable[Any]) -> None:
        if inspect.iscoroutine(awaitable):
            awaitable.close()

    @staticmethod
    def _start_task(
        loop: asyncio.AbstractEventLoop,
        awaitable: Awaitable[Any],
        future: "concurrent.futures.Future[Any]",
        finished: threading.Event,
        deadline: Optional[float],
        work: _InvocationWork,
    ) -> None:
        """Run on the loop: start ``awaitable`` as a task whose outcome goes to
        ``future``, and set ``finished`` once it has ended or will never start."""
        if future.cancelled() or (
            deadline is not None and time.monotonic() >= deadline
        ):
            # The loop picked this up after the caller gave up: never start it.
            _BackgroundEventLoopRunner._close_awaitable(awaitable)
            finished.set()
            _BackgroundEventLoopRunner._settle_future(
                future, error=TimeoutError("awaitable expired before it started")
            )
            return
        started = threading.Event()
        wrapped = _BackgroundEventLoopRunner._await_result(
            awaitable, future, deadline, started, work
        )
        try:
            task = loop.create_task(wrapped)
        except BaseException as error:
            # Such as an installed task factory raising: report it to the caller.
            wrapped.close()
            _BackgroundEventLoopRunner._close_awaitable(awaitable)
            finished.set()
            _BackgroundEventLoopRunner._settle_future(future, error=error)
            if not isinstance(error, Exception):
                raise
            return

        def task_done(task: "asyncio.Task[Any]") -> None:
            if not started.is_set():
                # Cancelled before its first step, which never enters the body.
                _BackgroundEventLoopRunner._close_awaitable(awaitable)
            finished.set()
            if task.cancelled():
                future.cancel()
            elif task.exception() is not None:
                _BackgroundEventLoopRunner._settle_future(
                    future, error=task.exception()
                )
            else:
                _BackgroundEventLoopRunner._settle_future(future, result=task.result())

        def future_done(future: "concurrent.futures.Future[Any]") -> None:
            if not future.cancelled():
                return
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                # The loop has closed, which already cancelled the task.
                pass

        task.add_done_callback(task_done)
        future.add_done_callback(future_done)

    @staticmethod
    def _settle_future(
        future: "concurrent.futures.Future[Any]",
        result: Any = None,
        error: Optional[BaseException] = None,
    ) -> None:
        try:
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)
        except concurrent.futures.InvalidStateError:
            # The caller cancelled it after giving up.
            pass

    @staticmethod
    async def _await_result(
        awaitable: Awaitable[Any],
        future: "concurrent.futures.Future[Any]",
        deadline: Optional[float],
        started: threading.Event,
        work: _InvocationWork,
    ) -> Any:
        started.set()
        if future.cancelled() or (
            deadline is not None and time.monotonic() >= deadline
        ):
            # The caller gave up before the task's first step: never start it.
            _BackgroundEventLoopRunner._close_awaitable(awaitable)
            raise TimeoutError("awaitable expired before it started")
        # This task runs in its own copy of the context, so only executor work
        # this invocation starts is tracked against it.
        _invocation_work.set(work)
        return await awaitable

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            ready_loop = self._ready_loop()
            if ready_loop is not None:
                return ready_loop

            startup: _LoopStartup
            if self._thread is None or not self._thread.is_alive():
                startup = _LoopStartup()
                self._startup = startup
                self._close_requested = False
                self._thread = threading.Thread(
                    target=self._run_loop,
                    args=(startup,),
                    name="PostHogBackgroundEventLoopRunner",
                    daemon=True,
                )
                self._thread.start()
            else:
                existing_startup = self._startup
                if existing_startup is None:
                    raise RuntimeError("event loop startup state is unavailable")
                startup = existing_startup

        startup.done.wait()
        if startup.error is not None:
            raise startup.error
        if startup.loop is None:
            raise RuntimeError("event loop startup completed without a loop")
        return startup.loop

    def _run_loop(self, startup: _LoopStartup) -> None:
        loop = None
        try:
            loop = asyncio.new_event_loop()
            loop = self._install_context_executor(loop)
            asyncio.set_event_loop(loop)
        except BaseException as error:
            self._fail_startup(startup, loop, error)
            return

        with self._lock:
            self._loop = loop
            startup.loop = loop
            close_requested = self._close_requested
            if close_requested and startup.error is None:
                startup.error = RuntimeError("runner closed during startup")
            startup.done.set()

        if close_requested:
            loop.call_soon(loop.stop)

        try:
            loop.run_forever()
        finally:
            self._close_loop(loop)
            current = threading.current_thread()
            with self._lock:
                if self._thread is current:
                    self._thread = None
                if self._loop is loop:
                    self._loop = None
                if self._startup is startup:
                    self._startup = None
                self._closing_threads.discard(current)

    def _ready_loop(self) -> asyncio.AbstractEventLoop | None:
        if (
            self._loop is not None
            and self._thread is not None
            and self._thread.is_alive()
            and not self._loop.is_closed()
        ):
            return self._loop
        return None

    @staticmethod
    def _close_loop(loop: asyncio.AbstractEventLoop) -> None:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        asyncio.set_event_loop(None)
        loop.close()

    @staticmethod
    def _install_context_executor(
        loop: asyncio.AbstractEventLoop,
    ) -> asyncio.AbstractEventLoop:
        original_run_in_executor = loop.run_in_executor

        def run_in_executor(executor, func, *args):
            return _run_in_executor_tracked(
                loop, original_run_in_executor, executor, func, args
            )

        try:
            setattr(loop, "run_in_executor", run_in_executor)
        except (AttributeError, TypeError):
            # A loop that cannot carry callback context is unsafe for
            # lifecycle re-entry from executor threads. Use the equivalent
            # context-aware platform loop rather than silently losing it.
            loop.close()
            loop = _ContextEventLoop()
        return loop

    def _fail_startup(
        self,
        startup: _LoopStartup,
        loop: asyncio.AbstractEventLoop | None,
        error: BaseException,
    ) -> None:
        if loop is not None and not loop.is_closed():
            loop.close()
        with self._lock:
            if startup.error is None:
                startup.error = error
            if self._thread is threading.current_thread():
                self._thread = None
            startup.done.set()


class _RunnerTimeout(TimeoutError):
    """Raised when the runner stops waiting for a call, as opposed to a
    ``TimeoutError`` raised by the call itself."""


class _CallExpiredBeforeStart(_RunnerTimeout):
    """Raised when the runner gives up on a call before it started."""


class _EarlierCallRunning(TimeoutError):
    """Raised when a call can't start because an earlier call still holds the
    runner, as opposed to the call itself timing out."""


class _BlockingCallRunner:
    """Run calls one at a time, with a time limit.

    Blocking calls run on a single daemon worker thread, so thread-local state in
    the callee, such as a lock owned by the thread that took it, carries over
    between calls. ``run_then_held`` also runs a follow-up on the caller's thread
    while holding the same slot, for work that has its own time limit, such as
    awaiting on an event loop an awaitable the call returned.

    A call waits, within its own time limit, for the one before it. While a call
    that timed out is still running, later calls raise ``TimeoutError`` straight
    away, or with ``wait_for_idle`` once it outlasts their own time limit, so a
    stuck call can't pile up work or let an old call finish after a newer one.
    ``admit`` runs when a call takes the slot, so it sees the state at the moment
    the call starts.
    """

    def __init__(self) -> None:
        self._idle = threading.Condition(threading.Lock())
        self._running: Optional[object] = None
        self._abandoned: Optional[object] = None
        self._work: "queue.SimpleQueue[Optional[Callable[[], None]]]" = (
            queue.SimpleQueue()
        )
        self._worker: Optional[threading.Thread] = None
        self._closed = False
        self._worker_done: set = set()

    def run(
        self,
        func: Callable[[], Any],
        timeout: float,
        wait_for_idle: bool = False,
        admit: Optional[Callable[[], None]] = None,
    ) -> Any:
        """Return ``func()``, or re-raise its error, run on the worker thread.

        Raise ``TimeoutError`` when it does not return within ``timeout`` seconds;
        it then keeps running and its result is discarded.
        """
        deadline = time.monotonic() + timeout
        call_id = self._acquire(deadline, wait_for_idle, admit)
        return self._run_on_worker(call_id, func, deadline, timeout, release=True)

    def run_then_held(
        self,
        func: Callable[[], Any],
        then: Callable[[Any, float], Any],
        timeout: float,
        wait_for_idle: bool = False,
        admit: Optional[Callable[[], None]] = None,
    ) -> Any:
        """Run ``func()`` on the worker thread, then ``then(result, remaining)``
        on the caller's thread, holding the slot across both and sharing one time
        limit. ``then`` must enforce the remaining time itself."""
        deadline = time.monotonic() + timeout
        call_id = self._acquire(deadline, wait_for_idle, admit)
        try:
            result = self._run_on_worker(
                call_id, func, deadline, timeout, release=False
            )
        except BaseException:
            # A call given up on keeps the slot until it ends; otherwise free it.
            self._release_unless_abandoned(call_id)
            raise
        try:
            return then(result, max(0.0, deadline - time.monotonic()))
        finally:
            self._release(call_id)

    def _run_on_worker(
        self,
        call_id: object,
        func: Callable[[], Any],
        deadline: float,
        timeout: float,
        release: bool,
    ) -> Any:
        outcomes: "queue.SimpleQueue[Tuple[bool, Any]]" = queue.SimpleQueue()
        context = copy_context()
        # Set by the caller when it stops waiting, so the worker frees the slot it
        # would otherwise leave to the caller.
        abandoned = threading.Event()
        # Set by the worker under the runner lock when it starts the call.
        started = threading.Event()
        # The outcome, recorded under the runner lock as the call finishes, so a
        # caller whose wait ends just then can read it without another wait.
        finished: List[Tuple[bool, Any]] = []

        def call() -> None:
            outcome: Tuple[bool, Any]
            with self._idle:
                expired = abandoned.is_set() or time.monotonic() >= deadline
                if expired:
                    # Given up on before it started: never start it late.
                    self._release_locked(call_id)
                else:
                    started.set()
            if expired:
                outcomes.put(
                    (False, _CallExpiredBeforeStart("call expired before it started"))
                )
                return
            try:
                outcome = (True, context.run(func))
            except BaseException as error:
                outcome = (False, error)
            # Freed before the outcome is published, so the caller's next call
            # doesn't find the runner busy.
            with self._idle:
                late = abandoned.is_set()
                if release or late:
                    self._release_locked(call_id)
                else:
                    finished.append(outcome)
                    self._worker_done.add(call_id)
            if late and outcome[0] and inspect.iscoroutine(outcome[1]):
                # Nobody will await a coroutine returned after the caller gave up.
                outcome[1].close()
            outcomes.put(outcome)

        if time.monotonic() >= deadline:
            # Expired already: don't start the worker thread just to reject it.
            self._release(call_id)
            raise _CallExpiredBeforeStart("call expired before it started")
        try:
            self._ensure_worker()
        except BaseException:
            self._release(call_id)
            raise
        self._work.put(call)

        try:
            succeeded, value = outcomes.get(
                timeout=max(0.0, deadline - time.monotonic())
            )
        except BaseException as error:
            # Timed out, or interrupted, such as by KeyboardInterrupt: either way
            # the call may still be queued or running, so give up on it.
            never_started = False
            with self._idle:
                finished_as_wait_ended = call_id in self._worker_done
                if finished_as_wait_ended:
                    # Finished just as the wait ended; the caller still holds the slot.
                    self._worker_done.discard(call_id)
                    self._release_locked(call_id)
                elif not started.is_set():
                    # The worker drops it unstarted, or already has: free the slot.
                    abandoned.set()
                    never_started = True
                    self._release_locked(call_id)
                elif self._running is call_id:
                    abandoned.set()
                    self._abandoned = call_id
                    # Waiters without wait_for_idle now give up at once.
                    self._idle.notify_all()
            if finished_as_wait_ended:
                succeeded, value = finished[0]
                if succeeded and inspect.iscoroutine(value):
                    value.close()
            if not isinstance(error, queue.Empty):
                raise
            if never_started:
                raise _CallExpiredBeforeStart(
                    "call expired before it started"
                ) from None
            raise _RunnerTimeout(
                f"call did not return within {timeout} seconds"
            ) from None
        with self._idle:
            self._worker_done.discard(call_id)
        if succeeded:
            return value
        raise value

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """Wait up to ``timeout`` seconds, or forever with ``None``, until no call
        holds the runner, and report whether none does."""
        with self._idle:
            return self._idle.wait_for(lambda: self._running is None, timeout)

    def close(self) -> None:
        """Stop the worker thread once its current call, if any, returns."""
        with self._idle:
            self._closed = True
            worker = self._worker
            self._worker = None
        if worker is not None:
            self._work.put(None)

    def _acquire(
        self,
        deadline: float,
        wait_for_idle: bool,
        admit: Optional[Callable[[], None]],
    ) -> object:
        call_id = object()
        with self._idle:
            while self._running is not None:
                remaining = deadline - time.monotonic()
                abandoned = self._abandoned is self._running
                if remaining <= 0 or (abandoned and not wait_for_idle):
                    raise _EarlierCallRunning("an earlier call is still running")
                self._idle.wait(remaining)
            if admit is not None:
                admit()
            self._running = call_id
        return call_id

    def _ensure_worker(self) -> None:
        with self._idle:
            if self._closed:
                raise RuntimeError("the runner is closed")
            if self._worker is not None and self._worker.is_alive():
                return
            worker = threading.Thread(
                target=self._work_loop, name="PostHogBlockingCallRunner", daemon=True
            )
            worker.start()
            self._worker = worker

    def _work_loop(self) -> None:
        while True:
            call = self._work.get()
            if call is None:
                return
            call()
            # Drop the finished call, so the idle worker holds no references.
            call = None

    def _release(self, call_id: object) -> None:
        with self._idle:
            self._release_locked(call_id)

    def _release_unless_abandoned(self, call_id: object) -> None:
        with self._idle:
            if self._abandoned is not call_id:
                self._release_locked(call_id)

    def _release_locked(self, call_id: object) -> None:
        if self._running is call_id:
            self._running = None
            self._abandoned = None
            self._idle.notify_all()
