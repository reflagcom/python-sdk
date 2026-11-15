"""Pure-Python evaluator for Reflag protocol-v2 flag collections.

The evaluator accepts compiled collections for reference-vector testing. Live/fallback
snapshots additionally pass the stricter wire validator in definitions.py.
"""

import math
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

from .compatibility import flatten_context, hash_int, parse_date, parse_number, stringify

Wire = dict[str, Any]
Errors = dict[str, Wire]


def missing_field(errors: Errors, field: str) -> None:
    errors[f"missing:{field}"] = {
        "code": "MISSING_CONTEXT_FIELD",
        "field": field,
        "message": f'Context field "{field}" is required to evaluate targeting rules.',
    }


def unsupported_array(errors: Errors, field: str, operator: str) -> None:
    errors[f"array:{field}:{operator}"] = {
        "code": "UNSUPPORTED_ARRAY_OPERATOR",
        "field": field,
        "operator": operator,
        "message": f'Operator {operator} does not support array-valued context field "{field}".',
    }


def invalid_comparison(errors: Errors, field: str, operator: str) -> bool:
    errors[f"comparison:{field}:{operator}"] = {
        "code": "INVALID_COMPARISON",
        "field": field,
        "operator": operator,
        "message": (
            f'Operator {operator} requires valid comparison values for context field "{field}".'
        ),
    }
    return False


def invalid_definition(errors: Errors, message: str) -> None:
    errors["invalid"] = {"code": "INVALID_FLAG_DEFINITION", "message": message}


def compare(value: str | list[str], filt: Wire, errors: Errors, now: datetime) -> bool:
    op: str = filt["operator"]
    field: str = filt["field"]
    target: str | None = next(iter(filt.get("values", [])), None)
    if op in ("ANY_OF", "NOT_ANY_OF"):
        candidates = value if isinstance(value, list) else [value]
        matched = any(item in filt["_value_set"] for item in candidates)
        return matched if op == "ANY_OF" else not matched
    if isinstance(value, list):
        if op in ("IS", "IS_NOT"):
            matched = len(value) == 1 and value[0] == target
            return target is not None and (matched if op == "IS" else not matched)
        if op in ("CONTAINS", "NOT_CONTAINS"):
            return target is not None and ((target in value) == (op == "CONTAINS"))
        if op in ("SET", "NOT_SET"):
            return bool(value) == (op == "SET")
        unsupported_array(errors, field, op)
        return False
    if op in ("CONTAINS", "NOT_CONTAINS"):
        return target is not None and ((target.lower() in value.lower()) == (op == "CONTAINS"))
    if op in ("GT", "LT"):
        left, right = parse_number(value), parse_number(target)
        if not math.isfinite(left) or not math.isfinite(right):
            return invalid_comparison(errors, field, op)
        return left > right if op == "GT" else left < right
    if op in ("AFTER", "BEFORE", "DATE_AFTER", "DATE_BEFORE"):
        date_left = parse_date(value)
        date_right: datetime | None
        if op in ("AFTER", "BEFORE"):
            days = parse_number(target)
            try:
                # JS Date.setDate truncates the resulting day, preserving the time of day.
                day = math.trunc(now.day - days)
                date_right = now.replace(day=1) + timedelta(days=day - 1)
            except (ValueError, OverflowError):
                date_right = None
        else:
            date_right = parse_date(target)
        if date_left is None or date_right is None:
            return invalid_comparison(errors, field, op)
        if op == "AFTER":
            return date_left > date_right
        if op == "BEFORE":
            return date_left < date_right
        return date_left >= date_right if op == "DATE_AFTER" else date_left <= date_right
    if op in ("SET", "NOT_SET"):
        return bool(value) == (op == "SET")
    if op in ("IS", "IS_NOT"):
        return (value == target) == (op == "IS")
    if op == "IS_TRUE":
        return value == "true"
    if op == "IS_FALSE":
        return value == "false"
    return invalid_comparison(errors, field, op)


def _prepare_filter(filt: Wire) -> None:
    if filt["type"] == "group":
        for child in filt["filters"]:
            _prepare_filter(child)
    elif filt["type"] == "negation":
        _prepare_filter(filt["filter"])
    elif filt["type"] == "context" and filt["operator"] in ("ANY_OF", "NOT_ANY_OF"):
        filt["_value_set"] = frozenset(filt.get("values", []))


