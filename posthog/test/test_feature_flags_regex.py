"""Regex compatibility with the flags service's Rust matcher, not just Python re."""

from unittest import mock

import pytest

from posthog import feature_flags
from posthog.client import Client
from posthog.feature_flags import (
    InconclusiveMatchError,
    match_cohort,
    match_property,
    match_property_group,
)
from posthog.test.test_utils import FAKE_TEST_API_KEY


pytestmark = pytest.mark.filterwarnings(
    r"ignore:`get_feature_flag` is deprecated:DeprecationWarning"
)


# These constructs either have different native semantics or require service syntax/budgets.
DEFERRED = [
    (r"^\p{L}+$", "é"),
    (r"^\p{L}+$", None),
    (r"^\P{L}+$", "123"),
    (r"(?<=a+)b", "aab"),
    (r"a(?=b)", "ab"),
    (r"(a)\1", "aa"),
    (r"(?i)^foo$", "FOO"),
    (r"(?m)^foo$", "foo\nbar"),
    (r"\Afoo\z", "foo"),
    (r"^[a&&b]$", "a"),
    (r"^[a-z&&[^aeiou]]+$", "bcdf"),
    (r"^[a-z--b]$", "b"),
    (r"^[a~~b]$", "~"),
    (r"^[[:alpha:]]+$", "foo"),
    (r"[]", "a"),
    (r"[^]", "a"),
    (r"\141", "a"),
    (r"\q", "q"),
    (r"^\x{41}$", "A"),
    (r"a++", "aa"),
    (r"a{,2}", "aa"),
    (r"a*{2}", "aa"),
    (r"{foo}", "{foo}"),
    (r"[\s-9]", "-"),
    (r"[a-\d]", "-"),
    (r"^?https?://", "https://a"),
    (r"$?", "x"),
    (r"\b+", "x"),
    (r"{2}", "x"),
    (r"a|{2}", "x"),
    (r"({2})", "x"),
    (r"(?:{2})", "x"),
    (r"(?:)*", "x"),
    (r"()+", "x"),
    (r"(?:){2}", "x"),
    (r"a{0,4294967296}", "x"),
    (r"a{4294967296,}", "x"),
    (r".*\bbot\b.*", "a" * 140),
    (r".*\Bbot\B.*", "a" * 140),
    (r"\<foo\>", "foo"),
    (r"[\@]", "@"),
    (r"[\B]", "B"),
    (r"^\w+$", "\u0301"),  # Rust includes combining marks; Python does not.
    (r"^\W+$", "²"),  # Python includes non-decimal numbers; Rust does not.
    (r"^\s$", "\x1c"),  # Python's extra ASCII whitespace is not Rust whitespace.
    (r"^\S$", "\x1f"),
    ("^.$", "\ud800"),
    ("\ud800", "x"),
    (r"^(a+)+$", "aa\n"),
    (r"^(a+)+$", "aa"),
    (r"^(?:ab*)+$", "ab"),
    (r"^(a{1,2}){2}$", "aa"),
    (r"^(a?b)*$", "ab"),
    (r"^(a+|b)+$", "a"),
    (r"^((a+))+$", "aa"),
    (r"^((a+)b)+$", "ab"),
    (r"^((a+)*b)+$", "aab"),
    (r"^(a+)+?$", "aa"),
    (r"(a+)+", "aa"),
    (r"^\s$", "\x1d"),
    (r"^\S$", "\x1e"),
    (r"^\s+$", "\u2003\x1c"),
    (r"^\w+$", "a\u0301"),
    ("^a.$", "a\ud800"),
    (r"^(a|aa)+$", "aa\n"),
    (r"^a+$", "aa\n"),
    (r"^a*$", "a\n"),
    (r"^a?$", "a\n"),
    (r"^a{2}$", "aa\n"),
    (r"^(?:ab|cd){2,3}$", "abcd\n"),
    (r"^(?:foo|bar)$", "foo\n"),
    (r"foo|bar$", "foo\n"),
    # The rows of the sdk-specs scenario "Engine-divergent regex evaluation defers to
    # the service".
    (r"^\d+$", "١٢٣"),
    (r"^\p{L}+$", "café"),
    (r"^a\b$", "a"),
    (r"^(a+)+$", "aaaaaaaaaaaaaaaaaaaaaaaaaaa\n"),
    # A non-ASCII input under a shorthand class, even one the class would not match:
    # each engine reads class membership from its own Unicode tables.
    (r"^\d+$", "١"),
    (r"^\D+$", "é"),
    (r"^\w+$", "é"),
    (r"^\w+$", "é١"),
    (r"^\W+$", "é١"),
    (r"^\s$", "\u2003"),
    (r"^\s$", "\ufeff"),
    (r"^\S+$", "é"),
    (r"^[\d-]+$", "١-٢"),
    (r"^[^\w]$", "é"),
    (r"\d", "1é"),
    # A non-ASCII pattern, as a character or as an escape.
    ("^é+$", "éé"),
    ("^é+$", "abc"),
    ("[é]", "e"),
    ("café", "café"),
    (r"^\xe9$", "é"),
    (r"^\x80", "x"),
    # A repeated group that holds an assertion.
    (r"(^)*a", "a"),
    (r"(?:^a)*b", "b"),
    (r"(?:$)+", "a"),
    (r"(?:a|$){2}", "a"),
    (r"(?:^)?a", "a"),
    (r"((^a))+", "a"),
    # A repeated group that holds an alternation: Python's backtracking takes time
    # exponential in the input length when the alternatives overlap.
    (r"^(a|a)+$", "a" * 22 + "b"),
    (r"^(?:a|aa)+$", "aa"),
    (r"^(?:ab|cd){2,3}$", "abcdab"),
    (r"^(?:foo|bar)*$", "foobar"),
    (r"^((a|b)c)+$", "acbc"),
    # More than the expansion budget: 100 Unicode classes or 10,000 other atoms,
    # after counted repetitions are multiplied out. The flags service rejects
    # `\w{210}`, `\w{105}\w{105}` and `a{1000000}` as too large to compile.
    (r"\w{210}", "a"),
    (r"\w{105}\w{105}", "a"),
    (r"a{1000000}", "a"),
    (r"\w{101}", "a"),
    (r"\w{100,}", "a"),
    (r"\w{0,101}", "a"),
    (r"\w{60}\d{41}", "a"),
    (r"\w{50}|\w{50}|\w", "a"),
    (r".{101}", "a"),
    (r"[^a]{101}", "a"),
    (r"[\w-]{101}", "a"),
    (r"a{10001}", "a"),
    (r"[a-z]{10001}", "a"),
    (r"(?:ab){5000}", "ab"),
]

