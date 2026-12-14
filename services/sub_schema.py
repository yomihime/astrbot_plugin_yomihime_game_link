"""Validate subscription parameters and filters against the declared schema."""

from collections.abc import Mapping
from math import isfinite


def matches(schema: Mapping[str, object], value: object) -> bool:
    return _matches(schema, value, 0)


def _matches(schema: Mapping[str, object], value: object, depth: int) -> bool:
    if depth > 64:
        return False
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, Mapping) or any(type(key) is not str for key in value):
            return False
        properties = schema.get("properties", {})
        required = schema.get("required", ())
        if not isinstance(properties, Mapping) or not isinstance(required, tuple):
            return False
        if set(value) - set(properties) or set(required) - set(value):
            return False
        return all(
            _matches(properties[key], item, depth + 1) for key, item in value.items()
        )
    if kind == "array":
        return isinstance(value, (tuple, list)) and all(
            _matches(schema["items"], item, depth + 1) for item in value
        )
    valid = (
        kind == "string"
        and isinstance(value, str)
        or kind == "boolean"
        and isinstance(value, bool)
        or kind == "integer"
        and type(value) is int
        or kind == "number"
        and type(value) in (int, float)
        and (type(value) is int or isfinite(value))
    )
    if not valid:
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    for bound in ("minimum", "maximum", "minLength", "maxLength"):
        if bound not in schema:
            continue
        actual = len(value) if bound.endswith("Length") else value  # type: ignore[arg-type]
        if bound in ("minimum", "minLength") and actual < schema[bound]:  # type: ignore[operator]
            return False
        if bound in ("maximum", "maxLength") and actual > schema[bound]:  # type: ignore[operator]
            return False
    return True
