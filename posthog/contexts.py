import contextvars
import os
import sys
from contextlib import contextmanager
from typing import Optional, Any, Callable, Dict, TypeVar, cast, TYPE_CHECKING

if TYPE_CHECKING:
    # To avoid circular imports
    from posthog.client import Client


_context_generation = 0


class ContextScope:
    def __init__(
        self,
        parent=None,
        fresh: bool = False,
        capture_exceptions: bool = True,
        client: Optional["Client"] = None,
    ):
        self.client: Optional[Client] = client
        self._generation = _context_generation
        self._span_context_active = True
        self.parent = parent
        self.fresh = fresh
        self.capture_exceptions = capture_exceptions
        self.session_id: Optional[str] = None
        self.distinct_id: Optional[str] = None
        self.device_id: Optional[str] = None
        self.tags: Dict[str, Any] = {}
        self.options: Dict[str, Any] = {}
        self.capture_exception_code_variables: Optional[bool] = None
        self.code_variables_mask_patterns: Optional[list] = None
        self.code_variables_ignore_patterns: Optional[list] = None
        self.code_variables_mask_url_credentials: Optional[bool] = None
        self.code_variables_detect_secrets: Optional[bool] = None

    def set_session_id(self, session_id: str):
        self.session_id = session_id

    def set_distinct_id(self, distinct_id: str):
        self.distinct_id = distinct_id

    def set_device_id(self, device_id: str):
        self.device_id = device_id

    def add_tag(self, key: str, value: Any):
        self.tags[key] = value

    def add_option(self, key: str, value: Any):
        self.options[key] = value

    def set_capture_exception_code_variables(self, enabled: bool):
        self.capture_exception_code_variables = enabled

    def set_code_variables_mask_patterns(self, mask_patterns: list):
        self.code_variables_mask_patterns = mask_patterns

    def set_code_variables_ignore_patterns(self, ignore_patterns: list):
        self.code_variables_ignore_patterns = ignore_patterns

    def set_code_variables_mask_url_credentials(self, enabled: bool):
        self.code_variables_mask_url_credentials = enabled

    def set_code_variables_detect_secrets(self, enabled: bool):
        self.code_variables_detect_secrets = enabled

    def get_parent(self):
        return self.parent

    def get_session_id(self) -> Optional[str]:
        if self.session_id is not None:
            return self.session_id
        if self.parent is not None and not self.fresh:
            return self.parent.get_session_id()
        return None

    def get_distinct_id(self) -> Optional[str]:
        if self.distinct_id is not None:
            return self.distinct_id
        if self.parent is not None and not self.fresh:
            return self.parent.get_distinct_id()
        return None

    def get_device_id(self) -> Optional[str]:
        if self.device_id is not None:
            return self.device_id
        if self.parent is not None and not self.fresh:
            return self.parent.get_device_id()
        return None

    def collect_tags(self) -> Dict[str, Any]:
        if self.parent and not self.fresh:
            # We want child tags to take precedence over parent tags,
            # so collect parent tags first, then update with child tags.
            tags = self.parent.collect_tags()
            tags.update(self.tags)
            return tags
        return self.tags.copy()

    def collect_options(self) -> Dict[str, Any]:
        if self.parent and not self.fresh:
            options = self.parent.collect_options()
            options.update(self.options)
            return options
        return self.options.copy()

    def get_capture_exception_code_variables(self) -> Optional[bool]:
        if self.capture_exception_code_variables is not None:
            return self.capture_exception_code_variables
        if self.parent is not None and not self.fresh:
            return self.parent.get_capture_exception_code_variables()
        return None

    def get_code_variables_mask_patterns(self) -> Optional[list]:
        if self.code_variables_mask_patterns is not None:
            return self.code_variables_mask_patterns
        if self.parent is not None and not self.fresh:
            return self.parent.get_code_variables_mask_patterns()
        return None

    def get_code_variables_ignore_patterns(self) -> Optional[list]:
        if self.code_variables_ignore_patterns is not None:
            return self.code_variables_ignore_patterns
        if self.parent is not None and not self.fresh:
            return self.parent.get_code_variables_ignore_patterns()
        return None

    def get_code_variables_mask_url_credentials(self) -> Optional[bool]:
        if self.code_variables_mask_url_credentials is not None:
            return self.code_variables_mask_url_credentials
        if self.parent is not None and not self.fresh:
            return self.parent.get_code_variables_mask_url_credentials()
        return None

    def get_code_variables_detect_secrets(self) -> Optional[bool]:
        if self.code_variables_detect_secrets is not None:
            return self.code_variables_detect_secrets
        if self.parent is not None and not self.fresh:
            return self.parent.get_code_variables_detect_secrets()
        return None


