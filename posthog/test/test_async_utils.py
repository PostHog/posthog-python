import asyncio
import os
import queue
import concurrent.futures
import threading
import time
import unittest
from unittest import mock

import pytest

from posthog._async_utils import (
    _BackgroundEventLoopRunner,
    _BlockingCallRunner,
    _CallExpiredBeforeStart,
    _LoopStartup,
)


class _PausingEvent:
    def __init__(self) -> None:
        self._completed = threading.Event()
        self.waiter_paused = threading.Event()
        self.release_waiter = threading.Event()

    def set(self) -> None:
        self._completed.set()

    def wait(self, timeout=None) -> bool:
        if not self._completed.wait(timeout):
            return False
        self.waiter_paused.set()
        return self.release_waiter.wait(2)


class TestBackgroundEventLoopRunner(unittest.TestCase):
    def test_startup_error_is_reported(self):
        runner = _BackgroundEventLoopRunner()
        awaitable = asyncio.sleep(0)

        with mock.patch(
            "posthog._async_utils.asyncio.new_event_loop",
            side_effect=RuntimeError("startup failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                runner.run(awaitable)

        self.assertIsNone(awaitable.cr_frame)

    def test_close_waits_for_run_during_startup(self):
        runner = _BackgroundEventLoopRunner()
        construction_started = threading.Event()
        release_construction = threading.Event()
        run_errors = []

        original_new_event_loop = asyncio.new_event_loop

        def create_loop():
            construction_started.set()
            self.assertTrue(release_construction.wait(2))
            return original_new_event_loop()

        def run():
            awaitable = asyncio.sleep(0)
            try:
                runner.run(awaitable)
            except BaseException as error:
                awaitable.close()
                run_errors.append(error)

        with mock.patch(
            "posthog._async_utils.asyncio.new_event_loop", side_effect=create_loop
        ):
            run_thread = threading.Thread(target=run)
            run_thread.start()
            self.assertTrue(construction_started.wait(1))

            close_thread = threading.Thread(target=runner.close)
            close_thread.start()
            deadline = time.monotonic() + 1
            while not runner._close_requested:
                if time.monotonic() >= deadline:
                    self.fail("close did not reach startup state")
                time.sleep(0.001)
            release_construction.set()
            run_thread.join(2)
            close_thread.join(2)

        self.assertFalse(run_thread.is_alive())
        self.assertFalse(close_thread.is_alive())
        self.assertEqual(len(run_errors), 1)
        self.assertRegex(str(run_errors[0]), "closed during startup")
        self.assertIsNone(runner._thread)
        self.assertIsNone(runner._loop)

    def test_run_retries_when_close_wins_after_startup_completes(self):
        runner = _BackgroundEventLoopRunner()
        first_startup = _LoopStartup()
        first_startup.done = _PausingEvent()  # type: ignore[assignment]
        second_startup = _LoopStartup()
        run_results = []
        run_errors = []

        async def result():
            return 42

        def run():
            try:
                run_results.append(runner.run(result()))
            except BaseException as error:
                run_errors.append(error)

        with mock.patch(
            "posthog._async_utils._LoopStartup",
            side_effect=[first_startup, second_startup],
        ):
            run_thread = threading.Thread(target=run)
            run_thread.start()
            self.assertTrue(first_startup.done.waiter_paused.wait(1))

            runner.close()
            first_startup.done.release_waiter.set()
            run_thread.join(2)

        runner.close()
        self.assertFalse(run_thread.is_alive())
        self.assertEqual(run_errors, [])
        self.assertEqual(run_results, [42])

    def test_startup_failure_state_is_not_overwritten_by_next_attempt(self):
        runner = _BackgroundEventLoopRunner()
        first_startup = _LoopStartup()
        first_startup.done = _PausingEvent()  # type: ignore[assignment]
        second_startup = _LoopStartup()
        original_new_event_loop = asyncio.new_event_loop
        loop_attempt = 0
        first_errors = []
        second_results = []

        def create_loop():
            nonlocal loop_attempt
            loop_attempt += 1
            if loop_attempt == 1:
                raise RuntimeError("first startup failed")
            return original_new_event_loop()

        async def result():
            return 42

        first_awaitable = asyncio.sleep(0)

        def first_run():
            try:
                runner.run(first_awaitable)
            except BaseException as error:
                first_errors.append(error)

        def second_run():
            second_results.append(runner.run(result()))

        with (
            mock.patch(
                "posthog._async_utils._LoopStartup",
                side_effect=[first_startup, second_startup],
            ),
            mock.patch(
                "posthog._async_utils.asyncio.new_event_loop",
                side_effect=create_loop,
            ),
        ):
            first_thread = threading.Thread(target=first_run)
            first_thread.start()
            self.assertTrue(first_startup.done.waiter_paused.wait(1))

            second_thread = threading.Thread(target=second_run)
            second_thread.start()
            second_thread.join(2)

            first_startup.done.release_waiter.set()
            first_thread.join(2)

        runner.close()
        self.assertFalse(first_thread.is_alive())
        self.assertFalse(second_thread.is_alive())
        self.assertEqual(len(first_errors), 1)
        self.assertRegex(str(first_errors[0]), "first startup failed")
        self.assertEqual(second_results, [42])
        self.assertIsNone(first_awaitable.cr_frame)

    def test_close_closes_awaitable_cancelled_before_first_step(self):
        runner = _BackgroundEventLoopRunner()
        runner.run(asyncio.sleep(0))
        loop = runner._loop
        self.assertIsNotNone(loop)

        loop_blocked = threading.Event()
        release_loop = threading.Event()
        scheduled = threading.Event()
        run_errors = []
        original_call_soon_threadsafe = loop.call_soon_threadsafe  # type: ignore[union-attr]

        def block_loop():
            loop_blocked.set()
            self.assertTrue(release_loop.wait(2))

        def schedule(callback, *args):
            handle = original_call_soon_threadsafe(callback, *args)
            if callback == runner._start_task:
                scheduled.set()
            return handle

        loop.call_soon_threadsafe(block_loop)  # type: ignore[union-attr]
        self.assertTrue(loop_blocked.wait(1))
        awaitable = asyncio.sleep(0)

        def run():
            try:
                runner.run(awaitable)
            except BaseException as error:
                run_errors.append(error)

        with mock.patch.object(loop, "call_soon_threadsafe", side_effect=schedule):
            run_thread = threading.Thread(target=run)
            run_thread.start()
            self.assertTrue(scheduled.wait(1))

            close_thread = threading.Thread(target=runner.close)
            close_thread.start()
            release_loop.set()
            run_thread.join(2)
            close_thread.join(2)

        self.assertFalse(run_thread.is_alive())
        self.assertFalse(close_thread.is_alive())
        self.assertEqual(len(run_errors), 1)
        self.assertIsNone(awaitable.cr_frame)

    # Python 3.14 deprecates the event loop policy API exercised here.
    @pytest.mark.filterwarnings(
        r"ignore:'asyncio\.(get_event_loop_policy|set_event_loop_policy|DefaultEventLoopPolicy)' is deprecated:DeprecationWarning"
    )
    def test_runner_preserves_configured_event_loop_policy(self):
        runner = _BackgroundEventLoopRunner()
        original_policy = asyncio.get_event_loop_policy()

        class Policy(asyncio.DefaultEventLoopPolicy):
            loop = None

            def new_event_loop(self):
                self.loop = super().new_event_loop()
                return self.loop

        policy = Policy()

        async def running_loop():
            return asyncio.get_running_loop()

        try:
            asyncio.set_event_loop_policy(policy)
            self.assertIs(runner.run(running_loop()), policy.loop)
            runner.close()
        finally:
            asyncio.set_event_loop_policy(original_policy)

    # Python 3.14 deprecates the event loop policy API exercised here.
    @pytest.mark.filterwarnings(
        r"ignore:'asyncio\.(get_event_loop_policy|set_event_loop_policy|DefaultEventLoopPolicy)' is deprecated:DeprecationWarning"
    )
    def test_runner_uses_context_aware_fallback_for_read_only_policy_loop(self):
        runner = _BackgroundEventLoopRunner()
        original_policy = asyncio.get_event_loop_policy()

        class ReadOnlyLoop(asyncio.SelectorEventLoop):
            def __setattr__(self, name, value):
                if name == "run_in_executor":
                    raise AttributeError("run_in_executor is read-only")
                super().__setattr__(name, value)

        class Policy(asyncio.DefaultEventLoopPolicy):
            loop = None

            def new_event_loop(self):
                self.loop = ReadOnlyLoop()
                return self.loop

        policy = Policy()

        async def running_loop():
            return asyncio.get_running_loop()

        try:
            asyncio.set_event_loop_policy(policy)
            running = runner.run(running_loop())
            self.assertIsNot(running, policy.loop)
            self.assertTrue(policy.loop.is_closed())
        finally:
            runner.close()
            asyncio.set_event_loop_policy(original_policy)

    def test_run_from_runner_thread_fails_instead_of_deadlocking(self):
        runner = _BackgroundEventLoopRunner()

        async def reenter():
            awaitable = asyncio.sleep(0)
            try:
                with self.assertRaisesRegex(RuntimeError, "runner thread"):
                    runner.run(awaitable)
            finally:
                awaitable.close()

        runner.run(reenter())
        runner.close()

    def test_close_from_runner_thread_allows_fresh_loop(self):
        runner = _BackgroundEventLoopRunner()

        async def close_runner():
            runner.close()

        runner.run(close_runner())
        runner.run(asyncio.sleep(0))
        runner.close()

    def test_run_timeout_raises_and_cancels_awaitable(self):
        runner = _BackgroundEventLoopRunner()
        cancelled = threading.Event()

        async def hang():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        try:
            with self.assertRaises(TimeoutError):
                runner.run(hang(), timeout=0.05)
            self.assertTrue(cancelled.wait(1))
            self.assertEqual(runner.run(asyncio.sleep(0, "ok"), timeout=1), "ok")
        finally:
            runner.close()

    def test_run_keeps_timeout_error_raised_by_awaitable(self):
        runner = _BackgroundEventLoopRunner()

        async def fail():
            raise TimeoutError("provider timed out")

        try:
            for timeout in (None, 1):
                with self.assertRaisesRegex(TimeoutError, "provider timed out"):
                    runner.run(fail(), timeout=timeout)
        finally:
            runner.close()

    def test_run_refuses_work_while_a_timed_out_awaitable_blocks_the_loop(self):
        runner = _BackgroundEventLoopRunner()
        release = threading.Event()

        async def block_loop():
            release.wait()

        try:
            with self.assertRaises(TimeoutError):
                runner.run(block_loop(), timeout=0.05)
            loop = runner._loop
            assert loop is not None
            queued_before = len(loop._ready)  # type: ignore[attr-defined]

            for _ in range(5):
                with self.assertRaisesRegex(TimeoutError, "earlier awaitable"):
                    runner.run(asyncio.sleep(0), timeout=0.01)

            self.assertEqual(len(loop._ready), queued_before)  # type: ignore[attr-defined]

            release.set()
            self.assertEqual(runner.run(asyncio.sleep(0, "ok"), timeout=1), "ok")
        finally:
            release.set()
            runner.close()

    def test_run_refuses_work_while_cancellation_cleanup_is_pending(self):
        runner = _BackgroundEventLoopRunner()
        cleanup_started = threading.Event()
        release_cleanup = asyncio.Event()
        started = 0

        async def slow_cleanup():
            nonlocal started
            started += 1
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()

        try:
            with self.assertRaises(TimeoutError):
                runner.run(slow_cleanup(), timeout=0.05)
            self.assertTrue(cleanup_started.wait(1))

            for _ in range(5):
                with self.assertRaisesRegex(TimeoutError, "earlier awaitable"):
                    runner.run(slow_cleanup(), timeout=0.01)
            self.assertEqual(started, 1)

            loop = runner._loop
            assert loop is not None
            loop.call_soon_threadsafe(release_cleanup.set)
            self.assertEqual(runner.run(asyncio.sleep(0, "ok"), timeout=1), "ok")
        finally:
            runner.close()

    def test_run_shares_its_timeout_with_waiting_for_an_earlier_awaitable(self):
        runner = _BackgroundEventLoopRunner()

        async def slow_cleanup():
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.2)

        try:
            with self.assertRaises(TimeoutError):
                runner.run(slow_cleanup(), timeout=0.05)
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                runner.run(asyncio.Event().wait(), timeout=0.3)
            self.assertLess(time.monotonic() - started, 0.45)
        finally:
            runner.close()

    def test_run_after_a_cooperative_timeout_runs_the_next_awaitable(self):
        runner = _BackgroundEventLoopRunner()

        try:
            with self.assertRaises(TimeoutError):
                runner.run(asyncio.Event().wait(), timeout=0.05)
            self.assertEqual(runner.run(asyncio.sleep(0, "ok"), timeout=1), "ok")
        finally:
            runner.close()

    def test_an_awaitable_given_up_on_before_it_starts_never_runs(self):
        runner = _BackgroundEventLoopRunner()
        release = threading.Event()
        ran = []

        async def block_loop():
            release.wait(2)

        async def provider():
            ran.append(True)

        try:
            runner.run(asyncio.sleep(0))
            loop = runner._loop
            assert loop is not None
            asyncio.run_coroutine_threadsafe(block_loop(), loop)
            with self.assertRaises(TimeoutError):
                runner.run(provider(), timeout=0.05)
            release.set()
            self.assertTrue(runner.wait_for_abandoned(0.5))
            self.assertEqual(ran, [])
        finally:
            release.set()
            runner.close()

    def test_an_interrupted_wait_cancels_and_tracks_the_awaitable(self):
        runner = _BackgroundEventLoopRunner()
        started = threading.Event()
        cancelled = threading.Event()
        release_cleanup = threading.Event()

        async def hang():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                # Cancellation cleanup that blocks the loop until released.
                release_cleanup.wait(2)
                raise

        class InterruptedFuture(concurrent.futures.Future):
            def result(self, timeout=None):
                assert started.wait(2)
                raise KeyboardInterrupt

        try:
            runner.run(asyncio.sleep(0))
            with mock.patch(
                "posthog._async_utils.concurrent.futures.Future", InterruptedFuture
            ):
                with self.assertRaises(KeyboardInterrupt):
                    runner.run(hang(), timeout=5)
            self.assertTrue(cancelled.wait(2))
            self.assertFalse(runner.wait_for_abandoned(0.05))
            release_cleanup.set()
            self.assertTrue(runner.wait_for_abandoned(2))
            self.assertEqual(runner.run(asyncio.sleep(0, "ok"), timeout=1), "ok")
        finally:
            release_cleanup.set()
            runner.close()

    def test_a_task_creation_error_is_raised_and_does_not_block_later_calls(self):
        runner = _BackgroundEventLoopRunner()

        def failing_task_factory(loop, coro, **kwargs):
            raise RuntimeError("task factory failed")

        async def provider():
            pass

        try:
            runner.run(asyncio.sleep(0))
            loop = runner._loop
            assert loop is not None
            loop.set_task_factory(failing_task_factory)
            awaitable = provider()
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "task factory failed"):
                runner.run(awaitable, timeout=1)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertIsNone(awaitable.cr_frame)
            loop.set_task_factory(None)
            self.assertTrue(runner.wait_for_abandoned(0))
            self.assertEqual(runner.run(asyncio.sleep(0, "ok"), timeout=0.5), "ok")
        finally:
            runner.close(timeout=0.5)

    def test_runner_recovers_after_awaitable_times_out_before_starting(self):
        runner = _BackgroundEventLoopRunner()
        blocked = threading.Event()
        release = threading.Event()
        ran = []

        async def block_loop():
            blocked.set()
            release.wait(2)

        async def provider():
            ran.append(True)

        try:
            runner.run(asyncio.sleep(0))
            loop = runner._loop
            assert loop is not None
            asyncio.run_coroutine_threadsafe(block_loop(), loop)
            self.assertTrue(blocked.wait(1.0))
            awaitable = provider()
            with self.assertRaises(TimeoutError):
                runner.run(awaitable, timeout=0.05)
            release.set()
            self.assertTrue(runner.wait_for_abandoned(0.5))
            self.assertIsNone(awaitable.cr_frame)
            self.assertEqual(runner.run(asyncio.sleep(0, "ok"), timeout=0.5), "ok")
            self.assertEqual(ran, [])
        finally:
            release.set()
            runner.close(timeout=0.5)

    def test_executor_work_of_a_timed_out_awaitable_blocks_later_calls(self):
        runner = _BackgroundEventLoopRunner()
        release = threading.Event()
        ran = []

        async def provider_on_a_thread():
            await asyncio.to_thread(release.wait, 2)

        async def later():
            ran.append(True)

        try:
            with self.assertRaises(TimeoutError):
                runner.run(provider_on_a_thread(), timeout=0.05)
            # The awaiter is cancelled, but its thread is still running.
            self.assertFalse(runner.wait_for_abandoned(0.05))
            with self.assertRaisesRegex(TimeoutError, "earlier awaitable"):
                runner.run(later(), timeout=0.05)
            self.assertEqual(ran, [])

            release.set()
            self.assertTrue(runner.wait_for_abandoned(1))
            runner.run(later(), timeout=1)
            self.assertEqual(ran, [True])
        finally:
            release.set()
            runner.close()

    def test_executor_work_cancelled_before_it_runs_does_not_block_later_calls(self):
        runner = _BackgroundEventLoopRunner()
        release = threading.Event()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

        async def saturate_then_queue():
            loop = asyncio.get_running_loop()
            await asyncio.gather(
                loop.run_in_executor(pool, release.wait, 2),
                # Queued behind the first, so the timeout cancels it before it runs.
                loop.run_in_executor(pool, release.wait, 2),
            )

        try:
            with self.assertRaises(TimeoutError):
                runner.run(saturate_then_queue(), timeout=0.05)
            release.set()
            self.assertTrue(runner.wait_for_abandoned(1))
            self.assertEqual(runner.run(asyncio.sleep(0, "ok"), timeout=1), "ok")
        finally:
            release.set()
            pool.shutdown(wait=True)
            runner.close()

    def test_running_process_pool_work_of_a_timed_out_call_blocks_later_calls(self):
        runner = _BackgroundEventLoopRunner()
        pool = concurrent.futures.ProcessPoolExecutor(max_workers=1)

        async def slow_in_another_process():
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(pool, time.sleep, 1)

        try:
            # Warm the pool up, so the slow job is running when the timeout hits.
            pool.submit(os.getpid).result(timeout=30)
            with self.assertRaises(TimeoutError):
                runner.run(slow_in_another_process(), timeout=0.2)
            self.assertFalse(runner.wait_for_abandoned(0.1))
            self.assertTrue(runner.wait_for_abandoned(5))
        finally:
            pool.shutdown(wait=True)
            runner.close()

    @unittest.skipUnless(
        hasattr(concurrent.futures, "InterpreterPoolExecutor"), "needs Python 3.14+"
    )
    def test_running_work_on_an_interpreter_pool_default_blocks_later_calls(self):
        runner = _BackgroundEventLoopRunner()
        pool = concurrent.futures.InterpreterPoolExecutor(max_workers=1)

        async def slow_on_the_default_executor():
            loop = asyncio.get_running_loop()
            loop.set_default_executor(pool)
            await loop.run_in_executor(None, time.sleep, 1)

        try:
            with self.assertRaises(TimeoutError):
                runner.run(slow_on_the_default_executor(), timeout=0.3)
            self.assertFalse(runner.wait_for_abandoned(0.1))
            self.assertTrue(runner.wait_for_abandoned(5))
        finally:
            pool.shutdown(wait=True)
            runner.close()

    def test_process_pool_work_does_not_block_later_calls(self):
        runner = _BackgroundEventLoopRunner()
        pool = concurrent.futures.ProcessPoolExecutor(max_workers=1)

        async def in_another_process():
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(pool, os.getpid)

        try:
            self.assertNotEqual(
                runner.run(in_another_process(), timeout=30), os.getpid()
            )
            with self.assertRaises(TimeoutError):
                runner.run(asyncio.Event().wait(), timeout=0.05)
            self.assertTrue(runner.wait_for_abandoned(1))
        finally:
            pool.shutdown(wait=True)
            runner.close()

    def test_background_work_of_an_earlier_successful_call_does_not_block(self):
        runner = _BackgroundEventLoopRunner()
        stop = threading.Event()
        holder = {}

        async def start_background_job():
            loop = asyncio.get_running_loop()
            holder["job"] = loop.run_in_executor(None, stop.wait, 5)

        async def stop_background_job():
            stop.set()

        try:
            runner.run(start_background_job(), timeout=1)
            with self.assertRaises(TimeoutError):
                runner.run(asyncio.Event().wait(), timeout=0.05)
            # Only the timed-out call's own work counts, so this call still runs.
            runner.run(stop_background_job(), timeout=1)
            self.assertTrue(stop.is_set())
        finally:
            stop.set()
            runner.close()

    def test_keeps_asyncio_default_executor_behaviour(self):
        runner = _BackgroundEventLoopRunner()

        async def to_thread_after_shutting_the_default_executor_down():
            await asyncio.get_running_loop().shutdown_default_executor()
            await asyncio.to_thread(lambda: None)

        try:
            with self.assertRaises(RuntimeError):
                runner.run(
                    to_thread_after_shutting_the_default_executor_down(), timeout=5
                )
        finally:
            runner.close()

    def test_a_later_timeout_does_not_hide_an_earlier_one_still_running(self):
        runner = _BackgroundEventLoopRunner()
        release = threading.Event()

        async def stuck_on_a_thread():
            await asyncio.to_thread(release.wait, 5)

        try:
            errors = []

            def call(awaitable):
                try:
                    runner.run(awaitable, timeout=0.2)
                except TimeoutError as error:
                    errors.append(error)

            # Two calls in flight at once: the first leaves a thread running, the
            # second ends cleanly once cancelled.
            first = threading.Thread(target=call, args=(stuck_on_a_thread(),))
            second = threading.Thread(target=call, args=(asyncio.Event().wait(),))
            first.start()
            second.start()
            first.join(2)
            second.join(2)

            self.assertEqual(len(errors), 2)
            self.assertFalse(runner.wait_for_abandoned(0.1))
            release.set()
            self.assertTrue(runner.wait_for_abandoned(5))
        finally:
            release.set()
            runner.close()

    def test_a_timeout_during_the_wait_for_an_earlier_one_is_also_waited_for(self):
        runner = _BackgroundEventLoopRunner()
        release_first = threading.Event()
        release_second = threading.Event()

        async def stuck_on(event):
            await asyncio.to_thread(event.wait, 5)

        releaser = None
        try:
            with self.assertRaises(TimeoutError):
                runner.run(stuck_on(release_first), timeout=0.1)
            # The second call starts before the waiter below, and times out while
            # it waits for the first.
            second = threading.Thread(
                target=lambda: self.assertRaises(
                    TimeoutError, runner.run, stuck_on(release_second), 0.3
                )
            )
            runner._abandoned_lock.acquire()
            try:
                pending = list(runner._abandoned)
            finally:
                runner._abandoned_lock.release()
            self.assertEqual(len(pending), 1)
            second_started = threading.Event()
            second_scheduled = threading.Event()

            def wait_then_release_first():
                second_started.wait(2)
                time.sleep(0.4)
                release_first.set()

            releaser = threading.Thread(target=wait_then_release_first, daemon=True)
            releaser.start()
            # Bypass run()'s own admission so the second call is in flight
            # alongside the waiter, as it is when two callers overlap.
            original = runner.wait_for_abandoned

            def admit_second(timeout):
                second_scheduled.set()
                return True

            runner.wait_for_abandoned = admit_second
            second.start()
            self.assertTrue(second_scheduled.wait(2))
            runner.wait_for_abandoned = original
            second_started.set()

            self.assertFalse(runner.wait_for_abandoned(1.5))
            release_second.set()
            second.join(2)
            self.assertTrue(runner.wait_for_abandoned(5))
        finally:
            release_first.set()
            release_second.set()
            if releaser is not None:
                releaser.join(2)
            runner.close()

    def test_executor_work_of_a_timed_out_call_does_not_wait_for_itself(self):
        runner = _BackgroundEventLoopRunner()
        release = threading.Event()
        nested = []

        def worker():
            release.wait(5)
            try:
                runner.run(asyncio.sleep(0, "nested"))
                nested.append("ran")
            except TimeoutError:
                nested.append("refused")

        async def outer():
            await asyncio.to_thread(worker)

        try:
            with self.assertRaises(TimeoutError):
                runner.run(outer(), timeout=0.1)
            release.set()
            self.assertTrue(runner.wait_for_abandoned(5))
            self.assertEqual(nested, ["refused"])
        finally:
            release.set()
            runner.close()

    def test_executor_work_of_a_later_timed_out_call_does_not_wait_for_itself(self):
        runner = _BackgroundEventLoopRunner()
        release_first = threading.Event()
        release_second = threading.Event()
        nested = []
        nested_done = threading.Event()

        def second_worker():
            release_second.wait(5)
            try:
                runner.run(asyncio.sleep(0, "nested"))
                nested.append("ran")
            except TimeoutError:
                nested.append("refused")
            finally:
                nested_done.set()

        async def first():
            # Stands in for a worker blocked on something only the second worker
            # would release.
            await asyncio.to_thread(release_first.wait, 30)

        async def second():
            await asyncio.to_thread(second_worker)

        try:
            with self.assertRaises(TimeoutError):
                runner.run(first(), timeout=0.1)
            # Let the second call in while the first is still stuck, as two
            # overlapping callers do.
            original = runner.wait_for_abandoned
            runner.wait_for_abandoned = lambda timeout: True
            try:
                with self.assertRaises(TimeoutError):
                    runner.run(second(), timeout=0.1)
            finally:
                runner.wait_for_abandoned = original
            release_second.set()
            self.assertTrue(nested_done.wait(2))
            # Refused straight away, not after the first call's worker ends.
            self.assertEqual(nested, ["refused"])
        finally:
            release_first.set()
            release_second.set()
            runner.close()

    def test_keeps_asyncio_shutdown_check_for_a_custom_default_executor(self):
        runner = _BackgroundEventLoopRunner()

        class CustomPool(concurrent.futures.ThreadPoolExecutor):
            pass

        async def run_after_shutting_the_default_executor_down():
            loop = asyncio.get_running_loop()
            await loop.shutdown_default_executor()
            loop.set_default_executor(CustomPool(max_workers=1))
            await loop.run_in_executor(None, lambda: None)

        try:
            with self.assertRaises(RuntimeError):
                runner.run(run_after_shutting_the_default_executor_down(), timeout=5)
        finally:
            runner.close()

    def test_close_timeout_returns_while_loop_is_blocked(self):
        runner = _BackgroundEventLoopRunner()
        release = threading.Event()
        blocking = threading.Event()

        async def block_loop():
            blocking.set()
            release.wait()

        runner.run(asyncio.sleep(0))
        loop = runner._loop
        assert loop is not None
        asyncio.run_coroutine_threadsafe(block_loop(), loop)
        self.assertTrue(blocking.wait(1))
        try:
            started = time.monotonic()
            runner.close(timeout=0.05)
            self.assertLess(time.monotonic() - started, 1)
        finally:
            release.set()


