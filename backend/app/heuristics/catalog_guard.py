from __future__ import annotations

import hashlib
import json
import math
import re
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


_PROFILE_FIELDS = ("instrument", "region", "universe", "delay", "neutralization")
_ARG_TYPES = {"MATRIX", "VECTOR", "NUMERIC", "GROUP", "ANY"}
_GROUPS = {"market", "sector", "industry", "subindustry", "country", "exchange", "currency"}
_NUMBER = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9]*"
_TOKEN = re.compile(rf"(?P<number>{_NUMBER})|(?P<identifier>{_IDENTIFIER})|(?P<symbol>[()+*/=,\-])")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def normalize_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Return the portable profile. Account scope belongs to the evaluation key."""
    settings = profile.get("settings", {})
    if not isinstance(settings, dict):
        raise ValueError("Profile settings must be an object")
    return json.loads(_json({**{name: profile.get(name) for name in _PROFILE_FIELDS}, "settings": settings}))


def profile_fingerprint(profile: dict[str, Any]) -> str:
    return _hash(normalize_profile(profile))


@dataclass(frozen=True)
class CatalogSnapshot:
    version: str
    catalog_hash: str
    operators: dict[str, dict[str, Any]]
    fields: dict[str, dict[str, Any]]
    profile_key: str


def snapshot_from_dict(data: dict[str, Any], profile: dict[str, Any] | None = None) -> CatalogSnapshot:
    profile_key = data.get("profile_key", "")
    if profile is not None:
        expected = profile_fingerprint(profile)
        if profile_key and profile_key != expected:
            raise ValueError("Catalog snapshot profile mismatch")
        profile_key = expected
    version = data.get("version", "regular-v1")
    operators = deepcopy(data.get("operators", {}))
    for signature in operators.values():
        if "numeric_param_bounds" in signature:
            signature["numeric_param_bounds"] = {
                str(key): value for key, value in signature["numeric_param_bounds"].items()
            }
    fields = deepcopy(data.get("fields", {}))
    catalog_hash = _hash([version, profile_key, operators, fields])
    if data.get("catalog_hash") not in (None, catalog_hash):
        raise ValueError("Catalog snapshot hash mismatch")
    return CatalogSnapshot(version, catalog_hash, operators, fields, profile_key)


def default_catalog_snapshot(
    profile: dict[str, Any] | None = None,
    *,
    version: str = "regular-v1",
    operators: dict[str, dict[str, Any]] | None = None,
    fields: dict[str, dict[str, Any]] | None = None,
) -> CatalogSnapshot:
    """Build a snapshot with a small baseline signature set and supplied profile fields."""
    if operators is None:
        operators = {
            "rank": {"arity": 1, "arg_types": ["MATRIX"], "return_type": "MATRIX"},
            "vec_avg": {"arity": 1, "arg_types": ["VECTOR"], "return_type": "MATRIX"},
        }
        for name in ("ts_mean", "ts_rank", "ts_delta", "ts_delay", "ts_sum", "ts_std_dev",
                     "ts_backfill", "ts_zscore", "ts_decay_linear", "ts_av_diff", "ts_median",
                     "ts_scale", "ts_arg_max", "ts_arg_min"):
            operators[name] = {
                "arity": 2, "arg_types": ["MATRIX", "NUMERIC"], "return_type": "MATRIX",
                "arg_names": ["x", "d"], "numeric_param_bounds": {"d": {"min": 1, "integer": True}},
                "smoothing": name == "ts_mean",
            }
    return snapshot_from_dict({"version": version, "operators": operators, "fields": fields or {}}, profile)


@dataclass(frozen=True)
class _Node:
    kind: str
    value: str
    children: tuple[_Node, ...] = ()


def _tokens(expression: str) -> tuple[str, ...]:
    tokens: list[str] = []
    offset = 0
    while offset < len(expression):
        if expression[offset] in " \t\r\n":
            offset += 1
            continue
        match = _TOKEN.match(expression, offset)
        if match is None:
            raise ValueError(f"Unexpected character at position {offset + 1}")
        tokens.append(match[0])
        offset = match.end()
    return tuple(tokens)


class _Parser:
    def __init__(self, tokens: tuple[str, ...]) -> None:
        self.tokens = tokens
        self.index = 0

    def peek(self, ahead: int = 0) -> str:
        index = self.index + ahead
        return self.tokens[index] if index < len(self.tokens) else ""

    def take(self) -> str:
        token = self.peek()
        if not token:
            raise ValueError("Unexpected end of expression")
        self.index += 1
        return token

    def expect(self, token: str) -> None:
        if self.peek() != token:
            raise ValueError(f"Expected {token!r} at token {self.index + 1}")
        self.take()

    def expression(self, minimum: int = 0) -> _Node:
        precedence = {"+": 1, "-": 1, "*": 2, "/": 2}
        left = self.atom()
        while precedence.get(self.peek(), -1) >= minimum:
            op = self.take()
            left = _Node("binary", op, (left, self.expression(precedence[op] + 1)))
        return left

    def atom(self) -> _Node:
        token = self.take()
        if token in {"+", "-"}:
            return _Node("unary", token, (self.atom(),))
        if token == "(":
            child = self.expression()
            self.expect(")")
            return child
        if re.fullmatch(_NUMBER, token):
            return _Node("number", token)
        if not re.fullmatch(_IDENTIFIER, token):
            raise ValueError(f"Unexpected token {token!r}")
        if self.peek() != "(":
            return _Node("identifier", token)
        self.take()
        args: list[_Node] = []
        if self.peek() != ")":
            while True:
                if re.fullmatch(_IDENTIFIER, self.peek()) and self.peek(1) == "=":
                    name = self.take()
                    self.take()
                    args.append(_Node("kwarg", name, (self.expression(),)))
                else:
                    args.append(self.expression())
                if self.peek() != ",":
                    break
                self.take()
        self.expect(")")
        return _Node("call", token, tuple(args))


def _parse(expression: str) -> _Node:
    parser = _Parser(_tokens(expression))
    root = parser.expression()
    if parser.peek():
        raise ValueError(f"Unexpected token {parser.peek()!r}")
    return root


def _regular_identity(expression: str | None) -> tuple[str, ...] | str | None:
    if expression is None:
        return None
    try:
        _parse(expression)
    except (ValueError, RecursionError):
        return expression.strip()
    return _tokens(expression)


def candidate_key(
    kind: str,
    expression: str | None,
    selection: str | None,
    combo: str | None,
    settings: dict[str, Any],
) -> str:
    """Preserve token spelling, grouping, argument order and evaluation order."""
    kind = kind.upper()
    formula = _regular_identity(expression) if kind == "REGULAR" else expression
    # Selection and Combo use their engine's syntax. Preserve internal whitespace.
    return _hash([kind, formula, selection.strip() if selection is not None else None,
                  combo.strip() if combo is not None else None, settings])


def evaluation_key(
    account_id: str,
    kind: str,
    candidate_key: str | None,
    profile_key: str,
    catalog_hash: str,
    schedule_fingerprint: str,
) -> str | None:
    if not all((account_id, kind, candidate_key, profile_key, catalog_hash, schedule_fingerprint)):
        return None
    return _hash([account_id, kind.upper(), candidate_key, profile_key, catalog_hash, schedule_fingerprint])


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    reject_reason: str | None = None
    detail: str | None = None
    candidate_key: str | None = None

    @property
    def ok(self) -> bool:
        return self.valid


class _Rejected(ValueError):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


def _check_profile(settings: dict[str, Any], profile: dict[str, Any]) -> str:
    try:
        normalized = normalize_profile(profile)
        nested = settings.get("settings", {})
        if not isinstance(nested, dict):
            raise ValueError("Proposal settings must be an object")
        for name in ("account_id", *_PROFILE_FIELDS, *normalized["settings"]):
            aliases = (name, "instrumentType") if name == "instrument" else (name,)
            observed = [source[key] for source in (settings, nested) for key in aliases if key in source]
            if name == "account_id":
                expected = profile.get(name)
                if not observed:
                    continue
            else:
                expected = normalized.get(name, normalized["settings"].get(name))
            if expected is None or not observed or any(_json(value) != _json(expected) for value in observed):
                raise ValueError(f"Settings do not match the locked profile for {name}")
        _json(settings)
        return _hash(normalized)
    except (TypeError, ValueError) as exc:
        raise _Rejected("profile_mismatch", str(exc)) from exc


def _numeric_literal(node: _Node) -> Decimal | None:
    if node.kind == "number":
        return Decimal(node.value)
    if node.kind == "unary":
        value = _numeric_literal(node.children[0])
        return value.copy_negate() if value is not None and node.value == "-" else value
    return None


def _bound_argument(label: str, node: _Node, bounds: dict[str, Any]) -> None:
    try:
        value = _numeric_literal(node)
        if value is not None and value.is_finite():
            low, high = bounds.get("min"), bounds.get("max")
            if ((low is None or value >= Decimal(str(low)))
                    and (high is None or value <= Decimal(str(high)))
                    and (not bounds.get("integer") or value == value.to_integral_value())):
                return
    except InvalidOperation:
        pass
    raise _Rejected("invalid_parameter", f"Parameter {label} is outside its numeric bounds")


def _bind_arguments(node: _Node, signature: dict[str, Any]) -> list[tuple[int, str | None, _Node, str]]:
    types = signature.get("arg_types", ())
    names = signature.get("arg_names", ())
    named_types = signature.get("kwarg_types", {})
    if isinstance(types, dict):
        names = names or tuple(sorted(types))
        types = tuple(types[name] for name in names)
    arity = signature.get("arity", len(types) if types else None)
    count = len(node.children)
    if ((isinstance(arity, int) and count != arity)
            or (isinstance(arity, (list, tuple)) and not arity[0] <= count <= arity[1])
            or (isinstance(arity, dict) and not arity.get("min", 0) <= count <= arity.get("max", count))):
        raise _Rejected("invalid_parameter", f"Invalid argument count for {node.value}: {count}")

    bound: list[tuple[int, str | None, _Node, str]] = []
    occupied: set[int] = set()
    keywords: set[str] = set()
    for position, argument in enumerate(node.children):
        name = names[position] if position < len(names) else None
        slot = position
        if argument.kind == "kwarg":
            name, argument = argument.value, argument.children[0]
            if name in keywords or ((names or named_types) and name not in names and name not in named_types):
                raise _Rejected("invalid_parameter", f"Invalid keyword {name} for {node.value}")
            keywords.add(name)
            if name in names:
                slot = names.index(name)
        elif keywords:
            raise _Rejected("invalid_parameter", "Positional argument follows a keyword")
        if slot in occupied:
            raise _Rejected("invalid_parameter", f"Duplicate argument for {node.value}")
        occupied.add(slot)
        expected = named_types.get(name, types[slot] if slot < len(types) else "ANY")
        bound.append((slot, name, argument, expected))
    if isinstance(arity, int):
        required = arity
    elif isinstance(arity, (list, tuple)):
        required = arity[0]
    else:
        required = arity.get("min", 0) if isinstance(arity, dict) else 0
    if not set(range(min(required, len(names)))).issubset(occupied):
        raise _Rejected("invalid_parameter", f"Missing argument for {node.value}")
    return bound


def _infer_type(
    node: _Node, catalog: CatalogSnapshot, profile_key: str, allowed_fields: set[str] | None
) -> str:
    if node.kind == "number":
        if not math.isfinite(float(node.value)):
            raise _Rejected("invalid_parameter", "Numeric literal must be finite")
        return "NUMERIC"
    if node.kind == "identifier":
        field = catalog.fields.get(node.value)
        if field is None or (allowed_fields is not None and node.value not in allowed_fields):
            raise _Rejected("unknown_field", f"Field {node.value} is outside the allowed catalog")
        if field.get("profile_key") not in (None, profile_key):
            raise _Rejected("profile_mismatch", f"Field {node.value} belongs to a different profile")
        field_type = field.get("field_type")
        if field_type not in {"MATRIX", "VECTOR", "GROUP"}:
            raise _Rejected("wrong_field_type", f"Invalid catalog field type for {node.value}")
        return field_type
    if node.kind in {"unary", "binary"}:
        types = [_infer_type(child, catalog, profile_key, allowed_fields) for child in node.children]
        if any(kind not in {"MATRIX", "NUMERIC"} for kind in types):
            raise _Rejected("wrong_field_type", f"Arithmetic {node.value} requires MATRIX or NUMERIC operands")
        return "MATRIX" if "MATRIX" in types else "NUMERIC"

    signature = catalog.operators.get(node.value)
    if signature is None:
        raise _Rejected("unknown_operator", f"Operator {node.value} is outside the catalog")
    bounds = signature.get("numeric_param_bounds", {})
    bound = _bind_arguments(node, signature)
    numeric_slots = [slot for slot, _, _, expected in bound if expected == "NUMERIC"]
    compact_bounds = "min" in bounds or "max" in bounds
    compact_slot = numeric_slots[-1] if numeric_slots else bound[-1][0] if bound else None
    if compact_bounds and compact_slot is None:
        raise _Rejected("invalid_parameter", f"Missing bounded parameter for {node.value}")
    if bounds and not compact_bounds and not signature.get("arg_names") and not isinstance(
        signature.get("arg_types"), dict
    ):
        # A single named bound can identify a single numeric slot in a positional signature.
        named_bounds = {key for key in bounds if not str(key).isdigit()}
        supplied_names = {name for _, name, _, _ in bound if name is not None}
        unmatched = named_bounds - supplied_names - signature.get("kwarg_types", {}).keys()
        if unmatched:
            if len(unmatched) != 1 or len(numeric_slots) != 1:
                raise _Rejected("invalid_parameter", f"Cannot bind numeric parameter bounds for {node.value}")
            bounds = {**bounds, str(numeric_slots[0]): bounds[next(iter(unmatched))]}
    for slot, name, argument, expected in bound:
        actual = _infer_type(argument, catalog, profile_key, allowed_fields)
        if expected != "ANY" and expected != actual:
            raise _Rejected("wrong_field_type", f"{node.value} argument {name or slot + 1}: expected {expected}, got {actual}")
        limits = bounds.get(name, bounds.get(str(slot), bounds.get(slot)))
        if limits is None and compact_bounds and slot == compact_slot:
            limits = bounds
        if limits is not None:
            if isinstance(limits, (list, tuple)):
                limits = dict(zip(("min", "max"), limits))
            _bound_argument(f"{node.value}.{name or slot + 1}", argument, limits)
    return_type = signature.get("return_type", "ANY")
    if return_type not in _ARG_TYPES:
        raise _Rejected("wrong_field_type", f"Invalid catalog return type for {node.value}")
    return return_type


def validate_regular_proposal(
    expression: str,
    settings: dict[str, Any],
    profile: dict[str, Any],
    catalog: CatalogSnapshot,
    *,
    origin_terms: list[dict[str, Any]] | None = None,
    allowed_fields: set[str] | None = None,
) -> ValidationResult:
    try:
        key = _check_profile(settings, profile)
        if catalog.profile_key and catalog.profile_key != key:
            raise _Rejected("profile_mismatch", "Catalog belongs to a different profile")
        for term in origin_terms or []:
            account = profile.get("account_id")
            if term.get("profile_key") != key or (
                account is not None and term.get("account_id", account) != account
            ):
                raise _Rejected("term_profile_mismatch", f"Origin term {term.get('term_id', '?')} is incompatible")
        root = _parse(expression)
        if _infer_type(root, catalog, key, allowed_fields) not in {"MATRIX", "ANY"}:
            raise _Rejected("wrong_field_type", "A Regular expression must produce a MATRIX")
        return ValidationResult(True, candidate_key=candidate_key("REGULAR", expression, None, None, settings))
    except _Rejected as exc:
        return ValidationResult(False, exc.reason, str(exc))
    except (ValueError, RecursionError) as exc:
        return ValidationResult(False, "invalid_expression", str(exc))


def validate_super_proposal(
    selection: str, combo: str, settings: dict[str, Any], profile: dict[str, Any]
) -> ValidationResult:
    try:
        _check_profile(settings, profile)
        if not selection.strip() or not combo.strip():
            raise _Rejected("invalid_expression", "Super requires both Selection and Combo")
        return ValidationResult(True, candidate_key=candidate_key("SUPER", None, selection, combo, settings))
    except _Rejected as exc:
        return ValidationResult(False, exc.reason, str(exc))


def _family(expression: str) -> _Node:
    fields: dict[str, str] = {}

    def visit(node: _Node) -> _Node:
        value = node.value
        if node.kind == "number":
            value = "<number>"
        elif node.kind == "identifier" and value not in _GROUPS:
            value = fields.setdefault(value, f"F{len(fields) + 1}")
        return _Node(node.kind, value, tuple(visit(child) for child in node.children))

    return visit(_parse(expression))


def _family_tree(node: _Node) -> tuple[Any, ...]:
    return (node.kind, node.value, *(_family_tree(child) for child in node.children))


def structural_family(expression: str) -> str:
    return _json(_family_tree(_family(expression)))


def _subtrees(tree: tuple[Any, ...], features: set[tuple[Any, ...]]) -> None:
    features.add(tree)
    for child in tree[2:]:
        _subtrees(child, features)


def structural_novelty(expr_a: str, expr_b: str) -> float:
    a: set[tuple[Any, ...]] = set()
    b: set[tuple[Any, ...]] = set()
    _subtrees(_family_tree(_family(expr_a)), a)
    _subtrees(_family_tree(_family(expr_b)), b)
    return 1 - len(a & b) / len(a | b)