LOCAL = [
    ("pro", "a pro plan", True),
    ("^pro$", "a pro plan", False),
    ("^pro$", "PRO", False),
    (r"^\d+$", "123", True),
    (r"^\w+$", "abc_123", True),
    ("^.$", "😀", True),
    ("^.$", "\r", True),
    (r"^[\w.+-]+@example\.com$", "a.b+tag@example.com", True),
    (r"^\\p\{L\}$", r"\p{L}", True),
    (r"^\(\?i\)$", "(?i)", True),
    (r"^\x41+$", "AA", True),
    (r"^nu", None, True),
    (r"^\++$", "++", True),
    (r"[\b]", "\b", True),
    (r"^a\-b$", "a-b", True),
    (r"\@example\.com$", "a@example.com", True),
    (r"^a\:b$", "a:b", True),
    (r"^a\_b$", "a_b", True),
    (r"^a\=b$", "a=b", True),
    (r"^a\ b$", "a b", True),
    (r"^\^?$", "", True),
    (r"^\${2}$", "$$", True),
    (r"^\({2}$", "((", True),
    (r"^\|{2}$", "||", True),
    (r"^[\^$?]+$", "$?^", True),
    (r"^[\w-]+$", "a-b", True),
    ("", "", True),
    ("", "é", True),
    ("", None, True),
    ("", "\r", True),
    ("^foo$", "foo\n", False),
    ("^foo$", "foo\nbar", False),
    ("foo$", "foo\r\n", False),
    (r"^([+*?])+$", "+*?", True),
    (r"^(\++)$", "++", True),
    (r"^(\+)+$", "++", True),
    (r"^\(+a+\)+$", "(aa)", True),
    (r"^(a+)(b+)$", "aabb", True),
    (r"^((ab)){2}$", "abab", True),
    (r"^([()]+)$", "()", True),
    (r"^(a)+(b)+$", "aabb", True),
    (r"^((a)+b)$", "aab", True),
    (r"^(a+)(?:b)+$", "aabb", True),
    ("", "\u0301", True),
    ("^$", "", True),
    (r"^[+*?{}|]$", "+\n", False),
    (r"^\+$", "+\n", False),
    (r"^\|$", "|\n", False),
    (r"^a\{$", "a{\n", False),
    (r"^a+\$", "aa$\n", True),
    (r"^foo\$$", "foo$\n", False),
    (r"^a+", "aa\n", True),
    # A non-ASCII input that no shorthand class reads.
    ("^caf.$", "café", True),
    ("^[^a]+$", "é١", True),
    (r"^\x41.$", "Aé", True),
    # Groups that are not repeated, or repeated without an alternation or assertion.
    (r"(^|,)beta(,|$)", "alpha,beta", True),
    (r"^(?:https?|ftp)://", "ftp://x", True),
    (r"^(foo|bar)?baz$", "baz", True),
    (r"^(?:foo|bar)$", "bar", True),
    # Within the expansion budget.
    (r"^\w{100}$", "a" * 100, True),
    (r"^\w{99,}$", "a" * 99, True),
    (r"^\w{50}|\w{50}$", "a" * 50, True),
    (r"^[a-f0-9]{64}$", "0" * 64, True),
    (r"^.{0,100}$", "", True),
    (r"^\d{3}-\d{4}$", "555-0100", True),
    (r"^a{10000}$", "a" * 10000, True),
    (r"^(?:ab){3333}$", "ab", False),
]


