import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reflag._internal.compatibility import (
    canonical_key,
    copy_json,
    flatten_context,
    hash_int,
    number_string,
    parse_date,
    parse_number,
)
from reflag._internal.definitions import prepare_collection
from reflag._internal.evaluation import Evaluator

FIXTURE = json.loads((Path(__file__).parent / "fixtures/evaluator-v2-parity.json").read_text())
NOW = datetime(2026, 11, 14, 12, tzinfo=UTC)
# Reviewed deterministic-ISO exceptions, not a blanket exemption for date operators.
DATE_EXCEPTIONS = {
    (0, "count", "42"),
    (1, "count", "7.5"),
    (1, "nested.deep", "1"),
    (2, "name", " 12 "),
}
DATE_OPS = {"AFTER", "BEFORE", "DATE_AFTER", "DATE_BEFORE"}
CASES = []
for suite in FIXTURE["suites"]:
    evaluator = Evaluator(suite["collection"])
    for position, case in enumerate(suite["cases"]):
        all_flags = evaluator.evaluate_all(case["context"], now=NOW)["flags"]
        for key, expected in case["flags"].items():
            CASES.append(
                (suite["name"], position, case["context"], key, expected, evaluator, all_flags)
            )


def iso_exception(suite, position, context, key):
    if suite != "operators":
        return False
    operator, field = key.split(":", 1)
    value = flatten_context(context).get(f"company.{field}")
    return (
        operator in DATE_OPS
        and isinstance(value, str)
        and (position, field, value) in DATE_EXCEPTIONS
    )


@pytest.mark.parametrize(
    "suite,position,context,key,expected,evaluator,all_flags",
    CASES,
    ids=[f"{s}:{i}:{k}" for s, i, _, k, *_ in CASES],
)
def test_reference_vectors(suite, position, context, key, expected, evaluator, all_flags):
    actual = all_flags[key]
    if iso_exception(suite, position, context, key):
        assert actual != expected  # Detect oracle changes instead of silently blessing them.
        operator, field = key.split(":", 1)
        expected = {
            "resolved": True,
            "flagKey": key,
            "sourceVersionId": f"version-{key}",
            "ruleResults": [
                {"ruleId": "rule-0", "matched": False},
                {
                    "ruleId": "default",
                    "matched": True,
                    "destination": {"type": "variant", "variantKey": "off"},
                },
            ],
            "errors": [
                {
                    "code": "INVALID_COMPARISON",
                    "field": f"company.{field}",
                    "operator": operator,
                    "message": f"Operator {operator} requires valid comparison values for "
                    f'context field "company.{field}".',
                }
            ],
            "value": False,
            "variantKey": "off",
            "matchedRuleId": "default",
        }
    assert actual == expected
    singular = evaluator.evaluate_flag(context, key, now=NOW)
    singular.pop("context")
    assert singular == expected


@pytest.mark.parametrize("prepare", [Evaluator, prepare_collection])
def test_filter_preparation_keeps_input_and_public_definitions_detached(collection, prepare):
    predicate = {"type": "context", "field": "other.plan", "operator": "ANY_OF", "values": ["pro"]}
    collection["segments"] = [
        {"key": "segment", "filter": {"type": "negation", "filter": deepcopy(predicate)}}
    ]
    collection["flags"][0]["rules"].insert(
        0,
        {
            "id": "targeted",
            "filter": {
                "type": "group",
                "operator": "or",
                "filters": [predicate, {"type": "segment", "key": "segment"}],
            },
            "result": {"type": "variant", "variantKey": "off"},
        },
    )
    original = deepcopy(collection)
    evaluator = prepare(collection)
    assert collection == original
    assert evaluator.definitions == original
    assert "_value_set" not in json.dumps(evaluator.definitions)
    predicate["field"] = "other.changed"
    collection["segments"][0]["filter"]["filter"]["field"] = "other.changed"
    assert evaluator.definitions == original
    for plan in ("pro", "free"):
        result = evaluator.evaluate_flag({"other": {"plan": plan}}, "flag")
        assert result["value"] is False
        assert result["errors"] == []