class Evaluator:
    def __init__(self, collection: Wire) -> None:
        self.definitions = deepcopy(collection)
        self.flags: dict[str, Wire] = {}
        self.segments: dict[str, Wire] = {}
        for definition in collection["flags"]:
            flag = deepcopy(definition)
            if flag["key"] in self.flags:
                raise ValueError("Duplicate flag key")
            for rule in flag["rules"]:
                _prepare_filter(rule["filter"])
                result = rule["result"]
                if result["type"] == "percentageDistribution":
                    total = 0
                    valid = bool(result["allocations"])
                    for allocation in result["allocations"]:
                        percentage = allocation["percentage"]
                        units = math.floor(percentage * 1000 + 0.5)
                        valid = (
                            valid
                            and 0 <= percentage <= 100
                            and abs(percentage * 1000 - units) <= 1e-8
                        )
                        total += units
                        allocation["upperBound"] = total
                    if not valid or total != 100_000:
                        result["error"] = f"Invalid percentage allocations in rule {rule['id']}"
            self.flags[flag["key"]] = flag
        for segment in collection.get("segments", []):
            if segment["key"] in self.segments:
                raise ValueError("Duplicate segment key")
            filt = deepcopy(segment["filter"])
            _prepare_filter(filt)
            self.segments[segment["key"]] = filt
        self._validate_references()

    def _validate_references(self) -> None:
        depths: dict[tuple[str, str], int] = {}
        visiting: set[tuple[str, str]] = set()

        def visit(kind: str, key: str) -> int:
            node = (kind, key)
            definitions = self.flags if kind == "flag" else self.segments
            if key not in definitions:
                raise ValueError(f"Unknown {kind} reference")
            if node in visiting:
                raise ValueError("Circular reference")
            if node in depths:
                return depths[node]
            if len(visiting) >= 64:
                raise ValueError("Reference depth exceeds 64 levels")
            visiting.add(node)
            if kind == "flag":
                depth = 1 + max(
                    (visit_filter(rule["filter"]) for rule in definitions[key]["rules"]), default=0
                )
            else:
                depth = 1 + visit_filter(definitions[key])
            if depth > 128:
                raise ValueError("Combined filter/reference nesting exceeds 128 levels")
            visiting.remove(node)
            depths[node] = depth
            return depth

        def visit_filter(filt: Wire) -> int:
            kind = filt["type"]
            if kind in ("flag", "segment"):
                depth = visit(kind, filt["key"])
                if kind == "flag" and filt["variantKey"] not in self.flags[filt["key"]]["variants"]:
                    raise ValueError("Unknown variant in flag reference")
                return 1 + depth
            if kind == "group":
                return 1 + max((visit_filter(item) for item in filt["filters"]), default=0)
            if kind == "negation":
                return 1 + visit_filter(filt["filter"])
            return 1

        for kind, definitions in (("flag", self.flags), ("segment", self.segments)):
            for key in definitions:
                visit(kind, key)

    def evaluate_all(self, context: Mapping[str, Any], *, now: datetime | None = None) -> Wire:
        state = _State(self, context, now)
        return {"context": state.context, "flags": {key: state.flag(key) for key in self.flags}}

    def evaluate_flag(
        self, context: Mapping[str, Any], key: str, *, now: datetime | None = None
    ) -> Wire:
        state = _State(self, context, now)
        return {**state.flag(key), "context": state.context}


