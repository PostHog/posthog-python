from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Optional

from ._event_limit import EventLimit
from .capture_compression import CaptureCompression
from .capture_send import _CAPTURE_V1_PATH, _parse_retry_after, _send_v1_batch
from .request import (
    APIError,
    DatetimeSerializer,
    QuotaLimitError,
    USER_AGENT,
    normalize_host,
    _decode_remote_config_payload,
    _remote_config_path,
    _is_connection_refused,
)
from .utils import remove_trailing_slash

try:  # pragma: no cover - exercised when the optional dependency is absent
    import httpx
except ImportError:  # pragma: no cover
    httpx = None


def _require_httpx():
    if httpx is None:  # pragma: no cover
        raise RuntimeError(
            "Async PostHog support requires httpx. Install it with `posthog[async]`."
        )
    return httpx


def _build_client(host: Optional[str] = None):
    httpx_module = _require_httpx()
    base_url = remove_trailing_slash(normalize_host(host))
    return httpx_module.AsyncClient(base_url=base_url, follow_redirects=False)


def _serialize_flags_body(
    project_api_key: str, body: dict[str, Any]
) -> tuple[str, dict[str, str]]:
    payload = {
        **body,
        "sent_at": datetime.now(tz=timezone.utc).isoformat(),
        "token": project_api_key,
    }
    return json.dumps(payload, cls=DatetimeSerializer), {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }


def _process_response(response: Any) -> None:
    if response.status_code == 200:
        return

    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
    try:
        payload = response.json()
        detail = payload["detail"]
    except (KeyError, TypeError, ValueError):
        detail = response.text
    raise APIError(response.status_code, detail, retry_after=retry_after)


def _process_flags_response(response: Any) -> Any:
    _process_response(response)
    payload = response.json()
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("quotaLimited"), list)
        and "feature_flags" in payload["quotaLimited"]
    ):
        raise QuotaLimitError(response.status_code, "Feature flags quota limited")
    return payload


async def async_flags(
    api_key: str,
    host: Optional[str],
    *,
    timeout: float,
    max_retries: int,
    client: Optional[Any] = None,
    **request_data: Any,
) -> Any:
    """Evaluate feature flags with the sync SDK's bounded retry contract."""
    retries = max(0, max_retries)
    httpx_module = _require_httpx()
    owns_client = client is None
    http_client = client or _build_client(host)
    try:
        for failed_attempt in range(retries + 1):
            try:
                data, headers = await asyncio.to_thread(
                    _serialize_flags_body, api_key, request_data
                )
                response = await http_client.post(
                    "/flags/?v=4", content=data, headers=headers, timeout=timeout
                )
                return await asyncio.to_thread(_process_flags_response, response)
            except httpx_module.TransportError as error:
                if failed_attempt >= retries or _is_connection_refused(error):
                    raise
            except APIError as error:
                if error.status not in (502, 504) or failed_attempt >= retries:
                    raise
            await asyncio.sleep(0.3 * (2**failed_attempt))
    finally:
        if owns_client:
            await http_client.aclose()


def _process_remote_config_response(response: Any) -> Any:
    _process_response(response)
    return _decode_remote_config_payload(response.json())


async def async_remote_config(
    secret_key: str,
    project_api_key: str,
    host: Optional[str],
    key: str,
    *,
    timeout: float,
    client: Optional[Any] = None,
) -> Any:
    """Fetch and decrypt one remote-config payload."""
    path = _remote_config_path(key)
    owns_client = client is None
    http_client = client or _build_client(host)
    headers = {"Authorization": f"Bearer {secret_key}", "User-Agent": USER_AGENT}
    try:
        response = await http_client.get(
            path,
            params={"token": project_api_key},
            headers=headers,
            timeout=timeout,
        )
        return await asyncio.to_thread(_process_remote_config_response, response)
    finally:
        if owns_client:
            await http_client.aclose()


async def async_send_v1_batch(
    api_key: str,
    host: Optional[str],
    batch: list[dict[str, Any]],
    *,
    compression: CaptureCompression,
    timeout: float,
    max_retries: int,
    historical_migration: bool,
    path: str = _CAPTURE_V1_PATH,
    event_limit: Optional[EventLimit] = None,
) -> None:
    """Run the existing capture-v1 submitter off-loop to preserve wire parity."""
    await asyncio.to_thread(
        _send_v1_batch,
        api_key,
        host,
        batch,
        compression=compression,
        timeout=timeout,
        max_retries=max_retries,
        historical_migration=historical_migration,
        path=path,
        event_limit=event_limit,
    )
