from copy import deepcopy

import pytest
from conftest import call, response

from reflag._internal.compatibility import hash_int
from reflag._internal.definitions import prepare_collection

# Fixed SHA-256 vectors exercise both sides of a split and the inclusive hash maximum.
HASH_BOUNDARIES = [
    ("company-6295", 0),
    ("company-20422", 59_999),
    ("company-27366", 60_000),
    ("company-161395", 99_999),
    ("company-1208267", 100_000),
]


def flag(key, *filters):
    return {
        "key": key,
        "sourceVersionId": f"version-{key}",
        "variants": {"on": True, "off": False},
        "rules": [
            *[
                {
                    "id": f"rule-{index}",
                    "filter": predicate,
                    "result": {"type": "variant", "variantKey": "on"},
                }
                for index, predicate in enumerate(filters)
            ],
            {
                "id": "default",
                "filter": {"type": "constant", "value": True},
                "result": {"type": "variant", "variantKey": "off"},
            },
        ],
    }


def reference(key, variant_key="on"):
    return {"type": "flag", "key": key, "variantKey": variant_key}


def segment(key):
    return {"type": "segment", "key": key}


def negate(predicate):
    return {"type": "negation", "filter": predicate}


@pytest.mark.parametrize("value", [None, False, 0, "", [], {}, {"model": "small"}])
def test_dependency_matches_authored_variant_key_not_payload(value):
    child = flag("child")
    child["variants"] = {"selected": value, "same-value": deepcopy(value)}
    child["rules"][0]["result"]["variantKey"] = "selected"
    evaluator = prepare_collection(
        {
            "flags": [
                flag("parent", reference("child", "selected")),
                flag("different-key", reference("child", "same-value")),
                child,
            ],
            "segments": [],
        }
    )
    results = evaluator.evaluate_all({})["flags"]
    assert results["parent"]["value"] is True
    assert results["different-key"]["value"] is False
    assert results["child"]["value"] == value
    assert all(result["errors"] == [] for result in results.values())


@pytest.mark.parametrize("key", ["shared", "__proto__", "constructor", "toString"])
def test_nested_mixed_dependencies_have_separate_flag_and_segment_namespaces(key):
    evaluator = prepare_collection(
        {
            "flags": [
                flag("parent", reference("branch")),
                flag("branch", segment("outer")),
                flag(key, segment(key)),
            ],
            "segments": [
                {"key": "outer", "filter": segment("inner")},
                {"key": "inner", "filter": reference(key)},
                {
                    "key": key,
                    "filter": {
                        "type": "context",
                        "field": "other.plan",
                        "operator": "IS",
                        "values": ["pro"],
                    },
                },
            ],
        }
    )
    for plan, expected in (("pro", True), ("free", False), ("pro", True)):
        result = evaluator.evaluate_flag({"other": {"plan": plan}}, "parent")
        assert result["value"] is expected
        assert result["errors"] == []


def test_valid_dependency_grant_keeps_nonfatal_diagnostics_through_segments():
    broken = {"type": "context", "field": "other.missing", "operator": "GT", "values": ["1"]}
    evaluator = prepare_collection(
        {
            "flags": [
                flag("parent", segment("outer")),
                flag("negated", negate(segment("outer"))),
                flag("child", broken, {"type": "constant", "value": True}),
            ],
            "segments": [
                {"key": "outer", "filter": segment("inner")},
                {"key": "inner", "filter": reference("child")},
            ],
        }
    )
    results = evaluator.evaluate_all({})["flags"]
    assert results["parent"]["value"] is True
    assert results["negated"]["value"] is False
    for result in results.values():
        assert len(result["errors"]) == 1
        assert result["errors"][0]["code"] == "MISSING_CONTEXT_FIELD"
    assert "source" not in results["child"]["errors"][0]
    for key in ("parent", "negated"):
        assert results[key]["errors"][0]["source"] == {"type": "flag", "key": "child"}


@pytest.mark.parametrize("kind", ["flag", "segment"])
def test_cached_dependency_errors_still_block_every_negated_rule(kind):
    broken = {"type": "context", "field": "other.missing", "operator": "IS", "values": ["yes"]}
    predicate = reference("child") if kind == "flag" else segment("child")
    collection = {
        "flags": [flag("parent", negate(predicate), negate(predicate), negate(predicate))],
        "segments": [],
    }
    if kind == "flag":
        collection["flags"].append(flag("child", broken))
    else:
        collection["segments"].append({"key": "child", "filter": broken})
    result = prepare_collection(collection).evaluate_flag({}, "parent")
    assert result["value"] is False
    assert [rule["matched"] for rule in result["ruleResults"]] == [False, False, False, True]
    assert len(result["errors"]) == 1
    assert result["errors"][0]["source"] == {"type": kind, "key": "child"}


