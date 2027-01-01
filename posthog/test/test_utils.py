import json
import numbers
import os
import sys
import time
import unittest
from collections import deque
from contextlib import ExitStack, contextmanager
from unittest import mock
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum, IntEnum
from fractions import Fraction
from typing import Iterator, Optional
from uuid import UUID

from parameterized import parameterized
from pydantic import BaseModel, RootModel
from pydantic.v1 import BaseModel as BaseModelV1

from posthog import utils
from posthog.client import Client
from posthog.test.capture_helpers import record_sync_capture_sends
from posthog.types import FeatureFlagResult

TEST_API_KEY = "kOOlRy2QlMY9jHZQv0bKz0FZyazBUoY8Arj0lFVNjs4"
FAKE_TEST_API_KEY = "random_key"


class _NumpyLikeScalar:
    """Like ``numpy.int64``: a registered number that subclasses neither int nor float."""

    def __init__(self, value):
        self.value = value

    def __int__(self):
        return int(self.value)

    def __float__(self):
        return float(self.value)


class _NumpyLikeInt(_NumpyLikeScalar):
    pass


class _NumpyLikeFloat(_NumpyLikeScalar):
    pass


numbers.Integral.register(_NumpyLikeInt)
numbers.Real.register(_NumpyLikeFloat)


@contextmanager
def local_timezone(tz: str) -> Iterator[None]:
    original_tz = os.environ.get("TZ")
    os.environ["TZ"] = tz
    time.tzset()
    try:
        yield
    finally:
        if original_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original_tz
        time.tzset()


