from __future__ import annotations

from collections import Counter
import hashlib
from math import sqrt
from typing import Any

from app.brain.vendor_path import ensure_vendor_path
from .identity import (
    canonical_expression,
    candidate_fingerprint,
    structural_family_fingerprint,
    structural_family_signature,
)

ensure_vendor_path()
import validator as V  # noqa: E402

DNA_VERSION = "alpha-dna-v1"
_GROUPS = {"industry", "sector", "subindustry", "market", "country", "exchange", "currency", "instrument"}
_CONSTANTS = {"true", "false", "nan", "inf"}


def _children(node):
    if isinstance(node, V.Call):
        return list(node.args)
    if isinstance(node, V.KwArg):
        return [node.value]
    if isinstance(node, V.Unary):
        return [node.operand]
    if isinstance(node, V.BinOp):
        return [node.left, node.right]
    if isinstance(node, V.Seq):
        return list(node.statements)
    return []


def _operator_family(name: str) -> str:
    low = str(name or "").lower()
    if low.startswith("ts_"):
        return "time_series"
    if low.startswith("group_"):
        return "group"
    if low.startswith("vec_"):
        return "vector"
    if low in {"rank", "zscore", "scale", "winsorize", "normalize"}:
        return "cross_sectional"
    if low in {"trade_when", "if_else"}:
        return "conditional"
    if low in {"add", "subtract", "multiply", "divide", "signed_power", "power"}:
        return "arithmetic"
    return "other"


def build_alpha_dna(expression: str, *, grammar: str = "regular-v1") -> tuple[dict[str, Any], list[float]]:
    canonical = canonical_expression(expression)
    root = V.parse(canonical)
    operators: list[str] = []
    fields: list[str] = []
    groups: list[str] = []
    numbers: list[float] = []
    keyword_args: list[str] = []
    arities: list[int] = []
    node_count = 0
    max_depth = 0

    def walk(node, depth: int = 0):
        nonlocal node_count, max_depth
        node_count += 1
        max_depth = max(max_depth, depth)
        if isinstance(node, V.Call):
            operators.append(node.name)
            arities.append(len(node.args))
        elif isinstance(node, V.KwArg):
            keyword_args.append(node.name)
        elif isinstance(node, V.Ident):
            low = node.name.lower()
            if low in _GROUPS:
                groups.append(low)
            elif low not in _CONSTANTS:
                fields.append(node.name)
        elif isinstance(node, V.Num):
            try:
                numbers.append(float(node.value))
            except Exception:
                pass
        for child in _children(node):
            walk(child, depth + 1)

    walk(root)
    op_counts = Counter(operators)
    family_counts = Counter(_operator_family(x) for x in operators)
    field_counts = Counter(fields)
    group_counts = Counter(groups)
    unique_numbers = sorted(set(numbers))
    likely_windows = sorted({int(x) for x in numbers if float(x).is_integer() and x > 0})
    payload: dict[str, Any] = {
        "version": DNA_VERSION,
        "grammar": grammar,
        "candidate_fingerprint": candidate_fingerprint(expression, grammar=grammar),
        "canonical_expression": canonical,
        "family_fingerprint": structural_family_fingerprint(expression, grammar=grammar),
        "family_signature": structural_family_signature(expression),
        "operators": operators,
        "operator_counts": dict(sorted(op_counts.items())),
        "operator_families": dict(sorted(family_counts.items())),
        "fields": list(dict.fromkeys(fields)),
        "field_counts": dict(sorted(field_counts.items())),
        "groups": list(dict.fromkeys(groups)),
        "group_counts": dict(sorted(group_counts.items())),
        "numeric_literals": unique_numbers,
        "likely_windows": likely_windows,
        "keyword_arguments": list(dict.fromkeys(keyword_args)),
        "node_count": node_count,
        "max_depth": max_depth,
        "call_count": len(operators),
        "unique_operator_count": len(op_counts),
        "unique_field_count": len(field_counts),
        "unique_group_count": len(group_counts),
        "mean_call_arity": (sum(arities) / len(arities)) if arities else 0.0,
        "negated": bool(canonical.lstrip().startswith("-")),
    }
    # Versioned normalized vector: topology first, then broad operator-family composition.
    raw = [
        float(node_count),
        float(max_depth),
        float(len(operators)),
        float(len(op_counts)),
        float(len(field_counts)),
        float(len(group_counts)),
        float(len(numbers)),
        float(payload["mean_call_arity"]),
        float(family_counts.get("time_series", 0)),
        float(family_counts.get("group", 0)),
        float(family_counts.get("vector", 0)),
        float(family_counts.get("cross_sectional", 0)),
        float(family_counts.get("conditional", 0)),
        float(family_counts.get("arithmetic", 0)),
        float(bool(payload["negated"])),
    ]
    scales = [40, 12, 20, 15, 8, 5, 12, 6, 12, 8, 8, 8, 5, 10, 1]
    vector = [min(5.0, value / scale) for value, scale in zip(raw, scales)]
    # Stable hashed identity buckets preserve operator/field distinctions without making the
    # vector dimensionality depend on the catalog. Structural family identity remains separate.
    op_buckets = [0.0] * 16
    field_buckets = [0.0] * 8
    for name, count in op_counts.items():
        idx = int.from_bytes(hashlib.sha256(name.encode("utf-8")).digest()[:2], "big") % len(op_buckets)
        op_buckets[idx] += float(count)
    for name, count in field_counts.items():
        idx = int.from_bytes(hashlib.sha256(name.encode("utf-8")).digest()[:2], "big") % len(field_buckets)
        field_buckets[idx] += float(count)
    vector.extend(min(3.0, x / 3.0) for x in op_buckets)
    vector.extend(min(3.0, x / 3.0) for x in field_buckets)
    return payload, vector


def euclidean_distance(left: list[float], right: list[float]) -> float:
    n = max(len(left), len(right))
    if not n:
        return 0.0
    a = left + [0.0] * (n - len(left))
    b = right + [0.0] * (n - len(right))
    return sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))
