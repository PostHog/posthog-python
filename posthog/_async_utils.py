import asyncio
import concurrent.futures
import inspect
import sys
import threading
import time
from collections.abc import Awaitable
from contextvars import Context, copy_context
from typing import Any, Optional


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
                        wrapped = self._await_result(awaitable, finished)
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
        awaitable: Awaitable[Any], finished: Optional[threading.Event] = None
    ) -> Any:
        try:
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