class FakeRedis:
    def __init__(self, fail=False):
        self.store = {}
        self.fail = fail
        self.setex_calls = []
        self.scan_calls = []
        self._last_scan_keys = []

    def _key(self, key):
        return key.decode() if isinstance(key, bytes) else key

    def get(self, key):
        if self.fail:
            raise RuntimeError("redis unavailable")
        return self.store.get(self._key(key))

    def setex(self, key, ttl, value):
        if self.fail:
            raise RuntimeError("redis unavailable")
        self.setex_calls.append((self._key(key), ttl, value))
        self.store[self._key(key)] = value

    def set(self, key, value):
        if self.fail:
            raise RuntimeError("redis unavailable")
        self.store[self._key(key)] = value

    def scan(self, cursor, match=None, count=None):
        if self.fail:
            raise RuntimeError("redis unavailable")
        self.scan_calls.append((cursor, match, count))
        prefix = match[:-1] if match and match.endswith("*") else match
        if cursor == 0:
            self._last_scan_keys = [
                key.encode()
                for key in sorted(self.store)
                if prefix is None or key.startswith(prefix)
            ]
        keys = self._last_scan_keys
        midpoint = max(1, len(keys) // 2)
        if cursor == 0 and len(keys) > 1:
            return 1, keys[:midpoint]
        return 0, keys[midpoint:] if cursor == 1 else keys

    def scan_iter(self, match=None, count=None):
        cursor = 0
        while True:
            cursor, keys = self.scan(cursor, match=match, count=count)
            yield from keys
            if cursor == 0:
                return

    def eval(self, script, numkeys, key, expected):
        # Model the single-key compare-and-delete script; Lua itself is checked
        # separately against a Redis-compatible interpreter.
        assert numkeys == 1
        assert script == (
            "if redis.call('get', KEYS[1]) == ARGV[1] then "
            "return redis.call('del', KEYS[1]) end return 0"
        )
        if self.get(key) == expected:
            self.delete(key)
            return 1
        return 0

    def delete(self, *keys):
        if self.fail:
            raise RuntimeError("redis unavailable")
        for key in keys:
            self.store.pop(self._key(key), None)


class TestUtils(unittest.TestCase):
    @parameterized.expand(
        [
            ("naive datetime should be naive", True),
            ("timezone-aware datetime should not be naive", False),
        ]
    )
    def test_is_naive(self, _name: str, expected_naive: bool):
        if expected_naive:
            dt = datetime.now()  # naive datetime
        else:
            dt = datetime.now(tz=timezone.utc)  # timezone-aware datetime

        assert utils.is_naive(dt) is expected_naive

    def test_timezone_utils(self):
        now = datetime.now()
        utcnow = datetime.now(tz=timezone.utc)

        fixed = utils.guess_timezone(now)
        assert utils.is_naive(fixed) is False

        shouldnt_be_edited = utils.guess_timezone(utcnow)
        assert utcnow == shouldnt_be_edited

        old_naive = datetime(2000, 1, 1)
        fixed_old = utils.guess_timezone(old_naive)
        assert fixed_old == old_naive.replace(tzinfo=timezone.utc)

    @unittest.skipUnless(hasattr(time, "tzset"), "requires time.tzset")
    def test_guess_timezone_preserves_recent_naive_local_instant_as_utc(self):
        with local_timezone("EST5EDT"):
            local_now = datetime(2026, 1, 15, 7, 30, 45, 123456)
            utc_now = datetime(2026, 1, 15, 12, 30, 45, 123456, tzinfo=timezone.utc)

            with mock.patch("posthog.utils.datetime", wraps=datetime) as mock_datetime:
                mock_datetime.now.side_effect = lambda tz=None: (
                    local_now if tz is None else utc_now.astimezone(tz)
                )
                normalized = utils.guess_timezone(local_now)

            assert normalized == utc_now
            assert normalized.isoformat() == "2026-01-15T12:30:45.123456+00:00"

    @unittest.skipUnless(hasattr(time, "tzset"), "requires time.tzset")
    def test_normalize_timestamp_treats_future_naive_string_as_utc(self):
        with local_timezone("EST5EDT"):
            now = datetime(2026, 1, 15, 12, 30, tzinfo=timezone.utc)

            with mock.patch("posthog.utils.datetime", wraps=datetime) as mock_datetime:
                mock_datetime.now.return_value = now.replace(tzinfo=None)
                normalized = utils._normalize_timestamp("2030-01-01T12:00:00")

            assert normalized == "2030-01-01T12:00:00.000000+00:00"

    def test_normalize_timestamp_converts_datetime_to_utc(self):
        timestamp = datetime(
            2026, 1, 15, 7, 30, 45, 123456, tzinfo=timezone(timedelta(hours=-5))
        )

        assert (
            utils._normalize_timestamp(timestamp) == "2026-01-15T12:30:45.123456+00:00"
        )

    @parameterized.expand(
        [
            (
                "whole_second_keeps_zero_fraction",
                datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc),
                "2026-01-15T12:00:00.000000+00:00",
            ),
            (
                "microseconds_kept",
                datetime(2026, 1, 15, 12, 0, 0, 120000, tzinfo=timezone.utc),
                "2026-01-15T12:00:00.120000+00:00",
            ),
            (
                "offset_converted_to_utc",
                datetime(2026, 1, 15, 7, 30, 0, tzinfo=timezone(timedelta(hours=-5))),
                "2026-01-15T12:30:00.000000+00:00",
            ),
        ]
    )
    @unittest.skipUnless(hasattr(time, "tzset"), "requires time.tzset")
    def test_rfc3339_timestamp_always_writes_the_fraction_in_utc(
        self, _name: str, value: datetime, expected: str
    ):
        # A non-UTC local zone tells UTC conversion apart from local conversion.
        with local_timezone("EST5EDT"):
            assert utils._rfc3339_timestamp(value) == expected

    def test_normalize_timestamp_converts_compact_offset_to_utc(self):
        with mock.patch("posthog.utils.datetime", wraps=datetime) as mock_datetime:
            normalized = utils._normalize_timestamp("2026-06-27T12:00:00+0530")

        mock_datetime.fromisoformat.assert_called_once_with("2026-06-27T12:00:00+05:30")
        assert normalized == "2026-06-27T06:30:00.000000+00:00"

    @parameterized.expand(["2026-06-27", "20260627", "not-Z-an-iso-timestamp"])
    def test_normalize_timestamp_rejects_invalid_string(self, timestamp):
        with self.assertRaisesRegex(ValueError, "Expected an ISO 8601 datetime string"):
            utils._normalize_timestamp(timestamp)

    @parameterized.expand(
        [
            ("unix_seconds", 1782563400),
            ("unix_seconds_float", 1782563400.5),
            ("date", date(2026, 6, 27)),
            ("bool", True),
        ]
    )
    def test_normalize_timestamp_rejects_non_datetime_types(self, _name, timestamp):
        with self.assertRaisesRegex(
            ValueError, "Expected a datetime or an ISO 8601 datetime string"
        ):
            utils._normalize_timestamp(timestamp)

    def test_total_seconds(self):
        delta = timedelta(days=2, seconds=3, microseconds=4)
        assert utils.total_seconds(delta) == 172803.000004

    def test_is_naive_when_tzinfo_has_no_offset(self):
        class NoOffset(tzinfo):
            def utcoffset(self, dt):
                if dt is None:
                    return timedelta(hours=1)
                return None

        assert utils.is_naive(datetime(2024, 1, 1, tzinfo=NoOffset())) is True

    def test_clean(self):
        simple = {
            "decimal": Decimal("0.142857"),
            "unicode": "woo",
            "date": datetime.now(),
            "long": 200000000,
            "integer": 1,
            "float": 2.0,
            "bool": True,
            "str": "woo",
            "none": None,
        }

        complicated = {
            "exception": Exception("This should show up"),
            "timedelta": timedelta(microseconds=20),
            "list": [1, 2, 3],
        }

        combined = dict(simple.items())
        combined.update(complicated.items())

        pre_clean_keys = combined.keys()

        utils.clean(combined)
        assert combined.keys() == pre_clean_keys

        # test UUID separately, as the UUID object doesn't equal its string representation according to Python
        assert (
            utils.clean(UUID("12345678123456781234567812345678"))
            == "12345678-1234-5678-1234-567812345678"
        )

    @parameterized.expand(
        [
            ("registered_integral", _NumpyLikeInt(3), 3, int),
            ("registered_real", _NumpyLikeFloat(1.5), 1.5, float),
            ("fraction", Fraction(1, 4), 0.25, float),
            ("complex", 1 + 2j, None, type(None)),
        ]
    )
    def test_capture_keeps_event_with_non_builtin_number(
        self, _name, value, expected, expected_type
    ):
        sent = record_sync_capture_sends(self)
        client = Client(FAKE_TEST_API_KEY, sync_mode=True)

        event_uuid = client.capture(
            "event", distinct_id="user", properties={"nested": [value]}
        )

        self.assertIsNotNone(event_uuid)
        [sent_value] = sent[0]["properties"]["nested"]
        self.assertEqual(sent_value, expected)
        self.assertIs(type(sent_value), expected_type)

    def test_clean_complex_numbers(self):
        assert utils.clean({"score": 1 + 2j, "ok": 1.5}) == {"score": None, "ok": 1.5}
        assert utils.clean([complex(1, 0)]) == [None]
        assert utils.clean(1 + 2j) is None

    def test_clean_with_dates(self):
        dict_with_dates = {
            "birthdate": date(1980, 1, 1),
            "registration": datetime.now(tz=timezone.utc),
        }
        assert dict_with_dates == utils.clean(dict_with_dates)

    def test_bytes(self):
        item = bytes(10)
        utils.clean(item)
        assert utils.clean(item) == "\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"

    def test_clean_fn(self):
        cleaned = utils.clean({"fn": lambda x: x, "number": 4})
        assert cleaned == {"fn": None, "number": 4}

    @parameterized.expand(
        [
            ("http://posthog.io/", "http://posthog.io"),
            ("http://posthog.io", "http://posthog.io"),
            ("https://example.com/path/", "https://example.com/path"),
            ("https://example.com/path", "https://example.com/path"),
        ]
    )
    def test_remove_slash(self, input_url, expected_url):
        assert expected_url == utils.remove_trailing_slash(input_url)

    @parameterized.expand(
        [
            ("random_ones", b"\xff" * 10, "01234567-89ab-7fff-bfff-ffffffffffff"),
            ("random_zeros", b"\x00" * 10, "01234567-89ab-7000-8000-000000000000"),
            (
                "random_mixed",
                bytes(range(0x10, 0x1A)),
                "01234567-89ab-7011-9213-141516171819",
            ),
        ]
    )
    def test_uuid7_layout(self, _name, random_bytes, expected):
        # Bit 48 of the millisecond clock is set to check that it is masked off.
        time_ns = ((1 << 48) + 0x0123456789AB) * 1_000_000 + 999_999
        with (
            mock.patch.object(utils.time, "time_ns", return_value=time_ns),
            mock.patch.object(
                utils.os,
                "urandom",
                side_effect=lambda n: (random_bytes + b"\xaa" * n)[:n],
            ),
        ):
            value = utils._uuid7()
        self.assertEqual(str(value), expected)
        self.assertEqual(value.version, 7)

    def test_clean_pydantic(self):
        class ModelV2(BaseModel):
            foo: str
            bar: int
            baz: Optional[str] = None

        class ModelV1(BaseModelV1):
            foo: int
            bar: str

        class NestedModel(BaseModel):
            foo: ModelV2

        class ModelDumpOnly:
            def model_dump(self):
                return {"foo": "model_dump"}

        assert utils.clean(ModelDumpOnly()) == {"foo": "model_dump"}
        assert utils.clean(ModelV2(foo="1", bar=2)) == {
            "foo": "1",
            "bar": 2,
            "baz": None,
        }
        # Pydantic V1 is not compatible with Python 3.14+
        if sys.version_info < (3, 14):
            assert utils.clean(ModelV1(foo=1, bar="2")) == {"foo": 1, "bar": "2"}
        assert utils.clean(NestedModel(foo=ModelV2(foo="1", bar=2, baz="3"))) == {
            "foo": {"foo": "1", "bar": 2, "baz": "3"}
        }

    def test_capture_preserves_pydantic_root_values(self):
        sent = record_sync_capture_sends(self)
        client = Client(FAKE_TEST_API_KEY, sync_mode=True)
        item_id = UUID("12345678123456781234567812345678")
        created_at = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        client.capture(
            "event",
            distinct_id="user",
            properties={
                "ids": RootModel[list[UUID]]([item_id]),
                "count": RootModel[int](0),
                "primary_id": RootModel[UUID](item_id),
                "created_at": RootModel[datetime](created_at),
            },
        )

        self.assertEqual(sent[0]["properties"]["ids"], [str(item_id)])
        self.assertEqual(sent[0]["properties"]["count"], 0)
        self.assertEqual(sent[0]["properties"]["primary_id"], str(item_id))
        self.assertEqual(sent[0]["properties"]["created_at"], created_at)

    def test_clean_pydantic_model_dumps_only_once(self) -> None:
        calls = 0

        class SelfWrapping:
            def model_dump(self):
                nonlocal calls
                calls += 1
                return SelfWrapping()

        self.assertIsNone(utils.clean(SelfWrapping()))
        self.assertEqual(calls, 1)
        self.assertIsNone(utils.clean(mock.MagicMock()))

    def test_clean_pydantic_like_class(self) -> None:
        class Dummy:
            def model_dump(self, required_param: str) -> dict:
                return {}

        # previously python 2 code would cause an error while cleaning,
        # and this entire object would be None, and we would log an error
        # let's allow ourselves to clean `Dummy` as None,
        # without blatting the `test` key
        with mock.patch.object(utils.log, "debug") as debug:
            assert utils.clean({"test": Dummy()}) == {"test": None}
        debug.assert_called_once()
        assert debug.call_args.args[0].startswith(
            "Could not serialize Pydantic-like model:"
        )

    def test_clean_containers_and_invalid_dict_values(self):
        assert utils.clean(
            (Decimal("1.5"), UUID("12345678123456781234567812345678"))
        ) == [
            1.5,
            "12345678-1234-5678-1234-567812345678",
        ]

        assert utils.clean(
            {
                "frozenset": frozenset([Decimal("1.5")]),
                "deque": deque([UUID("12345678123456781234567812345678")]),
            }
        ) == {
            "frozenset": [1.5],
            "deque": ["12345678-1234-5678-1234-567812345678"],
        }

        bad_value = object()

        def clean_or_raise(value):
            if value is bad_value:
                raise TypeError("unsupported")
            return value

        with (
            mock.patch("posthog.utils.clean", side_effect=clean_or_raise),
            mock.patch.object(utils.log, "warning") as warning,
        ):
            assert utils._clean_dict({"ok": 1, "bad": bad_value}) == {"ok": 1}

        warning.assert_called_once_with(
            'Dictionary value for key "%s" of type %s is not JSON serializable, dropping it.',
            "bad",
            type(bad_value),
        )

    def test_clean_enums(self):
        class Plan(Enum):
            PRO = "pro"
            PRICE = Decimal("1.5")
            UNSUPPORTED = object()

        class Level(IntEnum):
            TWO = 2

        class Tier(str, Enum):
            GOLD = "gold"

        class Order(BaseModel):
            plan: Plan

        @dataclass
        class Cart:
            plan: Plan

        assert utils.clean(
            {
                "plain": Plan.PRO,
                "value_is_cleaned": Plan.PRICE,
                "unsupported_value": Plan.UNSUPPORTED,
                "list": [Plan.PRO],
                "model": Order(plan=Plan.PRO),
                "dataclass": Cart(plan=Plan.PRO),
                "int": Level.TWO,
                "str": Tier.GOLD,
            }
        ) == {
            "plain": "pro",
            "value_is_cleaned": 1.5,
            "unsupported_value": None,
            "list": ["pro"],
            "model": {"plan": "pro"},
            "dataclass": {"plan": "pro"},
            "int": 2,
            "str": "gold",
        }

    @parameterized.expand(
        [
            ("missing", None, "missing"),
            ("non_string", 123, "non-string"),
            ("bytes", b"event", "non-string"),
            ("empty", "", "empty"),
            ("valid", "signed_up", None),
            ("whitespace_is_a_name", " ", None),
        ]
    )
    def test_invalid_event_name_reason(self, _, event, expected):
        assert utils._invalid_event_name_reason(event) == expected

    def test_drop_invalid_event_name_logs_each_reason_once(self):
        logger = mock.Mock()
        with mock.patch.object(utils, "_warned_reasons", set()):
            dropped = [
                utils._drop_invalid_event_name(logger, msg)
                for msg in ({"event": None}, {}, {"event": ""}, {"event": "ok"})
            ]

        assert dropped == [True, True, True, False]
        message = (
            "Dropping an event with a %s name: event names must be non-empty strings. "
            "Later events dropped for the same reason are not logged."
        )
        assert logger.warning.call_args_list == [
            mock.call(message, "missing"),
            mock.call(message, "empty"),
        ]

    def test_before_send_logs_name_the_event_and_never_the_exception_message(self):
        logger = mock.Mock()
        error = ValueError("secret@example.com")

        utils._log_before_send_error(logger, "signup", error)
        utils._log_before_send_bad_return(logger, "signup", ["not", "a", "dict"])

        assert logger.method_calls == [
            mock.call.error(
                "Error in before_send callback for event %s (%s), dropping the event",
                "signup",
                "ValueError",
            ),
            mock.call.debug("before_send callback traceback", exc_info=error),
            mock.call.error(
                "before_send must return a dict or None, not %s, dropping event %s",
                "list",
                "signup",
            ),
        ]

    def test_drop_invalid_distinct_id_logs_each_reason_once(self):
        logger = mock.Mock()
        with mock.patch.object(utils, "_warned_reasons", set()):
            dropped = [
                utils._drop_invalid_distinct_id(logger, msg)
                for msg in (
                    {"distinct_id": None},
                    {},
                    {"distinct_id": 123},
                    {"distinct_id": ["a"]},
                    {"distinct_id": "user"},
                    {"distinct_id": ""},
                )
            ]

        assert dropped == [True, True, True, True, False, False]
        message = (
            "Dropping an event with a %s distinct_id: distinct IDs must be strings. "
            "Later events dropped for the same reason are not logged."
        )
        assert logger.warning.call_args_list == [
            mock.call(message, "missing"),
            mock.call(message, "non-string"),
        ]

    def test_drop_ill_formed_ids_drops_lone_surrogates_in_the_name_and_ids_only(self):
        lone_high, lone_low = chr(0xD800), chr(0xDC00)
        # Built at runtime: a pair written as a source literal compiles to one character.
        pair = chr(0xD83E) + chr(0xDD94)
        logger = mock.Mock()
        with mock.patch.object(utils, "_warned_reasons", set()):
            dropped = [
                utils._drop_ill_formed_ids(logger, msg)
                for msg in (
                    {"event": "a" + lone_high, "distinct_id": "user"},
                    {"event": "e", "distinct_id": lone_low + "x"},
                    {"event": "e", "properties": {"$session_id": lone_low + lone_high}},
                    {"event": "e", "properties": {"$window_id": lone_high + pair}},
                    {
                        "event": pair,
                        "distinct_id": pair,
                        "properties": {"$session_id": pair},
                    },
                    {
                        "event": "e",
                        "distinct_id": "user",
                        "properties": {"note": lone_high},
                    },
                    {"event": "e", "distinct_id": "user", "properties": [lone_high]},
                    {"event": "\ufffd", "distinct_id": "\\ud800"},
                )
            ]

        assert dropped == [True, True, True, True, False, False, False, False]
        logger.warning.assert_called_once_with(
            "Dropping an event whose name, distinct_id, $session_id or $window_id is not valid Unicode "
            "(it holds a lone surrogate). Later events dropped for the same reason are not logged."
        )

    def test_warn_once_logs_each_reason_once(self):
        logger = mock.Mock()
        with mock.patch.object(utils, "_warned_reasons", set()):
            utils._warn_once(logger, "a", "first %s", 1)
            utils._warn_once(logger, "a", "again %s", 2)
            utils._warn_once(logger, "b", "second")

        assert logger.warning.call_args_list == [
            mock.call("first %s", 1),
            mock.call("second"),
        ]

    @parameterized.expand(
        [
            ("personal", "phx_abc", True),
            ("project", "phc_abc", False),
            ("prefix_elsewhere", "abc_phx_", False),
            ("empty", "", False),
        ]
    )
    def test_is_personal_api_key(self, _, api_key, expected):
        assert utils._is_personal_api_key(api_key) is expected

    def test_clean_drops_only_keys_json_cannot_write(self):
        cleaned = utils.clean(
            {
                ("t",): "tuple",
                "s": 1,
                2: "int",
                1.5: "float",
                True: "bool",
                None: "none",
            }
        )
        assert cleaned == {"s": 1, 2: "int", 1.5: "float", True: "bool", None: "none"}
        json.dumps(cleaned)

    def test_coerce_unicode(self):
        assert utils._coerce_unicode("already unicode") == "already unicode"
        assert utils._coerce_unicode(b"bytes") == "bytes"
        assert utils._coerce_unicode(123) is None

        with mock.patch.object(utils.log, "warning") as warning:
            assert utils._coerce_unicode(b"\xff") is None
        warning.assert_called_once()
        assert warning.call_args.args[0] == "Error decoding: %s"
        assert "invalid start byte" in warning.call_args.args[1]

        class UndecodableBytes(bytes):
            def decode(self, *args, **kwargs):
                raise Exception("left", "right")

        with mock.patch.object(utils.log, "warning") as warning:
            assert utils._coerce_unicode(UndecodableBytes(b"broken")) is None
        assert warning.call_args.args[1] == "left:right"

    def test_regex_datetime_and_case_helpers(self):
        assert utils.is_valid_regex("^posthog.*") is True
        assert utils.is_valid_regex("[") is False

        naive = datetime(2024, 1, 1)
        aware = datetime(2024, 1, 1, tzinfo=timezone.utc)
        assert utils.convert_to_datetime_aware(naive) == aware
        assert utils.convert_to_datetime_aware(aware) is aware

        assert utils.str_icontains("Hello World", "WORLD") is True
        assert utils.str_icontains("Hello World", "python") is False
        assert utils.str_iequals("Hello World", "hello world") is True
        assert utils.str_iequals("Hello World", "hello") is False
        assert utils.str_istartswith("Hello World", "HELLO") is True
        assert utils.str_istartswith("Hello World", "World") is False
        assert utils.str_iendswith("Hello World", "WORLD") is True
        assert utils.str_iendswith("Hello World", "Hello") is False

    @parameterized.expand(
        [
            (
                "win32 with version",
                "win32",
                {"$os": "Windows", "$os_version": "11"},
                ("11", "", "", ""),
            ),
            (
                "win32 without version",
                "win32",
                {"$os": "Windows", "$os_version": ""},
                ("", "", "", ""),
            ),
            (
                "darwin",
                "darwin",
                {"$os": "Mac OS X", "$os_version": "14.4"},
                None,
                ("14.4", ("", "", ""), ""),
            ),
            (
                "linux",
                "linux",
                {
                    "$os": "Linux",
                    "$os_version": "24.04",
                    "$os_distro": "Ubuntu",
                },
                None,
                None,
                {"version": "24.04"},
                "Ubuntu",
            ),
            (
                "freebsd",
                "freebsd13",
                {"$os": "FreeBSD", "$os_version": "13.2"},
                None,
                None,
                None,
                None,
                "13.2",
            ),
            (
                "generic fallback",
                "sunos",
                {"$os": "sunos", "$os_version": "5.11"},
                None,
                None,
                None,
                None,
                "5.11",
            ),
        ]
    )
    def test_get_os_info_branches(
        self,
        _name,
        sys_platform,
        expected,
        win32_ver=None,
        mac_ver=None,
        distro_info=None,
        distro_name=None,
        release=None,
    ):
        patches = [mock.patch.object(utils.sys, "platform", sys_platform)]
        if win32_ver is not None:
            patches.append(
                mock.patch.object(utils.platform, "win32_ver", return_value=win32_ver)
            )
        if mac_ver is not None:
            patches.append(
                mock.patch.object(utils.platform, "mac_ver", return_value=mac_ver)
            )
        if distro_info is not None:
            patches.append(
                mock.patch.object(utils.distro, "info", return_value=distro_info)
            )
        if distro_name is not None:
            patches.append(
                mock.patch.object(utils.distro, "name", return_value=distro_name)
            )
        if release is not None:
            patches.append(
                mock.patch.object(utils.platform, "release", return_value=release)
            )

        with ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            assert utils.get_os_info() == expected

    @parameterized.expand(
        [
            ("version", ("11", "", "", ""), ("Windows", "11", "")),
            ("empty_version", ("", "", "", ""), ("Windows", "", "")),
            ("missing_win32_ver", None, ("Windows", "", "")),
        ]
    )
    def test_get_windows_os_info(self, _name, win32_ver, expected):
        if win32_ver is None:
            with mock.patch.object(utils.platform, "win32_ver", create=True):
                delattr(utils.platform, "win32_ver")
                assert utils._get_windows_os_info() == expected
            return

        with mock.patch.object(utils.platform, "win32_ver", return_value=win32_ver):
            assert utils._get_windows_os_info() == expected

    @parameterized.expand(
        [
            ("version", ("14.4", ("", "", ""), ""), ("Mac OS X", "14.4", "")),
            ("empty_version", ("", ("", "", ""), ""), ("Mac OS X", "", "")),
            ("missing_mac_ver", None, ("Mac OS X", "", "")),
        ]
    )
    def test_get_macos_info(self, _name, mac_ver, expected):
        if mac_ver is None:
            with mock.patch.object(utils.platform, "mac_ver", create=True):
                delattr(utils.platform, "mac_ver")
                assert utils._get_macos_info() == expected
            return

        with mock.patch.object(utils.platform, "mac_ver", return_value=mac_ver):
            assert utils._get_macos_info() == expected

    @parameterized.expand(
        [
            (
                "version_and_distro",
                {"version": "24.04"},
                "Ubuntu",
                ("Linux", "24.04", "Ubuntu"),
            ),
            ("empty_version_and_distro", {"version": ""}, "", ("Linux", "", "")),
        ]
    )
    def test_get_linux_os_info(self, _name, distro_info, distro_name, expected):
        with (
            mock.patch.object(utils.distro, "info", return_value=distro_info),
            mock.patch.object(utils.distro, "name", return_value=distro_name),
        ):
            assert utils._get_linux_os_info() == expected

    @parameterized.expand(
        [
            ("release", "13.2", "13.2"),
            ("missing_release", None, ""),
        ]
    )
    def test_platform_release(self, _name, release, expected):
        if release is None:
            with mock.patch.object(utils.platform, "release", create=True):
                delattr(utils.platform, "release")
                assert utils._platform_release() == expected
            return

        with mock.patch.object(utils.platform, "release", return_value=release):
            assert utils._platform_release() == expected

    def test_system_context(self):
        with (
            mock.patch.object(
                utils.platform, "python_implementation", return_value="CPython"
            ),
            mock.patch.object(
                utils, "get_os_info", return_value={"$os": "TestOS", "$os_version": "1"}
            ),
        ):
            context = utils.system_context()

        assert context == {
            "$python_runtime": "CPython",
            "$python_version": f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}",
            "$os": "TestOS",
            "$os_version": "1",
        }

    def test_clean_dataclass(self):
        @dataclass
        class InnerDataClass:
            inner_foo: str
            inner_bar: int
            inner_uuid: UUID
            inner_date: datetime
            inner_optional: Optional[str] = None

        @dataclass
        class TestDataClass:
            foo: str
            bar: int
            nested: InnerDataClass

        assert utils.clean(
            TestDataClass(
                foo="1",
                bar=2,
                nested=InnerDataClass(
                    inner_foo="3",
                    inner_bar=4,
                    inner_uuid=UUID("12345678123456781234567812345678"),
                    inner_date=datetime(2025, 1, 1),
                ),
            )
        ) == {
            "foo": "1",
            "bar": 2,
            "nested": {
                "inner_foo": "3",
                "inner_bar": 4,
                "inner_uuid": "12345678-1234-5678-1234-567812345678",
                "inner_date": datetime(2025, 1, 1),
                "inner_optional": None,
            },
        }


