"""Validate complete v2 collections before preparing or publishing them."""

from typing import Any

from .compatibility import MAX_SAFE_INTEGER, copy_json
from .evaluation import Evaluator, Wire

OPERATORS = frozenset(
    {
        "IS",
        "IS_NOT",
        "ANY_OF",
        "NOT_ANY_OF",
        "CONTAINS",
        "NOT_CONTAINS",
        "GT",
        "LT",
        "AFTER",
        "BEFORE",
        "DATE_AFTER",
        "DATE_BEFORE",
        "SET",
        "NOT_SET",
        "IS_TRUE",
        "IS_FALSE",
    }
)


def require(condition: bool) -> None:
    if not condition:
        # Do not include raw response bodies or comparison/context values.
        raise ValueError("Invalid protocol-v2 flag collection")


def is_version(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_SAFE_INTEGER


def _string(value: object, *, nonempty: bool = False) -> bool:
    return isinstance(value, str) and (not nonempty or bool(value))


def _filter(value: Any) -> None:
    require(isinstance(value, dict))
    kind = value.get("type")
    if kind == "constant":
        require(type(value.get("value")) is bool)
    elif kind == "context":
        require(_string(value.get("field")) and value.get("operator") in OPERATORS)
        values = value.setdefault("values", [])
        require(isinstance(values, list) and all(isinstance(v, str) for v in values))
    elif kind == "rolloutPercentage":
        threshold = value.get("partialRolloutThreshold")
        require(_string(value.get("key")) and _string(value.get("partialRolloutAttribute")))
        require(type(threshold) is int and 0 <= threshold <= 100_000)
    elif kind == "flag":
        require(_string(value.get("key")) and _string(value.get("variantKey")))
    elif kind == "segment":
        require(_string(value.get("key")))
    elif kind == "negation":
        _filter(value.get("filter"))
    elif kind == "group":
        require(value.get("operator") in ("and", "or") and isinstance(value.get("filters"), list))
        for child in value["filters"]:
            _filter(child)
    else:
        require(False)


def _destination(value: Any, variants: Wire, *, next_rule: bool = False) -> None:
    require(isinstance(value, dict))
    if next_rule and value.get("type") == "nextRule":
        return
    require(value.get("type") == "variant" and isinstance(value.get("variantKey"), str))
    require(value["variantKey"] in variants)


def prepare_collection(value: object) -> Evaluator:
    copied = copy_json(value)
    require(isinstance(copied, dict))
    assert isinstance(copied, dict)
    flags, segments = copied.get("flags"), copied.get("segments")
    require(isinstance(flags, list) and isinstance(segments, list))
    assert isinstance(flags, list) and isinstance(segments, list)
    for flag in flags:
        require(isinstance(flag, dict))
        assert isinstance(flag, dict)
        require(_string(flag.get("key"), nonempty=True))
        require(_string(flag.get("sourceVersionId"), nonempty=True))
        variants, rules = flag.get("variants"), flag.get("rules")
        require(isinstance(variants, dict) and bool(variants) and all(variants))
        require(isinstance(rules, list) and bool(rules))
        assert isinstance(variants, dict) and isinstance(rules, list)
        ids: set[str] = set()
        for rule in rules:
            require(isinstance(rule, dict))
            assert isinstance(rule, dict)
            identity = rule.get("id")
            require(_string(identity, nonempty=True))
            assert isinstance(identity, str)
            require(identity not in ids)
            ids.add(identity)
            _filter(rule.get("filter"))
            result: Any = rule.get("result")
            require(isinstance(result, dict))
            if result.get("type") == "percentageDistribution":
                require(_string(result.get("key"), nonempty=True))
                require(_string(result.get("attribute"), nonempty=True))
                allocations = result.get("allocations")
                require(isinstance(allocations, list) and bool(allocations))
                total = 0
                for allocation in allocations:
                    require(isinstance(allocation, dict))
                    percentage = allocation.get("percentage")
                    # The evaluator supports thousandths; the wire contract requires integers.
                    require(type(percentage) in (int, float) and int(percentage) == percentage)
                    require(0 <= percentage <= 100)
                    total += int(percentage)
                    _destination(allocation.get("destination"), variants, next_rule=True)
                require(total == 100)
            else:
                _destination(result, variants)
        last: Any = rules[-1]
        require(last["filter"].get("type") == "constant" and last["filter"].get("value") is True)
        require(last["result"].get("type") == "variant")
    for segment in segments:
        require(isinstance(segment, dict))
        assert isinstance(segment, dict)
        require(_string(segment.get("key")))
        _filter(segment.get("filter"))
    return Evaluator({"flags": flags, "segments": segments})
