import asyncio
import contextvars
import gc
import os
import unittest
from unittest.mock import MagicMock, patch

import pytest

import posthog
from posthog.async_client import AsyncPosthog
from posthog.client import Client
from posthog.contexts import (
    get_context_options,
    get_tags,
    set_context_option,
    new_context,
    scoped,
    tag,
    identify_context,
    set_context_session,
    set_context_device_id,
    get_context_session_id,
    get_context_distinct_id,
    get_context_device_id,
)


class TestContexts(unittest.TestCase):
    def test_tag_and_get_tags(self):
        with new_context(fresh=True):
            tag("key1", "value1")
            tag("key2", 2)

            tags = get_tags()
            assert tags["key1"] == "value1"
            assert tags["key2"] == 2

    def test_new_context_isolation(self):
        with new_context(fresh=True):
            # Set tag in outer context
            tag("outer", "value")

            with new_context(fresh=True):
                # Inner context should start empty
                assert get_tags() == {}

                # Set tag in inner context
                tag("inner", "value")
                assert get_tags()["inner"] == "value"

                # Outer tag should not be visible
                self.assertNotIn("outer", get_tags())

            with new_context(fresh=False):
                # Inner context should inherit outer tag
                assert get_tags() == {"outer": "value"}

            # After exiting context, inner tag should be gone
            self.assertNotIn("inner", get_tags())

            # Outer tag should still be there
            assert get_tags()["outer"] == "value"

    def test_nested_contexts(self):
        with new_context(fresh=True):
            tag("level1", "value1")

            with new_context(fresh=True):
                tag("level2", "value2")

                with new_context(fresh=True):
                    tag("level3", "value3")
                    assert get_tags() == {"level3": "value3"}

                # Back to level 2
                assert get_tags() == {"level2": "value2"}

            # Back to level 1
            assert get_tags() == {"level1": "value1"}

    @patch("posthog.capture_exception")
    def test_scoped_decorator_success(self, mock_capture):
        @scoped()
        def successful_function(x, y):
            tag("x", x)
            tag("y", y)
            return x + y

        result = successful_function(1, 2)

        # Function should execute normally
        assert result == 3

        # No exception should be captured
        mock_capture.assert_not_called()

        # Context should be cleared after function execution
        assert get_tags() == {}

    @patch("posthog.capture_exception")
    def test_scoped_decorator_exception(self, mock_capture):
        def check_context_on_capture(exception, **kwargs):
            # Assert tags are available when capture_exception is called
            current_tags = get_tags()
            assert current_tags.get("important_context") == "value"

        mock_capture.side_effect = check_context_on_capture

        for name, is_async in [("sync", False), ("async", True)]:
            with self.subTest(name=name):
                test_exception = ValueError(f"Test {name} exception")

                if is_async:

                    @scoped(capture_exceptions=True)
                    async def failing_function():
                        tag("important_context", "value")
                        raise test_exception

                    def run():
                        return asyncio.run(failing_function())

                else:

                    @scoped(capture_exceptions=True)
                    def failing_function():
                        tag("important_context", "value")
                        raise test_exception

                    run = failing_function

                # Function should raise the exception
                with self.assertRaises(ValueError):
                    run()

                # Verify capture_exception was called
                mock_capture.assert_called_once_with(test_exception)

                # Context should be cleared after function execution
                assert get_tags() == {}

                mock_capture.reset_mock()

    @patch("posthog.capture_exception")
    def test_new_context_exception_handling(self, mock_capture):
        test_exception = RuntimeError("Context exception")

        def check_context_on_capture(exception, **kwargs):
            # Assert inner context tags are available when capture_exception is called
            current_tags = get_tags()
            assert current_tags.get("inner_context") == "inner_value"

        mock_capture.side_effect = check_context_on_capture

        # Set up outer context
        with new_context():
            tag("outer_context", "outer_value")

            try:
                with new_context(capture_exceptions=True):
                    tag("inner_context", "inner_value")
                    raise test_exception
            except RuntimeError:
                pass  # Expected exception

            # Outer context should still be intact
            assert get_tags()["outer_context"] == "outer_value"

        # Verify capture_exception was called
        mock_capture.assert_called_once_with(test_exception)

    @patch("posthog.capture_exception")
    def test_new_context_respects_global_exception_autocapture_setting(
        self, mock_capture
    ):
        cases = [
            (False, None, False),
            (False, True, True),
            (True, False, False),
        ]

        for global_setting, explicit_arg, expect_captured in cases:
            with self.subTest(
                global_setting=global_setting,
                capture_exceptions=explicit_arg,
                expect_captured=expect_captured,
            ):
                original_default_client = posthog.default_client
                original_enable_exception_autocapture = (
                    posthog.enable_exception_autocapture
                )
                posthog.default_client = None
                posthog.enable_exception_autocapture = global_setting
                test_exception = RuntimeError("Context exception")

                try:
                    with self.assertRaises(RuntimeError):
                        kwargs = {}
                        if explicit_arg is not None:
                            kwargs["capture_exceptions"] = explicit_arg

                        with posthog.new_context(**kwargs):
                            raise test_exception
                finally:
                    posthog.default_client = original_default_client
                    posthog.enable_exception_autocapture = (
                        original_enable_exception_autocapture
                    )

                if expect_captured:
                    mock_capture.assert_called_once_with(test_exception)
                else:
                    mock_capture.assert_not_called()
                mock_capture.reset_mock()

    def test_new_context_defaults_to_custom_client_exception_autocapture_disabled(self):
        client = Client(
            "phc_test",
            sync_mode=True,
            disabled=True,
            enable_exception_autocapture=False,
        )
        client.capture_exception = MagicMock()
        test_exception = RuntimeError("Context exception")

        try:
            with self.assertRaises(RuntimeError):
                with client.new_context():
                    raise test_exception
        finally:
            client.shutdown()

        client.capture_exception.assert_not_called()

    def test_new_context_with_async_client_defaults_to_no_exception_capture(self):
        client = AsyncPosthog("phc_test", disabled=True)
        client.capture_exception = MagicMock()

        with self.assertRaises(RuntimeError):
            with new_context(client=client):
                raise RuntimeError("Context exception")
        client.capture_exception.assert_not_called()

        test_exception = RuntimeError("Context exception")
        with self.assertRaises(RuntimeError):
            with new_context(client=client, capture_exceptions=True):
                raise test_exception
        client.capture_exception.assert_called_once_with(test_exception)

    def test_identify_context(self):
        with new_context(fresh=True):
            # Initially no distinct ID
            assert get_context_distinct_id() is None

            # Set distinct ID
            identify_context("user123")
            assert get_context_distinct_id() == "user123"

    def test_set_context_session(self):
        with new_context(fresh=True):
            # Initially no session ID
            assert get_context_session_id() is None

            # Set session ID
            set_context_session("session456")
            assert get_context_session_id() == "session456"

    def test_context_inheritance_fresh_context(self):
        with new_context(fresh=True):
            identify_context("user123")
            set_context_session("session456")

            with new_context(fresh=True):
                # Fresh context should not inherit
                assert get_context_distinct_id() is None
                assert get_context_session_id() is None

            # Original context should still have values
            assert get_context_distinct_id() == "user123"
            assert get_context_session_id() == "session456"

    def test_context_inheritance_non_fresh_context(self):
        with new_context(fresh=True):
            identify_context("user123")
            set_context_session("session456")

            with new_context(fresh=False):
                # Non-fresh context should inherit
                assert get_context_distinct_id() == "user123"
                assert get_context_session_id() == "session456"

                # Override in child context
                identify_context("user789")
                set_context_session("session999")
                assert get_context_distinct_id() == "user789"
                assert get_context_session_id() == "session999"

            # Original context should still have original values
            assert get_context_distinct_id() == "user123"
            assert get_context_session_id() == "session456"

    @unittest.skipUnless(
        hasattr(os, "fork") and hasattr(os, "register_at_fork"),
        "requires os.fork and os.register_at_fork",
    )
    @pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
    def test_fork_clears_context_in_child_and_preserves_parent(self):
        def context_state():
            return (
                get_context_distinct_id(),
                get_context_session_id(),
                get_context_device_id(),
                get_tags(),
            )

        read_fd, write_fd = os.pipe()
        pid = -1
        child_result = b""
        child_exit_code = 1
        try:
            with new_context(fresh=True):
                identify_context("parent-user")
                set_context_session("parent-session")
                set_context_device_id("parent-device")
                tag("parent-tag", "parent-value")

                with new_context():
                    copied_context = contextvars.copy_context()
                    pid = os.fork()
                    if pid == 0:
                        os.close(read_fd)
                        with new_context():
                            identify_context("child-user")
                            set_context_session("child-session")
                            set_context_device_id("child-device")
                            tag("child-tag", "child-value")
                            child_local_state = context_state()
                        child_state_after_local_scope = context_state()
                    else:
                        os.close(write_fd)

                if pid == 0:
                    child_state_after_inner_scope = context_state()
                else:
                    parent_state = context_state()

            if pid == 0:
                child_states = (
                    child_local_state,
                    child_state_after_local_scope,
                    child_state_after_inner_scope,
                    context_state(),
                    copied_context.run(context_state),
                )
                child_result = repr(child_states).encode()
                child_exit_code = 0
        except BaseException as error:
            if pid != 0:
                raise
            child_result = f"{type(error).__name__}: {error}".encode()
        finally:
            if pid == 0:
                try:
                    os.write(write_fd, child_result)
                finally:
                    try:
                        os.close(write_fd)
                    finally:
                        os._exit(child_exit_code)

        child_states = os.read(read_fd, 4096)
        os.close(read_fd)
        _, status = os.waitpid(pid, 0)

        empty_state = (None, None, None, {})
        self.assertTrue(
            os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0,
            child_states.decode(errors="replace"),
        )
        child_local_state = (
            "child-user",
            "child-session",
            "child-device",
            {"child-tag": "child-value"},
        )
        self.assertEqual(
            child_states,
            repr(
                (
                    child_local_state,
                    empty_state,
                    empty_state,
                    empty_state,
                    empty_state,
                )
            ).encode(),
        )
        self.assertEqual(
            parent_state,
            (
                "parent-user",
                "parent-session",
                "parent-device",
                {"parent-tag": "parent-value"},
            ),
        )

    def test_context_options_inherit_like_tags(self):
        with new_context(fresh=True):
            set_context_option("cookieless_mode", True)
            set_context_option("process_person_profile", False)

            with new_context(fresh=False):
                set_context_option("process_person_profile", True)
                assert get_context_options() == {
                    "cookieless_mode": True,
                    "process_person_profile": True,
                }

            with new_context(fresh=True):
                assert get_context_options() == {}

            assert get_context_options() == {
                "cookieless_mode": True,
                "process_person_profile": False,
            }

    def test_child_tags_override_parent_tags_in_non_fresh_context(self):
        with new_context(fresh=True):
            tag("shared_key", "parent_value")
            tag("parent_only", "parent")

            with new_context(fresh=False):
                # Child should inherit parent tags
                assert get_tags()["parent_only"] == "parent"

                # Child sets same key - should override parent
                tag("shared_key", "child_value")
                tag("child_only", "child")

                tags = get_tags()
                # Child value should win for shared key
                assert tags["shared_key"] == "child_value"
                # Both parent and child tags should be present
                assert tags["parent_only"] == "parent"
                assert tags["child_only"] == "child"

            # Parent context should be unchanged
            parent_tags = get_tags()
            assert parent_tags["shared_key"] == "parent_value"
            assert parent_tags["parent_only"] == "parent"
            assert "child_only" not in parent_tags

    def test_scoped_decorator_with_context_ids(self):
        @scoped()
        def sync_function_with_context():
            identify_context("user456")
            set_context_session("session789")
            return get_context_distinct_id(), get_context_session_id()

        @scoped()
        async def async_function_with_context():
            identify_context("user456")
            set_context_session("session789")
            return get_context_distinct_id(), get_context_session_id()

        cases = [
            ("sync", sync_function_with_context, lambda func: func()),
            ("async", async_function_with_context, lambda func: asyncio.run(func())),
        ]

        for name, func, run in cases:
            with self.subTest(name=name):
                distinct_id, session_id = run(func)
                assert distinct_id == "user456"
                assert session_id == "session789"

                # Context should be cleared after function execution
                assert get_context_distinct_id() is None
                assert get_context_session_id() is None

    def test_scoped_decorator_async_concurrent_context_isolation(self):
        first_ready = asyncio.Event()
        second_ready = asyncio.Event()
        first_checked = asyncio.Event()

        @scoped()
        async def first():
            identify_context("user_1")
            first_ready.set()
            await second_ready.wait()
            distinct_id = get_context_distinct_id()
            first_checked.set()
            return distinct_id

        @scoped()
        async def second():
            await first_ready.wait()
            identify_context("user_2")
            second_ready.set()
            await first_checked.wait()
            return get_context_distinct_id()

        async def run():
            return await asyncio.wait_for(asyncio.gather(first(), second()), timeout=1)

        assert asyncio.run(run()) == ["user_1", "user_2"]

    def test_scoped_decorator_generator_context_isolation(self):
        @scoped()
        def generator():
            identify_context("generator_user")
            tag("source", "generator")
            yield get_context_distinct_id(), get_tags()
            yield get_context_distinct_id(), get_tags()

        with new_context(fresh=True):
            identify_context("caller")
            tag("outer", "value")

            steps = 0
            for distinct_id, tags in generator():
                steps += 1
                assert distinct_id == "generator_user"
                assert tags == {"outer": "value", "source": "generator"}

                # The code that consumes the generator keeps its own context
                assert get_context_distinct_id() == "caller"
                assert get_tags() == {"outer": "value"}

            assert steps == 2
            assert get_context_distinct_id() == "caller"
            assert get_tags() == {"outer": "value"}

    def test_scoped_decorator_async_generator_context_isolation(self):
        @scoped()
        async def generator():
            identify_context("generator_user")
            tag("source", "generator")
            yield get_context_distinct_id(), get_tags()
            await asyncio.sleep(0)
            yield get_context_distinct_id(), get_tags()

        async def run():
            with new_context(fresh=True):
                identify_context("caller")
                tag("outer", "value")

                steps = 0
                async for distinct_id, tags in generator():
                    steps += 1
                    assert distinct_id == "generator_user"
                    assert tags == {"outer": "value", "source": "generator"}

                    # The code that consumes the generator keeps its own context
                    assert get_context_distinct_id() == "caller"
                    assert get_tags() == {"outer": "value"}

                assert steps == 2
                assert get_context_distinct_id() == "caller"
                assert get_tags() == {"outer": "value"}

        asyncio.run(run())

    @patch("posthog.capture_exception")
    def test_scoped_decorator_generator_exception(self, mock_capture):
        def check_context_on_capture(exception, **kwargs):
            assert get_tags() == {"important_context": "value"}

        mock_capture.side_effect = check_context_on_capture
        test_exception = ValueError("Test exception")

        @scoped(capture_exceptions=True)
        def failing_generator():
            tag("important_context", "value")
            yield 1
            raise test_exception

        @scoped(capture_exceptions=True)
        async def failing_async_generator():
            tag("important_context", "value")
            yield 1
            raise test_exception

        async def consume():
            async for _ in failing_async_generator():
                pass

        cases = [
            ("sync", lambda: list(failing_generator())),
            ("async", lambda: asyncio.run(consume())),
        ]

        for name, run in cases:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    run()

                mock_capture.assert_called_once_with(test_exception)
                assert get_tags() == {}
                mock_capture.reset_mock()

    @patch("posthog.capture_exception")
    def test_scoped_decorator_generator_send_throw_close_and_return(self, mock_capture):
        closed = []

        @scoped(capture_exceptions=True)
        def generator():
            identify_context("generator_user")
            try:
                received = yield "started"
                try:
                    yield received
                except KeyError:
                    yield "handled"
                return "result"
            finally:
                closed.append(get_context_distinct_id())

        gen = generator()
        assert next(gen) == "started"
        assert gen.send("sent") == "sent"
        assert gen.throw(KeyError("thrown")) == "handled"
        with self.assertRaises(StopIteration) as stop:
            next(gen)
        assert stop.exception.value == "result"

        gen = generator()
        next(gen)
        gen.close()

        # Cleanup code runs in the generator's context, and closing isn't an error
        assert closed == ["generator_user", "generator_user"]
        assert get_context_distinct_id() is None
        mock_capture.assert_not_called()

    @patch("posthog.capture_exception")
    def test_scoped_decorator_async_generator_send_throw_and_close(self, mock_capture):
        closed = []

        @scoped(capture_exceptions=True)
        async def generator():
            identify_context("generator_user")
            try:
                received = yield "started"
                try:
                    yield received
                except KeyError:
                    yield "handled"
            finally:
                await asyncio.sleep(0)
                closed.append(get_context_distinct_id())

        async def run():
            gen = generator()
            assert await gen.__anext__() == "started"
            assert await gen.asend("sent") == "sent"
            assert await gen.athrow(KeyError("thrown")) == "handled"
            with self.assertRaises(StopAsyncIteration):
                await gen.__anext__()

            gen = generator()
            await gen.__anext__()
            await gen.aclose()
            assert get_context_distinct_id() is None

        asyncio.run(run())

        assert closed == ["generator_user", "generator_user"]
        mock_capture.assert_not_called()

    def test_scoped_decorator_generator_with_changing_caller_context(self):
        @scoped(fresh=True)
        def generator(distinct_id):
            identify_context(distinct_id)
            with new_context():
                tag("nested", distinct_id)
                while True:
                    yield get_context_distinct_id(), get_tags()

        first, second = generator("user_1"), generator("user_2")

        # Interleaved generators don't see each other
        for _ in range(2):
            assert next(first) == ("user_1", {"nested": "user_1"})
            assert next(second) == ("user_2", {"nested": "user_2"})

        # A context the caller opens or closes between steps is left alone
        with new_context(fresh=True):
            identify_context("caller")
            assert next(first) == ("user_1", {"nested": "user_1"})
            assert get_context_distinct_id() == "caller"
            first.close()
            assert get_context_distinct_id() == "caller"
        assert get_context_distinct_id() is None

        # Web frameworks may run each step in its own copy of the context
        for _ in range(2):
            step = contextvars.copy_context().run(next, second)
            assert step == ("user_2", {"nested": "user_2"})
        second.close()
        assert get_context_distinct_id() is None

    @patch("posthog.capture_exception")
    def test_scoped_decorator_unclosed_async_generator(self, mock_capture):
        closed = []

        @scoped(capture_exceptions=True)
        async def generator():
            identify_context("generator_user")
            try:
                yield 1
                yield 2
            finally:
                await asyncio.sleep(0)
                closed.append(get_context_distinct_id())

        async def held_at_shutdown():
            gen = generator()
            await gen.__anext__()
            await asyncio.get_running_loop().shutdown_asyncgens()
            assert closed == ["generator_user"]

        async def consumer_raises():
            # The traceback keeps the generator alive until the event loop closes
            gen = generator()
            async for _ in gen:
                raise ValueError("consumer failed")

        async def garbage_collected():
            gen = generator()
            await gen.__anext__()
            cycle = [gen]
            cycle.append(cycle)
            del gen, cycle
            gc.collect()
            while not closed:
                await asyncio.sleep(0)

        for case in (held_at_shutdown, consumer_raises, garbage_collected):
            with self.subTest(case=case.__name__):
                closed.clear()
                errors = []

                async def run():
                    asyncio.get_running_loop().set_exception_handler(
                        lambda _, context: errors.append(context)
                    )
                    await asyncio.wait_for(case(), timeout=1)

                if case is consumer_raises:
                    with self.assertRaises(ValueError):
                        asyncio.run(run())
                else:
                    asyncio.run(run())

                # It is closed once, in its own context, without any errors
                assert closed == ["generator_user"]
                assert errors == []
                mock_capture.assert_not_called()

    def test_scoped_decorator_generator_close_traceback(self):
        # If the traceback pointed to the decorator's frame, Python 3.11 could crash
        # when the function yields or awaits again instead of stopping
        tracebacks = []

        @scoped()
        def generator():
            try:
                yield 1
            except GeneratorExit as error:
                tracebacks.append(error.__traceback__)

        @scoped()
        async def async_generator():
            try:
                yield 1
            except GeneratorExit as error:
                tracebacks.append(error.__traceback__)

        def close():
            gen = generator()
            next(gen)
            gen.close()

        async def async_close():
            gen = async_generator()
            await gen.__anext__()
            await gen.aclose()

        cases = [("sync", close), ("async", lambda: asyncio.run(async_close()))]

        for name, run in cases:
            with self.subTest(name=name):
                tracebacks.clear()
                run()
                assert len(tracebacks) == 1
                assert tracebacks[0].tb_next is None

    def test_client_scoped_decorator_generator_unhandled_throw(self):
        client = Client(
            "phc_test",
            sync_mode=True,
            disabled=True,
            enable_exception_autocapture=True,
        )
        self.addCleanup(client.shutdown)
        captured = []
        client.capture_exception = MagicMock(
            side_effect=lambda exception, **kwargs: captured.append(
                (exception, get_tags())
            )
        )

        @client.scoped()
        def generator():
            tag("source", "generator")
            yield 1

        @client.scoped()
        async def async_generator():
            tag("source", "generator")
            yield 1

        def throw(exception):
            gen = generator()
            next(gen)
            gen.throw(exception)

        def async_throw(exception):
            async def run():
                gen = async_generator()
                await gen.__anext__()
                await gen.athrow(exception)

            asyncio.run(run())

        for name, run in (("sync", throw), ("async", async_throw)):
            with self.subTest(name=name), new_context(fresh=True):
                captured.clear()
                identify_context("caller")
                thrown = RuntimeError("unhandled")

                with self.assertRaises(RuntimeError) as raised:
                    run(thrown)

                assert raised.exception is thrown
                assert captured == [(thrown, {"source": "generator"})]
                assert get_context_distinct_id() == "caller"
                assert get_tags() == {}