class _State:
    def __init__(
        self, evaluator: Evaluator, context: Mapping[str, Any], now: datetime | None
    ) -> None:
        self.evaluator = evaluator
        self.context = flatten_context(context)
        self.now = now or datetime.now(UTC)
        self.results: dict[str, Wire] = {}
        self.segment_results: dict[str, tuple[bool, Errors, Errors]] = {}

    @staticmethod
    def propagate(
        values: Iterable[Wire],
        kind: str,
        key: str,
        diagnostics: Errors,
        errors: Errors | None = None,
    ) -> None:
        for error in values:
            diagnostic = (
                error if "source" in error else {**error, "source": {"type": kind, "key": key}}
            )
            identity = stringify(diagnostic)
            diagnostics[identity] = diagnostic
            if errors is not None:
                errors[identity] = diagnostic

    def predicate(self, filt: Wire, errors: Errors, diagnostics: Errors) -> bool:
        kind = filt["type"]
        if kind == "constant":
            return bool(filt["value"])
        if kind == "context":
            if filt["field"] not in self.context and filt["operator"] not in ("SET", "NOT_SET"):
                missing_field(errors, filt["field"])
                return False
            return compare(self.context.get(filt["field"], ""), filt, errors, self.now)
        if kind == "rolloutPercentage":
            field = filt["partialRolloutAttribute"]
            if field not in self.context:
                missing_field(errors, field)
                return False
            value = self.context[field]
            if isinstance(value, list):
                unsupported_array(errors, field, "rolloutPercentage")
                return False
            threshold: int = filt["partialRolloutThreshold"]
            return hash_int(f"{filt['key']}.{value}") < threshold
        if kind == "flag":
            result = self.flag(filt["key"])
            matched = result["resolved"] and result["variantKey"] == filt["variantKey"]
            self.propagate(
                result["errors"], "flag", filt["key"], diagnostics, None if matched else errors
            )
            return bool(matched)
        if kind == "segment":
            key = filt["key"]
            if key not in self.segment_results:
                child_errors: Errors = {}
                child_diagnostics: Errors = {}
                matched = self.predicate(
                    self.evaluator.segments[key], child_errors, child_diagnostics
                )
                self.segment_results[key] = matched, child_errors, child_diagnostics
            matched, child_errors, child_diagnostics = self.segment_results[key]
            self.propagate(child_diagnostics.values(), "segment", key, diagnostics)
            self.propagate(child_errors.values(), "segment", key, diagnostics, errors)
            return matched and not child_errors
        if kind == "group":
            for child in filt["filters"]:
                matched = self.predicate(child, errors, diagnostics)
                if filt["operator"] == "and" and not matched:
                    return False
                if filt["operator"] == "or" and matched:
                    return True
            return bool(filt["operator"] == "and")
        if kind == "negation":
            return not self.predicate(filt["filter"], errors, diagnostics)
        invalid_definition(errors, "Unsupported filter type")
        return False

    def flag(self, key: str) -> Wire:
        if key in self.results:
            return self.results[key]
        flag = self.evaluator.flags[key]
        errors: Errors = {}
        rules: list[Wire] = []
        result: Wire = {
            "flagKey": key,
            "resolved": False,
            "sourceVersionId": flag["sourceVersionId"],
            "ruleResults": rules,
        }
        for rule in flag["rules"]:
            rule_errors: Errors = {}
            matched = self.predicate(rule["filter"], rule_errors, errors)
            errors.update(rule_errors)
            rule_result: Wire = {"ruleId": rule["id"], "matched": matched and not rule_errors}
            rules.append(rule_result)
            if not rule_result["matched"]:
                continue
            destination = rule["result"]
            if destination["type"] == "percentageDistribution":
                if "error" in destination:
                    invalid_definition(errors, destination["error"])
                    break
                field = destination["attribute"]
                if field not in self.context:
                    missing_field(errors, field)
                    continue
                value = self.context[field]
                if isinstance(value, list):
                    unsupported_array(errors, field, "percentageDistribution")
                    continue
                bucket = min(hash_int(f"{destination['key']}.{value}"), 99_999)
                allocations = destination["allocations"]
                index = 0
                while index < len(allocations) - 1 and bucket >= allocations[index]["upperBound"]:
                    index += 1
                rule_result["allocationIndex"] = index
                destination = allocations[index]["destination"]
            rule_result["destination"] = deepcopy(destination)
            if destination["type"] == "nextRule":
                continue
            variant = destination["variantKey"]
            if variant not in flag["variants"]:
                invalid_definition(errors, f"Unknown variant {variant} in rule {rule['id']}")
                break
            result.update(
                resolved=True,
                value=deepcopy(flag["variants"][variant]),
                variantKey=variant,
                matchedRuleId=rule["id"],
            )
            if "allocationIndex" in rule_result:
                result["allocationIndex"] = rule_result["allocationIndex"]
            break
        if not result["resolved"] and "invalid" not in errors:
            invalid_definition(
                errors, "No rule selected a variant; a catch-all default is required"
            )
        result["errors"] = list(errors.values())
        self.results[key] = result
        return result