_context_stack: contextvars.ContextVar[Optional[ContextScope]] = contextvars.ContextVar(
    "posthog_context_stack", default=None
)


def _reset_context_after_fork() -> None:
    global _context_generation

    _context_generation += 1
    _context_stack.set(None)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_context_after_fork)


def _get_current_context() -> Optional[ContextScope]:
    current_context = _context_stack.get()
    if (
        current_context is not None
        and current_context._generation != _context_generation
    ):
        return None
    return current_context


def _get_active_span_context() -> Dict[str, Optional[str]]:
    values: Dict[str, Optional[str]] = {"distinct_id": None, "session_id": None}
    scope = _get_current_context()
    while scope is not None and scope._span_context_active:
        if values["distinct_id"] is None:
            values["distinct_id"] = scope.distinct_id
        if values["session_id"] is None:
            values["session_id"] = scope.session_id
        if scope.fresh:
            break
        scope = scope.parent
    return values


def _default_capture_exceptions(client: Optional["Client"] = None) -> bool:
    if client is not None:
        return getattr(client, "enable_exception_autocapture", False)

    from . import default_client, enable_exception_autocapture

    if default_client is not None:
        client_default = getattr(default_client, "enable_exception_autocapture", None)
        if isinstance(client_default, bool):
            return client_default

    return enable_exception_autocapture


@contextmanager
def new_context(
    fresh: bool = False,
    capture_exceptions: Optional[bool] = None,
    client: Optional["Client"] = None,
):
    """
    Create a new context scope that will be active for the duration of the with block.
    Any tags set within this scope will be isolated to this context. Any exceptions raised
    or events captured within the context will be tagged with the context tags.

    Args:
        fresh: Whether to start with a fresh context (default: False).
               If False, inherits tags, identity and session id's from parent context.
               If True, starts with no state
        capture_exceptions: Whether to capture exceptions raised within the context.
               If omitted, defaults to the relevant client's exception autocapture setting.
               If True, captures exceptions and tags them with the context tags before propagating them.
               If False, exceptions will propagate without being tagged or captured.
        client: Optional client instance to use for capturing exceptions (default: None).
                If provided, the client will be used to capture exceptions within the context.
                If not provided, the default (global) client will be used. Note that the passed
                client controls exception capture and OpenTelemetry ID enrichment within the context.
                Nested span enrichment keeps the nearest supplied client, including in fresh scopes.
                Other events captured via `Client.capture` or `posthog.capture` still carry the context
                state (tags, identity, session id), but will be captured by the client directly used (or
                the global one, in the case of `posthog.capture`)

    Examples:
        ```python
        # Inherit parent context tags
        with posthog.new_context():
            posthog.tag("request_id", "123")
            # Both this event and the exception will be tagged with the context tags
            posthog.capture("event_name", {"property": "value"})
            raise ValueError("Something went wrong")
        ```
        ```python
        # Start with fresh context (no inherited tags)
        with posthog.new_context(fresh=True):
            posthog.tag("request_id", "123")
            # Both this event and the exception will be tagged with the context tags
            posthog.capture("event_name", {"property": "value"})
            raise ValueError("Something went wrong")
        ```

    Category:
        Contexts
    """
    from . import capture_exception

    current_context = _get_current_context()
    context_generation = _context_generation
    resolved_capture_exceptions = (
        capture_exceptions
        if capture_exceptions is not None
        else _default_capture_exceptions(client)
    )
    new_context = ContextScope(
        current_context,
        fresh,
        resolved_capture_exceptions,
        client,
    )
    _context_stack.set(new_context)

    try:
        yield
    except Exception as e:
        if new_context.capture_exceptions:
            if new_context.client:
                new_context.client.capture_exception(e)
            else:
                capture_exception(e)
        raise
    finally:
        new_context._span_context_active = False
        if context_generation == _context_generation:
            _context_stack.set(new_context.get_parent())


