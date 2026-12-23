"""The evaluator for config version 2 flags, replayed against the evaluation corpora.

The corpora, the local outcome mapping, the hash vectors and the config fixtures in
``fixtures/feature_flag_rules_v2`` are copied unchanged from a
``PostHog/posthog-sdk-test-harness`` contract; ``SOURCE.json`` records which. Each
corpus case gives a configuration, a person or group and the exact expected result, and
``local_outcomes.json`` says what a local evaluator does with it. ``manifest.json``
says whether the config schema accepts each config fixture.
"""

from __future__ import annotations

import collections
import copy
import datetime
import itertools
import struct
import types
from decimal import Decimal
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

import jsonschema
import pytest
from referencing import Registry, Resource

from posthog import _feature_flags_v2 as v2
from posthog.test.test_flags_v4_response import FIXTURES, _load
from posthog.types import UnresolvedFlagReason

BOOLEAN_CORPUS = "v2_boolean_evaluation.json"
VALUE_CORPUS = "v2_value_evaluation.json"
EXPERIMENT_CORPUS = "v2_experiment_evaluation.json"
GROUP_CORPUS = "v2_group_evaluation.json"
LOCAL_CORPUS = "v2_local_evaluation.json"
CORPORA = (
    BOOLEAN_CORPUS,
    VALUE_CORPUS,
    EXPERIMENT_CORPUS,
    GROUP_CORPUS,
    LOCAL_CORPUS,
)
HASH_VECTORS = _load("hash_sha1_60_v1.json")
# The local outcome of a case, by the status and the error or parse error kind of its
# expected result: conclusive, inconclusive with an unresolved reason, or not
# applicable.
LOCAL_OUTCOMES = _load("local_outcomes.json")

# A ``not_applicable`` case describes the flags service, so it is skipped here. The
# service leaves an inactive, deleted or unrequested flag out of its response before it
# evaluates anything, and it knows every group type of the project.
NOT_APPLICABLE = "not_applicable"
SKIP_NOT_APPLICABLE = "the case is about the flags service, not a local evaluator"


def _corpus_cases(name: str) -> Iterator[Dict[str, Any]]:
    """Each case of a corpus, with the corpus defaults for its flag and context applied."""
    corpus = _load(name)
    defaults = corpus.get("defaults", {})
    for case in corpus["cases"]:
        yield {
            **case,
            "corpus": name,
            "flag": case.get("flag", defaults.get("flag")),
            "context": {**defaults.get("context", {}), **case.get("context", {})},
        }


def _local_outcome(expected: Mapping[str, Any]) -> Dict[str, Any]:
    """The row of the local outcome mapping for a case's expected result."""
    [row] = [
        row
        for row in LOCAL_OUTCOMES["rows"]
        if row["status"] == expected["status"]
        and row.get("error") == expected.get("error")
        and row.get("kind") == expected.get("kind")
    ]
    return row


CASES = [case for name in CORPORA for case in _corpus_cases(name)]
SKIPPED = [
    case
    for case in CASES
    if case["id"] in LOCAL_OUTCOMES["not_applicable_cases"]
    or _local_outcome(case["expected"])["local_evaluation"] == NOT_APPLICABLE
]
REPLAYED = [case for case in CASES if case not in SKIPPED]


def _binary64(hexadecimal: str) -> float:
    return struct.unpack(">d", bytes.fromhex(hexadecimal))[0]


def _binary64_hex(value: float) -> str:
    return struct.pack(">d", value).hex()


def _context(raw: Dict[str, Any]) -> v2._Context:
    return v2._Context(
        identifier=raw["identifier"],
        properties=raw["properties"],
        properties_complete=raw["properties_complete"],
        explicit_exact_matching=raw["explicit_exact_matching"],
        # A null timezone is one the SDK does not know.
        timezone=None if raw["timezone"] is None else ZoneInfo(raw["timezone"]),
        now=datetime.datetime.fromisoformat(raw["now"].replace("Z", "+00:00")),
        # Only the cases about groups have these.
        groups=v2._Groups(
            types=raw.get("group_type_mapping") or {},
            keys=raw.get("groups", {}),
            properties=raw.get("group_properties") or {},
            properties_complete=raw.get("group_properties_complete", False),
        ),
    )