class TestFlagCache(unittest.TestCase):
    def setUp(self):
        self.cache = utils.FlagCache(max_size=3, default_ttl=1)
        self.flag_result = FeatureFlagResult.from_value_and_payload(
            "test-flag", True, None
        )

    def test_default_cache_settings(self):
        cache = utils.FlagCache()
        assert cache.max_size == 10000
        assert cache.default_ttl == 300

    def test_cache_entry_validity(self):
        entry = utils.FlagCacheEntry(
            self.flag_result, flag_definition_version=1, timestamp=100
        )

        # Standalone entries have no definition snapshot provenance.
        assert entry._snapshot_fingerprint is None
        assert entry._is_remote is False
        assert entry.is_valid(current_time=109, ttl=10, current_flag_version=1) is True
        assert entry.is_valid(current_time=110, ttl=10, current_flag_version=1) is False
        assert entry.is_valid(current_time=111, ttl=10, current_flag_version=1) is False
        assert entry.is_valid(current_time=109, ttl=10, current_flag_version=2) is False
        assert entry.is_stale_but_usable(current_time=109, max_stale_age=10) is True
        assert entry.is_stale_but_usable(current_time=110, max_stale_age=10) is False
        assert entry.is_stale_but_usable(current_time=3700) is False
        assert entry.is_stale_but_usable(current_time=3700.5) is False

    def test_cache_basic_operations(self):
        distinct_id = "user123"
        flag_key = "test-flag"
        flag_version = 1

        # Test cache miss
        result = self.cache.get_cached_flag(distinct_id, flag_key, flag_version)
        assert result is None

        # Test cache set and hit
        self.cache.set_cached_flag(
            distinct_id, flag_key, self.flag_result, flag_version
        )
        result = self.cache.get_cached_flag(distinct_id, flag_key, flag_version)
        assert result is not None
        assert result.get_value()

    def test_remote_result_uses_memory_generation_fence(self):
        self.cache._advance_generation(7)
        self.cache._set_cached_remote_flag("user", "beta", self.flag_result, 7)
        assert self.cache.get_cached_flag("user", "beta", 7) is self.flag_result
        self.cache._advance_generation(8)
        self.cache._set_cached_remote_flag("user", "beta", False, 7)
        assert self.cache.get_stale_cached_flag("user", "beta") is None

    def test_generation_fences_reads_and_writes_and_prunes_reused_users(self):
        self.cache.set_cached_flag("user", "old", False, 1)
        self.cache.set_cached_flag("user", "current", "variant", 2)
        self.cache._advance_generation(2)

        assert self.cache.get_cached_flag("user", "old", 1) is None
        assert self.cache.get_stale_cached_flag("user", "old") is None
        assert self.cache.get_cached_flag("user", "current", 2) == "variant"
        assert self.cache.get_stale_cached_flag("user", "current") == "variant"
        access_times = self.cache.access_times.copy()
        self.cache.set_cached_flag("missing-user", "late", True, 1)
        self.cache.set_cached_flag("user", "current", False, 1)
        assert "missing-user" not in self.cache.cache
        assert self.cache.access_times == access_times
        assert self.cache.get_cached_flag("user", "current", 2) == "variant"

        self.cache.set_cached_flag("user", "future", True, 3)
        assert set(self.cache.cache["user"]) == {"current", "future"}
        assert self.cache.get_cached_flag("user", "future", 3) is True

    def test_cache_ttl_expiration(self):
        distinct_id = "user123"
        flag_key = "test-flag"
        flag_version = 1

        # Set flag in cache
        self.cache.set_cached_flag(
            distinct_id, flag_key, self.flag_result, flag_version
        )

        # Should be available immediately
        result = self.cache.get_cached_flag(distinct_id, flag_key, flag_version)
        assert result is not None

        # Wait for TTL to expire (1 second + buffer)
        time.sleep(1.1)

        # Should be expired
        result = self.cache.get_cached_flag(distinct_id, flag_key, flag_version)
        assert result is None

    def test_cache_version_invalidation(self):
        distinct_id = "user123"
        flag_key = "test-flag"
        old_version = 1
        new_version = 2

        # Set flag with old version
        self.cache.set_cached_flag(distinct_id, flag_key, self.flag_result, old_version)

        # Should hit with old version
        result = self.cache.get_cached_flag(distinct_id, flag_key, old_version)
        assert result is not None
        assert self.cache.cache[distinct_id][flag_key].timestamp <= time.time()

        # Should miss with new version
        result = self.cache.get_cached_flag(distinct_id, flag_key, new_version)
        assert result is None

        # Invalidate old version
        self.cache.invalidate_version(old_version)

        # Should miss even with old version after invalidation
        result = self.cache.get_cached_flag(distinct_id, flag_key, old_version)
        assert result is None
        assert distinct_id not in self.cache.access_times

    def test_cache_version_invalidation_keeps_users_with_other_flags(self):
        self.cache.set_cached_flag("user123", "old-flag", self.flag_result, 1)
        self.cache.set_cached_flag("user123", "new-flag", self.flag_result, 2)

        self.cache.invalidate_version(1)

        assert "old-flag" not in self.cache.cache["user123"]
        assert "new-flag" in self.cache.cache["user123"]
        assert "user123" in self.cache.access_times

        old_empty_user = "old-empty-user"
        self.cache.set_cached_flag(old_empty_user, "old-flag", self.flag_result, 1)
        self.cache.invalidate_version(1)
        assert old_empty_user not in self.cache.cache
        assert old_empty_user not in self.cache.access_times

    def test_cache_misses_when_user_exists_without_flag(self):
        self.cache.cache["user123"] = {}

        assert self.cache.get_cached_flag("user123", "missing-flag", 1) is None

    def test_remove_missing_user_does_not_raise(self):
        self.cache.cache["existing-user"] = {}
        self.cache.access_times["existing-user"] = 123

        self.cache._remove_user("missing-user")

        assert self.cache.cache == {"existing-user": {}}
        assert self.cache.access_times == {"existing-user": 123}

    def test_stale_cache_misses(self):
        assert self.cache.get_stale_cached_flag("missing-user", "test-flag") is None

        self.cache.cache["user123"] = {}
        assert self.cache.get_stale_cached_flag("user123", "missing-flag") is None

    def test_stale_cache_returns_none_when_entry_is_too_old(self):
        self.cache.cache["user123"] = {
            "test-flag": utils.FlagCacheEntry(self.flag_result, 1, timestamp=100)
        }

        assert self.cache.get_stale_cached_flag("user123", "test-flag", 10) is None

    def test_stale_cache_passes_current_time_and_max_age(self):
        class StrictEntry:
            flag_result = "stale-result"
            flag_definition_version = 1
            _listing_digest = None

            def is_stale_but_usable(self, current_time, max_stale_age=3600):
                assert current_time == 1234
                assert max_stale_age == 99
                return True

        self.cache.cache["user123"] = {"test-flag": StrictEntry()}
        with mock.patch.object(utils.time, "time", return_value=1234):
            assert (
                self.cache.get_stale_cached_flag("user123", "test-flag", 99)
                == "stale-result"
            )

    def test_stale_cache_functionality(self):
        distinct_id = "user123"
        flag_key = "test-flag"
        flag_version = 1

        # Set flag in cache
        self.cache.set_cached_flag(
            distinct_id, flag_key, self.flag_result, flag_version
        )

        # Wait for TTL to expire
        time.sleep(1.1)

        # Should not get fresh cache
        result = self.cache.get_cached_flag(distinct_id, flag_key, flag_version)
        assert result is None

        # Should get stale cache (within 1 hour default)
        stale_result = self.cache.get_stale_cached_flag(distinct_id, flag_key)
        assert stale_result is not None
        assert stale_result.get_value()

    def test_lru_eviction(self):
        # Cache has max_size=3, so adding 4 users should evict the LRU one
        flag_version = 1

        # Add 3 users
        for i in range(3):
            user_id = f"user{i}"
            self.cache.set_cached_flag(
                user_id, "test-flag", self.flag_result, flag_version
            )

        # Access user0 to make it recently used
        self.cache.get_cached_flag("user0", "test-flag", flag_version)

        # Add 4th user, should evict user1 (least recently used)
        self.cache.set_cached_flag("user3", "test-flag", self.flag_result, flag_version)

        # user0 should still be there (was recently accessed)
        result = self.cache.get_cached_flag("user0", "test-flag", flag_version)
        assert result is not None

        # user2 should still be there (was recently added)
        result = self.cache.get_cached_flag("user2", "test-flag", flag_version)
        assert result is not None

        # user3 should be there (just added)
        result = self.cache.get_cached_flag("user3", "test-flag", flag_version)
        assert result is not None

    def test_lru_eviction_removes_twenty_percent(self):
        cache = utils.FlagCache(max_size=10, default_ttl=60)
        for i in range(10):
            cache.set_cached_flag(f"user{i}", "test-flag", self.flag_result, 1)
            cache.access_times[f"user{i}"] = i

        cache.set_cached_flag("user10", "test-flag", self.flag_result, 1)

        assert "user0" not in cache.cache
        assert "user1" not in cache.cache
        assert "user0" not in cache.access_times
        assert "user1" not in cache.access_times
        assert len(cache.cache) == 9

    def test_empty_lru_eviction_and_clear(self):
        self.cache._evict_lru()
        assert self.cache.cache == {}
        assert self.cache.access_times == {}

        self.cache.set_cached_flag("user123", "test-flag", self.flag_result, 1)
        self.cache.clear()
        assert self.cache.cache == {}
        assert self.cache.access_times == {}


