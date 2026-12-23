"""
PostHog Python SDK Test Adapter

This adapter implements the SDK Test Adapter Interface defined in the PostHog Capture API Contract.
It wraps the posthog-python SDK and exposes a REST API for the test harness to exercise.
"""

import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

from flask import Flask, jsonify, request

from posthog import Client
from posthog.capture_compression import CaptureCompression
from posthog.capture_send import _CAPTURE_V1_PATH
from posthog.capture_send import _post_v1 as original_post_v1
from posthog.request import USER_AGENT
from posthog.version import VERSION

# Configure logging
logging.basicConfig(
    level=logging.WARNING, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# The harness has one enable_compression flag but a test per codec, so each
# adapter instance takes its codec from COMPRESSION and advertises only that
# codec's encoding_<codec> capability. The SDK has no brotli support.
COMPRESSION_CODECS = {
    "gzip": CaptureCompression.GZIP,
    "deflate": CaptureCompression.DEFLATE,
    "zstd": CaptureCompression.ZSTD,
}


def compression_name() -> str:
    return os.environ.get("COMPRESSION") or "gzip"


class RequestInfo:
    """Information about an HTTP request made by the SDK"""

    def __init__(
        self,
        timestamp_ms: int,
        status_code: int,
        retry_attempt: int,
        event_count: int,
        uuid_list: List[str],
    ):
        self.timestamp_ms = timestamp_ms
        self.status_code = status_code
        self.retry_attempt = retry_attempt
        self.event_count = event_count
        self.uuid_list = uuid_list

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp_ms": self.timestamp_ms,
            "status_code": self.status_code,
            "retry_attempt": self.retry_attempt,
            "event_count": self.event_count,
            "uuid_list": self.uuid_list,
        }


class SDKState:
    """Tracks SDK internal state for test assertions"""

    def __init__(self):
        self.lock = threading.Lock()
        self.pending_events = 0
        self.total_events_captured = 0
        self.total_events_sent = 0
        self.total_retries = 0
        self.last_error: Optional[str] = None
        self.requests_made: List[RequestInfo] = []
        self.client: Optional[Client] = None
        self.remote_client: Client | None = None
        self.reload_thread: threading.Thread | None = None
        self.reported_drops: List[Dict[str, Any]] = []
        self.log_lines: List[str] = []

    def reset(self):
        """Reset all state"""
        with self.lock:
            clients_to_shutdown = (self.client, self.remote_client)
            self.client = None
            self.remote_client = None
            # A timed-out load only owns its old Client, never a replacement.
            self.reload_thread = None

        for client in clients_to_shutdown:
            if client:
                # Flush outside state.lock: transport instrumentation needs it.
                try:
                    client.shutdown()
                except Exception as e:
                    logger.warning(f"Error shutting down client: {e}")

        # Cleared after shutdown, which can still report drops and log lines for the old client.
        with self.lock:
            self.reported_drops = []
            self.log_lines = []
            self.pending_events = 0
            self.total_events_captured = 0
            self.total_events_sent = 0
            self.total_retries = 0
            self.last_error = None
            self.requests_made = []

    def increment_captured(self):
        """Increment total events captured"""
        with self.lock:
            self.total_events_captured += 1
            self.pending_events += 1

    def record_request_v1(
        self, status_code: int, batch: List[Dict], attempt: int, terminal_count: int
    ):
        """Record a capture-v1 HTTP attempt.

        Unlike v0, the retry attempt is carried on the request (PostHog-Attempt,
        1-based) rather than inferred from a batch id, and a 2xx no longer means
        the whole batch was accepted — only events with a terminal (non-"retry")
        per-event result count as sent.
        """
        with self.lock:
            uuid_list = [event.get("uuid", "") for event in batch]
            self.requests_made.append(
                RequestInfo(
                    timestamp_ms=int(time.time() * 1000),
                    status_code=status_code,
                    retry_attempt=attempt - 1,
                    event_count=len(batch),
                    uuid_list=uuid_list,
                )
            )
            if attempt > 1:
                self.total_retries += 1
            if 200 <= status_code < 300:
                self.total_events_sent += terminal_count
                self.pending_events = max(0, self.pending_events - terminal_count)

    def record_error(self, error: str):
        """Record an error"""
        with self.lock:
            self.last_error = error

    def get_state(self) -> Dict[str, Any]:
        """Get current state as dict"""
        with self.lock:
            return {
                "pending_events": self.pending_events,
                "total_events_captured": self.total_events_captured,
                "total_events_sent": self.total_events_sent,
                "total_retries": self.total_retries,
                "last_error": self.last_error,
                "requests_made": [r.to_dict() for r in self.requests_made],
                "reported_drops": list(self.reported_drops),
                "log_lines": list(self.log_lines),
            }

    def record_drops(self, error: Exception, batch: List[Dict[str, Any]]) -> None:
        """on_error hook: record each event capture dropped, by uuid."""
        # A duplicate uuid has several names in batch order; capture keeps the first copy.
        names: Dict[Optional[str], List[Optional[str]]] = {}
        for event in batch or []:
            names.setdefault(event.get("uuid"), []).append(event.get("event"))
        duplicates_seen: Dict[str, int] = {}
        with self.lock:
            for uuid, details in getattr(error, "drops", []):
                copies = names.get(uuid, [])
                index = 0
                if details == "duplicate_event_uuid":
                    index = duplicates_seen.get(uuid, 0) + 1
                    duplicates_seen[uuid] = index
                name = copies[min(index, len(copies) - 1)] if copies else None
                self.reported_drops.append(
                    {"uuid": uuid, "event": name, "details": details}
                )

    def record_log(self, line: str) -> None:
        with self.lock:
            self.log_lines.append(line)


