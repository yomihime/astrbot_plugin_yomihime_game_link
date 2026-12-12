"""Host-owned schema for bounded JSON records on role-authorized reads."""

import re
from dataclasses import dataclass


def identifier(value):
    return (type(value) is int and 0 <= value <= 2**53 - 1) or (
        type(value) is str and re.fullmatch(r"[0-9]{1,32}", value) is not None
    )


def _contract(rule, depth):
    if depth > 6:
        raise ValueError("role record too deep")
    if type(rule) is PlayerRecord:
        return rule.contract(depth)
    if type(rule) is tuple and len(rule) == 3:
        low, high, element = rule
        if type(low) is int and type(high) is int and 0 <= low <= high <= 32:
            return [low, high, _contract(element, depth + 1)]
    if type(rule) is str and rule in ("id", "uint", "flag", "label"):
        return rule
    raise ValueError("invalid role record field")


def _accept(rule, value):
    if type(rule) is PlayerRecord:
        return rule.accepts(value)
    if type(rule) is tuple:
        low, high, element = rule
        return (
            type(value) is list
            and low <= len(value) <= high
            and all(_accept(element, v) for v in value)
        )
    if rule == "id":
        return identifier(value)
    if rule == "uint":
        return type(value) is int and 0 <= value <= 2**31 - 1
    if rule == "flag":
        return type(value) is bool
    return type(value) is str and 0 < len(value) <= 128 and value.isprintable()


@dataclass(frozen=True, slots=True)
class PlayerRecord:
    """Exact required and optional field sets. Lists use (min, max, element)."""

    fields: tuple
    optional: tuple = ()

    def __post_init__(self):
        if (
            type(self.fields) is not tuple
            or type(self.optional) is not tuple
            or not self.fields
            or len(self.fields) + len(self.optional) > 32
        ):
            raise ValueError("invalid role record fields")
        names = set()
        for pair in self.fields + self.optional:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("invalid role record field")
            name, rule = pair
            if (
                type(name) is not str
                or not re.fullmatch("[a-z][A-Za-z0-9_]{0,31}", name)
                or name.lower() in names
            ):
                raise ValueError("invalid role record key")
            names.add(name.lower())
            _contract(rule, 1)

    def contract(self, depth=0):
        return [
            [[name, _contract(rule, depth + 1)] for name, rule in group]
            for group in (self.fields, self.optional)
        ]

    def accepts(self, value):
        if type(value) is not dict:
            return False
        remaining = value.copy()
        for name, rule in self.fields:
            if name not in remaining or not _accept(rule, remaining.pop(name)):
                return False
        for name, rule in self.optional:
            if name in remaining and not _accept(rule, remaining.pop(name)):
                return False
        return not remaining