def property_filter(pattern, operator):
    return {"key": "value", "type": "person", "operator": operator, "value": pattern}


@pytest.mark.parametrize("operator", ["regex", "not_regex"])
@pytest.mark.parametrize("pattern,value", DEFERRED)
def test_match_property_regex_defers_unsupported(pattern, value, operator):
    with pytest.raises(InconclusiveMatchError):
        match_property(property_filter(pattern, operator), {"value": value})


@pytest.mark.parametrize("operator", ["regex", "not_regex"])
@pytest.mark.parametrize("pattern,value,expected", LOCAL)
def test_match_property_regex_keeps_portable_patterns_local(
    pattern, value, expected, operator
):
    assert match_property(property_filter(pattern, operator), {"value": value}) is (
        expected if operator == "regex" else not expected
    )


@pytest.mark.parametrize("operator", ["regex", "not_regex"])
@pytest.mark.parametrize("pattern", ["[", "(", "*", "?*"])
@pytest.mark.parametrize("value", ["value", "é", "\r"])
def test_match_property_regex_invalid_is_false_for_both_operators(
    pattern, value, operator
):
    assert match_property(property_filter(pattern, operator), {"value": value}) is False


@pytest.mark.parametrize("operator", ["regex", "not_regex"])
@pytest.mark.parametrize("pattern", [r"*foo$", r"(a|b$"])
def test_match_property_regex_invalid_precedes_final_newline_policy(pattern, operator):
    assert (
        match_property(property_filter(pattern, operator), {"value": "foo\n"}) is False
    )


@pytest.mark.parametrize("group", ["(", "(?:"])
def test_regex_service_group_nesting_limit(group):
    def nested(depth):
        return property_filter(group * depth + "a" + ")" * depth, "regex")

    assert match_property(nested(63), {"value": "a"})
    with pytest.raises(InconclusiveMatchError):
        match_property(nested(64), {"value": "a"})


@pytest.mark.parametrize("operator", ["regex", "not_regex"])
@pytest.mark.parametrize("negation", [False, True])
@pytest.mark.parametrize(
    "pattern,value",
    [
        (r"\p{L}+", "é"),
        (r"(é+)+", "é"),
        (r"^\d+$", "١٢٣"),
        (r"\w{210}", "a"),
        (r"^(a|a)+$", "aab"),
    ],
)
def test_match_property_regex_cohort_does_not_negate_inconclusive(
    operator, negation, pattern, value
):
    prop = {**property_filter(pattern, operator), "negation": negation}
    with pytest.raises(InconclusiveMatchError):
        match_property_group({"type": "AND", "values": [prop]}, {"value": value}, {})