class TestRedisFlagCache(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.cache = utils.RedisFlagCache(
            self.redis, default_ttl=10, stale_ttl=60, key_prefix="test:flags:"
        )

    def test_default_cache_settings(self):
        default_cache = utils.RedisFlagCache(self.redis)
        assert default_cache.default_ttl == 300
        assert default_cache.stale_ttl == 3600
        assert default_cache.key_prefix == "posthog:flags:"
        assert default_cache.version_key == "posthog:flags:version"

    def test_listed_cache_key_stays_inside_the_key_prefix(self):
        for key_prefix in ("test:flags:", "_flags:", "x", ""):
            cache = utils.RedisFlagCache(self.redis, key_prefix=key_prefix)
            listed_key = cache._get_cache_key("user", "beta", "digest")
            assert listed_key.startswith(key_prefix)
            assert listed_key != cache._get_cache_key("user", "beta")
            assert cache._key_patterns() == [f"{key_prefix}*"]

    def test_listed_entry_round_trips_with_an_empty_key_prefix(self):
        cache = utils.RedisFlagCache(self.redis, key_prefix="")
        cache._set_cached_flag("user", "beta", True, 1, listing_digest="digest")
        assert (
            cache._get_stale_cached_flag("user", "beta", listing_digest="digest")
            is True
        )

    def test_clearing_one_prefix_keeps_listed_entries_of_another(self):
        flags = utils.RedisFlagCache(self.redis, key_prefix="flags:")
        underscored = utils.RedisFlagCache(self.redis, key_prefix="_flags:")
        flags._set_cached_flag("user", "beta", True, 1, listing_digest="digest")
        underscored.clear()
        underscored.invalidate_version(1)
        assert (
            flags._get_stale_cached_flag("user", "beta", listing_digest="digest")
            is True
        )

    def test_listed_entry_reads_as_a_miss_where_only_unlisted_results_are_read(self):
        # Released SDKs read entry["flag_result"] and treat a KeyError as a miss,
        # and a listed key can equal an unlisted one for a crafted distinct_id.
        self.cache._set_cached_flag("user", "beta", True, 1, listing_digest="digest")
        [listed_key] = [k for k in self.redis.store if k != self.cache.version_key]
        entry = json.loads(self.redis.store[listed_key])
        assert "flag_result" not in entry
        assert entry["flag_version"] == 1
        colliding_id = listed_key[len(self.cache.key_prefix) :].rsplit(":", 1)[0]
        assert self.cache._get_cache_key(colliding_id, "beta") == listed_key
        assert self.cache.get_cached_flag(colliding_id, "beta", 1) is None
        assert self.cache.get_stale_cached_flag(colliding_id, "beta") is None

    def test_listed_entries_stay_within_their_own_key_prefix(self):
        caches = [
            utils.RedisFlagCache(self.redis, key_prefix=key_prefix)
            for key_prefix in ("project-1", "project-2", utils.CACHE_KEY_PREFIX)
        ]
        for writer in caches:
            writer._set_cached_flag("user", "beta", True, 1, listing_digest="digest")
            for reader in caches:
                expected = True if reader is writer else None
                assert (
                    reader._get_stale_cached_flag(
                        "user", "beta", listing_digest="digest"
                    )
                    is expected
                )
            writer.clear()

    def test_cache_key_and_serialization(self):
        assert self.cache._get_cache_key("user123", "beta") == "test:flags:user123:beta"

        generated_timestamp = json.loads(self.cache._serialize_entry(True, 3))[
            "timestamp"
        ]
        assert isinstance(generated_timestamp, float)

        serialized = self.cache._serialize_entry(
            {"enabled": True, "count": Decimal("1.5")}, 3, timestamp=123
        )
        assert json.loads(serialized) == {
            "flag_result": {"enabled": True, "count": 1.5},
            "flag_version": 3,
            "timestamp": 123,
        }

        entry = self.cache._deserialize_entry(serialized)
        assert entry.flag_result == {"enabled": True, "count": 1.5}
        assert entry.flag_definition_version == 3
        assert entry.timestamp == 123
        assert self.cache._deserialize_entry("not json") is None
        assert self.cache._deserialize_entry(json.dumps({"flag_result": True})) is None

    def test_feature_flag_result_round_trip(self):
        flag_result = FeatureFlagResult(
            key="checkout-redesign",
            enabled=True,
            variant="test",
            payload={"discount": Decimal("12.5")},
            reason="matched rollout condition",
        )

        serialized = self.cache._serialize_entry(flag_result, 3, timestamp=123)

        assert json.loads(serialized) == {
            "flag_result": {
                "key": "checkout-redesign",
                "enabled": True,
                "variant": "test",
                "payload": {"discount": 12.5},
                "reason": "matched rollout condition",
            },
            "flag_version": 3,
            "timestamp": 123,
            "flag_result_type": "FeatureFlagResult",
            "flag_result_schema_version": 1,
        }
        entry = self.cache._deserialize_entry(serialized)
        assert entry is not None
        assert entry.flag_result == FeatureFlagResult(
            key="checkout-redesign",
            enabled=True,
            variant="test",
            payload={"discount": 12.5},
            reason="matched rollout condition",
        )

    @parameterized.expand(
        [
            ("boolean", True),
            ("variant", "test"),
            ("dictionary", {"enabled": True, "payload": {"plan": "pro"}}),
        ]
    )
    def test_untyped_flag_result_round_trip(self, _name, flag_result):
        serialized = self.cache._serialize_entry(flag_result, 3, timestamp=123)

        assert "flag_result_type" not in json.loads(serialized)
        entry = self.cache._deserialize_entry(serialized)
        assert entry is not None
        assert entry.flag_result == flag_result

    def test_legacy_unmarked_feature_flag_result_remains_a_dict(self):
        legacy_result = {
            "key": "checkout-redesign",
            "enabled": True,
            "variant": None,
            "payload": {"plan": "pro"},
            "reason": "legacy entry",
        }
        serialized = json.dumps(
            {"flag_result": legacy_result, "flag_version": 3, "timestamp": 123}
        )

        entry = self.cache._deserialize_entry(serialized)

        assert entry is not None
        assert entry.flag_result == legacy_result
        assert isinstance(entry.flag_result, dict)

    def test_unknown_feature_flag_result_schema_is_a_cache_miss(self):
        serialized = json.dumps(
            {
                "flag_result": {},
                "flag_version": 3,
                "timestamp": 123,
                "flag_result_type": "FeatureFlagResult",
                "flag_result_schema_version": 2,
            }
        )

        assert self.cache._deserialize_entry(serialized) is None

    def test_get_set_and_stale_cached_flags(self):
        self.cache.set_cached_flag("user123", "beta", True, 7)

        assert self.cache.get_cached_flag("user123", "beta", 7) is True
        assert self.cache.get_cached_flag("user123", "beta", 8) is None
        assert self.redis.store["test:flags:version"] == 7
        assert self.redis.setex_calls[0][1] == 60
        assert "snapshot_fingerprint" not in json.loads(self.redis.setex_calls[0][2])

        stale_key = self.cache._get_cache_key("user123", "old-beta")
        self.redis.store[stale_key] = self.cache._serialize_entry(
            True, 7, timestamp=time.time() - 20
        )
        assert self.cache.get_cached_flag("user123", "old-beta", 7) is None
        assert (
            self.cache.get_stale_cached_flag("user123", "old-beta", max_stale_age=30)
            is True
        )
        assert (
            self.cache.get_stale_cached_flag("user123", "old-beta", max_stale_age=5)
            is None
        )

        default_stale_key = self.cache._get_cache_key("user123", "default-stale")
        self.redis.store[default_stale_key] = self.cache._serialize_entry(
            True, 7, timestamp=time.time() - 30
        )
        assert self.cache.get_stale_cached_flag("user123", "default-stale") is True

        boundary_key = self.cache._get_cache_key("user123", "boundary-stale")
        self.redis.store[boundary_key] = self.cache._serialize_entry(
            True, 7, timestamp=time.time() - 3600.5
        )
        assert self.cache.get_stale_cached_flag("user123", "boundary-stale") is None

    def test_local_and_remote_writes_preserve_standalone_metadata(self):
        for write in (self.cache.set_cached_flag, self.cache._set_cached_remote_flag):
            write("user", "beta", False, 7)
            data = json.loads(
                self.redis.store[self.cache._get_cache_key("user", "beta")]
            )
            assert data["flag_result"] is False
            assert data["flag_version"] == 7
            assert "snapshot_fingerprint" not in data
            assert self.redis.store[self.cache.version_key] == 7
            if write == self.cache.set_cached_flag:
                assert "evaluation_source" not in data
            else:
                assert data["evaluation_source"] == "remote"

    @parameterized.expand([(6, "snapshot-a"), (8, "snapshot-a"), (7, "")])
    def test_remote_writes_reject_wrong_generation_or_reset(self, version, fingerprint):
        self.cache._advance_generation(7, fingerprint)
        self.cache._set_cached_remote_flag("user", "beta", True, version)
        assert self.redis.store == {}
        assert self.redis.setex_calls == []

    def test_remote_result_round_trip_and_cold_worker_provenance(self):
        self.cache._advance_generation(7, "snapshot-a")
        with mock.patch("posthog.utils.time.time", return_value=100):
            self.cache._set_cached_remote_flag("user", "beta", False, 7)
        key, ttl, data = self.redis.setex_calls[-1]
        assert key == "test:flags:user:beta"
        assert ttl == 60
        assert json.loads(data) == {
            "flag_result": False,
            "flag_version": 7,
            "timestamp": 100,
            "snapshot_fingerprint": "snapshot-a",
            "evaluation_source": "remote",
        }
        entry = self.cache._deserialize_entry(data)
        assert entry._is_remote is True
        assert entry._snapshot_fingerprint == "snapshot-a"
        reader = utils.RedisFlagCache(self.redis, key_prefix="test:flags:")
        with mock.patch("posthog.utils.time.time", return_value=101):
            reader._advance_generation(2, "remote-only:cold-worker")
            assert reader.get_cached_flag("user", "beta", 2) is False
            assert reader.get_stale_cached_flag("user", "beta") is False
            for fingerprint in ("snapshot-b", "", "not-remote-only:cold-worker"):
                reader._advance_generation(3, fingerprint)
                assert reader.get_stale_cached_flag("user", "beta") is None
            reader._advance_generation(4, "snapshot-a")
            assert reader.get_stale_cached_flag("user", "beta") is False

    @parameterized.expand([(None,), ("local",), ("REMOTE",)])
    def test_cold_worker_rejects_entries_not_explicitly_remote(self, source):
        data = json.loads(
            self.cache._serialize_entry(True, 7, fingerprint="snapshot-a")
        )
        if source is not None:
            data["evaluation_source"] = source
        entry = self.cache._deserialize_entry(json.dumps(data))
        assert entry._is_remote is False
        self.cache._advance_generation(2, "remote-only:cold-worker")
        self.redis.store[self.cache._get_cache_key("user", "beta")] = json.dumps(data)
        assert self.cache.get_stale_cached_flag("user", "beta") is None

    def test_snapshot_round_trip_reuses_matching_worker_with_different_generation(self):
        self.cache._advance_generation(7, "snapshot-a")
        with mock.patch("posthog.utils.time.time", return_value=100):
            self.cache.set_cached_flag("user", "beta", False, 7)
        key, ttl, data = self.redis.setex_calls[-1]
        assert key == "test:flags:user:beta"
        assert ttl == 60
        assert json.loads(data) == {
            "flag_result": False,
            "flag_version": 7,
            "timestamp": 100,
            "snapshot_fingerprint": "snapshot-a",
        }
        assert self.redis.store[self.cache.version_key] == 7
        reader = utils.RedisFlagCache(
            self.redis, default_ttl=10, stale_ttl=60, key_prefix="test:flags:"
        )
        reader._advance_generation(2, "snapshot-a")
        with mock.patch("posthog.utils.time.time", return_value=109):
            assert reader.get_cached_flag("user", "beta", 2) is False
            assert reader.get_cached_flag("user", "beta", 7) is None
            assert reader.get_stale_cached_flag("user", "beta") is False
        with mock.patch("posthog.utils.time.time", return_value=110):
            assert reader.get_cached_flag("user", "beta", 2) is None
            assert reader.get_stale_cached_flag("user", "beta") is False
        with mock.patch("posthog.utils.time.time", return_value=160):
            assert reader.get_stale_cached_flag("user", "beta") is None

    @parameterized.expand([(None,), ("snapshot-old",), ("",)])
    def test_snapshot_reads_reject_missing_or_mismatched_fingerprints(
        self, fingerprint
    ):
        self.cache._advance_generation(7, "snapshot-current")
        key = self.cache._get_cache_key("user", "beta")
        self.redis.store[key] = self.cache._serialize_entry(
            True, 7, fingerprint=fingerprint
        )
        assert self.cache.get_cached_flag("user", "beta", 7) is None
        assert self.cache.get_stale_cached_flag("user", "beta") is None

    @parameterized.expand([(6, "snapshot-a"), (8, "snapshot-a"), (7, "")])
    def test_snapshot_writes_reject_wrong_generation_or_disabled_snapshot(
        self, version, fingerprint
    ):
        self.cache._advance_generation(7, fingerprint)
        self.cache.set_cached_flag("user", "beta", True, version)
        assert self.redis.store == {}
        assert self.redis.setex_calls == []

    def test_disabled_snapshot_rejects_matching_empty_fingerprint(self):
        self.cache._advance_generation(7, "")
        key = self.cache._get_cache_key("user", "beta")
        self.redis.store[key] = self.cache._serialize_entry(True, 7, fingerprint="")
        assert self.cache.get_cached_flag("user", "beta", 7) is None
        assert self.cache.get_stale_cached_flag("user", "beta") is None

    def test_generation_without_snapshot_fences_standalone_cache(self):
        self.cache.set_cached_flag("user", "old", True, 1)
        self.cache._advance_generation(2)
        assert self.cache.get_cached_flag("user", "old", 1) is None
        assert self.cache.get_stale_cached_flag("user", "old") is None
        before = self.redis.store.copy()
        self.cache.set_cached_flag("user", "old", False, 1)
        assert self.redis.store == before
        for version in (2, 3):
            self.cache.set_cached_flag("user", "current", "variant", version)
            assert self.cache.get_cached_flag("user", "current", version) == "variant"
            assert self.cache.get_stale_cached_flag("user", "current") == "variant"

    def test_generation_advance_during_serialization_discards_late_write(self):
        self.cache._advance_generation(7, "snapshot-a")
        serialize = self.cache._serialize_entry

        def refresh_then_serialize(*args, **kwargs):
            self.cache._advance_generation(8, "snapshot-b")
            return serialize(*args, **kwargs)

        with mock.patch.object(
            self.cache, "_serialize_entry", side_effect=refresh_then_serialize
        ):
            self.cache.set_cached_flag("user", "beta", True, 7)
        assert self.redis.store == {}
        assert self.redis.setex_calls == []

    def test_generation_advance_without_fingerprint_preserves_snapshot_binding(self):
        self.cache._advance_generation(7, "snapshot-a")
        self.cache._advance_generation(8)
        assert self.cache._snapshot == (7, "snapshot-a")
        assert not self.cache._is_version_current(7)
        assert self.cache._is_version_current(8)

    @parameterized.expand([(None,), ("not json",)])
    def test_missing_or_corrupt_entry_is_a_cache_miss(self, data):
        if data is not None:
            self.redis.store[self.cache._get_cache_key("user", "beta")] = data
        assert self.cache.get_cached_flag("user", "beta", 7) is None
        assert self.cache.get_stale_cached_flag("user", "beta") is None

    @parameterized.expand([(None,), ("",), ("remote-only:worker",)])
    def test_snapshot_cleanup_skips_unbound_identity(self, fingerprint):
        with mock.patch.object(self.redis, "scan") as scan:
            self.cache._invalidate_snapshot(fingerprint)
        scan.assert_not_called()

    def test_snapshot_cleanup_only_deletes_matching_observed_entries(self):
        self.redis.store[self.cache.version_key] = 7
        for key, fingerprint in (
            ("old", "snapshot-a"),
            ("new", "snapshot-b"),
            ("legacy", None),
        ):
            self.redis.store[self.cache._get_cache_key("user", key)] = (
                self.cache._serialize_entry(True, 7, fingerprint=fingerprint)
            )
        self.redis.store[self.cache._get_cache_key("user", "corrupt")] = "not json"
        self.redis.store["other:old"] = self.cache._serialize_entry(
            True, 7, fingerprint="snapshot-a"
        )
        last_key = self.cache._get_cache_key("zzzz-user", "old")
        self.redis.store[last_key] = self.cache._serialize_entry(
            True, 7, fingerprint="snapshot-a"
        )
        original_scan = self.redis.scan

        def scan_page(cursor, match=None, count=None):
            unlisted_scans = [
                call for call in self.redis.scan_calls if call[1] == "test:flags:*"
            ]
            assert match != "test:flags:*" or len(unlisted_scans) < 2, (
                "scan restarted after final page"
            )
            return original_scan(cursor, match=match, count=count)

        with (
            mock.patch.object(self.redis, "get", wraps=self.redis.get) as get,
            mock.patch.object(self.redis, "scan", side_effect=scan_page) as scan,
        ):
            self.cache._invalidate_snapshot("snapshot-a")
        assert scan.call_count == 2
        assert last_key not in self.redis.store
        assert self.redis.scan_calls == [
            (0, "test:flags:*", 100),
            (1, "test:flags:*", 100),
        ]
        assert self.cache._get_cache_key("user", "old") not in self.redis.store
        assert len(self.redis.store) == 5
        assert mock.call(self.cache.version_key.encode()) not in get.call_args_list

    def test_snapshot_cleanup_preserves_concurrent_replacement(self):
        key = self.cache._get_cache_key("user", "beta")
        old = self.cache._serialize_entry(True, 7, fingerprint="snapshot-a")
        new = self.cache._serialize_entry(False, 8, fingerprint="snapshot-b")
        self.redis.store[key] = old
        original = self.redis.eval

        def replace(*args):
            self.redis.store[key] = new
            return original(*args)

        with mock.patch.object(self.redis, "eval", side_effect=replace) as delete:
            self.cache._invalidate_snapshot("snapshot-a")
        delete.assert_called_once()
        assert delete.call_args.args[1:] == (1, key.encode(), old)
        assert self.redis.store[key] == new

    @parameterized.expand([("scan",), ("get",), ("eval",)])
    def test_snapshot_cleanup_redis_errors_are_best_effort(self, operation):
        self.cache._advance_generation(7, "snapshot-a")
        self.cache.set_cached_flag("user", "beta", True, 7)
        before = self.redis.store.copy()
        with mock.patch.object(
            self.redis, operation, side_effect=RuntimeError("offline")
        ) as failed:
            self.cache._invalidate_snapshot("snapshot-a")
        assert failed.called
        assert self.redis.store == before

    def test_redis_errors_fall_back_to_miss(self):
        failing_cache = utils.RedisFlagCache(FakeRedis(fail=True))

        assert failing_cache.get_cached_flag("user123", "beta", 1) is None
        assert failing_cache.get_stale_cached_flag("user123", "beta") is None
        failing_cache.set_cached_flag("user123", "beta", True, 1)
        failing_cache.invalidate_version(1)
        failing_cache.clear()

    @parameterized.expand(
        [
            ("string", "test:flags:user123:beta", "test:flags:user123:beta"),
            ("bytes", b"test:flags:user123:beta", "test:flags:user123:beta"),
        ]
    )
    def test_redis_key_to_string(self, _name, key, expected):
        assert self.cache._redis_key_to_string(key) == expected

    def test_key_has_version_returns_false_when_missing(self):
        key = self.cache._get_cache_key("user123", "missing")

        assert self.cache._key_has_version(key, 1) is False

    @parameterized.expand(
        [
            ("matching_version", 1, True),
            ("different_version", 2, False),
        ]
    )
    def test_key_has_version_checks_flag_version(self, _name, old_version, expected):
        key = self.cache._get_cache_key("user123", "beta")
        self.redis.store[key] = self.cache._serialize_entry(True, 1, timestamp=100)

        assert self.cache._key_has_version(key, old_version) is expected

    def test_key_has_version_does_not_delete_corrupt_json(self):
        invalid_key = self.cache._get_cache_key("user123", "invalid")
        self.redis.store[invalid_key] = "not json"

        with self.assertRaises(json.JSONDecodeError):
            self.cache._key_has_version(invalid_key, 1)
        assert invalid_key in self.redis.store

    def test_delete_keys_with_version_deletes_corrupt_json(self):
        invalid_key = self.cache._get_cache_key("user123", "invalid")
        self.redis.store[invalid_key] = "not json"

        self.cache._delete_keys_with_version([invalid_key], 1)

        assert invalid_key not in self.redis.store

    def test_invalidate_version(self):
        old_key = self.cache._get_cache_key("user123", "old")
        new_key = self.cache._get_cache_key("user123", "new")
        invalid_key = self.cache._get_cache_key("user123", "invalid")
        self.redis.store[old_key] = self.cache._serialize_entry(True, 1, timestamp=100)
        self.redis.store[new_key] = self.cache._serialize_entry(True, 2, timestamp=100)
        self.redis.store[invalid_key] = "not json"
        self.redis.store[self.cache.version_key] = 2

        self.cache.invalidate_version(1)

        assert self.redis.scan_calls == [
            (0, "test:flags:*", 100),
            (1, "test:flags:*", 100),
        ]
        assert old_key not in self.redis.store
        assert invalid_key not in self.redis.store
        assert new_key in self.redis.store
        assert self.cache.version_key in self.redis.store

    def test_invalidate_version_continues_after_version_key_in_scan_batch(self):
        self.redis.store[self.cache.version_key] = 2
        old_key = self.cache._get_cache_key("zzz-user", "old-beta")
        newer_key = self.cache._get_cache_key("zzzz-user", "new-beta")
        self.redis.store[old_key] = self.cache._serialize_entry(False, 1)
        self.redis.store[newer_key] = self.cache._serialize_entry(True, 2)
        self.redis.store[self.cache._get_cache_key("zzzzz-user", "newer-beta")] = (
            self.cache._serialize_entry(True, 2)
        )

        self.cache.invalidate_version(1)

        assert old_key not in self.redis.store
        assert newer_key in self.redis.store

    def test_clear(self):
        self.redis.store[self.cache._get_cache_key("user123", "beta")] = "value"
        self.redis.store[self.cache.version_key] = 1
        self.redis.store["other:key"] = "value"

        self.cache.clear()

        assert self.redis.scan_calls == [
            (0, "test:flags:*", 100),
            (1, "test:flags:*", 100),
        ]
        assert self.redis.store == {"other:key": "value"}