def test_shared_segments_are_evaluated_once_per_context(collection, monkeypatch):
    from reflag._internal import evaluation

    collection["segments"] = [
        {
            "key": "s0",
            "filter": {
                "type": "context",
                "field": "other.value",
                "operator": "IS",
                "values": ["yes"],
            },
        }
    ]
    for index in range(1, 17):
        collection["segments"].append(
            {
                "key": f"s{index}",
                "filter": {
                    "type": "group",
                    "operator": "and",
                    "filters": [
                        {"type": "segment", "key": f"s{index - 1}"},
                        {"type": "segment", "key": f"s{index - 1}"},
                    ],
                },
            }
        )
    flag = collection["flags"][0]
    flag["rules"][0]["result"]["variantKey"] = "off"
    flag["rules"].insert(
        0,
        {
            "id": "targeted",
            "filter": {"type": "segment", "key": "s16"},
            "result": {"type": "variant", "variantKey": "on"},
        },
    )
    collection["flags"].append({**deepcopy(flag), "key": "second"})
    evaluator = prepare_collection(collection)
    calls = 0
    original = evaluation.compare

    def compare(*args):
        nonlocal calls
        calls += 1
        return original(*args)

    monkeypatch.setattr(evaluation, "compare", compare)
    enabled = evaluator.evaluate_all({"other": {"value": "yes"}})["flags"]
    assert all(result["value"] is True for result in enabled.values())
    assert calls == 1
    disabled = evaluator.evaluate_all({"other": {"value": "no"}})["flags"]
    assert all(result["value"] is False for result in disabled.values())
    assert calls == 2  # Results must not leak into a different evaluation/context.
    missing = evaluator.evaluate_all({})["flags"]
    assert (
        missing["flag"]["errors"]
        == missing["second"]["errors"]
        == [
            {
                "code": "MISSING_CONTEXT_FIELD",
                "field": "other.value",
                "message": 'Context field "other.value" is required to evaluate targeting rules.',
                "source": {"type": "segment", "key": "s0"},
            }
        ]
    )
    assert all(result["value"] is False for result in missing.values())


def test_exception_count_is_fixed():
    assert sum(iso_exception(s, i, c, k) for s, i, c, k, *_ in CASES) == 16


@pytest.mark.parametrize("item", FIXTURE["hashes"], ids=lambda item: item["input"])
def test_cohort_hashes(item):
    assert hash_int(item["input"]) == item["value"]


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, "true"),
        (False, "false"),
        (1.0, "1"),
        (1e-6, "0.000001"),
        (1e-7, "1e-7"),
        (1e20, "100000000000000000000"),
        (1e21, "1e+21"),
        (-0.0, "0"),
    ],
)
def test_scalar_normalization(value, expected):
    assert flatten_context({"value": value}) == {"value": expected}


def test_canonical_context_types_and_array_order():
    assert canonical_key({"a": True}) != canonical_key({"a": 1})
    assert canonical_key({"a": "1"}) != canonical_key({"a": 1})
    assert canonical_key({"a": 1.0}) == canonical_key({"a": 1})
    assert canonical_key({"x": {"b": 2, "a": 1}}) == canonical_key({"x": {"a": 1, "b": 2}})
    assert canonical_key({"a": [1, 2]}) != canonical_key({"a": [2, 1]})


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), object(), {1: "value"}, 10**1000, "\ud800"]
)
def test_rejects_non_json(value):
    with pytest.raises((ValueError, TypeError)):
        copy_json(value)


def test_cycles_and_depth():
    value = []
    value.append(value)
    with pytest.raises(ValueError, match="Cyclic"):
        copy_json(value)
    value = {}
    for _ in range(70):
        value = {"nested": value}
    with pytest.raises(ValueError, match="nesting"):
        copy_json(value)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("count", "groups"), [(70, 0), (12, 10)])
