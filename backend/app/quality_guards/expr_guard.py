"""Offline expression guard for Spec 025."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal

from .ast_dedup import (
    OPERATOR_SIGNATURES,
    CoverageGap,
    ExpressionNode,
    FastExprSyntaxError,
    ParsedExpression,
    _decimal,
    _exact_fingerprint,
    _exact_fingerprints,
    argument_value,
    extract_datafields,
    numeric_literal,
    parse_fastexpr,
    walk,
)


STRICT_REJECT = "STRICT_REJECT"
WARN = "WARN"
PASS = "PASS"
_SEVERITY = {PASS: 0, WARN: 1, STRICT_REJECT: 2}
_OPERATIONS = frozenset({"unary", "binary", "ternary", "call"})
_AST_RULES = ("S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "W1", "W2", "W4")


@dataclass(frozen=True, slots=True)
class GuardFinding:
    code: str
    severity: str
    reason: str
    span_start: int
    span_end: int


@dataclass(frozen=True, slots=True)
class GuardResult:
    raw_expression: str
    verdict: str
    findings: tuple[GuardFinding, ...]
    strict_self_ratio: bool
    ast: ParsedExpression | None = None
    datafields: frozenset[str] = frozenset()
    coverage_gaps: tuple[CoverageGap, ...] = ()
    not_evaluated: tuple[str, ...] = ()


def _finding(code: str, reason: str, node: ExpressionNode, severity: str = STRICT_REJECT) -> GuardFinding:
    return GuardFinding(code, severity, reason, node.span_start, node.span_end)


def _call_findings(node: ExpressionNode) -> list[GuardFinding]:
    signature = OPERATOR_SIGNATURES.get(node.value)
    if signature is None:
        return []
    findings = []
    if signature.check_arity and node.signature_error:
        findings.append(_finding("S5", f"Invalid arguments for {node.value}: {node.signature_error}", node))
    if any(parameter.role == "lookback" for parameter in signature.required):
        windows = [argument_value(arg) for arg in node.children if arg.role == "lookback"]
        if not windows:
            findings.append(_finding("S7", f"{node.value} requires a lookback argument.", node))
        for window in windows:
            number = _decimal(window)
            if window.literal_type != "integer" or number is None or number <= 0:
                findings.append(_finding("S7", "Lookback must be a positive integer literal.", window))
    if node.value.startswith("group_"):
        for arg in node.children:
            if arg.role == "group" and numeric_literal(argument_value(arg)) is not None:
                findings.append(_finding("S8", "Grouping argument must be a grouping identifier.", argument_value(arg)))
    return findings


def _literal_number(node: ExpressionNode) -> Decimal | None:
    literal = numeric_literal(node)
    return _decimal(literal) if literal is not None else None


def _binary_findings(
    node: ExpressionNode, fingerprints: dict[ExpressionNode, str], verified: dict[ExpressionNode, bool],
    strict_self_ratio: bool,
) -> list[GuardFinding]:
    left, right = node.children
    if node.value in {"-", "/"} and verified[left] and verified[right] and fingerprints[left] == fingerprints[right]:
        if node.value == "-":
            return [_finding("S1", "Binary subtraction has identical operands.", node)]
        severity = STRICT_REJECT if strict_self_ratio else WARN
        return [_finding("S3", "Division has identical operands. Zero and NaN can affect its result.", node, severity)]
    if node.value == "*" and any(_literal_number(operand) == 0 for operand in (left, right)):
        return [_finding("S2", "Multiplication has a literal zero operand.", node)]
    if node.value == "/" and right.kind == "binary" and right.value in {"+", "-"}:
        base, offset = right.children
        number = _literal_number(offset)
        if fingerprints[left] == fingerprints[base] and number is not None and number != 0:
            return [_finding("W2", "Denominator differs from the numerator by a nonzero numeric literal.", node, WARN)]
    return []


def _mirrored_findings(
    root: ExpressionNode, fingerprints: dict[ExpressionNode, str],
) -> list[GuardFinding]:
    calls = defaultdict(list)
    for node in walk(root):
        if node.kind == "call":
            key = (node.value, tuple(fingerprints[arg] for arg in node.children))
            calls[key].append(node)
    findings = []
    for (name, arguments), matching_calls in calls.items():
        for index, arg in enumerate(matching_calls[0].children):
            value = argument_value(arg)
            if value.kind != "unary" or value.value != "-":
                continue
            unsigned = replace(value.children[0], role=value.role)
            fingerprint = _exact_fingerprint(unsigned, fingerprints)
            if arg.kind == "named_argument":
                fingerprint = _exact_fingerprint(arg, {value: fingerprint})
            unsigned_key = (name, (*arguments[:index], fingerprint, *arguments[index + 1:]))
            for signed_call in matching_calls:
                for unsigned_call in calls.get(unsigned_key, ()):
                    findings.append(GuardFinding(
                        "W1", WARN, f"Two {name} calls differ by unary minus on one corresponding argument.",
                        min(signed_call.span_start, unsigned_call.span_start),
                        max(signed_call.span_end, unsigned_call.span_end),
                    ))
    return findings


def evaluate_expression_guard(
    expression: str | ParsedExpression, *, strict_self_ratio: bool = False,
) -> GuardResult:
    """Evaluate every applicable rule using the captured self-ratio policy."""
    strict_self_ratio = strict_self_ratio is True
    try:
        ast = parse_fastexpr(expression) if isinstance(expression, str) else expression
    except FastExprSyntaxError as error:
        finding = GuardFinding("S0", STRICT_REJECT, error.reason, error.offset, error.offset)
        return GuardResult(expression, STRICT_REJECT, (finding,), strict_self_ratio, not_evaluated=_AST_RULES)

    datafields = extract_datafields(ast)
    fingerprints = _exact_fingerprints(ast.root)
    verified: dict[ExpressionNode, bool] = {}
    depths: dict[ExpressionNode, int] = {}
    findings = []
    deepest = None
    uses_grouping = False
    for node in walk(ast.root, postorder=True):
        node_findings = []
        if node.kind == "call":
            node_findings.extend(_call_findings(node))
        elif node.literal_type == "string":
            node_findings.append(_finding("S6", "Use bare identifiers in expressions. Quoted strings are disallowed.", node))
        verified[node] = (
            not (node.coverage_gaps or node.signature_error or node_findings)
            and all(verified[child] for child in node.children)
        )
        if node.kind == "binary":
            node_findings.extend(_binary_findings(node, fingerprints, verified, strict_self_ratio))
        findings.extend(node_findings)
        uses_grouping |= node.role == "group"
        depths[node] = max((depths[child] for child in node.children), default=0) + (node.kind in _OPERATIONS)
        if node.kind in _OPERATIONS and (deepest is None or depths[node] > depths[deepest]):
            deepest = node

    if not datafields and not uses_grouping and verified[ast.root]:
        findings.append(_finding("S4", "Expression is constant and references no datafields.", ast.root))
    findings.extend(_mirrored_findings(ast.root, fingerprints))
    if deepest is not None and depths[deepest] >= 4:
        findings.append(_finding("W4", f"Operator nesting reaches depth {depths[deepest]}.", deepest, WARN))
    findings.sort(key=lambda finding: (finding.span_start, finding.span_end, finding.code))
    verdict = max((finding.severity for finding in findings), key=_SEVERITY.__getitem__, default=PASS)
    return GuardResult(ast.raw_expression, verdict, tuple(findings), strict_self_ratio, ast, datafields, ast.coverage_gaps)