def tag(key: str, value: Any) -> None:
    """
    Add a tag to the current context. All tags are added as properties to any event, including exceptions, captured
    within the context.

    Args:
        key: The tag key
        value: The tag value

    Example:
        ```python
        posthog.tag("user_id", "123")
        ```

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        current_context.add_tag(key, value)


def get_tags() -> Dict[str, Any]:
    """
    Get all tags from the current context. Note, modifying
    the returned dictionary will not affect the current context.

    Returns:
        Dict of all tags in the current context

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        return current_context.collect_tags()
    return {}


def set_context_option(key: str, value: Any) -> None:
    """
    Set a capture option for every event captured within the current context.

    Context options fill options an event leaves unset, before ``before_send``
    runs, so the hook sees them. They override the client's ``super_options``.
    An event's own ``options`` override them, and ``before_send`` can change
    them. Child contexts inherit them unless they are fresh. They never set
    ``process_person_profile`` on identify-style events, such as ``$identify``
    or ``$set``, whose distinct ID the SDK did not generate: those default it
    to ``True``.

    Args:
        key: The option name, such as ``"process_person_profile"``
        value: The option value, sent as given

    Example:
        ```python
        with posthog.new_context():
            posthog.set_context_option("process_person_profile", False)
            posthog.capture("health_check")
        ```

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        current_context.add_option(key, value)


def get_context_options() -> Dict[str, Any]:
    """
    Get all capture options from the current context. Note, modifying
    the returned dictionary will not affect the current context.

    Returns:
        Dict of all capture options in the current context

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        return current_context.collect_options()
    return {}


def identify_context(distinct_id: str) -> None:
    """
    Identify the current context with a distinct ID, associating all events captured in this or
    child contexts with the given distinct ID (unless identify_context is called again). This is overridden by
    distinct id's passed directly to posthog.capture and related methods (identify, set etc). Entering a
    fresh context will clear the context-level distinct ID. The distinct-id passed should be uniquely associated
    with one of your users. Events captured outside of a context, or in a context with no associated distinct
    ID, will be assigned a random UUID, and captured as "personless".

    Args:
        distinct_id: The distinct ID to associate with the current context and its children.

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        current_context.set_distinct_id(distinct_id)


def set_context_session(session_id: str) -> None:
    """
    Set the session ID for the current context, associating all events captured in this or
    child contexts with the given session ID (unless set_context_session is called again).
    Entering a fresh context will clear the context-level session ID.

    Args:
        session_id: The session ID to associate with the current context and its children. See https://posthog.com/docs/data/sessions

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        current_context.set_session_id(session_id)


def get_context_session_id() -> Optional[str]:
    """
    Get the session ID for the current context.

    Returns:
        The session ID if set, None otherwise

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        return current_context.get_session_id()
    return None


def get_context_distinct_id() -> Optional[str]:
    """
    Get the distinct ID for the current context.

    Returns:
        The distinct ID if set, None otherwise

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        return current_context.get_distinct_id()
    return None