@pytest.mark.parametrize(
    "flags,segments,error",
    [
        ([flag("a", reference("missing"))], [], "Unknown flag"),
        ([flag("a", reference("b", "missing")), flag("b")], [], "Unknown variant"),
        ([flag("a", segment("missing"))], [], "Unknown segment"),
        ([], [{"key": "unused", "filter": segment("missing")}], "Unknown segment"),
        ([flag("a", reference("a"))], [], "Circular"),
        ([flag("a", negate(reference("a")))], [], "Circular"),
        ([flag("a", reference("b")), flag("b", reference("a"))], [], "Circular"),
        (
            [],
            [{"key": "s", "filter": segment("t")}, {"key": "t", "filter": negate(segment("s"))}],
            "Circular",
        ),
        ([flag("a", segment("s"))], [{"key": "s", "filter": reference("a")}], "Circular"),
        (
            [],
            [
                {"key": "s", "filter": {"type": "constant", "value": True}},
                {"key": "s", "filter": {"type": "constant", "value": False}},
            ],
            "Duplicate segment",
        ),
    ],
)
def test_invalid_dependency_graphs_are_rejected_before_evaluation(flags, segments, error):
    with pytest.raises(ValueError, match=error):
        prepare_collection({"flags": flags, "segments": segments})


def test_shared_flag_dependencies_are_cached_only_within_one_evaluation(monkeypatch):
    from reflag._internal import evaluation

    evaluator = prepare_collection(
        {
            "flags": [
                flag(
                    "root",
                    {
                        "type": "group",
                        "operator": "and",
                        "filters": [reference("left"), reference("right")],
                    },
                ),
                flag("left", reference("leaf")),
                flag("right", reference("leaf")),
                flag(
                    "leaf",
                    {"type": "context", "field": "other.plan", "operator": "IS", "values": ["pro"]},
                ),
            ],
            "segments": [],
        }
    )
    calls = 0
    original = evaluation.compare

    def compare(*args):
        nonlocal calls
        calls += 1
        return original(*args)

    monkeypatch.setattr(evaluation, "compare", compare)
    for index, (plan, expected) in enumerate((("pro", True), ("free", False), ("pro", True)), 1):
        results = evaluator.evaluate_all({"other": {"plan": plan}})["flags"]
        assert all(result["value"] is expected for result in results.values())
        assert calls == index


@pytest.mark.parametrize("identifier,bucket", HASH_BOUNDARIES)
@pytest.mark.parametrize("threshold", [0, 1, 60_000, 100_000])
def test_rollout_threshold_boundaries_preserve_published_cohorts(identifier, bucket, threshold):
    assert hash_int(f"split.{identifier}") == bucket
    evaluator = prepare_collection(
        {
            "flags": [
                flag("parent", reference("child")),
                flag(
                    "child",
                    {
                        "type": "rolloutPercentage",
                        "key": "split",
                        "partialRolloutAttribute": "company.id",
                        "partialRolloutThreshold": threshold,
                    },
                ),
            ],
            "segments": [],
        }
    )
    # Raw rollout filters retain strict < even for the rare 100000 hash.
    # Do not clamp this hash and silently move existing rollout cohorts.
    result = evaluator.evaluate_flag({"company": {"id": identifier}}, "parent")
    assert result["value"] is (bucket < threshold)
    assert result["errors"] == []


@pytest.mark.parametrize("identifier,bucket", HASH_BOUNDARIES)
def test_distribution_boundaries_skip_zero_allocations_and_cap_the_maximum(identifier, bucket):
    child = flag("model")
    child["variants"] = {"on": {"model": "large"}, "off": None, "unused": []}
    child["rules"][0]["result"]["variantKey"] = "unused"
    child["rules"].insert(
        0,
        {
            "id": "split-rule",
            "filter": {"type": "constant", "value": True},
            "result": {
                "type": "percentageDistribution",
                "key": "split",
                "attribute": "company.id",
                "allocations": [
                    {
                        "percentage": percentage,
                        "destination": {"type": "variant", "variantKey": key},
                    }
                    for percentage, key in [
                        (0, "unused"),
                        (60, "on"),
                        (0, "unused"),
                        (40, "off"),
                        (0, "unused"),
                    ]
                ],
            },
        },
    )
    results = prepare_collection(
        {"flags": [flag("parent", reference("model")), child], "segments": []}
    ).evaluate_all({"company": {"id": identifier}})["flags"]
    expected = bucket < 60_000
    assert results["parent"]["value"] is expected
    assert results["model"]["variantKey"] == ("on" if expected else "off")
    assert results["model"]["allocationIndex"] == (1 if expected else 3)
    assert results["model"]["matchedRuleId"] == "split-rule"
    assert all(result["errors"] == [] for result in results.values())


@pytest.mark.parametrize(
    "plan,expected,matched_rule", [("pro", True, "rule-0"), ("free", False, "default")]
)
def test_next_rule_distribution_continues_to_the_next_authored_rule(plan, expected, matched_rule):
    child = flag(
        "child", {"type": "context", "field": "other.plan", "operator": "IS", "values": ["pro"]}
    )
    child["rules"].insert(
        0,
        {
            "id": "split-rule",
            "filter": {"type": "constant", "value": True},
            "result": {
                "type": "percentageDistribution",
                "key": "split",
                "attribute": "company.id",
                "allocations": [{"percentage": 100, "destination": {"type": "nextRule"}}],
            },
        },
    )
    result = prepare_collection({"flags": [child], "segments": []}).evaluate_flag(
        {"company": {"id": "company-1208267"}, "other": {"plan": plan}}, "child"
    )
    assert result["value"] is expected
    assert result["matchedRuleId"] == matched_rule
    assert "allocationIndex" not in result
    assert result["ruleResults"][0] == {
        "ruleId": "split-rule",
        "matched": True,
        "allocationIndex": 0,
        "destination": {"type": "nextRule"},
    }