class TestBlockingCallRunner(unittest.TestCase):
    def _runner(self) -> _BlockingCallRunner:
        runner = _BlockingCallRunner()
        self.addCleanup(runner.close)
        return runner

    @staticmethod
    def _interrupting_outcome_queue(started: threading.Event):
        class InterruptedWait(queue.SimpleQueue):
            def get(self, block=True, timeout=None):
                if timeout is None:
                    return super().get(block)
                assert started.wait(2)
                raise KeyboardInterrupt

        return mock.patch("posthog._async_utils.queue.SimpleQueue", InterruptedWait)

    def test_an_interrupted_wait_keeps_the_slot_until_the_call_ends(self):
        for name in ("run", "run_then_held"):
            with self.subTest(name):
                runner = self._runner()
                started = threading.Event()
                release = threading.Event()
                ended = threading.Event()
                self.addCleanup(release.set)

                def blocked():
                    started.set()
                    release.wait(2)
                    ended.set()

                with self._interrupting_outcome_queue(started):
                    with self.assertRaises(KeyboardInterrupt):
                        if name == "run":
                            runner.run(blocked, timeout=5)
                        else:
                            runner.run_then_held(
                                blocked, lambda result, remaining: result, timeout=5
                            )

                with self.assertRaisesRegex(TimeoutError, "earlier call"):
                    runner.run(lambda: "too soon", timeout=1)
                release.set()
                self.assertTrue(ended.wait(2))
                self.assertEqual(
                    runner.run(lambda: "ok", timeout=1, wait_for_idle=True), "ok"
                )
                self.assertEqual(runner._worker_done, set())

    def test_a_call_whose_wait_is_interrupted_before_it_starts_never_runs(self):
        runner = self._runner()
        runner.run(lambda: None, timeout=1)
        hold_started = threading.Event()
        hold = threading.Event()
        self.addCleanup(hold.set)
        ran = []

        def hold_worker():
            hold_started.set()
            hold.wait(2)

        # Keeps the worker busy so the interrupted call is still queued.
        runner._work.put(hold_worker)
        with self._interrupting_outcome_queue(hold_started):
            with self.assertRaises(KeyboardInterrupt):
                runner.run(lambda: ran.append(True), timeout=5)
        hold.set()

        self.assertEqual(runner.run(lambda: "ok", timeout=1, wait_for_idle=True), "ok")
        self.assertEqual(ran, [])

    def test_an_interrupt_after_the_outcome_is_taken_does_not_hang(self):
        runner = self._runner()

        class InterruptedAfterTaking(queue.SimpleQueue):
            def get(self, block=True, timeout=None):
                super().get(block, timeout)
                raise KeyboardInterrupt

        errors = []

        def call():
            with mock.patch(
                "posthog._async_utils.queue.SimpleQueue", InterruptedAfterTaking
            ):
                try:
                    runner.run_then_held(
                        lambda: "done", lambda result, remaining: result, timeout=5
                    )
                except BaseException as error:
                    errors.append(error)

        caller = threading.Thread(target=call, daemon=True)
        caller.start()
        caller.join(2)

        self.assertFalse(caller.is_alive())
        self.assertEqual([type(error) for error in errors], [KeyboardInterrupt])
        self.assertEqual(runner.run(lambda: "ok", timeout=1), "ok")

    def test_a_call_still_queued_when_its_wait_ends_frees_the_slot(self):
        runner = self._runner()
        runner.run(lambda: None, timeout=1)
        hold = threading.Event()
        self.addCleanup(hold.set)
        ran = []
        # Keeps the worker busy so the next call is still queued at its deadline.
        runner._work.put(lambda: hold.wait(2))

        with self.assertRaises(_CallExpiredBeforeStart):
            runner.run(lambda: ran.append(True), timeout=0.05)
        hold.set()

        self.assertEqual(runner.run(lambda: "ok", timeout=1), "ok")
        self.assertEqual(ran, [])

    def test_a_call_dropped_by_the_worker_before_the_wait_ends_never_started(self):
        runner = self._runner()
        runner.run(lambda: None, timeout=1)
        hold = threading.Event()
        self.addCleanup(hold.set)
        ran = []
        runner._work.put(lambda: hold.wait(2))

        class WorkerDropsTheCallFirst(queue.SimpleQueue):
            def get(self, block=True, timeout=None):
                try:
                    return super().get(block, timeout)
                except queue.Empty:
                    # Let the worker drop the expired call, and free the slot,
                    # before the caller handles its own timeout.
                    hold.set()
                    super().get(timeout=2)
                    raise

        with mock.patch(
            "posthog._async_utils.queue.SimpleQueue", WorkerDropsTheCallFirst
        ):
            with self.assertRaises(_CallExpiredBeforeStart):
                runner.run(lambda: ran.append(True), timeout=0.05)

        self.assertEqual(runner.run(lambda: "ok", timeout=1), "ok")
        self.assertEqual(ran, [])

    def test_an_expired_call_does_not_start_the_worker(self):
        runner = self._runner()

        with self.assertRaises(TimeoutError):
            runner.run_then_held(
                lambda: None, lambda result, remaining: result, timeout=0.0
            )

        self.assertIsNone(runner._worker)

    def test_run_returns_result_from_another_thread(self):
        runner = self._runner()
        caller = threading.get_ident()

        self.assertNotEqual(runner.run(threading.get_ident, timeout=1), caller)

    def test_a_call_given_up_on_before_it_starts_never_runs(self):
        runner = self._runner()
        runner.run(lambda: None, timeout=1)
        hold = threading.Event()
        # Keeps the worker busy so the next call stays queued past its deadline.
        runner._work.put(lambda: hold.wait(2))
        ran = []
        drained = threading.Event()

        with self.assertRaises(TimeoutError):
            runner.run(lambda: ran.append(True), timeout=0.05)
        # Runs after the expired call has been picked up and dropped.
        runner._work.put(drained.set)
        runner.close()
        hold.set()
        self.assertTrue(drained.wait(2))

        self.assertEqual(ran, [])

    def test_a_coroutine_returned_just_as_the_wait_ends_is_closed(self):
        runner = self._runner()
        runner.run(lambda: None, timeout=1)
        wait_ended = threading.Event()

        class OutcomeWhenTheWaitHasEnded(queue.SimpleQueue):
            def get(self, block=True, timeout=None):
                try:
                    return super().get(block, timeout)
                except queue.Empty:
                    wait_ended.set()
                    raise

            def put(self, item, block=True, timeout=None):
                # The worker has finished and marked the call done, but the
                # caller's wait ends before the outcome is published.
                self.assert_wait_ended()
                super().put(item, block, timeout)

            @staticmethod
            def assert_wait_ended():
                assert wait_ended.wait(2)

        async def provider():
            pass

        awaitable = provider()
        with mock.patch(
            "posthog._async_utils.queue.SimpleQueue", OutcomeWhenTheWaitHasEnded
        ):
            with self.assertRaises(TimeoutError):
                runner.run_then_held(
                    lambda: awaitable, lambda result, remaining: result, timeout=0.05
                )

        self.assertIsNone(awaitable.cr_frame)
        self.assertEqual(runner.run(lambda: "ok", timeout=1), "ok")

    def test_calls_share_one_worker_thread(self):
        runner = self._runner()
        local = threading.local()

        def remember():
            local.owner = "lock-token"

        runner.run(remember, timeout=1)
        self.assertEqual(
            runner.run(lambda: getattr(local, "owner", None), timeout=1),
            "lock-token",
        )

    def test_run_reraises_the_call_error(self):
        runner = self._runner()

        def fail():
            raise ValueError("provider failed")

        with self.assertRaisesRegex(ValueError, "provider failed"):
            runner.run(fail, timeout=1)

    def test_run_timeout_raises_without_waiting_for_the_call(self):
        runner = self._runner()
        release = threading.Event()

        try:
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                runner.run(release.wait, timeout=0.05)
            self.assertLess(time.monotonic() - started, 1)
        finally:
            release.set()

    def test_run_refuses_calls_while_a_timed_out_call_is_running(self):
        runner = self._runner()
        release = threading.Event()
        calls = []

        try:
            with self.assertRaises(TimeoutError):
                runner.run(release.wait, timeout=0.05)
            started = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "earlier call"):
                runner.run(lambda: calls.append(1), timeout=1)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(calls, [])

            release.set()
            self.assertTrue(runner.wait_idle(2))
            self.assertEqual(runner.run(lambda: "ok", timeout=1), "ok")
        finally:
            release.set()

    def test_run_waiting_for_idle_shares_its_timeout(self):
        runner = self._runner()
        release = threading.Event()

        try:
            with self.assertRaises(TimeoutError):
                runner.run(release.wait, timeout=0.05)
            started = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "earlier call"):
                runner.run(lambda: "ok", timeout=0.1, wait_for_idle=True)
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            release.set()

    def test_run_waiting_for_idle_runs_once_the_earlier_call_finishes(self):
        runner = self._runner()
        release = threading.Event()

        try:
            with self.assertRaises(TimeoutError):
                runner.run(release.wait, timeout=0.05)
            timer = threading.Timer(0.05, release.set)
            timer.start()
            self.addCleanup(timer.join, 2)
            self.assertEqual(
                runner.run(lambda: "ok", timeout=1, wait_for_idle=True), "ok"
            )
        finally:
            release.set()

    def test_concurrent_calls_run_one_at_a_time(self):
        runner = self._runner()
        running = 0
        most_running = 0
        lock = threading.Lock()

        def call():
            nonlocal running, most_running
            with lock:
                running += 1
                most_running = max(most_running, running)
            time.sleep(0.01)
            with lock:
                running -= 1

        threads = [
            threading.Thread(target=runner.run, args=(call,), kwargs={"timeout": 5})
            for _ in range(5)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        self.assertEqual(most_running, 1)