@pytest.mark.parametrize("operator", ["regex", "not_regex"])
@pytest.mark.parametrize(
    "pattern,value",
    [
        (r"\p{L}+", "é"),
        (r".*\bbot\b.*", "a" * 140),
        (r"^(a+)+$", "aa\n"),
        (r"^\d+$", "١٢٣"),
        (r"\w{210}", "a"),
    ],
)
def test_match_cohort_regex_not_in_does_not_negate_inconclusive(
    operator, pattern, value
):
    cohorts = {"1": {"type": "AND", "values": [property_filter(pattern, operator)]}}
    with pytest.raises(InconclusiveMatchError):
        match_cohort(
            {"value": 1, "operator": "not_in", "type": "cohort"},
            {"value": value},
            cohorts,
        )


@pytest.mark.parametrize("operator", ["regex", "not_regex"])
@pytest.mark.parametrize(
    "pattern,cases",
    [
        (
            r"^\w+$",
            [("abc", True), ("a\u0301", "defer"), ("!", False), ("é١", "defer")],
        ),
        (
            r"^\s+$",
            [
                (" ", True),
                ("\x1c", "defer"),
                ("\u2003", "defer"),
                ("\u2003\x1c", "defer"),
                ("\ufeff", "defer"),
            ],
        ),
        (r"^\d+$", [("123", True), ("١٢٣", "defer"), ("12a", False), ("1é", "defer")]),
        (r"^a+$", [("aa", True), ("aa\n", "defer"), ("b", False)]),
        (r"^.$", [("😀", True), ("\ud800", "defer"), ("\n", False), ("\r", True)]),
        (r"^é+$", [("é", "defer"), ("é\n", "defer"), ("foo", "defer")]),
        ("[", [("value", "invalid"), ("value\n", "invalid"), ("\ud800", "invalid")]),
        (r"\p{L}", [("abc", "defer"), ("é", "defer"), ("\n", "defer")]),
    ],
)
def test_match_property_regex_same_pattern_different_values(pattern, cases, operator):
    for sequence in (cases, list(reversed(cases))):
        for value, expected in sequence:
            prop = property_filter(pattern, operator)
            if expected == "defer":
                with pytest.raises(InconclusiveMatchError):
                    match_property(prop, {"value": value})
            elif expected == "invalid":
                assert match_property(prop, {"value": value}) is False
            else:
                assert match_property(prop, {"value": value}) is (
                    expected if operator == "regex" else not expected
                )


@pytest.fixture
def regex_pattern_cache():
    from posthog.feature_flags import _classify_regex

    _classify_regex.cache_clear()
    yield _classify_regex
    _classify_regex.cache_clear()


def test_regex_pattern_cache_reuses_metadata_not_match_results(regex_pattern_cache):
    prop = property_filter("^cached$", "regex")
    assert match_property(prop, {"value": "cached"}) is True
    assert match_property(prop, {"value": "other"}) is False
    assert (
        match_property(property_filter("^cached$", "not_regex"), {"value": "other"})
        is True
    )
    info = regex_pattern_cache.cache_info()
    assert (info.misses, info.hits, info.currsize) == (1, 2, 1)
    metadata = regex_pattern_cache("^cached$")
    assert regex_pattern_cache("^cached$") is metadata
    with pytest.raises(AttributeError):
        metadata.uses_shorthand_class = True


def test_regex_pattern_cache_is_bounded_and_evicts_least_recently_used(
    regex_pattern_cache,
):
    first = regex_pattern_cache("^cache-first$")
    second = regex_pattern_cache("^cache-second$")
    limit = regex_pattern_cache.cache_info().maxsize
    assert limit == 256
    for index in range(limit - 2):
        regex_pattern_cache(f"^cache-{index}$")
    assert regex_pattern_cache("^cache-first$") is first
    regex_pattern_cache("^cache-overflow$")
    info = regex_pattern_cache.cache_info()
    assert info.currsize == limit
    assert regex_pattern_cache("^cache-first$") is first
    assert regex_pattern_cache.cache_info().misses == info.misses
    assert regex_pattern_cache("^cache-second$") is not second
    assert regex_pattern_cache.cache_info().misses == info.misses + 1
    assert regex_pattern_cache.cache_info().currsize == limit