# Global state
state = SDKState()


class _StateLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        state.record_log(self.format(record))


# The SDK logs under "posthog"; /state returns those lines (log_capture).
_sdk_logger = logging.getLogger("posthog")
_sdk_logger.addHandler(_StateLogHandler())
_sdk_logger.setLevel(logging.DEBUG)

_PADDING_KEY = "$test_padding"


def _padded_properties(
    properties: Optional[Dict[str, Any]], size: int, marker: str
) -> Dict[str, Any]:
    """Add one ASCII padding property so the properties' compact JSON is exactly ``size`` bytes."""
    padded = {**(properties or {}), _PADDING_KEY: ""}
    fill = size - len(
        json.dumps(padded, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    # The marker's bytes as written in JSON, escapes included, without its quotes.
    marker_bytes = len(json.dumps(marker, ensure_ascii=False).encode("utf-8")) - 2
    if fill < marker_bytes:
        raise ValueError(
            f"pad_properties_to_bytes {size} is smaller than the properties"
        )
    padded[_PADDING_KEY] = marker + "x" * (fill - marker_bytes)
    return padded


def _before_send(set_properties: Dict[str, Any]):
    def hook(event: Dict[str, Any]) -> Dict[str, Any]:
        event.setdefault("properties", {}).update(set_properties)
        return event

    return hook


def patched_post_v1(
    api_key: str,
    host: Optional[str],
    batch_body: Dict,
    *,
    attempt: int,
    request_id: str,
    compression: CaptureCompression = CaptureCompression.NONE,
    timeout: float = 15,
    sdk_info: str = USER_AGENT,
    session: Any = None,
    path: str = _CAPTURE_V1_PATH,
):
    """Patched version of _post_v1 that records requests for /state assertions.

    Reads the retry attempt from the call (1-based) and counts only terminal
    per-event results as sent.
    """
    batch = batch_body.get("batch", [])
    try:
        response = original_post_v1(
            api_key,
            host,
            batch_body,
            attempt=attempt,
            request_id=request_id,
            compression=compression,
            timeout=timeout,
            sdk_info=sdk_info,
            session=session,
            path=path,
        )
    except Exception as e:
        status_code = getattr(e, "status", 0)
        state.record_request_v1(
            status_code if isinstance(status_code, int) else 0, batch, attempt, 0
        )
        state.record_error(str(e))
        raise

    terminal = 0
    status = response.status_code
    if 200 <= status < 300:
        try:
            results = response.json().get("results", {})
            # Mirror _send_v1_batch: only a non-retry directive is terminal. A
            # missing/null `result` is not counted as sent.
            terminal = sum(
                1
                for r in results.values()
                if (r or {}).get("result") not in (None, "retry")
            )
        except Exception:
            terminal = 0
    state.record_request_v1(status, batch, attempt, terminal)
    return response


# Patch the capture-v1 submitter. `_send_v1_batch` resolves `_post_v1` as a module
# global at call time, so patching it here covers both the async consumer and the
# sync client paths.
import posthog.capture_send  # noqa: E402

posthog.capture_send._post_v1 = patched_post_v1


@app.route("/health", methods=["GET"])
def health():
    """Health check endpoint"""
    capabilities = [
        "capture_v1",
        "capture_ai_v1",
        "event_options",
        "event_uuid_override",
        "bounded_retries",
        "disable_geoip",
        "historical_migration",
        "reported_drops",
        "log_capture",
        "generated_payloads",
        "property_layers",
        "fail_open",
        "encoding_" + compression_name(),
        "feature_flags_local_evaluation_v1",
        "feature_flags_known_absent_v1",
        # Definitions requests send v=2, and config version 2 flags evaluate locally.
        # /get_feature_flag honors allow_remote_fallback.
        "feature_flags_local_evaluation_v2",
        # /get_feature_flag passes a group key that is not a string to the SDK unchanged.
        "feature_flags_json_group_keys_v1",
        # /init honors feature_flags_polling_interval_ms and feature_flags_polling_default.
        "feature_flags_definition_polling_v1",
        # The SDK accepts negative feature_flags_polling_interval_ms values and
        # applies the same floor as any interval below the minimum.
        "feature_flags_definition_polling_negative_interval_v1",
        # Remote /flags requests send ?v=4 and read the v4 flag record.
        "flags_response_v4",
        # The legacy payload accessor is exposed on /get_feature_flag_payload.
        "feature_flag_payloads",
    ]
    return jsonify(
        {
            "sdk_name": "posthog-python",
            "sdk_version": VERSION,
            "adapter_version": "1.0.0",
            "capabilities": capabilities,
        }
    )


@app.route("/init", methods=["POST"])
def init():
    """Initialize the SDK client"""
    try:
        data = request.json or {}

        # Reset state
        state.reset()

        # Extract config
        api_key = data.get("api_key")
        host = data.get("host")
        flush_at = data.get("flush_at", 100)
        flush_interval_ms = data.get("flush_interval_ms", 500)
        max_retries = data.get("max_retries", 3)
        enable_compression = data.get("enable_compression", False)
        # Compliance tests assert the request-level default when callers omit
        # disable_geoip, so the adapter default keeps geoip-enabled /flags
        # requests while still allowing per-call overrides.
        disable_geoip = data.get("disable_geoip", False)
        historical_migration = data.get("historical_migration", False)

        # An empty or personal key must reach the SDK, which disables itself (fail_open).
        if api_key is None:
            return jsonify({"error": "api_key is required"}), 400
        if not host:
            return jsonify({"error": "host is required"}), 400

        # Convert flush_interval from ms to seconds
        flush_interval = flush_interval_ms / 1000.0

        compression = (
            COMPRESSION_CODECS[compression_name()]
            if enable_compression
            else CaptureCompression.NONE
        )
        # Explicit reloads exercise the real loader without background polling
        # racing the harness's per-test definition snapshots.
        client_options = {
            "project_api_key": api_key,
            "host": host,
            "flush_at": flush_at,
            "flush_interval": flush_interval,
            "capture_compression": compression,
            "capture_ai_compression": compression,
            "max_retries": max_retries,
            "debug": False,
            "disable_geoip": disable_geoip,
            "historical_migration": historical_migration,
            "poll_interval": 0,
            "on_error": state.record_drops,
            "super_properties": data.get("super_properties"),
        }
        before_send = data.get("before_send")
        if before_send:
            client_options["before_send"] = _before_send(
                before_send.get("set_properties", {})
            )
        personal_api_key = data.get("personal_api_key")
        polling_interval_ms = data.get("feature_flags_polling_interval_ms")
        polling_scheduled = polling_interval_ms is not None or bool(
            data.get("feature_flags_polling_default")
        )
        local_options = dict(client_options)
        if polling_scheduled:
            # The polling suite watches the SDK's own background schedule.
            del local_options["poll_interval"]
            if polling_interval_ms is not None:
                local_options["poll_interval"] = polling_interval_ms / 1000.0
        client = Client(**local_options, secret_key=personal_api_key)
        state.client = client
        if polling_scheduled and personal_api_key:
            client.load_feature_flags()
        if personal_api_key:
            # The SDK has no force-remote switch once definitions are loaded.
            # A definitions-free Client preserves the real remote API and its
            # event side effects without mutating the local Client's snapshot.
            state.remote_client = Client(
                **client_options, enable_local_evaluation=False
            )

        logger.info(
            f"Initialized SDK with api_key={api_key[:4]}..., host={host}, "
            f"flush_at={flush_at}, flush_interval={flush_interval}, "
            f"max_retries={max_retries}, compression={enable_compression}, "
            f"disable_geoip={disable_geoip}, "
            f"historical_migration={historical_migration}"
        )

        return jsonify({"success": True})
    except Exception as e:
        logger.exception("Error initializing SDK")
        return jsonify({"error": str(e)}), 500


def _capture_with(capture_method_name: str):
    """Capture one event through the named SDK method.

    Options pass through unchanged, and a supplied uuid stays on the wire. The
    response carries the uuid the SDK actually sent, which differs from the
    supplied one when the SDK canonicalizes or replaces it.
    """
    if not state.client:
        return jsonify({"error": "SDK not initialized"}), 400

    data = request.json or {}

    distinct_id = data.get("distinct_id")
    event = data.get("event")
    timestamp = data.get("timestamp")

    if not distinct_id:
        return jsonify({"error": "distinct_id is required"}), 400
    if not event:
        return jsonify({"error": "event is required"}), 400

    properties = data.get("properties")
    if data.get("pad_properties_to_bytes") is not None:
        properties = _padded_properties(
            properties, data["pad_properties_to_bytes"], data.get("marker") or ""
        )
    kwargs = {
        "distinct_id": distinct_id,
        "properties": properties,
        "options": data.get("options"),
    }
    if timestamp:
        # Parse ISO8601 timestamp
        from dateutil.parser import parse

        kwargs["timestamp"] = parse(timestamp)
    if data.get("uuid"):
        kwargs["uuid"] = data["uuid"]

    uuid = getattr(state.client, capture_method_name)(event, **kwargs)

    # Track that we captured an event
    state.increment_captured()

    logger.info(f"Captured event: {event} for {distinct_id}, uuid={uuid}")

    return jsonify({"success": True, "uuid": uuid})


@app.route("/capture", methods=["POST"])
def capture():
    """Capture a single event"""
    try:
        return _capture_with("capture")
    except Exception as e:
        logger.exception("Error capturing event")
        state.record_error(str(e))
        return jsonify({"error": str(e)}), 500


@app.route("/capture_ai", methods=["POST"])
def capture_ai():
    """Capture a single AI event on the dedicated AI capture endpoint"""
    try:
        return _capture_with("capture_ai")
    except Exception as e:
        logger.exception("Error capturing AI event")
        state.record_error(str(e))
        return jsonify({"error": str(e)}), 500


@app.route("/identify", methods=["POST"])
def identify():
    """Identify a user"""
    try:
        if not state.client:
            return jsonify({"error": "SDK not initialized"}), 400

        data = request.json or {}

        distinct_id = data.get("distinct_id")
        properties = data.get("properties")
        properties_set_once = data.get("properties_set_once")

        if not distinct_id:
            return jsonify({"error": "distinct_id is required"}), 400

        # Use the identify pattern - set + set_once
        if properties:
            state.client.set(distinct_id=distinct_id, properties=properties)
            state.increment_captured()

        if properties_set_once:
            state.client.set_once(
                distinct_id=distinct_id, properties=properties_set_once
            )
            state.increment_captured()

        logger.info(f"Identified user: {distinct_id}")

        return jsonify({"success": True})
    except Exception as e:
        logger.exception("Error identifying user")
        state.record_error(str(e))
        return jsonify({"error": str(e)}), 500


@app.route("/flush", methods=["POST"])
def flush():
    """Force flush all pending events"""
    try:
        if not state.client:
            return jsonify({"error": "SDK not initialized"}), 400

        # Flush and wait
        state.client.flush()

        # Wait a bit for flush to complete
        # The flush() method triggers queue.join() which blocks until all items are processed
        time.sleep(0.5)

        logger.info("Flushed pending events")

        return jsonify({"success": True, "events_flushed": state.total_events_sent})
    except Exception as e:
        logger.exception("Error flushing events")
        state.record_error(str(e))
        return jsonify({"error": str(e), "errors": [str(e)]}, 500)


@app.route("/state", methods=["GET"])
def get_state():
    """Get internal SDK state"""
    try:
        return jsonify(state.get_state())
    except Exception as e:
        logger.exception("Error getting state")
        return jsonify({"error": str(e)}), 500


@app.route("/reload_feature_flag_definitions", methods=["POST"])
def reload_feature_flag_definitions():
    """Bound a fresh SDK load and acknowledge only its successful publication."""
    data = request.json or {}
    timeout_ms = data.get("timeout_ms", 5000)
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 30000:
        return jsonify(success=False, ready=False, error="Invalid timeout_ms"), 400

    errors = []
    with state.lock:
        client = state.client
        if client is None or not client.personal_api_key:
            return jsonify(
                success=False, ready=False, error="A personal_api_key is required"
            ), 400
        if state.reload_thread and state.reload_thread.is_alive():
            return jsonify(
                success=False,
                ready=False,
                error="A definitions reload is still running",
            ), 409
        previous_generation = client._flag_definition_published_generation

        def load():
            try:
                client.load_feature_flags()
            except Exception as error:
                logger.exception("Error reloading feature flag definitions")
                errors.append(str(error))

        worker = threading.Thread(target=load, daemon=True)
        state.reload_thread = worker
        worker.start()

    # The SDK's definitions transport timeout is longer than the adapter's
    # deadline. Do not block this endpoint on it or start overlapping reloads.
    worker.join(timeout_ms / 1000)
    if worker.is_alive():
        return jsonify(
            success=False, ready=False, error="Definitions reload timed out"
        ), 504
    if errors:
        return jsonify(success=False, ready=False, error=errors[0]), 502
    with state.lock:
        if state.client is not client:
            return jsonify(
                success=False, ready=False, error="SDK reset during reload"
            ), 409
    # load_feature_flags returns None even on failure. Its publication generation
    # advances on successful GET/304 and auth/quota resets; the latter clear the
    # fingerprint. Checking both avoids acknowledging stale or reset definitions.
    with client._flag_definition_publication_lock:
        ready = (
            client._flag_definition_published_generation > previous_generation
            and bool(client._flag_definition_fingerprint)
            and client.feature_flags is not None
        )
    if not ready:
        return jsonify(
            success=False, ready=False, error="Fresh definitions were not loaded"
        ), 502
    return jsonify(success=True, ready=True)


@app.route("/get_feature_flag", methods=["POST"])
def get_feature_flag():
    """Evaluate a feature flag"""
    try:
        if not state.client:
            return jsonify({"error": "SDK not initialized"}), 400

        data = request.json or {}

        key = data.get("key")
        distinct_id = data.get("distinct_id")
        person_properties = data.get("person_properties")
        groups = data.get("groups")
        group_properties = data.get("group_properties")
        # Passed through unchanged so the SDK's own validation is exercised.
        known_absent = {
            name: data[name]
            for name in (
                "person_property_keys_known_absent",
                "group_property_keys_known_absent",
            )
            if name in data
        }
        disable_geoip = data.get("disable_geoip")
        only_evaluate_locally = data.get("only_evaluate_locally", False)
        allow_remote_fallback = data.get("allow_remote_fallback", False)
        force_remote = data.get(
            "force_remote", not only_evaluate_locally and not allow_remote_fallback
        )

        if only_evaluate_locally and force_remote:
            return jsonify(
                {"error": "only_evaluate_locally conflicts with force_remote"}
            ), 400
        if allow_remote_fallback and (only_evaluate_locally or force_remote):
            return jsonify(
                {
                    "error": "allow_remote_fallback conflicts with force_remote "
                    "and only_evaluate_locally"
                }
            ), 400
        if not key:
            return jsonify({"error": "key is required"}), 400
        if not distinct_id:
            return jsonify({"error": "distinct_id is required"}), 400

        if only_evaluate_locally:
            result = state.client.get_feature_flag_result(
                key,
                distinct_id,
                person_properties=person_properties,
                groups=groups,
                group_properties=group_properties,
                disable_geoip=disable_geoip,
                only_evaluate_locally=True,
                send_feature_flag_events=False,
                **known_absent,
            )
            # The real local-only SDK API returns None for inconclusive results;
            # a conclusive false is a FeatureFlagResult, not a cache miss.
            conclusive = result is not None
            return jsonify(
                success=conclusive,
                value=result.get_value() if result is not None else None,
                locally_evaluated=conclusive,
            )

        if allow_remote_fallback:
            # The default getter: local evaluation, then /flags when inconclusive.
            client = state.client
            value = client.get_feature_flag(
                key,
                distinct_id,
                person_properties=person_properties,
                groups=groups,
                group_properties=group_properties,
                disable_geoip=disable_geoip,
                **known_absent,
            )
        else:
            client = (
                (state.remote_client or state.client) if force_remote else state.client
            )
            value = client.get_feature_flag(
                key,
                distinct_id,
                person_properties=person_properties,
                groups=groups,
                group_properties=group_properties,
                disable_geoip=disable_geoip,
                only_evaluate_locally=not force_remote,
                **known_absent,
            )

        # Ensure the SDK's side-effect $feature_flag_called event is sent before
        # the adapter action returns. Otherwise the harness may reset mock-server
        # state for the next test while the background consumer is still flushing,
        # leaking the previous test's event into the next test.
        client.flush()

        logger.info(f"Feature flag {key} for {distinct_id}: {value}")

        return jsonify({"success": True, "value": value})
    except Exception as e:
        logger.exception("Error evaluating feature flag")
        return jsonify({"error": str(e)}), 500


@app.route("/get_feature_flag_payload", methods=["POST"])
def get_feature_flag_payload():
    """Read a flag's payload with the legacy payload accessor.

    Takes only_evaluate_locally and force_remote as /get_feature_flag does, but not
    allow_remote_fallback; remote by default.
    """
    try:
        if not state.client:
            return jsonify({"error": "SDK not initialized"}), 400
        data = request.json or {}
        only_evaluate_locally = data.get("only_evaluate_locally", False)
        force_remote = data.get("force_remote", not only_evaluate_locally)
        if only_evaluate_locally and force_remote:
            return jsonify(
                {"error": "only_evaluate_locally conflicts with force_remote"}
            ), 400
        if not data.get("key") or not data.get("distinct_id"):
            return jsonify({"error": "key and distinct_id are required"}), 400
        client = (state.remote_client or state.client) if force_remote else state.client
        payload = client.get_feature_flag_payload(
            data["key"],
            data["distinct_id"],
            person_properties=data.get("person_properties"),
            groups=data.get("groups"),
            group_properties=data.get("group_properties"),
            disable_geoip=data.get("disable_geoip"),
            only_evaluate_locally=not force_remote,
        )
        client.flush()
        return jsonify({"success": True, "value": payload})
    except Exception as e:
        logger.exception("Error reading feature flag payload")
        return jsonify({"error": str(e)}), 500


@app.route("/reset", methods=["POST"])
def reset():
    """Reset SDK state"""
    try:
        state.reset()
        logger.info("Reset SDK state")
        return jsonify({"success": True})
    except Exception as e:
        logger.exception("Error resetting state")
        return jsonify({"error": str(e)}), 500


def main():
    """Main entry point"""
    port = int(os.environ.get("PORT", 8080))
    if compression_name() not in COMPRESSION_CODECS:
        raise SystemExit(
            f"unsupported COMPRESSION {compression_name()!r}: "
            f"want one of {', '.join(COMPRESSION_CODECS)}"
        )
    logger.info(
        f"Starting SDK Test Adapter on port {port} (compression={compression_name()})"
    )
    app.run(host="0.0.0.0", port=port, debug=False)


if __name__ == "__main__":
    main()