@pytest.mark.parametrize("operation", ["rolloutPercentage", "percentageDistribution"])
@pytest.mark.parametrize(
    "context,code",
    [({}, "MISSING_CONTEXT_FIELD"), ({"other": {"bucket": ["a"]}}, "UNSUPPORTED_ARRAY_OPERATOR")],
)
def test_invalid_bucketing_context_cannot_grant_a_negated_dependency(operation, context, code):
    child = flag("child")
    if operation == "rolloutPercentage":
        child = flag(
            "child",
            {
                "type": operation,
                "key": "split",
                "partialRolloutAttribute": "other.bucket",
                "partialRolloutThreshold": 50_000,
            },
        )
    else:
        child["rules"].insert(
            0,
            {
                "id": "split-rule",
                "filter": {"type": "constant", "value": True},
                "result": {
                    "type": operation,
                    "key": "split",
                    "attribute": "other.bucket",
                    "allocations": [
                        {"percentage": 100, "destination": {"type": "variant", "variantKey": "on"}}
                    ],
                },
            },
        )
    results = prepare_collection(
        {
            "flags": [
                flag("parent", reference("child")),
                flag("negated", negate(reference("child"))),
                flag("fallback-match", reference("child", "off")),
                child,
            ],
            "segments": [],
        }
    ).evaluate_all(context)["flags"]
    assert results["parent"]["value"] is False
    assert results["negated"]["value"] is False
    assert results["fallback-match"]["value"] is True
    for key in ("parent", "negated", "fallback-match"):
        assert len(results[key]["errors"]) == 1
        assert results[key]["errors"][0]["code"] == code
        assert results[key]["errors"][0]["source"] == {"type": "flag", "key": "child"}


@pytest.mark.parametrize("threshold", [-1, 100_001, 0.5, True])
def test_wire_rejects_invalid_rollout_thresholds(threshold):
    collection = {
        "flags": [
            flag(
                "a",
                {
                    "type": "rolloutPercentage",
                    "key": "split",
                    "partialRolloutAttribute": "company.id",
                    "partialRolloutThreshold": threshold,
                },
            )
        ],
        "segments": [],
    }
    with pytest.raises(ValueError):
        prepare_collection(collection)


@pytest.mark.parametrize(
    "percentages", [[], [99], [-1, 101], [101, -1], [True, 99], [33.333, 66.667], [float("nan")]]
)
def test_wire_rejects_invalid_distributions(percentages):
    child = flag("child")
    child["rules"].insert(
        0,
        {
            "id": "split-rule",
            "filter": {"type": "constant", "value": True},
            "result": {
                "type": "percentageDistribution",
                "key": "split",
                "attribute": "company.id",
                "allocations": [
                    {
                        "percentage": percentage,
                        "destination": {"type": "variant", "variantKey": "on"},
                    }
                    for percentage in percentages
                ],
            },
        },
    )
    with pytest.raises(ValueError):
        prepare_collection({"flags": [child], "segments": []})


@pytest.mark.parametrize("invalid", ["missing-segment", "cycle", "allocation-sum"])
async def test_bad_targeting_refresh_retains_the_entire_previous_snapshot(factory, invalid):
    client, harness = factory()
    collection = {
        "flags": [flag("parent", reference("child")), flag("child", segment("plan"))],
        "segments": [
            {
                "key": "plan",
                "filter": {
                    "type": "context",
                    "field": "other.plan",
                    "operator": "IS",
                    "values": ["pro"],
                },
            }
        ],
    }
    harness.default = response(collection)
    await call(client, "initialize")
    original = client.get_flag_definitions()
    assert client.get_flag("parent", context={"other": {"plan": "pro"}}, telemetry=False) is True
    broken = deepcopy(collection)
    if invalid == "missing-segment":
        broken["segments"] = []
    elif invalid == "cycle":
        broken["segments"][0]["filter"] = reference("parent")
    else:
        broken["flags"][1]["rules"][0]["result"] = {
            "type": "percentageDistribution",
            "key": "split",
            "attribute": "other.plan",
            "allocations": [
                {"percentage": 99, "destination": {"type": "variant", "variantKey": "on"}}
            ],
        }
    harness.default = response(broken, version=2, etag='"invalid-v2"')
    await call(client, "refresh_flags")
    assert client.status == "ready" and client.flag_state_version == 1
    assert client.get_flag_definitions() == original
    assert client.get_flag("parent", context={"other": {"plan": "pro"}}, telemetry=False) is True
    assert client.get_flag("parent", context={"other": {"plan": "free"}}, telemetry=False) is False
