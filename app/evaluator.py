"""Exact condition evaluation (Rule Language §1.3-1.4)."""
from __future__ import annotations

import unicodedata

from .facts import MISSING


def _same_type(a, b) -> bool:
    # JSON types are strict: booleans are not numbers.
    return type(a) is type(b)


def compare(value, op: str, expected) -> bool:
    if op == "is_missing":
        return value is MISSING or value is None
    if value is MISSING or value is None:
        return False
    if op in ("eq", "neq"):
        if not _same_type(value, expected):
            return False
        return value == expected if op == "eq" else value != expected
    if op in ("gt", "gte", "lt", "lte"):
        if not (isinstance(value, int) and not isinstance(value, bool)):
            return False
        if not (isinstance(expected, int) and not isinstance(expected, bool)):
            return False
        return {"gt": value > expected, "gte": value >= expected,
                "lt": value < expected, "lte": value <= expected}[op]
    if op in ("in", "not_in"):
        if not isinstance(expected, list):
            return False
        hit = any(_same_type(value, element) and value == element for element in expected)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(value, str) or not isinstance(expected, list):
            return False
        haystack = unicodedata.normalize("NFC", value).lower()
        return any(
            isinstance(element, str)
            and unicodedata.normalize("NFC", element).lower() in haystack
            for element in expected
        )
    return False


def evaluate(condition: dict, fact):
    """Evaluate a condition tree; ``fact(name)`` returns a value or MISSING."""
    if "all" in condition:
        return all(evaluate(child, fact) for child in condition["all"])
    if "any" in condition:
        return any(evaluate(child, fact) for child in condition["any"])
    if "not" in condition:
        return not evaluate(condition["not"], fact)
    return compare(fact(condition.get("fact")), condition.get("op", "eq"), condition.get("value"))