def test_regex_pattern_cache_reuses_invalid_classification(regex_pattern_cache):
    assert match_property(property_filter("[", "regex"), {"value": "x"}) is False
    for operator in ("regex", "not_regex"):
        assert match_property(property_filter("[", operator), {"value": "x\n"}) is False
    info = regex_pattern_cache.cache_info()
    assert (info.misses, info.hits, info.currsize) == (1, 2, 1)


@pytest.mark.parametrize("pattern", [r"\p{L}", "a{10001}"])
def test_regex_pattern_cache_reuses_deferrals_with_fresh_errors(
    regex_pattern_cache, pattern
):
    errors = []
    for operator in ("regex", "not_regex"):
        with pytest.raises(InconclusiveMatchError) as raised:
            match_property(property_filter(pattern, operator), {"value": "a"})
        errors.append(raised.value)
    assert errors[0] is not errors[1]
    info = regex_pattern_cache.cache_info()
    assert (info.misses, info.hits, info.currsize) == (1, 1, 1)


def test_regex_empty_pattern_bypasses_pattern_cache(regex_pattern_cache):
    for operator in ("regex", "not_regex"):
        for value in ("", "é", "\n"):
            assert match_property(property_filter("", operator), {"value": value}) is (
                operator == "regex"
            )
    info = regex_pattern_cache.cache_info()
    assert (info.misses, info.hits, info.currsize) == (0, 0, 0)


@pytest.fixture
def client():
    instance = Client(FAKE_TEST_API_KEY, send=False)
    yield instance
    instance.shutdown()


def read_regex_flag(client, api, properties, local_only):
    kwargs = {"person_properties": properties, "only_evaluate_locally": local_only}
    if api == "evaluate_flags":
        return client.evaluate_flags("user-1", **kwargs).get_flag("regex-flag")
    return client.get_feature_flag(
        "regex-flag", "user-1", send_feature_flag_events=False, **kwargs
    )


@pytest.mark.parametrize("api", ["evaluate_flags", "get_feature_flag"])
@pytest.mark.parametrize(
    "first_variant,second_variant,rollout,early_exit,server_value,needs_server",
    [
        ("a", "b", 100, False, "a", True),
        (None, None, 0, True, False, True),
        ("a", "a", 100, False, "a", False),
        ("a", "b", 0, False, "b", False),
        (None, None, 100, True, True, False),
    ],
)
def test_ordered_conditions_after_deferred_regex(
    client,
    api,
    first_variant,
    second_variant,
    rollout,
    early_exit,
    server_value,
    needs_server,
):
    filters = {
        "early_exit": early_exit,
        "groups": [
            {
                "properties": [property_filter("^é$", "regex")],
                "variant": first_variant,
                "rollout_percentage": rollout,
            },
            {"properties": [], "variant": second_variant},
        ],
    }
    if first_variant:
        filters["multivariate"] = {
            "variants": [{"key": key, "rollout_percentage": 50} for key in ("a", "b")]
        }
    client.feature_flags = [
        {"id": 1, "key": "regex-flag", "active": True, "filters": filters}
    ]
    with mock.patch("posthog.client.flags") as remote:
        remote.return_value = {
            "flags": {
                "regex-flag": {
                    "enabled": bool(server_value),
                    "variant": server_value if isinstance(server_value, str) else None,
                }
            }
        }
        for local_only in (True, False):
            value = read_regex_flag(client, api, {"value": "é"}, local_only)
            assert value == (None if local_only and needs_server else server_value)
            assert remote.call_count == int(needs_server and not local_only)