def _same_json(left: Any, right: Any) -> bool:
    """Equality of JSON values by type as well as value: ``1`` is not ``True``."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(_same_json, left, right))
    numbers = (int, float)
    same_kind = type(left) is type(right) or (
        isinstance(left, numbers) and isinstance(right, numbers)
    )
    return same_kind and left == right


def _as_expectation(outcome: v2._Outcome) -> Dict[str, Any]:
    """An outcome in the shape of a corpus ``expected`` member, which is exhaustive."""
    if isinstance(outcome, v2._Evaluated):
        expectation: Dict[str, Any] = {
            "status": "success",
            "value": outcome.value,
            "reason": outcome.reason,
        }
        rule = {
            "id": outcome.rule_id,
            "rule_type": outcome.rule_type,
            "index": outcome.rule_index,
        }
        if any(field is not None for field in rule.values()):
            expectation["rule"] = rule
        if outcome.variant_key is not None:
            expectation["variant"] = outcome.variant_key
        return expectation
    if isinstance(outcome, v2._Unsupported):
        return {"status": "parse_error", "kind": outcome.kind}
    if isinstance(outcome, v2._Inconclusive):
        return {"status": "error", "error": outcome.reason.value}
    return {"status": "error", "error": outcome.kind}


def _replay(case: Dict[str, Any]) -> Tuple[v2._Outcome, List[Tuple[str, str, str]]]:
    """Evaluate a case. Returns the outcome and each hash drawn as (use, input, hash)."""
    drawn: List[Tuple[str, str, str]] = []
    replaced = case.get("white_box", {}).get("hash01_binary64_hex")

    def draw(use: str, seed: str, subject: str) -> float:
        if replaced is not None:
            return _binary64(replaced)
        hash01 = v2._draw(use, seed, subject)
        prefix = seed if use == "holdout" else seed + "."
        salt = "variant" if use == "variant" else ""
        drawn.append((use, prefix + subject + salt, _binary64_hex(hash01)))
        return hash01

    # The parser must not change the document it reads.
    document = copy.deepcopy(case["config"])
    config = v2._parse_config(document)
    assert document == case["config"]
    outcome = v2._evaluate_with_hash(
        config, _context(case["context"]), draw, active=case["flag"]["active"]
    )
    if replaced is None:
        # The hash seam and the evaluator's own hash agree.
        assert outcome == v2._evaluate(
            config, _context(case["context"]), active=case["flag"]["active"]
        )
    return outcome, drawn


@pytest.mark.parametrize(
    "case",
    REPLAYED
    + [
        pytest.param(case, marks=pytest.mark.skip(reason=SKIP_NOT_APPLICABLE))
        for case in SKIPPED
    ],
    ids=lambda case: case["id"],
)
def test_a_corpus_case_evaluates_to_its_exact_expected_result(case):
    expected = case["expected"]
    outcome, drawn = _replay(case)

    assert _same_json(_as_expectation(outcome), expected), outcome
    local = _local_outcome(expected)
    if local["local_evaluation"] == "conclusive":
        assert isinstance(outcome, v2._Evaluated)
    else:
        assert local["local_evaluation"] == "inconclusive"
        assert not isinstance(outcome, v2._Evaluated)
        # The evaluator names the reason of an inconclusive outcome. It leaves the
        # reason of a rejected document or an evaluation error to its caller.
        if isinstance(outcome, v2._Inconclusive):
            assert outcome.reason.value == local["unresolved_reason"]

    evidence = case.get("hash_evidence")
    if isinstance(evidence, list):
        # The experiment corpus lists every hash an evaluation draws, in draw order.
        assert drawn == [
            (
                entry["use"],
                entry["prefix"] + entry["identifier"] + entry["salt"],
                entry["hash01_binary64_hex"],
            )
            for entry in evidence
        ]
    elif evidence is not None and drawn:
        # The boolean corpus records one rollout hash, also for a case that draws none.
        assert drawn == [
            (
                "rollout",
                bytes.fromhex(evidence["input_utf8_hex"]).decode("utf-8"),
                evidence["hash01_binary64_hex"],
            )
        ]


def test_the_replay_compares_every_rule_field():
    # A result without a rule matches an expectation without a ``rule`` member only
    # when it has none of the three rule fields.
    expected = {"status": "success", "value": False, "reason": "no_rule_match"}
    stray = v2._Evaluated(False, "no_rule_match", rule_type="targeted_release")

    assert _same_json(_as_expectation(v2._Evaluated(False, "no_rule_match")), expected)
    assert not _same_json(_as_expectation(stray), expected)
    assert not _same_json(
        _as_expectation(v2._Evaluated(False, "no_rule_match", rule_index=0)), expected
    )


def test_the_replay_covers_every_corpus_case():
    # The replay reads each corpus the local outcome mapping covers.
    files = _load("SOURCE.json")["files"]
    assert [files[name]["source_path"] for name in CORPORA] == LOCAL_OUTCOMES["corpora"]
    statuses = collections.Counter(
        (case["corpus"], case["expected"]["status"]) for case in CASES
    )
    assert statuses == {
        (BOOLEAN_CORPUS, "success"): 118,
        (BOOLEAN_CORPUS, "error"): 9,
        (BOOLEAN_CORPUS, "parse_error"): 14,
        (BOOLEAN_CORPUS, "omitted"): 3,
        (VALUE_CORPUS, "success"): 38,
        (VALUE_CORPUS, "parse_error"): 11,
        (EXPERIMENT_CORPUS, "success"): 60,
        (EXPERIMENT_CORPUS, "parse_error"): 13,
        (GROUP_CORPUS, "success"): 18,
        (GROUP_CORPUS, "error"): 2,
        (GROUP_CORPUS, "parse_error"): 7,
        (LOCAL_CORPUS, "success"): 12,
        (LOCAL_CORPUS, "error"): 4,
        (LOCAL_CORPUS, "parse_error"): 1,
    }
    local_outcomes = collections.Counter(
        (row["local_evaluation"], row.get("unresolved_reason"))
        for row in (_local_outcome(case["expected"]) for case in REPLAYED)
    )
    assert local_outcomes == {
        ("conclusive", None): 245,
        ("inconclusive", "missing_context"): 12,
        ("inconclusive", "unsupported_definition"): 49,
    }
    assert sorted(case["id"] for case in SKIPPED) == [
        "v2_boolean.eligibility.deleted",
        "v2_boolean.eligibility.inactive",
        "v2_boolean.eligibility.request_filtered",
        "v2_group.key.unknown_group_type",
    ]
    families = collections.Counter(
        (case["corpus"], case["family"]) for case in REPLAYED
    )
    assert families == {
        (BOOLEAN_CORPUS, "ordering"): 15,
        (BOOLEAN_CORPUS, "properties"): 67,
        (BOOLEAN_CORPUS, "context"): 8,
        (BOOLEAN_CORPUS, "errors"): 6,
        (BOOLEAN_CORPUS, "hashing"): 21,
        (BOOLEAN_CORPUS, "white_box"): 10,
        (BOOLEAN_CORPUS, "parser"): 14,
        (VALUE_CORPUS, "ordering"): 27,
        (VALUE_CORPUS, "values"): 11,
        (VALUE_CORPUS, "parser"): 11,
        (EXPERIMENT_CORPUS, "holdout"): 7,
        (EXPERIMENT_CORPUS, "ordering"): 16,
        (EXPERIMENT_CORPUS, "assignment"): 19,
        (EXPERIMENT_CORPUS, "values"): 8,
        (EXPERIMENT_CORPUS, "white_box"): 10,
        (EXPERIMENT_CORPUS, "parser"): 13,
        (GROUP_CORPUS, "key"): 7,
        (GROUP_CORPUS, "holdout"): 2,
        (GROUP_CORPUS, "properties"): 6,
        (GROUP_CORPUS, "assignment"): 4,
        (GROUP_CORPUS, "parser"): 7,
        (LOCAL_CORPUS, "flag_disabled"): 6,
        (LOCAL_CORPUS, "context"): 11,
    }


# The local evaluation files of the contract and the schema of each. The definitions
# feed fixture is the dispatch's test input; its schema refers to the local corpus
# schema by ID.
LOCAL_EVALUATION_SCHEMAS = {
    "local_outcomes.json": "local_outcomes.schema.json",
    LOCAL_CORPUS: "v2_local_evaluation.schema.json",
    "definitions_feed.json": "definitions_feed_fixture.schema.json",
}


@pytest.mark.parametrize("name", list(LOCAL_EVALUATION_SCHEMAS))
def test_a_local_evaluation_file_matches_its_schema(name):
    schemas = [_load(schema) for schema in LOCAL_EVALUATION_SCHEMAS.values()]
    registry: Registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas
    )
    validator = jsonschema.Draft202012Validator(
        _load(LOCAL_EVALUATION_SCHEMAS[name]), registry=registry
    )

    validator.validate(_load(name))


# --- Hash vectors --------------------------------------------------------------------


@pytest.mark.parametrize("vector", HASH_VECTORS["vectors"], ids=lambda v: v["id"])
def test_a_hash_vector_gives_its_exact_binary64_hash(vector):
    # The JSON reader must round the decimal literal correctly, or a boundary case moves.
    assert _binary64_hex(vector["hash01"]) == vector["hash01_binary64_hex"]

    hash01 = v2._hash01(vector["prefix"], vector["identifier"], vector["salt"])

    assert _binary64_hex(hash01) == vector["hash01_binary64_hex"]
    if "identifier_before_truncation" in vector:
        truncated = vector["identifier_before_truncation"][: v2._MAX_IDENTIFIER_LENGTH]
        assert truncated == vector["identifier"]
    for check in vector.get("rollout_checks", []):
        included = v2._in_rollout(check["rollout_percentage"], lambda: hash01)
        assert included is check["included"]
    for check in vector.get("holdout_checks", []):
        member = v2._in_rollout(check["exclusion_percentage"], lambda: hash01)
        assert member is check["member"]
    if "variant_check" in vector:
        variants = _variants(vector["variant_check"]["variants"])
        selected = v2._select_variant(hash01, variants)
        assert selected.key == vector["variant_check"]["selected"]


def _variants(raw: List[Dict[str, Any]]) -> Tuple[v2._Variant, ...]:
    # The vectors name a variant's weight ``rollout_percentage``, as version 1 does.
    return tuple(
        v2._Variant(variant["key"], variant["rollout_percentage"], True)
        for variant in raw
    )


@pytest.mark.parametrize(
    "vector", HASH_VECTORS["threshold_vectors"], ids=lambda v: v["id"]
)
def test_a_threshold_vector_is_included_as_stated(vector):
    def draw() -> float:
        assert not vector.get("short_circuit"), "100 percent must not hash"
        return vector["hash01"]

    included = v2._in_rollout(vector["rollout_percentage"], draw)

    assert included is vector["included"]


@pytest.mark.parametrize(
    "vector", HASH_VECTORS["variant_vectors"], ids=lambda v: v["id"]
)
def test_a_variant_vector_selects_the_stated_variant(vector):
    selected = v2._select_variant(vector["hash01"], _variants(vector["variants"]))

    # Past the last boundary version 1 selects nothing, and version 2 the last variant.
    assert selected.key == vector.get("v2_selected", vector["selected"])


@pytest.mark.parametrize(
    "parity",
    [parity for parity in HASH_VECTORS["seed_parity"] if "v2" in parity],
    ids=lambda parity: parity["id"],
)
def test_a_seed_equal_to_the_flag_key_hashes_the_version_1_input(parity):
    seeded = parity["v2"]
    use = {"": "rollout", "variant": "variant"}[seeded["salt"]]
    if seeded["prefix"] == seeded["seed"]:
        use = "holdout"

    hash01 = v2._draw(use, seeded["seed"], seeded["identifier"])

    assert seeded["prefix"] + seeded["identifier"] + seeded["salt"] == seeded["input"]
    assert hash01 == v2._hash01(seeded["prefix"], seeded["identifier"], seeded["salt"])
    assert hash01 == parity["hash01"]
    assert (seeded["input"] == parity["v1_input"]) is parity["identical_bytes"]


# --- Config fixtures -----------------------------------------------------------------

# The manifest says whether the config schema accepts each config fixture. The vendored
# name of a fixture is the one ``SOURCE.json`` records for its contract path.
MANIFEST = _load("manifest.json")
VENDORED = {
    entry["source_path"]: name for name, entry in _load("SOURCE.json")["files"].items()
}
CONFIG_FIXTURES = [
    {**artifact, "document": _load(VENDORED[artifact["path"]])}
    for artifact in MANIFEST["artifacts"]
    if artifact["kind"] == "fixture"
]
# A group flag with a person filter. The schema cannot reject one, but a reader does.
UNSUPPORTED_CONFIG = "config.valid.group_all_rule_types"

INVALID_CONFIGS = [
    fixture for fixture in CONFIG_FIXTURES if fixture["expected"] == "invalid"
]
VALID_CONFIGS = [
    fixture
    for fixture in CONFIG_FIXTURES
    if fixture["expected"] == "valid" and fixture["fixture_id"] != UNSUPPORTED_CONFIG
]


def _fixture_id(fixture: Mapping[str, Any]) -> str:
    return fixture["fixture_id"]


def _falls_back_to_the_flags_service(outcome: v2._Outcome) -> bool:
    local = _local_outcome(_as_expectation(outcome))
    return local["unresolved_reason"] == "unsupported_definition"


@pytest.mark.parametrize("fixture", INVALID_CONFIGS, ids=_fixture_id)
def test_a_config_the_schema_rejects_is_unsupported(fixture):
    config = v2._parse_config(fixture["document"])

    assert isinstance(config, v2._Unsupported), config
    assert _falls_back_to_the_flags_service(config)


@pytest.mark.parametrize("fixture", VALID_CONFIGS, ids=_fixture_id)
def test_a_config_the_schema_accepts_is_parsed(fixture):
    document = fixture["document"]

    config = v2._parse_config(document)

    assert isinstance(config, v2._Config), config
    assert config.group_type_index == document.get("aggregation_group_type_index")


def test_a_group_config_with_a_person_filter_is_unsupported():
    [fixture] = [
        fixture
        for fixture in CONFIG_FIXTURES
        if fixture["fixture_id"] == UNSUPPORTED_CONFIG
    ]

    config = v2._parse_config(fixture["document"])

    assert fixture["expected"] == "valid"
    assert config == v2._Unsupported("unsupported", "property.type")
    assert _falls_back_to_the_flags_service(config)


def test_the_config_replay_covers_every_config_fixture():
    source = _load("SOURCE.json")
    assert MANIFEST["contract"]["version"] == source["contract_version"]
    # Every vendored config file is a manifest fixture, and every fixture is replayed.
    vendored = {
        path.relative_to(FIXTURES).as_posix()
        for path in (FIXTURES / "config").rglob("*")
        if path.is_file()
    }
    assert vendored == {VENDORED[fixture["path"]] for fixture in CONFIG_FIXTURES}
    assert {fixture["expected"] for fixture in CONFIG_FIXTURES} == {"valid", "invalid"}
    # The valid configs do not include the unsupported one.
    assert (len(INVALID_CONFIGS), len(VALID_CONFIGS)) == (54, 9)


# --- What the corpora do not cover ---------------------------------------------------

RULE_ID = "7f3c2a10-8d4e-4b6a-9c21-5e0f1a2b3c4d"
OTHER_RULE_ID = "2b9d4e61-0c7a-4f35-8e12-6a4b3c2d1e0f"
NOW = datetime.datetime(2025, 6, 15, 12, 0, tzinfo=datetime.timezone.utc)
OSLO = ZoneInfo("Europe/Oslo")


def _targeted(*properties: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    return {
        "id": RULE_ID,
        "rule_type": "targeted_release",
        "targeting": {"properties": list(properties)},
        "value": True,
        **fields,
    }


def _experiment(**fields: Any) -> Dict[str, Any]:
    return {
        "id": RULE_ID,
        "rule_type": "experiment",
        "targeting": {"properties": []},
        "paused": False,
        "rollout_percentage": 100,
        "on_rollout_miss": "continue",
        "assignment_algorithm": "sha1_60_v1",
        "seed": "layout-test",
        "variants": [
            {"key": "control", "weight": 50, "value": False},
            {"key": "test", "weight": 50, "value": True},
        ],
        **fields,
    }


def _filters(*rules: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    return {
        "version": 2,
        "return_type": "boolean",
        "default_value": False,
        "rules": list(rules),
        **fields,
    }


def _holdout(percentage: float) -> Dict[str, Any]:
    return {"seed": "layout-holdout", "exclusion_percentage": percentage}


def _person(key: str, operator: str, value: Any) -> Dict[str, Any]:
    return {"key": key, "type": "person", "operator": operator, "value": value}


def _nested(depth: int) -> Any:
    value: Any = 0
    for _ in range(depth):
        value = [value]
    return value


def _evaluate(
    filters: Any,
    properties: Optional[Dict[str, Any]] = None,
    *,
    identifier: str = "visitor-42",
    complete: bool = True,
    timezone: Optional[datetime.tzinfo] = OSLO,
    active: bool = True,
) -> v2._Outcome:
    context = v2._Context(
        identifier=identifier,
        properties={} if properties is None else properties,
        properties_complete=complete,
        explicit_exact_matching=True,
        timezone=timezone,
        now=NOW,
    )
    return v2._evaluate(v2._parse_config(filters), context, active=active)


def _match(
    operator: str, filter_value: Any, property_value: Any, **options: Any
) -> Any:
    """Whether a person whose ``plan`` is ``property_value`` matches the filter.

    ``True`` or ``False`` for a decided filter. Otherwise the name of what ended the
    evaluation: the reason of an inconclusive result, or the kind of an error or of a
    rejected document.
    """
    filters = _filters(_targeted(_person("plan", operator, filter_value)))
    outcome = _evaluate(filters, {"plan": property_value}, **options)
    if isinstance(outcome, v2._Evaluated):
        return outcome.reason == "targeting_match"
    if isinstance(outcome, v2._Inconclusive):
        return outcome.reason.value
    return outcome.kind


def _document_with(path: List[Any], value: Any) -> Dict[str, Any]:
    """A valid document that uses every part of the format, with one member set."""
    document = _filters(
        _experiment(
            targeting={"properties": [_person("plan", "exact", "pro")]},
        ),
        holdout=_holdout(5),
    )
    target: Any = document
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    return document


RULE = ["rules", 0]
PROPERTY = RULE + ["targeting", "properties", 0]
VARIANT = RULE + ["variants", 0]
HOLDOUT = ["holdout"]


def test_the_document_the_parser_cases_change_is_valid():
    assert isinstance(
        v2._parse_config(_document_with(["default_value"], True)), v2._Config
    )


@pytest.mark.parametrize(
    "path, value, kind",
    [
        # An unknown field at any level.
        (["unknown"], 1, "malformed"),
        (RULE + ["unknown"], 1, "malformed"),
        (RULE + ["targeting", "unknown"], 1, "malformed"),
        (PROPERTY + ["unknown"], 1, "malformed"),
        (VARIANT + ["unknown"], 1, "malformed"),
        (HOLDOUT + ["unknown"], 1, "malformed"),
        # A field of config version 1, or of another rule type.
        (["groups"], [], "malformed"),
        (RULE + ["value"], True, "malformed"),
        # A holdout belongs to the flag, not to a rule.
        (RULE + ["holdout"], _holdout(5), "malformed"),
        # An unknown literal.
        (["return_type"], "integer", "malformed"),
        (RULE + ["rule_type"], "variant_rollout", "malformed"),
        (RULE + ["assignment_algorithm"], "murmur3", "malformed"),
        (RULE + ["on_rollout_miss"], "stop", "malformed"),
        (RULE + ["assign_by"], "group", "malformed"),
        (PROPERTY + ["operator"], "is_like", "malformed"),
        (PROPERTY + ["operator"], "in", "malformed"),
        (PROPERTY + ["operator"], "min", "malformed"),
        (PROPERTY + ["type"], "event", "malformed"),
        # A filter that does not read what the flag is assigned by.
        (PROPERTY + ["type"], "cohort", "unsupported"),
        (PROPERTY + ["type"], "group", "unsupported"),
        (PROPERTY + ["type"], "flag", "unsupported"),
        (["aggregation_group_type_index"], 0, "unsupported"),
        # A config version that is not the number 2.
        (["version"], 3, "unsupported"),
        (["version"], 1, "unsupported"),
        (["version"], "2", "unsupported"),
        (["version"], True, "unsupported"),
        (["version"], None, "unsupported"),
        # A wrong type, or a value out of range.
        (["rules"], {}, "malformed"),
        (RULE + ["id"], RULE_ID.replace("-", ""), "malformed"),
        (RULE + ["paused"], 0, "malformed"),
        (RULE + ["rollout_percentage"], True, "malformed"),
        (RULE + ["rollout_percentage"], 100.5, "malformed"),
        (["default_value"], None, "malformed"),
        (RULE + ["rollout_percentage"], 12.345, "malformed"),
        (RULE + ["rollout_percentage"], float("nan"), "malformed"),
        (RULE + ["seed"], "", "malformed"),
        (RULE + ["seed"], "s" * 401, "malformed"),
        (RULE + ["seed"], "\ud800", "malformed"),
        (RULE + ["description"], None, "malformed"),
        (RULE + ["metadata"], [], "malformed"),
        (RULE + ["metadata"], {"ratio": float("inf")}, "malformed"),
        (RULE + ["metadata"], {"count": 10**400}, "malformed"),
        (RULE + ["metadata"], {"when": NOW}, "malformed"),
        (RULE + ["metadata"], {"nested": _nested(200)}, "malformed"),
        (HOLDOUT, None, "malformed"),
        (RULE + ["variants"], [], "malformed"),
        (VARIANT + ["key"], "con trol", "malformed"),
        (VARIANT + ["value"], 1, "malformed"),
        (PROPERTY + ["key"], "", "malformed"),
        (PROPERTY + ["negation"], "yes", "malformed"),
        (PROPERTY + ["group_type_index"], 0, "malformed"),
        (PROPERTY + ["label"], 7, "malformed"),
        (PROPERTY + ["group_key_names"], {"0": 1}, "malformed"),
    ],
)
def test_the_parser_rejects_the_whole_document(path, value, kind):
    outcome = _evaluate(_document_with(path, value), {"plan": "pro"})

    assert isinstance(outcome, v2._Unsupported)
    assert outcome.kind == kind


def _group_document_with(path: List[Any], value: Any) -> Dict[str, Any]:
    """The same document for a flag that is assigned by group type 1."""
    document = _document_with(PROPERTY + ["type"], "group")
    document["aggregation_group_type_index"] = 1
    document["rules"][0]["targeting"]["properties"][0]["group_type_index"] = 1
    target: Any = document
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    return document


@pytest.mark.parametrize(
    "path, value, kind",
    [
        # The group corpus has the operator ``in`` and the other filters that do not
        # read the flag's group.
        (PROPERTY + ["type"], "flag", "unsupported"),
        (PROPERTY + ["operator"], "not_in", "unsupported"),
        (PROPERTY + ["operator"], "flag_evaluates_to", "unsupported"),
        (PROPERTY + ["operator"], "is_like", "malformed"),
        (PROPERTY + ["group_type_index"], None, "unsupported"),
        (PROPERTY + ["group_type_index"], 0.5, "malformed"),
        (PROPERTY + ["group_type_index"], "1", "malformed"),
        (PROPERTY + ["group_type_index"], True, "malformed"),
        (["aggregation_group_type_index"], None, "malformed"),
        (["aggregation_group_type_index"], 0.5, "malformed"),
        (["aggregation_group_type_index"], "1", "malformed"),
        (["aggregation_group_type_index"], True, "malformed"),
        (RULE + ["assign_by"], None, "malformed"),
    ],
)
def test_the_parser_rejects_the_whole_document_of_a_group_flag(path, value, kind):
    config = v2._parse_config(_group_document_with(path, value))

    assert isinstance(config, v2._Unsupported)
    assert config.kind == kind


@pytest.mark.parametrize(
    "path",
    [["aggregation_group_type_index"], PROPERTY + ["group_type_index"]],
    ids=["flag", "filter"],
)
def test_a_group_type_index_with_a_zero_fraction_is_an_integer(path):
    config = v2._parse_config(_group_document_with(path, 1.0))

    assert isinstance(config, v2._Config)
    # As text, so that 1.0 differs from 1: the mapping's keys are the text of integers.
    assert str(config.group_type_index) == "1"


@pytest.mark.parametrize(
    "path, value",
    [
        (["version"], 2.0),
        (RULE + ["description"], "Layout test"),
        (RULE + ["metadata"], {"owner": {"team": ["growth"]}, "nested": _nested(50)}),
        (RULE + ["assign_by"], "person"),
        (RULE + ["rollout_percentage"], 33.33),
        (PROPERTY + ["negation"], None),
        (PROPERTY + ["group_type_index"], None),
        (PROPERTY + ["label"], "Plan"),
        (PROPERTY + ["cohort_name"], None),
        (PROPERTY + ["group_key_names"], {"0": "Acme"}),
    ],
)
def test_the_parser_reads_every_optional_member(path, value):
    assert isinstance(v2._parse_config(_document_with(path, value)), v2._Config)


@pytest.mark.parametrize(
    "return_type, value",
    [("string", "compact"), ("number", 24), ("object", {"layout": "grid"})],
)
def test_a_flag_that_is_not_boolean_may_have_a_null_default(return_type, value):
    # A boolean flag may not: the parser rejects its document at ``default_value``.
    filters = _filters(
        _targeted(value=value), return_type=return_type, default_value=None
    )

    assert isinstance(v2._parse_config(filters), v2._Config)


@pytest.mark.parametrize("filters", [None, [], "{}", 2])
def test_a_document_that_is_not_an_object_is_malformed(filters):
    assert v2._parse_config(filters) == v2._Unsupported("malformed", "filters")


def test_rule_ids_are_unique_whatever_their_letter_case():
    upper = _targeted(id=RULE_ID.upper())

    duplicate = v2._parse_config(_filters(_targeted(), upper))
    outcome = _evaluate(_filters(upper))

    assert duplicate == v2._Unsupported("malformed", "rule.id")
    assert isinstance(outcome, v2._Evaluated) and outcome.rule_id == RULE_ID


@pytest.mark.parametrize(
    "field, document",
    [
        ("rules", _filters(*[_targeted()] * 101)),
        ("properties", _filters(_targeted(*[_person("plan", "is_set", None)] * 101))),
        ("variants", _filters(_experiment(variants=[{}] * 21))),
    ],
)
def test_a_document_over_a_count_limit_is_malformed(field, document):
    assert v2._parse_config(document) == v2._Unsupported("malformed", field)


# A filter without a ``value`` member.
MISSING = object()


def _plan(operator: Optional[str], value: Any) -> Dict[str, Any]:
    """A filter on ``plan``. ``None`` leaves the operator out, ``MISSING`` the value."""
    prop: Dict[str, Any] = {"key": "plan", "type": "person"}
    if operator is not None:
        prop["operator"] = operator
    if value is not MISSING:
        prop["value"] = value
    return prop


@pytest.mark.parametrize(
    "operator, value",
    [
        # A number, also in a list or without an operator: the flags service compares
        # its text, and the text depends on how the document spells the number.
        ("exact", 7),
        ("is_not", 7.0),
        ("exact", 2**64 - 1),
        ("exact", ["blue", 7]),
        (None, 7),
        # An object or a nested list, whose text depends on the language.
        ("exact", {"color": "blue"}),
        ("exact", ["blue", ["7"]]),
        # No value, which the flags service reads as no match.
        ("is_not", None),
        ("exact", MISSING),
        (None, None),
        # An empty list, which the flags service reads as a test that the property is
        # true.
        ("exact", []),
        # Not a string, for an operator that reads one.
        ("icontains", True),
        ("icontains", ["a"]),
        ("not_starts_with", 7),
        ("regex", 5),
        ("not_regex", None),
        ("semver_eq", 3),
        ("semver_tilde", MISSING),
        ("is_date_after", 1704067200),
        # Not a list of strings.
        ("icontains_multi", "a"),
        ("icontains_multi", [1, True]),
        ("not_icontains_multi", ["pro", None]),
        ("icontains_multi", MISSING),
        # Neither a number nor a string.
        ("gt", True),
        ("gte", ["5"]),
        ("lt", {"value": 5}),
        ("gt", None),
        ("lte", MISSING),
        # A string that is not a finite decimal number, though ``float`` reads some.
        ("gt", "abc"),
        ("gt", ""),
        ("lt", "Infinity"),
        ("lt", "-inf"),
        ("gte", "nan"),
        ("lt", "1e999"),
        ("gt", " 7"),
        ("gt", "7\n"),
        ("gte", "1_000"),
        ("lte", "0x10"),
        # An Arabic-Indic seven, which ``float`` reads, and "inf" with a dotless i.
        ("lte", "\u0667"),
        ("lt", "\u0131nf"),
    ],
)
def test_a_filter_value_of_a_shape_its_operator_does_not_read_is_malformed(
    operator, value
):
    outcome = _evaluate(_filters(_targeted(_plan(operator, value))), {"plan": "7"})

    assert outcome == v2._Unsupported("malformed", "property.value")
    # A local evaluator falls back to the flags service.
    local = _local_outcome(_as_expectation(outcome))
    assert local["unresolved_reason"] == "unsupported_definition"


@pytest.mark.parametrize(
    "operator, value, property_value",
    [
        ("exact", "7", "7"),
        (None, "7", "7"),
        ("exact", True, "true"),
        ("is_not", ["7.0", "1e2", True], "7"),
        ("exact", ["blue", False], False),
        ("icontains", "7", "a7"),
        ("icontains_multi", ["4", "2"], 42),
        ("not_icontains_multi", [], "pro"),
        ("gte", 7, "7"),
        ("lt", "100", 7),
        ("gt", "7", 8),
        ("lt", "-1.5", "-2"),
        ("gte", "+5", 5),
        ("lte", ".5", "0.5"),
        ("lte", "5.", 5),
        ("gte", "07", 7),
        ("gt", "1E-3", 0.01),
        ("semver_gte", "3.8.0", "3.9.0"),
        ("is_date_after", "2024-01-01", "2025-01-01"),
        # The presence operators ignore the value, so any value or none is valid.
        ("is_set", 7, "pro"),
        ("is_set", {"any": ["value"]}, "pro"),
        ("is_set", MISSING, "pro"),
    ],
)
def test_a_filter_value_of_the_shape_its_operator_reads_is_evaluated(
    operator, value, property_value
):
    filters = _filters(_targeted(_plan(operator, value)))

    outcome = _evaluate(filters, {"plan": property_value})

    assert isinstance(outcome, v2._Evaluated)
    assert outcome.reason == "targeting_match"


@pytest.mark.parametrize(
    "operator, value",
    [
        ("semver_eq", "v1.2.3"),
        ("semver_eq", "1.2.3+build"),
        ("semver_eq", "1.0.0-rc.01"),
        ("semver_eq", "1.x"),
        ("semver_eq", "18446744073709551616.0.0"),
        ("semver_wildcard", "*"),
        ("semver_wildcard", "1.*.3"),
    ],
)
def test_a_filter_value_its_operator_cannot_use_is_malformed(operator, value):
    assert _match(operator, value, "pro") == "malformed"


@pytest.mark.parametrize(
    "value",
    [
        "2025-06-15T12:00:00",
        "2025-06-15 12:00:00 UTC",
        "2025-06-15T12:00:00+25:00",
        "2025-02-30",
        "June 15, 2025",
        "1704067200",
        "10000d",
        "3x",
    ],
)
def test_a_date_filter_the_evaluator_cannot_resolve_is_unsupported(value):
    assert _match("is_date_after", value, "2025-06-15") == "unsupported"


def test_an_absent_or_null_operator_is_exact():
    absent = {"key": "plan", "type": "person", "value": "pro"}

    for prop in (absent, {**absent, "operator": None}):
        outcome = _evaluate(_filters(_targeted(prop)), {"plan": "PRO"})

        assert isinstance(outcome, v2._Evaluated)
        assert outcome.reason == "targeting_match"


def test_an_inactive_flag_has_no_value_whatever_its_version_2_document_holds():
    disabled = v2._Evaluated(None, "flag_disabled")
    unknown_rule_field = _filters({**_targeted(), "schedule": "weekdays"})

    assert _evaluate(_filters(_targeted()), active=False) == disabled
    assert _evaluate(_filters(holdout=_holdout(100)), active=False) == disabled
    assert _evaluate(unknown_rule_field, active=False) == disabled


@pytest.mark.parametrize("version", [3, "2", None, True, 0], ids=repr)
def test_an_inactive_flag_of_another_config_version_is_unsupported(version):
    # Only a version 2 document makes the flag a disabled version 2 flag.
    unsupported = v2._Unsupported("unsupported", "version")

    assert _evaluate(_filters(version=version), active=False) == unsupported


def test_an_inconclusive_rule_stops_the_evaluation_before_a_later_rule():
    first = _targeted(_person("plan", "exact", "pro"))
    filters = _filters(first, _targeted(id=OTHER_RULE_ID))

    outcome = _evaluate(filters, {"country": "NO"}, complete=False)

    assert isinstance(outcome, v2._Inconclusive)
    assert outcome.reason is UnresolvedFlagReason.MISSING_CONTEXT


def test_an_earlier_terminal_rule_hides_a_later_rule_that_cannot_be_decided():
    later = _targeted(_person("plan", "exact", "pro"), id=OTHER_RULE_ID)

    outcome = _evaluate(_filters(_targeted(), later), complete=False)

    assert outcome == v2._Evaluated(
        True, "targeting_match", RULE_ID, "targeted_release", 0
    )


def test_an_identifier_that_is_not_unicode_text_is_inconclusive_when_hashed():
    hashed = _evaluate(
        _filters(_experiment(rollout_percentage=50)), identifier="\ud800"
    )
    not_hashed = _evaluate(_filters(_targeted()), identifier="\ud800")

    assert isinstance(hashed, v2._Inconclusive)
    assert hashed.reason is UnresolvedFlagReason.MISSING_CONTEXT
    assert isinstance(not_hashed, v2._Evaluated)


PERCENTAGE_ROLLOUT = {
    **_targeted(),
    "rule_type": "percentage_rollout",
    "rollout_percentage": 50,
    "on_rollout_miss": "continue",
    "assignment_algorithm": "sha1_60_v1",
    "seed": "layout-rollout",
}


@pytest.mark.parametrize(
    "filters",
    [
        _filters(_experiment(rollout_percentage=50)),
        _filters(PERCENTAGE_ROLLOUT),
        # The rule alone would decide without a hash.
        _filters(_targeted(), holdout=_holdout(10)),
    ],
    ids=["experiment", "percentage_rollout", "holdout"],
)
@pytest.mark.parametrize(
    "identifier",
    ["a" * 199 + "\ud800", "a" * 200 + "\ud800"],
    ids=["before_the_truncation", "past_the_truncation"],
)
def test_a_lone_surrogate_anywhere_in_the_identifier_is_inconclusive_when_hashed(
    filters, identifier
):
    # The flags service rejects a request whose identifier has a lone surrogate, before
    # it cuts the identifier to the characters it hashes.
    hashed = _evaluate(filters, identifier=identifier)
    not_hashed = _evaluate(_filters(_targeted()), identifier=identifier)

    assert isinstance(hashed, v2._Inconclusive)
    assert hashed.reason is UnresolvedFlagReason.MISSING_CONTEXT
    assert isinstance(not_hashed, v2._Evaluated)


@pytest.mark.parametrize(
    "now, timezone",
    [
        (
            datetime.datetime(9999, 12, 31, 23, 59, 59, 999999, datetime.timezone.utc),
            ZoneInfo("Europe/Oslo"),
        ),
        (
            datetime.datetime(1, 1, 1, tzinfo=datetime.timezone.utc),
            ZoneInfo("America/New_York"),
        ),
    ],
    ids=["after_the_last_wall_clock", "before_the_first_wall_clock"],
)
def test_a_relative_date_from_a_clock_past_the_wall_clock_limits_is_inconclusive(
    now, timezone
):
    # The time is within one UTC offset of the datetime limits, so it has no wall clock
    # in the project's timezone to count back from.
    config = v2._parse_config(
        _filters(_targeted(_person("seen", "is_date_after", "-7d")))
    )
    context = v2._Context(
        "visitor-42", {"seen": "2025-06-15"}, True, True, timezone, now=now
    )

    outcome = v2._evaluate(config, context)

    assert isinstance(outcome, v2._Inconclusive)
    assert outcome.reason is UnresolvedFlagReason.MISSING_CONTEXT


def test_an_object_value_is_returned_as_configured():
    layout = {"columns": 2, "panels": [{"id": "a", "ratio": 0.5}], "title": None}
    filters = _filters(
        _targeted(value=layout), return_type="object", default_value=None
    )

    outcome = _evaluate(filters)

    assert isinstance(outcome, v2._Evaluated) and outcome.value == layout


@pytest.mark.parametrize(
    "operator, filter_value, property_value, expected",
    [
        # A property value is compared as the JSON text the flags service sees.
        ("exact", "null", None, True),
        ("exact", ["1.5", "2"], 1.5, True),
        ("is_not", "true", True, False),
        ("icontains", "ul", None, True),
        ("icontains_multi", ["x", "RO"], "pro", True),
        ("not_icontains_multi", ["x", "RO"], "pro", False),
        ("icontains_multi", [], "pro", False),
        ("starts_with", "pro", "pro\U0001f600", True),
        # A property integer within 64 bits is read as itself.
        ("exact", "18446744073709551615", 2**64 - 1, True),
        ("exact", "-9223372036854775808", -(2**63), True),
        ("regex", "^nu", None, True),
        ("regex", "", "anything", True),
    ],
)
def test_a_text_operator_compares_json_text(
    operator, filter_value, property_value, expected
):
    assert _match(operator, filter_value, property_value) == expected


FILTER_VALUES = {
    **dict.fromkeys(v2._NUMBER_COMPARISONS, "5"),
    "icontains_multi": ["pro"],
    "not_icontains_multi": ["pro"],
    "is_date_exact": "2025-06-15",
    "is_date_after": "2025-06-15",
    "is_date_before": "2025-06-15",
}


@pytest.mark.parametrize("operator", sorted(v2._OPERATORS))
def test_only_a_negative_operator_matches_a_person_without_the_property(operator):
    filter_value = FILTER_VALUES.get(operator, "1.2.3")
    filters = _filters(_targeted(_person("plan", operator, filter_value)))

    outcome = _evaluate(filters, {})

    negative = operator in v2._OPERATORS_MATCHING_ABSENCE or operator == "is_not_set"
    assert isinstance(outcome, v2._Evaluated)
    assert (outcome.reason == "targeting_match") is negative


@pytest.mark.parametrize(
    "group_properties, reason",
    [
        ({"company": {}}, "targeting_match"),
        # No map of the group is not a complete one.
        ({"company": None}, UnresolvedFlagReason.MISSING_CONTEXT),
        ({"workspace": {}}, UnresolvedFlagReason.MISSING_CONTEXT),
    ],
    ids=["empty", "none", "another_group_type"],
)
def test_only_a_map_of_the_flags_own_group_can_be_complete(group_properties, reason):
    prop = {**_person("plan", "is_not_set", None), "type": "group"}
    rule = _targeted({**prop, "group_type_index": 0})
    context = v2._Context(
        identifier="visitor-42",
        properties={},
        properties_complete=True,
        explicit_exact_matching=True,
        groups=v2._Groups(
            types={"0": "company"},
            keys={"company": "acme"},
            properties=group_properties,
            properties_complete=True,
        ),
    )

    outcome = v2._evaluate(
        v2._parse_config(_filters(rule, aggregation_group_type_index=0)), context
    )

    assert isinstance(outcome, (v2._Evaluated, v2._Inconclusive))
    assert outcome.reason == reason


def test_an_invalid_pattern_is_an_error_for_a_person_without_the_property():
    filters = _filters(_targeted(_person("plan", "not_regex", "[")))

    assert _evaluate(filters, {}) == v2._EvaluationError(
        "invalid_regex", "The pattern for 'plan' is not valid"
    )


def test_a_pattern_python_cannot_run_like_the_flags_service_is_inconclusive():
    assert _match("regex", r"(?<=pre)mium", "premium") == "unsupported_definition"


@pytest.mark.parametrize("operator", ["regex", "not_regex"])
@pytest.mark.parametrize(
    "pattern, property_value",
    [
        (r"^\d+$", "١٢٣"),
        ("^é+$", "é"),
        (r"\w{210}", "a"),
        (r"(?:^a)*b", "b"),
        (r"^(a|a)+$", "aab"),
    ],
)
def test_a_pattern_outside_the_portable_regex_subset_is_inconclusive(
    operator, pattern, property_value
):
    assert _match(operator, pattern, property_value) == "unsupported_definition"


def test_a_pattern_too_large_for_the_flags_service_is_inconclusive_without_the_property():
    # The flags service cannot compile it, so it does not decide the predicate either.
    filters = _filters(_targeted(_person("plan", "not_regex", r"\w{210}")))

    outcome = _evaluate(filters, {})

    assert isinstance(outcome, v2._Inconclusive)
    assert outcome.reason is UnresolvedFlagReason.UNSUPPORTED_DEFINITION


@pytest.mark.parametrize(
    "operator, filter_value, property_value, expected",
    [
        ("gt", "5", "6", True),
        ("gt", 5, "6.0e0", True),
        ("lte", 0.1, ".1", True),
        ("lt", 5, "-inf", True),
        ("gt", 5, "Infinity", True),
        ("gte", 5, "nan", False),
        ("lte", 5, "NaN", False),
        ("gt", 5, True, "invalid_property"),
        ("gt", 5, "six", "invalid_property"),
        ("gt", 5, " 6", "invalid_property"),
        ("gt", 5, "6_0", "invalid_property"),
        ("gt", 5, "0x10", "invalid_property"),
        ("gt", 5, [6], "invalid_property"),
        ("gt", "five", 6, "malformed"),
    ],
)
def test_a_number_operator_reads_numbers_like_the_flags_service(
    operator, filter_value, property_value, expected
):
    assert _match(operator, filter_value, property_value) == expected


@pytest.mark.parametrize("property_value", ["\u0131nf", "\u0130nf"])
def test_a_word_with_a_letter_that_case_folds_to_i_is_not_a_number(property_value):
    # Python's case-insensitive matching folds a dotless or dotted i to "i", but
    # ``float`` does not read the word. The ASCII spelling is still infinity.
    assert _match("gt", 5, property_value) == "invalid_property"
    assert _match("is_date_after", "2025-06-15", property_value) is False
    assert _match("gt", 5, "INF") is True


# Many digits and then a character that ends the number. A pattern whose digit
# quantifiers overlap backtracks over this in quadratic time.
LONG_DIGITS = "1" * 100_000 + "x"


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "operator, filter_value, property_value, expected",
    [
        pytest.param("gt", 5, LONG_DIGITS, "invalid_property", id="gt-property"),
        pytest.param("gt", LONG_DIGITS, 6, "malformed", id="gt-filter"),
        pytest.param(
            "is_date_after", "2025-06-15", LONG_DIGITS, "missing_context", id="date"
        ),
    ],
)
def test_a_long_string_that_is_not_a_number_is_read_in_linear_time(
    operator, filter_value, property_value, expected
):
    assert _match(operator, filter_value, property_value) == expected


@pytest.mark.parametrize(
    "operator, filter_value, property_value",
    [
        ("gt", 5, float("nan")),
        ("gt", 5, float("inf")),
        ("gt", 5, 10**400),
        ("gt", 5, NOW),
        ("is_date_after", "2025-06-15", float("nan")),
        ("is_date_after", "2025-06-15", NOW),
        ("semver_gt", "1.2.3", float("inf")),
        ("exact", "pro", NOW),
        ("icontains", "pro", float("nan")),
        ("icontains_multi", ["pro"], NOW),
        ("regex", "pro", NOW),
        # An integer beyond binary64, also one too long for Python to write out.
        pytest.param("exact", "pro", 10**400, id="exact-400-digits"),
        pytest.param("exact", "pro", 10**5000, id="exact-5000-digits"),
        pytest.param("icontains", "pro", 10**5000, id="icontains-5000-digits"),
        pytest.param("regex", "pro", 10**5000, id="regex-5000-digits"),
        pytest.param("semver_eq", "1.2.3", 10**5000, id="semver-5000-digits"),
        # An integer outside the 64 bits the flags service reads from a request.
        pytest.param("exact", "100000000000000000000", 10**20, id="exact-above-u64"),
        pytest.param("gt", 5, 2**64, id="gt-above-u64"),
        pytest.param("semver_eq", "1.2.3", 2**64, id="semver-above-u64"),
        pytest.param("exact", "pro", [-(2**63) - 1], id="exact-below-i64"),
        # Nesting deeper than a JSON reader reads, and than Python recurses.
        pytest.param("exact", "pro", _nested(1500), id="exact-nested"),
        pytest.param("icontains", "pro", _nested(1500), id="icontains-nested"),
        pytest.param("semver_eq", "1.2.3", _nested(1500), id="semver-nested"),
        pytest.param("gt", 5, _nested(1500), id="gt-nested"),
        pytest.param("is_date_after", "2025-06-15", _nested(1500), id="date-nested"),
        # A lone surrogate, in a string or an object key, which the flags service
        # cannot decode.
        pytest.param("starts_with", "pro", "pro\ud800", id="starts-with-surrogate"),
        pytest.param("icontains", "pro", ["pro\udc00"], id="icontains-surrogate"),
        pytest.param("icontains", "pro", {"\ud800": "pro"}, id="key-surrogate"),
        pytest.param("not_icontains_multi", ["x"], "\ud800", id="multi-surrogate"),
        pytest.param("semver_eq", "1.2.3", "1.2.3\ud800", id="semver-surrogate"),
        pytest.param("gt", 5, "6\ud800", id="gt-surrogate"),
        pytest.param("is_date_after", "2025-06-15", "\ud800", id="date-surrogate"),
        # A value or an object key that is not JSON, at any depth.
        pytest.param("exact", "pro", Decimal("1.5"), id="exact-decimal"),
        pytest.param(
            "is_date_after", "2025-06-15", [Decimal("1.5")], id="date-nested-decimal"
        ),
        pytest.param("gt", 5, [object()], id="gt-nested-object"),
        pytest.param("icontains", "pro", [NOW], id="icontains-nested-datetime"),
        pytest.param("exact", "pro", [(1, 2)], id="exact-nested-tuple"),
        pytest.param(
            "is_date_before", "2025-06-15", {(1, 2): "a"}, id="date-tuple-key"
        ),
        pytest.param("icontains", "pro", {"a": {1: "pro"}}, id="icontains-integer-key"),
        pytest.param(
            "semver_eq", "1.2.3", {"v": Decimal("1")}, id="semver-nested-decimal"
        ),
    ],
)
def test_a_property_value_json_cannot_carry_is_inconclusive(
    operator, filter_value, property_value
):
    assert _match(operator, filter_value, property_value) == "missing_context"


def test_a_negated_filter_on_a_value_json_cannot_carry_is_inconclusive():
    filters = _filters(
        _targeted(
            {
                **_person("seen", "is_date_after", "2025-06-15T00:00:00Z"),
                "negation": True,
            }
        )
    )
    context = v2._Context("user-1", {"seen": [Decimal("1.5")]}, True, True)
    outcome = v2._evaluate(v2._parse_config(filters), context)
    assert isinstance(outcome, v2._Inconclusive)
    assert outcome.reason is UnresolvedFlagReason.MISSING_CONTEXT


@pytest.mark.parametrize(
    "operator, filter_value, property_value, expected",
    [
        # Leading zeros, a missing patch number and one leading "v" are read.
        ("semver_eq", "3.8.0", "v03.08", True),
        ("semver_eq", "3.8.0", 3.8, True),
        ("semver_eq", "3.8.0", " 3.8.0\n", True),
        ("semver_eq", "3.8.0", "V3.8.0", False),
        ("semver_eq", "3.8.0", "3.8.0.1", False),
        ("semver_neq", "3.8.0", "not a version", False),
        # A pre-release sorts below its release, and its parts sort one by one.
        ("semver_lt", "1.0.0", "1.0.0-rc.1", True),
        ("semver_gt", "1.0.0-alpha", "1.0.0-alpha.1", True),
        ("semver_gt", "1.0.0-alpha.9", "1.0.0-alpha.10", True),
        ("semver_gt", "1.0.0-1", "1.0.0-alpha", True),
        ("semver_eq", "1.0.0-rc.1", "1.0.0-rc.1", True),
        # Build metadata takes part in the comparison.
        ("semver_eq", "1.0.0", "1.0.0+build.5", False),
        ("semver_gt", "1.0.0", "1.0.0+build.5", True),
        ("semver_gt", "1.0.0-rc+7", "1.0.0-rc+10", True),
        # A tilde range keeps the minor number.
        ("semver_tilde", "1.2.3", "1.2.9", True),
        ("semver_tilde", "1.2.3", "1.2.2", False),
        ("semver_tilde", "1.2.3", "1.3.0", False),
        ("semver_tilde", "1.2", "1.2.0", True),
        # A caret range keeps the leftmost number that is not zero.
        ("semver_caret", "1.2.3", "1.9.0", True),
        ("semver_caret", "1.2.3", "1.2.2", False),
        ("semver_caret", "1.2.3", "2.0.0", False),
        ("semver_caret", "0.2.3", "0.2.9", True),
        ("semver_caret", "0.2.3", "0.3.0", False),
        ("semver_caret", "0.0.3", "0.0.3", True),
        ("semver_caret", "0.0.3", "0.0.4", False),
        # A range matches a pre-release only of the version it names one for.
        ("semver_caret", "1.2.3", "1.3.0-rc.1", False),
        ("semver_caret", "1.2.3-rc.1", "1.2.3-rc.2", True),
        ("semver_caret", "1.2.3-rc.2", "1.2.3-rc.1", False),
        ("semver_caret", "1.2.3-rc.1", "1.2.4-rc.1", False),
        ("semver_tilde", "1.2.3-rc.1", "1.2.3", True),
        # A wildcard fixes the numbers before the first "*".
        ("semver_wildcard", "1.*", "1.9.9", True),
        ("semver_wildcard", "1.*", "2.0.0", False),
        ("semver_wildcard", "1.*.*", "1.0.0", True),
        ("semver_wildcard", "01.02.*", "1.2.7", True),
        ("semver_wildcard", "1.2.*", "1.3.0", False),
        ("semver_wildcard", "1.2.*", "1.2.3-rc.1", False),
        # Without a "*" the value reads as a caret range.
        ("semver_wildcard", "1.2.3", "1.4.0", True),
        ("semver_wildcard", "1.2", "1.1.0", False),
        ("semver_wildcard", "0.2", "0.3.0", False),
        ("semver_wildcard", "1", "1.0.0", True),
        # The format admits these values, but they are not ranges.
        ("semver_wildcard", "1.2.3.*", "1.2.3", "invalid_property"),
        ("semver_wildcard", "1.2-rc.*", "1.2.0", "invalid_property"),
        # After a pre-release the "*" is not a wildcard but the letter "x".
        ("semver_wildcard", "1.2.3-rc.*", "1.2.3-rc.x", True),
        ("semver_wildcard", "1.2.3-rc.*", "1.2.3-rc.w", False),
        ("semver_wildcard", "1.2.3-rc.*", "1.4.0", True),
        ("semver_wildcard", "1.2.3.*", "not a version", False),
    ],
)
def test_a_semver_operator_orders_versions_like_the_flags_service(
    operator, filter_value, property_value, expected
):
    assert _match(operator, filter_value, property_value) == expected


@pytest.mark.parametrize(
    "operator, filter_value, property_value, expected",
    [
        # Nanoseconds are compared.
        (
            "is_date_after",
            "2025-06-15T12:00:00Z",
            "2025-06-15T12:00:00.000000001Z",
            True,
        ),
        ("is_date_exact", "2025-06-15T12:00:00.5Z", "2025-06-15T12:00:00.500Z", True),
        # A date and time without an offset is a wall clock in the project's timezone.
        ("is_date_exact", "2025-06-15 14:00", "2025-06-15T12:00:00Z", True),
        ("is_date_exact", "2025-06-15 14:00:00.25", "2025-06-15T14:00:00.250", True),
        ("is_date_exact", "2025-06-15", "2025-06-14T22:00:00+00:00", True),
        ("is_date_exact", "2025-06-15T12:00:00-03:30", "2025-06-15T15:30:00Z", True),
        # A number is Unix epoch seconds. The fraction of a negative number is dropped.
        ("is_date_exact", "2025-06-15T12:00:00.5Z", 1749988800.5, True),
        ("is_date_exact", "1969-12-31T23:59:58Z", -1.5, True),
        ("is_date_exact", "1970-01-01T00:00:00Z", "0", True),
        ("is_date_before", "2025-06-15", "1e9", True),
        # A property can hold a relative date too.
        ("is_date_exact", "-1d", "1d", True),
        ("is_date_exact", "-2m", "2025-04-15T12:00:00Z", True),
        # A wall clock in a spring-forward gap is no instant.
        ("is_date_exact", "2025-03-30 02:30:00", "2025-03-30T02:30:00", False),
        ("is_date_before", "2026-01-01", "2025-03-30T02:30:00", False),
        # A wall clock that repeats means its first instant.
        ("is_date_exact", "2025-10-26 02:30:00", "2025-10-26T00:30:00Z", True),
        # Not a date at all.
        ("is_date_before", "2026-01-01", "soon", False),
        ("is_date_before", "2026-01-01", True, False),
        ("is_date_before", "2026-01-01", None, False),
        ("is_date_before", "2026-01-01", ["2025-06-15"], False),
        # A form or a range that only the flags service resolves.
        ("is_date_before", "2026-01-01", "15/06/2025", "missing_context"),
        ("is_date_before", "2026-01-01", "2025-06-15T12:00:00+0200", "missing_context"),
        ("is_date_before", "2026-01-01", "2025-06-15t12:00:00z", "missing_context"),
        ("is_date_before", "2026-01-01", "2025-06-31", "missing_context"),
        ("is_date_before", "2026-01-01", "2025-06-15T23:59:60Z", "missing_context"),
        ("is_date_before", "2026-01-01", "99999d", "missing_context"),
        ("is_date_before", "2026-01-01", 1e12, "missing_context"),
        ("is_date_before", "2026-01-01", 0.9999999999, "missing_context"),
        ("is_date_after", "-2025y", "2025-06-15", "missing_context"),
    ],
)
def test_a_date_operator_compares_instants_like_the_flags_service(
    operator, filter_value, property_value, expected
):
    assert _match(operator, filter_value, property_value) == expected


@pytest.mark.parametrize(
    "filter_value, property_value, expected",
    [
        ("2025-06-15T12:00:00Z", "2025-06-15T14:00:00+02:00", True),
        ("2025-06-15T12:00:00Z", 1749988800, True),
        ("2025-06-15", "2025-06-15T00:00:00Z", "missing_context"),
        ("2025-06-15T12:00:00Z", "2025-06-15 12:00:00", "missing_context"),
        ("-1d", "2025-06-14T12:00:00Z", "missing_context"),
    ],
)
def test_a_date_that_needs_the_project_timezone_is_inconclusive_without_it(
    filter_value, property_value, expected
):
    result = _match("is_date_exact", filter_value, property_value, timezone=None)

    assert result == expected


def test_a_relative_date_counts_back_from_the_current_time_by_default():
    config = v2._parse_config(
        _filters(_targeted(_person("seen", "is_date_after", "-1h")))
    )
    # UTC has no skipped hour, so the hour before now always exists.
    utc = datetime.timezone.utc
    now = int(datetime.datetime.now(utc).timestamp())

    def evaluate(seen: int) -> v2._Outcome:
        context = v2._Context("visitor-42", {"seen": seen}, True, True, utc)
        return v2._evaluate(config, context)

    assert evaluate(now) == v2._Evaluated(
        True, "targeting_match", RULE_ID, "targeted_release", 0
    )
    assert evaluate(now - 7200) == v2._Evaluated(False, "no_rule_match")


def test_every_relative_date_of_one_evaluation_counts_back_from_the_same_time(
    monkeypatch,
):
    seconds = itertools.count()

    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            # Each read of the clock is one second after the read before it.
            return NOW + datetime.timedelta(seconds=next(seconds))

    clock = types.SimpleNamespace(**{**vars(datetime), "datetime": Clock})
    monkeypatch.setattr(v2, "datetime", clock)
    config = v2._parse_config(
        _filters(_targeted(_person("seen", "is_date_exact", "-1d")))
    )
    utc = datetime.timezone.utc
    context = v2._Context("visitor-42", {"seen": "1d"}, True, True, utc)

    assert v2._evaluate(config, context) == v2._Evaluated(
        True, "targeting_match", RULE_ID, "targeted_release", 0
    )


def _hashes_drawn(
    filters: Dict[str, Any], identifier: str
) -> List[Tuple[str, str, str]]:
    """The hashes an evaluation draws, when every hash is 0.25."""
    drawn: List[Tuple[str, str, str]] = []

    def draw(use: str, seed: str, subject: str) -> float:
        drawn.append((use, seed, subject))
        return 0.25

    context = v2._Context(identifier, {}, True, True)
    v2._evaluate_with_hash(v2._parse_config(filters), context, draw)
    return drawn


def test_the_holdout_hash_is_drawn_once_before_the_hashes_of_each_rule():
    missed = {**PERCENTAGE_ROLLOUT, "id": OTHER_RULE_ID, "rollout_percentage": 10}
    filters = _filters(missed, _experiment(rollout_percentage=50), holdout=_holdout(10))

    drawn = _hashes_drawn(filters, "v" * 250)

    assert drawn == [
        ("holdout", "layout-holdout", "v" * 200),
        ("rollout", "layout-rollout", "v" * 200),
        ("rollout", "layout-test", "v" * 200),
        ("variant", "layout-test", "v" * 200),
    ]


def test_a_full_percentage_and_an_empty_identifier_are_decided_without_a_hash():
    held_out = _filters(_experiment(), holdout=_holdout(100))
    below_full = _filters(_experiment(rollout_percentage=50), holdout=_holdout(10))

    assert _hashes_drawn(held_out, "visitor-42") == []
    assert _hashes_drawn(below_full, "") == []
    assert _hashes_drawn(_filters(_experiment()), "visitor-42") == [
        ("variant", "layout-test", "visitor-42")
    ]
