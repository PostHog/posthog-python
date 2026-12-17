import asyncio
import concurrent.futures
import inspect
import queue
import sys
import threading
import time
from collections.abc import Awaitable
from contextvars import Context, copy_context
from typing import Any, Callable, Optional, Tuple


class _PlainExecutorCall:
    def __init__(self, func, args, kwargs) -> None:
        self._func = func
        self._args = args
        self._kwargs = kwargs

    def __call__(self):
        return self._func(*self._args, **self._kwargs)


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
        call = _ContextExecutorCall(copy_context(), func, args)
        return super().run_in_executor(executor, call)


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
        self._abandoned: tuple[asyncio.AbstractEventLoop, threading.Event] | None = None

    def run(self, awaitable: Awaitable[Any], timeout: Optional[float] = None) -> Any:
        """Return the awaitable's result.

        With ``timeout``, raise ``TimeoutError`` after that many seconds and
        cancel the awaitable on the loop.
        """
        if threading.current_thread() is self._thread:
            self._close_awaitable(awaitable)
            raise RuntimeError("cannot synchronously run from the runner thread")

        deadline = None if timeout is None else time.monotonic() + timeout
        abandoned = self._abandoned
        if abandoned is not None and abandoned[0] is self._loop:
            # Within this call's own time budget, let the earlier awaitable finish
            # cancelling, so a call right after a timeout still runs.
            if not abandoned[1].wait(timeout):
                self._close_awaitable(awaitable)
                raise TimeoutError("an earlier awaitable is still running")

        try:
            while True:
                loop = self._ensure_loop()
                with self._lock:
                    if loop is self._loop and not self._close_requested:
                        finished = threading.Event()
                        wrapped = self._await_result(awaitable, finished, deadline)
                        try:
                            future = asyncio.run_coroutine_threadsafe(wrapped, loop)
                        except BaseException:
                            wrapped.close()
                            raise
                        break
        except BaseException:
            self._close_awaitable(awaitable)
            raise
        timed_out = False
        try:
            return future.result(
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
        except concurrent.futures.TimeoutError:
            if future.done():
                # On Python 3.11+ this is the builtin TimeoutError, which the
                # awaitable itself may have raised.
                raise
            timed_out = True
            # Cancels the task on the loop, which throws CancelledError into the
            # running awaitable, so it must not also be closed from this thread.
            self._abandoned = (loop, finished)
            future.cancel()
            raise TimeoutError(
                f"awaitable did not finish within {timeout} seconds"
            ) from None
        finally:
            if future.cancelled() and not timed_out:
                self._close_awaitable(awaitable)

    def wait_for_abandoned(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for an awaitable that timed out to
        finish on the current loop, and report whether none is still running."""
        abandoned = self._abandoned
        if abandoned is None or abandoned[0] is not self._loop:
            return True
        return abandoned[1].wait(timeout)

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
    async def _await_result(
        awaitable: Awaitable[Any],
        finished: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> Any:
        try:
            if deadline is not None and time.monotonic() >= deadline:
                # The loop picked this up after the caller gave up: never start it.
                _BackgroundEventLoopRunner._close_awaitable(awaitable)
                raise TimeoutError("awaitable expired before it started")
            return await awaitable
        finally:
            if finished is not None:
                finished.set()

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
            call = _ContextExecutorCall(copy_context(), func, args)
            return original_run_in_executor(executor, call)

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


class _BlockingCallRunner:
    """Run calls one at a time, with a time limit.

    Blocking calls run on a single daemon worker thread, so thread-local state in
    the callee, such as a lock owned by the thread that took it, carries over
    between calls. ``run_held`` instead runs a call on the caller's thread while
    holding the same slot, for work that has its own time limit, such as an
    awaitable run on an event loop.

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
        except _RunnerTimeout:
            # The slot passed to the abandoned call, or was already freed.
            raise
        except BaseException:
            self._release(call_id)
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

        def call() -> None:
            outcome: Tuple[bool, Any]
            if abandoned.is_set() or time.monotonic() >= deadline:
                # Given up on before it started: never start it late.
                with self._idle:
                    self._release_locked(call_id)
                outcomes.put((False, _RunnerTimeout("call expired before it started")))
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
                    self._worker_done.add(call_id)
            if late and outcome[0] and inspect.iscoroutine(outcome[1]):
                # Nobody will await a coroutine returned after the caller gave up.
                outcome[1].close()
            outcomes.put(outcome)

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
        except queue.Empty:
            with self._idle:
                if call_id in self._worker_done:
                    # Finished just as the wait ended; the caller still holds the slot.
                    self._worker_done.discard(call_id)
                    self._release_locked(call_id)
                elif self._running is call_id:
                    abandoned.set()
                    self._abandoned = call_id
                    # Waiters without wait_for_idle now give up at once.
                    self._idle.notify_all()
            raise _RunnerTimeout(
                f"call did not return within {timeout} seconds"
            ) from None
        with self._idle:
            self._worker_done.discard(call_id)
        if succeeded:
            return value
        raise value

    def run_held(
        self,
        func: Callable[[float], Any],
        timeout: float,
        wait_for_idle: bool = False,
        admit: Optional[Callable[[], None]] = None,
    ) -> Any:
        """Return ``func(remaining_seconds)`` run on the caller's thread while
        holding the slot. ``func`` must enforce the time limit itself."""
        deadline = time.monotonic() + timeout
        call_id = self._acquire(deadline, wait_for_idle, admit)
        try:
            return func(max(0.0, deadline - time.monotonic()))
        finally:
            self._release(call_id)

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
                    raise TimeoutError("an earlier call is still running")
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

    def _release_locked(self, call_id: object) -> None:
        if self._running is call_id:
            self._running = None
            self._abandoned = None
            self._idle.notify_all()
