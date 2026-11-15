"""Normalize native mapping contexts without case folding or caller mutation."""

from typing import Any

from ._internal.compatibility import MAX_SAFE_INTEGER, copy_json, number_string
from .types import Context


def normalize_id(value: object) -> str:
    if isinstance(value, str) and value:
        copy_json(value)
        return value
    if type(value) is int and abs(value) <= MAX_SAFE_INTEGER:
        return number_string(value)
    raise ValueError("Identifiers must be nonempty strings or JS-safe integers (not booleans)")


def normalize_context(context: Context | None) -> dict[str, Any]:
    copied = copy_json({} if context is None else context)
    if not isinstance(copied, dict):
        raise TypeError("context must be a mapping")
    if set(copied) - {"user", "company", "other"}:
        raise ValueError("context accepts user, company and other fields")
    result: dict[str, Any] = {}
    for kind, entity in copied.items():
        if entity is None:
            continue
        if not isinstance(entity, dict):
            raise TypeError("context entities must be mappings")
        if kind == "other":
            result[kind] = entity
            continue
        attrs = entity.pop("attributes", {})
        if not isinstance(attrs, dict):
            raise TypeError("context attributes must be a mapping")
        if set(attrs) & set(entity):
            raise ValueError("Explicit and inferred context attributes collide")
        entity.update(attrs)
        if "id" in entity and entity["id"] is not None:
            entity["id"] = normalize_id(entity["id"])
        profile_fields = {"name", "avatar"} | ({"email"} if kind == "user" else set())
        for field in profile_fields:
            if field in entity and entity[field] is not None and not isinstance(entity[field], str):
                raise TypeError("Well-known context attributes must be strings")
        entity = {
            k: v for k, v in entity.items() if v is not None or k not in profile_fields | {"id"}
        }
        if entity:
            result[kind] = entity
    return result
