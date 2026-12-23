"""
Flag Definition Cache Provider interface for multi-worker environments.

This module provides an interface for external caching of feature flag definitions,
enabling multi-worker environments (Kubernetes, load-balanced servers, serverless
functions) to share flag definitions and reduce API calls.

Usage:

    from posthog import Posthog
    from posthog.flag_definition_cache import FlagDefinitionCacheProvider

    cache = RedisFlagDefinitionCache(redis_client, "my-team")
    posthog = Posthog(
        "<project_api_key>",
        secret_key="<secret_key>",
        flag_definition_cache_provider=cache,
    )
"""

from typing import (
    Any,
    Awaitable,
    Dict,
    List,
    Optional,
    Protocol,
    Union,
    runtime_checkable,
)

from typing_extensions import NotRequired, Required, TypedDict


class FlagDefinitionCacheData(TypedDict):
    """
    Data structure for cached flag definitions.

    Attributes:
        flags: List of feature flag definition dictionaries from the API.
        group_type_mapping: Mapping of group type indices to group names.
        cohorts: Dictionary of cohort definitions for local evaluation.
        property_matching_version: Exact/is_not matching selector. Missing means
            legacy; only version 2 enables explicit matching.
        minimal_flag_called_events: Server-controlled gate for minimal
            ``$feature_flag_called`` events. Treated as False when absent.
        timezone: The project's timezone as an IANA name, such as
            ``"Europe/Oslo"``, as the definitions response gives it. Absent when
            the response has none. Without it, or when the name does not resolve
            to a timezone, the timezone is unknown.
    """

    flags: Required[List[Dict[str, Any]]]
    group_type_mapping: Required[Dict[str, str]]
    cohorts: Required[Dict[str, Any]]
    minimal_flag_called_events: NotRequired[bool]
    property_matching_version: NotRequired[int]
    timezone: NotRequired[str]


@runtime_checkable
class FlagDefinitionCacheProvider(Protocol):
    """
    Interface for external caching of feature flag definitions.

    Enables multi-worker environments to share flag definitions, reducing API
    calls while ensuring all workers have consistent data.

    Methods may be implemented as either synchronous functions or async
    functions. Each call is limited to 10 seconds, and a timeout is treated as
    an error of that method. The SDK cancels an awaitable that times out. It
    calls every method on a separate thread, and stops waiting for it at the
    limit. Calls run one at a time: until a timed-out call has ended, later
    calls fail straight away. For an async method, that includes executor work
    it started, such as ``asyncio.to_thread()``. Client shutdown waits for
    the provider within one 10-second limit in total. When a timed-out call
    is still running then, `shutdown()` is called once that call ends, and no
    other method after it. Once the client starts shutting down, a poll still
    running makes no further provider calls and fetches nothing.

    A client without ``secret_key`` cannot fetch definitions, so it only calls
    `get_flag_definitions()` on each poll, and `shutdown()`.

    The four methods handle the complete lifecycle of flag definition caching:

    1. `should_fetch_flag_definitions()` - Called before each poll, when the
       client has a ``secret_key``, to determine if this worker should fetch
       new definitions. Use for distributed lock
       coordination to ensure only one worker fetches at a time.

    2. `get_flag_definitions()` - Called when `should_fetch_flag_definitions()`
       returns False, or on each poll without a ``secret_key``. Returns cached
       definitions if available.

    3. `on_flag_definitions_received()` - Called after successfully fetching
       new definitions from the API. Store the data in your external cache
       and release any locks.

    4. `shutdown()` - Called when the PostHog client shuts down. Release any
       distributed locks and clean up resources.

    Error Handling:
        All methods are wrapped in try/except. Errors will be logged but will
        never break flag evaluation. On error:
        - `should_fetch_flag_definitions()` errors default to fetching (fail-safe)
        - `get_flag_definitions()` errors, and malformed data, keep the loaded
          definitions, and fall back to an API fetch only when none are loaded
          and a ``secret_key`` is configured. Data is malformed unless it is a
          dict whose ``flags`` is a list of dicts each with a non-blank string
          ``key`` and a ``filters`` dict or ``None``, and whose ``group_type_mapping`` and
          ``cohorts`` are dicts when present. Missing ``cohorts`` are read as
          empty. A missing ``group_type_mapping`` leaves the project's group types
          unknown. A ``flags_v2`` that is a list is checked like ``flags``; any
          other value, such as ``None``, counts as omitted.
        - `on_flag_definitions_received()` errors are logged but flags remain in memory
        - `shutdown()` errors are logged but shutdown continues
    """

    def get_flag_definitions(
        self,
    ) -> Union[
        Optional[FlagDefinitionCacheData], Awaitable[Optional[FlagDefinitionCacheData]]
    ]:
        """
        Retrieve cached flag definitions.

        Returns:
            Cached flag definitions if available and valid, None otherwise.
            May return an awaitable resolving to the same value. Returning None
            or malformed data keeps the loaded definitions, or triggers a fetch
            from the API if this worker has no flags loaded yet and has a
            ``secret_key``.
        """
        ...

    def should_fetch_flag_definitions(self) -> Union[bool, Awaitable[bool]]:
        """
        Determine whether this instance should fetch new flag definitions.

        Use this for distributed lock coordination. Only one worker should
        return True to avoid thundering herd problems. A typical implementation
        uses a distributed lock (e.g., Redis SETNX) that expires after the
        poll interval.

        Returns:
            True if this instance should fetch from the API, False otherwise.
            May return an awaitable resolving to the same value. When False, the
            client will call `get_flag_definitions()` to retrieve cached data
            instead.
        """
        ...

    def on_flag_definitions_received(
        self, data: FlagDefinitionCacheData
    ) -> Optional[Awaitable[None]]:
        """
        Called after successfully receiving new flag definitions from PostHog.

        Use this to store the data in your external cache and release any
        distributed locks acquired in `should_fetch_flag_definitions()`.

        Args:
            data: The flag definitions to cache, containing flags,
                  group_type_mapping, and cohorts.
        """
        ...

    def shutdown(self) -> Optional[Awaitable[None]]:
        """
        Called when the PostHog client shuts down.

        Use this to release any distributed locks and clean up resources.
        This method is called even if `should_fetch_flag_definitions()`
        returned False, so implementations should handle the case where
        no lock was acquired.
        """
        ...