def test_regex_deferral_through_cohort_and_flag_dependency(client):
    client.cohorts = {
        "1": {
            "type": "AND",
            "values": [
                property_filter(r"^\w+$", "regex"),
                {"key": "plan", "value": "pro"},
            ],
        }
    }
    client.feature_flags = [
        {
            "id": 1,
            "key": "base",
            "active": True,
            "filters": {"groups": [{"properties": [{"type": "cohort", "value": 1}]}]},
        },
        {
            "id": 2,
            "key": "regex-flag",
            "active": True,
            "filters": {
                "early_exit": True,
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "flag",
                                "key": "base",
                                "operator": "flag_evaluates_to",
                                "value": True,
                                "dependency_chain": ["base"],
                            }
                        ],
                        "rollout_percentage": 0,
                    },
                    {"properties": []},
                ],
            },
        },
    ]
    for plan, expected in [("pro", None), ("free", True)]:
        result = client.evaluate_flags(
            "user-1",
            person_properties={"value": "é", "plan": plan},
            flag_keys=["regex-flag"],
            only_evaluate_locally=True,
        )
        assert result.get_flag("regex-flag") is expected
        assert dict(result.unresolved_flags) == (
            {"regex-flag": "unresolved_dependency"} if expected is None else {}
        )


def depends_on_base(value):
    return {
        "type": "flag",
        "key": "base",
        "operator": "flag_evaluates_to",
        "value": value,
        "dependency_chain": ["base"],
    }


def test_deferred_dependency_is_evaluated_once_and_keeps_its_error_type(client):
    client.feature_flags = [
        {
            "id": 1,
            "key": "base",
            "active": True,
            "filters": {
                "groups": [{"properties": [property_filter(r"^\w+$", "regex")]}]
            },
        },
        {
            "id": 2,
            "key": "regex-flag",
            "active": True,
            "filters": {
                "early_exit": True,
                "groups": [
                    {"properties": [depends_on_base(True)], "rollout_percentage": 100},
                    # Disables the flag through early_exit when the server says base
                    # is false, so the later match must not resolve the flag locally.
                    {"properties": [depends_on_base(False)], "rollout_percentage": 0},
                    {"properties": []},
                ],
            },
        },
    ]
    with mock.patch(
        "posthog.feature_flags._compute_flag_locally",
        wraps=feature_flags._compute_flag_locally,
    ) as compute_dependency:
        result = client.evaluate_flags(
            "user-1",
            person_properties={"value": "é"},
            flag_keys=["regex-flag"],
            only_evaluate_locally=True,
        )
    assert result.get_flag("regex-flag") is None
    assert dict(result.unresolved_flags) == {"regex-flag": "unresolved_dependency"}
    assert [call.args[0]["key"] for call in compute_dependency.call_args_list] == [
        "base"
    ]


@pytest.mark.parametrize("api", ["evaluate_flags", "get_feature_flag"])
@pytest.mark.parametrize("operator", ["regex", "not_regex"])
def test_regex_public_fallback_boundaries(client, api, operator):
    cases = [(p, {"value": v}, None) for p, v in DEFERRED]
    cases += [
        (p, {"value": v}, expected if operator == "regex" else not expected)
        for p, v, expected in LOCAL
    ]
    cases += [
        ("[", {"value": "x"}, False),
        (r"*foo$", {"value": "foo\n"}, False),
        (r"(a|b$", {"value": "foo\n"}, False),
        ("safe", {}, None),
    ]
    with (
        mock.patch("posthog.client.flags") as remote,
        mock.patch.object(Client, "capture"),
    ):
        remote.return_value = {
            "flags": {"regex-flag": {"enabled": True, "variant": None}}
        }
        for pattern, properties, local_result in cases:
            client.feature_flags = [
                {
                    "id": 1,
                    "key": "regex-flag",
                    "active": True,
                    "filters": {
                        "groups": [
                            {
                                "properties": [property_filter(pattern, operator)],
                                "rollout_percentage": 100,
                            }
                        ]
                    },
                }
            ]
            for local_only in (False, True):
                remote.reset_mock()
                result = read_regex_flag(client, api, properties, local_only)
                expected = (
                    (None if local_only else True)
                    if local_result is None
                    else local_result
                )
                assert result is expected, (
                    api,
                    operator,
                    pattern,
                    properties,
                    local_only,
                )
                assert remote.call_count == int(local_result is None and not local_only)