def test_combined_reference_depth_is_bounded_independent_of_definition_order(
    collection, reverse, count, groups
):
    collection["flags"] = []
    for index in range(count):
        predicate = {"type": "constant", "value": True}
        if index:
            predicate = {"type": "flag", "key": f"f{index - 1}", "variantKey": "on"}
        for _ in range(groups):
            predicate = {"type": "group", "operator": "and", "filters": [predicate]}
        collection["flags"].append(
            {
                "key": f"f{index}",
                "sourceVersionId": "source",
                "variants": {"on": True},
                "rules": [
                    {
                        "id": "targeted",
                        "filter": predicate,
                        "result": {"type": "variant", "variantKey": "on"},
                    },
                    {
                        "id": "default",
                        "filter": {"type": "constant", "value": True},
                        "result": {"type": "variant", "variantKey": "on"},
                    },
                ],
            }
        )
    if reverse:
        collection["flags"].reverse()
    with pytest.raises(ValueError, match="depth|nesting"):
        prepare_collection(collection)


def test_fixture_provenance():
    directory = Path(__file__).parent / "fixtures"
    provenance = json.loads((directory / "provenance.json").read_text())
    assert FIXTURE["generatedBy"] == provenance["oracle"]
    for name, field in (
        ("evaluator-v2-parity.json", "fixtureSha256"),
        ("generate-evaluator-parity.mjs", "generatorSha256"),
    ):
        assert hashlib.sha256((directory / name).read_bytes()).hexdigest() == provenance[field]


def test_number_and_date_compatibility():
    assert copy_json(10**20) == 10**20
    assert number_string(10**20) == "100000000000000000000"
    assert number_string(2**53 + 1) == "9007199254740992"
    assert parse_number("0xff") == 255
    assert parse_number("0b10") == 2
    assert parse_number("  ") == 0
    assert number_string(12.5) == "12.5"
    assert parse_date("2026-11-14T12:00:00+02:00").hour == 10
    for raw in ("42", "7.5", "1", " 12 ", "11/14/2026"):
        assert parse_date(raw) is None


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
def test_date_conversion_outside_datetime_range_is_an_invalid_comparison(collection, value):
    assert parse_date(value) is None
    collection["flags"][0]["rules"].insert(
        0,
        {
            "id": "date",
            "filter": {
                "type": "context",
                "field": "other.date",
                "operator": "DATE_AFTER",
                "values": ["2026-01-01"],
            },
            "result": {"type": "variant", "variantKey": "off"},
        },
    )
    result = prepare_collection(collection).evaluate_flag({"other": {"date": value}}, "flag")
    assert result["value"] is True
    assert result["errors"][0]["code"] == "INVALID_COMPARISON"


def test_wire_rejects_invalid_collections(collection):
    for mutate in (
        lambda c: c["flags"][0].update(key=""),
        lambda c: c["flags"][0]["rules"][0]["result"].update(variantKey="missing"),
        lambda c: c["flags"][0]["rules"][0]["filter"].update(value=1),
        lambda c: c["flags"].append(deepcopy(c["flags"][0])),
        lambda c: c.update(segments=[{"key": "bad", "filter": {"type": "segment", "key": "bad"}}]),
    ):
        invalid = deepcopy(collection)
        mutate(invalid)
        with pytest.raises(ValueError):
            prepare_collection(invalid)


def test_reference_validation_checks_unreachable_branches(collection):
    invalid = deepcopy(collection)
    invalid["flags"][0]["rules"].insert(
        0,
        {
            "id": "unreachable",
            "filter": {
                "type": "group",
                "operator": "and",
                "filters": [
                    {"type": "constant", "value": False},
                    {"type": "flag", "key": "missing", "variantKey": "x"},
                ],
            },
            "result": {"type": "variant", "variantKey": "on"},
        },
    )
    with pytest.raises(ValueError, match="reference"):
        prepare_collection(invalid)