def set_context_device_id(device_id: str) -> None:
    """
    Set the device ID for the current context, associating all feature flag requests in this or
    child contexts with the given device ID (unless set_context_device_id is called again).
    Entering a fresh context will clear the context-level device ID.

    Args:
        device_id: The device ID to associate with the current context and its children.

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        current_context.set_device_id(device_id)


def get_context_device_id() -> Optional[str]:
    """
    Get the device ID for the current context.

    Returns:
        The device ID if set, None otherwise

    Category:
        Contexts
    """
    current_context = _get_current_context()
    if current_context:
        return current_context.get_device_id()
    return None


def set_capture_exception_code_variables_context(enabled: bool) -> None:
    """
    Set whether code variables are captured for the current context.
    """
    current_context = _get_current_context()
    if current_context:
        current_context.set_capture_exception_code_variables(enabled)


def set_code_variables_mask_patterns_context(mask_patterns: list) -> None:
    """
    Variable names matching these patterns will be masked with *** when capturing code variables.
    """
    current_context = _get_current_context()
    if current_context:
        current_context.set_code_variables_mask_patterns(mask_patterns)


def set_code_variables_ignore_patterns_context(ignore_patterns: list) -> None:
    """
    Variable names matching these patterns will be ignored completely when capturing code variables.
    """
    current_context = _get_current_context()
    if current_context:
        current_context.set_code_variables_ignore_patterns(ignore_patterns)


def set_code_variables_mask_url_credentials_context(enabled: bool) -> None:
    """
    Whether to scrub credentials embedded in URLs/DSNs (e.g. user:pass@host) from
    captured code variables for the current context.
    """
    current_context = _get_current_context()
    if current_context:
        current_context.set_code_variables_mask_url_credentials(enabled)


def set_code_variables_detect_secrets_context(enabled: bool) -> None:
    """
    Whether to apply entropy-based secret detection as a last-resort redaction of
    high-entropy values (API keys, tokens, strong passwords) in captured code
    variables for the current context.
    """
    current_context = _get_current_context()
    if current_context:
        current_context.set_code_variables_detect_secrets(enabled)


def get_capture_exception_code_variables_context() -> Optional[bool]:
    current_context = _get_current_context()
    if current_context:
        return current_context.get_capture_exception_code_variables()
    return None


def get_code_variables_mask_patterns_context() -> Optional[list]:
    current_context = _get_current_context()
    if current_context:
        return current_context.get_code_variables_mask_patterns()
    return None


def get_code_variables_ignore_patterns_context() -> Optional[list]:
    current_context = _get_current_context()
    if current_context:
        return current_context.get_code_variables_ignore_patterns()
    return None


def get_code_variables_mask_url_credentials_context() -> Optional[bool]:
    current_context = _get_current_context()
    if current_context:
        return current_context.get_code_variables_mask_url_credentials()
    return None


def get_code_variables_detect_secrets_context() -> Optional[bool]:
    current_context = _get_current_context()
    if current_context:
        return current_context.get_code_variables_detect_secrets()
    return None


F = TypeVar("F", bound=Callable[..., Any])


def _start_async_generator(generator: Any) -> Any:
    """
    Return the first step of an async generator that another one wraps, without
    registering it with the event loop.

    The event loop closes every async generator it knows about when it shuts down.
    If it knew about the wrapped one too, it would close both at the same time, and
    one of them would fail with "asynchronous generator is already running". Only
    the wrapper is registered, and closing it closes the wrapped generator.
    """
    hooks = sys.get_asyncgen_hooks()
    # The finalizer does nothing, instead of being None, so that the garbage
    # collector leaves closing the wrapped generator to the wrapper
    sys.set_asyncgen_hooks(firstiter=None, finalizer=lambda _: None)
    try:
        # Python reads the hooks here, before any of the generator's code runs
        return generator.asend(None)
    finally:
        sys.set_asyncgen_hooks(*hooks)


def _scoped(
    fresh: bool = False,
    capture_exceptions: Optional[bool] = None,
    client: Optional["Client"] = None,
):
    def decorator(func: F) -> F:
        from functools import wraps
        from inspect import isasyncgenfunction, iscoroutinefunction, isgeneratorfunction

        if iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args, **kwargs):
                with new_context(
                    fresh=fresh, capture_exceptions=capture_exceptions, client=client
                ):
                    return await func(*args, **kwargs)

            return cast(F, async_wrapper)

        # Calling a generator function doesn't run its body, so the context has to
        # stay open across the steps of the generator. It is only active while the
        # body runs: at each `yield`, the caller gets its own context back. Both are
        # kept in local variables, because each step may run in a different
        # `contextvars` context, as in a thread pool.
        if isgeneratorfunction(func):

            @wraps(func)
            def generator_wrapper(*args, **kwargs):
                caller_context = _context_stack.get()
                try:
                    with new_context(
                        fresh=fresh,
                        capture_exceptions=capture_exceptions,
                        client=client,
                    ):
                        generator = func(*args, **kwargs)
                        resume, argument = generator.send, None
                        while True:
                            try:
                                value = resume(argument)
                            except StopIteration as stop:
                                return stop.value
                            body_context = _context_stack.get()
                            _context_stack.set(caller_context)
                            try:
                                argument = yield value
                                resume = generator.send
                            except GeneratorExit:
                                # Not the exception raised here. Its traceback points
                                # to this frame, and then Python 3.11 can crash if
                                # the function doesn't stop.
                                resume, argument = generator.throw, GeneratorExit()
                            except BaseException as error:
                                resume, argument = generator.throw, error
                            caller_context = _context_stack.get()
                            _context_stack.set(body_context)
                finally:
                    _context_stack.set(caller_context)

            return cast(F, generator_wrapper)

        if isasyncgenfunction(func):

            @wraps(func)
            async def async_generator_wrapper(*args, **kwargs):
                caller_context = _context_stack.get()
                try:
                    with new_context(
                        fresh=fresh,
                        capture_exceptions=capture_exceptions,
                        client=client,
                    ):
                        generator = func(*args, **kwargs)
                        step = _start_async_generator(generator)
                        while True:
                            try:
                                value = await step
                            except StopAsyncIteration:
                                return
                            body_context = _context_stack.get()
                            _context_stack.set(caller_context)
                            try:
                                step = generator.asend((yield value))
                            except GeneratorExit:
                                # A new exception, for the reason given above
                                step = generator.athrow(GeneratorExit())
                            except BaseException as error:
                                step = generator.athrow(error)
                            caller_context = _context_stack.get()
                            _context_stack.set(body_context)
                finally:
                    _context_stack.set(caller_context)

            return cast(F, async_generator_wrapper)

        @wraps(func)
        def wrapper(*args, **kwargs):
            with new_context(
                fresh=fresh, capture_exceptions=capture_exceptions, client=client
            ):
                return func(*args, **kwargs)

        return cast(F, wrapper)

    return decorator


def scoped(fresh: bool = False, capture_exceptions: Optional[bool] = None):
    """
    Decorator that creates a new context for the function. Simply wraps
    the function in a with posthog.new_context(): block.

    Generator and async generator functions work too: the context is active while
    the generator's own code runs, and not in the code that iterates over it.

    Args:
        fresh: Whether to start with a fresh context (default: False)
        capture_exceptions: Whether to capture and track exceptions with posthog error tracking. If omitted, defaults to the global exception autocapture setting.

    Example:
        @posthog.scoped()
        def process_payment(payment_id):
            posthog.tag("payment_id", payment_id)
            posthog.tag("payment_method", "credit_card")

            # This event will be captured with tags
            posthog.capture("payment_started")
            # If this raises an exception, it will be captured with tags
            # and then re-raised
            some_risky_function()

        # When stacking decorators, the posthog.scoped decorator must be
        # closest to the function. For example, with FastAPI middleware:
        @app.middleware("http")
        @posthog.scoped()
        async def middleware(request, call_next):
            return await call_next(request)

    Category:
        Contexts
    """
    return _scoped(fresh=fresh, capture_exceptions=capture_exceptions)
