"""Explicit JSON/ECMAScript compatibility; never serialize arbitrary Python objects."""

import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from reflag.types import JSONValue

MAX_SAFE_INTEGER = 2**53 - 1


def copy_json(value: object, *, _ancestors: frozenset[int] = frozenset()) -> JSONValue:
    if len(_ancestors) > 64:
        raise ValueError("JSON nesting exceeds 64 levels")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeError as error:
            raise ValueError("JSON strings must contain valid Unicode scalar values") from error
        return value
    if isinstance(value, (int, float)):
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("JSON numbers must be finite in the wire number range")
        return value
    if id(value) in _ancestors:
        raise ValueError("Cyclic JSON values are not supported")
    ancestors = _ancestors | {id(value)}
    if isinstance(value, Mapping):
        result: dict[str, JSONValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            copy_json(key)
            result[key] = copy_json(item, _ancestors=ancestors)
        return result
    if isinstance(value, list):
        return [copy_json(item, _ancestors=ancestors) for item in value]
    raise TypeError("Expected a JSON-compatible value")


def number_string(value: int | float) -> str:
    """JS String(number), including notation boundaries and negative zero."""
    if value == 0:
        return "0"
    if isinstance(value, int):
        if abs(value) <= MAX_SAFE_INTEGER:
            return str(value)
        value = float(value)
    raw = repr(value).lower()
    if 1e-6 <= abs(value) < 1e21:
        expanded = format(Decimal(raw), "f")
        return expanded.rstrip("0").rstrip(".") if "." in expanded else expanded
    mantissa, exponent = raw.split("e")
    exponent_number = int(exponent)
    return f"{mantissa.removesuffix('.0')}e{'+' if exponent_number >= 0 else ''}{exponent_number}"


def scalar_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return number_string(value)
    return str(value)


def stringify(value: Any, *, canonical: bool = False) -> str:
    """JSON number categories are shared, but booleans must remain distinct."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return number_string(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(stringify(v, canonical=canonical) for v in value) + "]"
    keys = list(value)
    if canonical:
        keys.sort()
    else:
        # ECMAScript enumerates own array-index keys before other object keys.
        numeric = [k for k in keys if re.fullmatch(r"0|[1-9][0-9]*", k) and int(k) < 2**32 - 1]
        numeric_keys = set(numeric)
        keys = sorted(numeric, key=int) + [k for k in keys if k not in numeric_keys]
    return (
        "{"
        + ",".join(
            f"{json.dumps(k, ensure_ascii=False)}:{stringify(value[k], canonical=canonical)}"
            for k in keys
        )
        + "}"
    )


def canonical_key(value: Any) -> str:
    return hashlib.sha256(stringify(value, canonical=True).encode("utf-8")).hexdigest()


def flatten_context(context: Mapping[str, Any]) -> dict[str, str | list[str]]:
    result: dict[str, str | list[str]] = {}

    def visit(value: Any, path: str) -> None:
        if isinstance(value, list):
            result[path] = [
                stringify(item) if isinstance(item, (dict, list)) else scalar_string(item)
                for item in value
            ]
        elif isinstance(value, dict) and value:
            for key, item in value.items():
                visit(item, f"{path}.{key}" if path else key)
        else:
            result[path] = "" if isinstance(value, dict) else scalar_string(value)

    for key, value in context.items():
        visit(value, key)
    return result


def hash_int(value: str) -> int:
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return math.floor((int.from_bytes(digest[:4], "little") & 0xFFFFF) / 0xFFFFF * 100_000)


def parse_number(value: str | None) -> float:
    if value is None:
        return math.nan
    text = value.strip()
    if not text:
        return 0.0
    try:
        if re.fullmatch(r"0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+", text):
            return float(int(text, 0))
        if not re.fullmatch(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
            return math.nan
        return float(text)
    except (ValueError, OverflowError):
        return math.nan


def parse_date(value: str | None) -> datetime | None:
    """Deterministic ISO subset; deliberately no locale/V8 numeric-date heuristics."""
    if value is None or not re.match(r"^[0-9]{4}(?:-|$)", value):
        return None
    try:
        # JS accepts year-only and year/month ISO forms as UTC.
        if len(value) == 4:
            value += "-01-01"
        elif len(value) == 7:
            value += "-01"
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
