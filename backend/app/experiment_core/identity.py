from __future__ import annotations

import hashlib
import json
from typing import Any

from app.brain.vendor_path import ensure_vendor_path

ensure_vendor_path()
import validator as V  # noqa: E402


def _serialize(node) -> str:
    if isinstance(node, V.Num): return node.raw
    if isinstance(node, V.Str): return node.raw
    if isinstance(node, V.Ident): return node.name
    if isinstance(node, V.KwArg): return f"{node.name}={_serialize(node.value)}"
    if isinstance(node, V.Call): return f"{node.name}({', '.join(_serialize(x) for x in node.args)})"
    if isinstance(node, V.Unary): return f"{node.op}({_serialize(node.operand)})"
    if isinstance(node, V.BinOp): return f"({_serialize(node.left)} {node.op} {_serialize(node.right)})"
    if isinstance(node, V.Seq): return "; ".join(_serialize(x) for x in node.statements)
    raise TypeError(type(node).__name__)


def canonical_expression(expression: str) -> str:
    return _serialize(V.parse(str(expression or '').strip()))


def stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def candidate_fingerprint(expression: str, *, grammar: str = "regular-v1") -> str:
    return sha256_text(f"{grammar}\n{canonical_expression(expression)}")


def configuration_payload(**kwargs) -> dict:
    # Only semantic/evaluation inputs belong here.  Tags, UI ranges and concurrency do not.
    keep = {
        "instrument", "region", "delay", "universe", "neutralization", "decay", "truncation",
        "test_period", "pasteurization", "unit_handling", "nan_handling", "max_trade", "visualization",
        "check_submission", "get_pnl", "get_stats", "engine_version", "simulation_version",
    }
    return {k: kwargs.get(k) for k in sorted(keep) if k in kwargs}


def configuration_fingerprint(payload: dict) -> str:
    return sha256_text(stable_json(payload))


def trial_fingerprint(expression: str, configuration: dict, *, grammar: str = "regular-v1") -> str:
    return sha256_text(f"{candidate_fingerprint(expression, grammar=grammar)}\n{configuration_fingerprint(configuration)}")


_GROUP_IDENTIFIERS={"industry","sector","subindustry","market","country","exchange","currency","instrument"}

def structural_family_signature(expression: str) -> str:
    """AST-derived expression-family identity.

    Operator topology, keyword names and group identifiers are preserved. Concrete field ids and
    numeric/string constants are abstracted, while repeated fields keep stable F1/F2/... identities.
    This makes parameter sweeps and field substitutions members of the same structural family
    without relying on brittle raw-string normalization.
    """
    root=V.parse(str(expression or "").strip()); field_map={}
    def ser(node):
        if isinstance(node,V.Num): return "<N>"
        if isinstance(node,V.Str): return "<S>"
        if isinstance(node,V.Ident):
            low=node.name.lower()
            if low in _GROUP_IDENTIFIERS:return low
            if low in {"true","false","nan","inf"}:return low
            if node.name not in field_map:field_map[node.name]=f"F{len(field_map)+1}"
            return field_map[node.name]
        if isinstance(node,V.KwArg):return f"{node.name}={ser(node.value)}"
        if isinstance(node,V.Call):return f"{node.name}({','.join(ser(x) for x in node.args)})"
        if isinstance(node,V.Unary):return f"{node.op}({ser(node.operand)})"
        if isinstance(node,V.BinOp):return f"({ser(node.left)}{node.op}{ser(node.right)})"
        if isinstance(node,V.Seq):return ";".join(ser(x) for x in node.statements)
        raise TypeError(type(node).__name__)
    return ser(root)


def structural_family_fingerprint(expression: str, *, grammar: str="regular-v1") -> str:
    return sha256_text(f"{grammar}\n{structural_family_signature(expression)}")


def regular_identity(owner: str, expression: str, grammar: str, settings: dict) -> str:
    """Regular-only namespace. Legacy ownerless keys cannot collide with an account."""
    if not owner or not owner.strip() or not grammar or not settings:
        raise ValueError("Incomplete trial identity")
    return trial_fingerprint(expression, {"owner": owner, "kind": "REGULAR",
                             "grammar": grammar, "settings": settings}, grammar=grammar)
