"""Typed FastExpr parsing, exact identity, and ordered subtree comparison."""

from __future__ import annotations

from collections.abc import Collection, Generator, Iterator
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from types import MappingProxyType

from app.submission_hub.power_pool import (
    GROUPING_FIELDS,
    _LITERALS,
    _PRECEDENCE,
    tokenize_fastexpr,
)
from app.submission_hub.service import canonical_sha256


GRAMMAR_VERSION = 1
IDENTIFIER_EQUIVALENCE_VERSION = 1
SIGNATURE_REGISTRY_VERSION = 1
FIELD_CATALOG_VERSION = "price-volume-v1"
_BASE_FIELDS = frozenset({"open", "high", "low", "close", "volume", "vwap", "returns"})
_NUMBER_TYPES = frozenset({"integer", "real"})
_PARAMETER_ROLES = frozenset({"lookback", "keyword"})


@dataclass(frozen=True, slots=True)
class Parameter:
    name: str
    role: str = "data"


@dataclass(frozen=True, slots=True)
class OperatorSignature:
    required: tuple[Parameter, ...]
    options: tuple[Parameter, ...] = ()
    check_arity: bool = False
    returns_group: bool = False


def _options(*names: str) -> tuple[Parameter, ...]:
    return tuple(Parameter(name, "keyword") for name in names)


_X = Parameter("x")
_Y = Parameter("y")
_D = Parameter("d", "lookback")
_GROUP = Parameter("group", "group")

# D1 rule scope and the bundled Operator Atlas signatures. Match exact spellings
# for call, field, group and keyword names. The shared lexer verifies case
# equivalence only for its reserved literals.
OPERATOR_SIGNATURES = MappingProxyType({
    **{name: OperatorSignature((_X,), check_arity=True) for name in ("log", "abs", "sign", "zscore")},
    **{name: OperatorSignature((_X, _Y), check_arity=True) for name in ("max", "min", "signed_power")},
    "rank": OperatorSignature((_X,), _options("rate"), check_arity=True),
    "normalize": OperatorSignature((_X,), _options("useStd", "limit"), check_arity=True),
    "winsorize": OperatorSignature((_X,), _options("std", "range"), check_arity=True),
    **{name: OperatorSignature((_X, _D)) for name in (
        "ts_zscore", "ts_mean", "ts_std_dev", "ts_delta", "ts_sum", "ts_min", "ts_max",
        "ts_arg_max", "ts_arg_min", "ts_delay", "ts_product",
    )},
    "ts_rank": OperatorSignature((_X, _D), _options("constant")),
    "ts_scale": OperatorSignature((_X, _D), _options("constant")),
    "ts_decay_linear": OperatorSignature((_X, _D), _options("dense")),
    "ts_backfill": OperatorSignature((_X, _D), _options("k")),
    "ts_corr": OperatorSignature((_X, _Y, _D)),
    "ts_covariance": OperatorSignature((_Y, _X, _D)),
    **{name: OperatorSignature((_X, _GROUP)) for name in (
        "group_rank", "group_neutralize", "group_zscore", "group_scale", "group_sum", "group_max", "group_min",
    )},
    "group_mean": OperatorSignature((_X, Parameter("weight"), _GROUP)),
    "densify": OperatorSignature((_GROUP,), returns_group=True),
    "bucket": OperatorSignature((_X,), _options("range"), returns_group=True),
})


class FastExprSyntaxError(ValueError):
    def __init__(self, message: str, offset: int) -> None:
        self.offset = offset
        self.reason = message
        super().__init__(f"{message} at offset {offset}")


@dataclass(frozen=True, slots=True)
class CoverageGap:
    kind: str
    symbol: str
    reason: str
    span_start: int
    span_end: int


@dataclass(frozen=True, slots=True, eq=False)
class ExpressionNode:
    """Typed node whose span includes any source parentheses around it."""

    kind: str
    span_start: int
    span_end: int
    value: str | Decimal | bool | None = None
    children: tuple[ExpressionNode, ...] = ()
    role: str = "data"
    literal_type: str | None = None
    coverage_gaps: tuple[CoverageGap, ...] = ()
    signature_error: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedExpression:
    raw_expression: str
    root: ExpressionNode
    field_catalog_version: str
    grammar_version: int = GRAMMAR_VERSION
    identifier_equivalence_version: int = IDENTIFIER_EQUIVALENCE_VERSION
    signature_registry_version: int = SIGNATURE_REGISTRY_VERSION

    @property
    def coverage_gaps(self) -> tuple[CoverageGap, ...]:
        return tuple(sorted(
            (gap for node in walk(self.root) for gap in node.coverage_gaps),
            key=lambda gap: (gap.span_start, gap.span_end, gap.kind, gap.symbol, gap.reason),
        ))


_ParseFrame = Generator["_ParseFrame", ExpressionNode, ExpressionNode]


def argument_value(node: ExpressionNode) -> ExpressionNode:
    return node.children[0] if node.kind == "named_argument" else node


def _with_role(node: ExpressionNode, role: str) -> ExpressionNode:
    if node.kind == "named_argument":
        return replace(node, role=role, children=(replace(argument_value(node), role=role),))
    return replace(node, role=role)


def _gap(node: ExpressionNode, kind: str, symbol: str, reason: str) -> CoverageGap:
    return CoverageGap(kind, symbol, reason, node.span_start, node.span_end)


def _bind_arguments(
    arguments: tuple[ExpressionNode, ...], signature: OperatorSignature,
) -> tuple[tuple[ExpressionNode, ...], tuple[str, ...], tuple[CoverageGap, ...]]:
    parameters = {param.name: param for param in (*signature.required, *signature.options)}
    bound: set[str] = set()
    tagged = []
    errors = []
    gaps = []
    positional = 0
    seen_named = False
    for arg in arguments:
        if arg.kind == "named_argument":
            seen_named = True
            parameter = parameters.get(arg.value)
            reason = f"Unknown keyword {arg.value!r}." if parameter is None else None
        else:
            parameter = signature.required[positional] if positional < len(signature.required) else None
            positional += 1
            reason = None
            if parameter is None:
                reason = "Unexpected positional argument."
            elif seen_named:
                reason = "Positional argument follows a named argument."
        if parameter is not None:
            if parameter.name in bound:
                reason = f"Duplicate binding for {parameter.name!r}."
            bound.add(parameter.name)
        if reason:
            errors.append(reason)
            gaps.append(_gap(arg, "argument", arg.value if arg.kind == "named_argument" else "", reason))
        tagged.append(_with_role(arg, parameter.role if parameter is not None else "unverified"))
    for parameter in signature.required:
        if parameter.name not in bound:
            errors.append(f"Missing required argument {parameter.name!r}.")
    return tuple(tagged), tuple(errors), tuple(gaps)


def _lex_error(source: str, offset: int, reason: str) -> FastExprSyntaxError:
    if source.startswith("/*", offset):
        return FastExprSyntaxError("Unterminated block comment", len(source))
    if source[offset] in {"'", '"'}:
        escaped = False
        for index in range(offset + 1, len(source)):
            char = source[index]
            if char == "\n" or (char == "\r" and not escaped):
                return FastExprSyntaxError("Unterminated string literal", index)
            escaped = not escaped and char == "\\"
        return FastExprSyntaxError("Unterminated string literal", len(source))
    return FastExprSyntaxError(reason, offset)


class _Parser:
    def __init__(self, source: str) -> None:
        try:
            self.tokens = [*tokenize_fastexpr(source), ("END", "", len(source))]
        except ValueError as error:
            reason, _, offset = str(error).rpartition(" at offset ")
            raise _lex_error(source, int(offset), reason) from error
        self.index = 0
        self.locals: set[str] = set()

    @property
    def token(self) -> tuple[str, str, int]:
        return self.tokens[self.index]

    def _take(self) -> tuple[str, str, int]:
        token = self.token
        self.index += 1
        return token

    def _expect(self, value: str) -> int:
        if self.token[1] != value:
            raise FastExprSyntaxError(f"Expected {value!r}", self.token[2])
        return self._take()[2] + len(value)

    def _binding(self) -> bool:
        return self.token[0] == "IDENTIFIER" and self.tokens[self.index + 1][1] == "="

    def parse(self) -> ExpressionNode:
        statements = []
        while True:
            if self._binding():
                _, name, start = self._take()
                if name.lower() in _LITERALS:
                    raise FastExprSyntaxError("Expected a local variable name", start)
                self._take()
                value = self._parse_expression()
                self.locals.add(name)
                statement = ExpressionNode("assignment", start, value.span_end, name, (value,))
            else:
                statement = self._parse_expression()
            statements.append(replace(statement, role="statement"))
            if self.token[0] == "END":
                if len(statements) == 1:
                    return replace(statements[0], role="root")
                end = statement.span_end
                terminated = False
                break
            end = self._expect(";")
            if self.token[0] == "END":
                terminated = True
                break
        return ExpressionNode("program", statements[0].span_start, end, terminated, tuple(statements), "root")

    def _parse_expression(self) -> ExpressionNode:
        # Pratt frames yield their child parse. An explicit stack keeps valid
        # nesting independent of the Python call stack.
        frames = [self._expression()]
        value = None
        while frames:
            frame = frames[-1]
            try:
                child_frame = next(frame) if value is None else frame.send(value)
            except StopIteration as completed:
                frames.pop()
                value = completed.value
            else:
                frames.append(child_frame)
                value = None
        return value

    def _expression(self, minimum: int = 1) -> _ParseFrame:
        left = yield self._operand()
        while (precedence := _PRECEDENCE.get(self.token[1], 0)) >= minimum:
            _, operator, _ = self._take()
            if operator == "?":
                middle = yield self._expression()
                self._expect(":")
                right = yield self._expression(precedence)
                left = ExpressionNode("ternary", left.span_start, right.span_end, "?:", (left, middle, right))
            else:
                right = yield self._expression(precedence if operator == "^" else precedence + 1)
                left = ExpressionNode("binary", left.span_start, right.span_end, operator, (left, right))
        return left

    def _operand(self) -> _ParseFrame:
        kind, value, start = self.token
        if value in ("+", "-", "!"):
            self._take()
            node = yield self._operand()
            return ExpressionNode("unary", start, node.span_end, value, (node,))
        if value == "(":
            self._take()
            node = yield self._expression()
            return replace(node, span_start=start, span_end=self._expect(")"))
        if kind not in ("NUMBER", "STRING", "IDENTIFIER"):
            raise FastExprSyntaxError("Expected an operand", start)
        self._take()
        end = start + len(value)
        if kind == "NUMBER":
            literal_type = "integer" if value.isdecimal() else "real"
            try:
                number = Decimal(value)
            except InvalidOperation:
                number = None
            numeric_value = number if number is not None and number.is_finite() else value
            return ExpressionNode("literal", start, end, numeric_value, literal_type=literal_type)
        if kind == "STRING":
            # Preserve quotes and escapes where the lexer supplies no equivalence.
            return ExpressionNode("literal", start, end, value, literal_type="string")
        if self.token[1] == "(":
            return (yield self._call(value, start))
        literal = value.lower()
        if literal in _LITERALS:
            if literal in {"true", "false"}:
                return ExpressionNode("literal", start, end, literal == "true", literal_type="boolean")
            literal_type = "nonfinite" if literal in {"nan", "inf"} else "null"
            return ExpressionNode("literal", start, end, literal, literal_type=literal_type)
        return ExpressionNode("local" if value in self.locals else "identifier", start, end, value)

    def _call(self, name: str, start: int) -> _ParseFrame:
        self._take()
        arguments = []
        if self.token[1] != ")":
            while True:
                if self._binding():
                    _, keyword, offset = self._take()
                    self._take()
                    value = yield self._expression()
                    arg = ExpressionNode("named_argument", offset, value.span_end, keyword, (value,))
                else:
                    arg = yield self._expression()
                arguments.append(arg)
                if self.token[1] != ",":
                    break
                self._take()
        end = self._expect(")")
        return ExpressionNode("call", start, end, name, tuple(arguments))


def walk(root: ExpressionNode, *, postorder: bool = False) -> Iterator[ExpressionNode]:
    """Visit nodes without using Python recursion for left-associated expressions."""
    stack = [(root, False)]
    while stack:
        node, visited = stack.pop()
        if postorder and not visited:
            stack.append((node, True))
        else:
            yield node
            if visited:
                continue
        stack.extend((child, False) for child in reversed(node.children))


def _is_datafield(node: ExpressionNode) -> bool:
    return node.kind == "identifier" and node.role != "group"


def _tag_coverage(root: ExpressionNode, known_fields: Collection[str]) -> ExpressionNode:
    # Bind call slots top-down so leaf classification can use their incoming roles.
    tagged: dict[ExpressionNode, ExpressionNode] = {}
    stack = [(root, None)]
    while stack:
        node, prepared = stack.pop()
        if prepared is not None:
            tagged[node] = replace(prepared, children=tuple(tagged[child] for child in prepared.children))
            continue
        children = node.children
        gaps = []
        signature_error = None
        signature = OPERATOR_SIGNATURES.get(node.value) if node.kind == "call" else None
        if node.kind == "call":
            if signature is None:
                gaps.append(_gap(node, "operator", node.value, "Operator signature is unverified."))
                children = tuple(_with_role(child, "unverified") for child in children)
            else:
                children, errors, argument_gaps = _bind_arguments(children, signature)
                gaps.extend(argument_gaps)
                if errors:
                    signature_error = " ".join(errors)
                    if not signature.check_arity:
                        gaps.append(_gap(node, "signature", node.value, signature_error))
        if node.kind != "named_argument" and node.role == "group":
            known_group = node.kind == "identifier" and node.value in GROUPING_FIELDS
            if not (known_group or (signature and signature.returns_group) or node.literal_type == "string"
                    or numeric_literal(node) is not None):
                gaps.append(_gap(node, "group", str(node.value or ""), "Grouping value is unverified."))
        elif _is_datafield(node) and node.value not in known_fields:
            gaps.append(_gap(node, "field", node.value, "Datafield is absent from the verified catalog."))
        elif node.role in _PARAMETER_ROLES and node.kind in {"identifier", "local"}:
            gaps.append(_gap(node, "argument", node.value, "Parameter value is unverified."))
        prepared = replace(node, children=children, coverage_gaps=tuple(gaps), signature_error=signature_error)
        stack.append((node, prepared))
        stack.extend((child, None) for child in reversed(children))
    return tagged[root]


def field_catalog_fingerprint(known_fields: Collection[str]) -> str:
    if known_fields is _BASE_FIELDS:
        return FIELD_CATALOG_VERSION
    return canonical_sha256({
        "domain": "fast_expr_field_catalog", "version": 1, "fields": sorted(set(known_fields)),
    })


def parse_fastexpr(
    expression: str, *, known_fields: Collection[str] = _BASE_FIELDS, field_catalog_version: str | None = None,
) -> ParsedExpression:
    """Parse FastExpr and report gaps against the supplied field catalog."""
    root = _Parser(expression).parse()
    if field_catalog_version is None:
        field_catalog_version = field_catalog_fingerprint(known_fields)
    return ParsedExpression(expression, _tag_coverage(root, known_fields), field_catalog_version)


def _root(ast: ParsedExpression | ExpressionNode) -> ExpressionNode:
    return ast.root if isinstance(ast, ParsedExpression) else ast


def extract_datafields(ast: ParsedExpression | ExpressionNode) -> frozenset[str]:
    """Return field references, including candidates awaiting catalog verification."""
    return frozenset(node.value for node in walk(_root(ast)) if _is_datafield(node))


def numeric_literal(node: ExpressionNode) -> ExpressionNode | None:
    """Find the literal token in a numeric literal or a single signed literal."""
    if node.kind == "unary" and node.value in {"+", "-"}:
        node = node.children[0]
    if node.kind == "literal" and node.literal_type in _NUMBER_TYPES:
        return node
    return None


def _decimal(node: ExpressionNode) -> Decimal | None:
    return node.value if isinstance(node.value, Decimal) else None


def _node_form(node: ExpressionNode, *, skeleton: bool) -> tuple[tuple, tuple[ExpressionNode, ...]]:
    if skeleton and (node.literal_type in _NUMBER_TYPES or (
        node.role in _PARAMETER_ROLES and numeric_literal(node) is not None
    )):
        return (node.role, "numeric_wildcard"), ()
    value = node.value
    if node.literal_type in _NUMBER_TYPES:
        # Keep large exponents in scientific notation when plain D5 decimal
        # rendering would expand one small token into an enormous payload.
        number = _decimal(node)
        if number is not None and number and abs(number.adjusted()) > 4096:
            value = str(number)
    return (node.role, node.kind, node.literal_type, value), node.children


def canonical_form(ast: ParsedExpression | ExpressionNode, *, skeleton: bool = False) -> tuple[tuple, ...]:
    """Serialize an ordered tree as a preorder stream with each node's child count."""
    rows = []
    stack = [_root(ast)]
    while stack:
        label, children = _node_form(stack.pop(), skeleton=skeleton)
        rows.append((*label, len(children)))
        stack.extend(reversed(children))
    return tuple(rows)


def _expression_hash(ast: str | ParsedExpression | ExpressionNode, *, skeleton: bool, domain: str) -> str:
    if isinstance(ast, str):
        ast = parse_fastexpr(ast)
    return canonical_sha256({
        "domain": domain, "version": 1, "grammar": GRAMMAR_VERSION,
        "identifier_equivalence": IDENTIFIER_EQUIVALENCE_VERSION, "signatures": SIGNATURE_REGISTRY_VERSION,
        "tree": canonical_form(ast, skeleton=skeleton),
    })


def canonical_expr_hash(ast: str | ParsedExpression | ExpressionNode) -> str:
    return _expression_hash(ast, skeleton=False, domain="fast_expr_exact")


def core_hash(ast: str | ParsedExpression | ExpressionNode) -> str:
    return _expression_hash(ast, skeleton=True, domain="fast_expr_core")


def _exact_fingerprints(root: ExpressionNode) -> dict[ExpressionNode, str]:
    fingerprints: dict[ExpressionNode, str] = {}
    for node in walk(root, postorder=True):
        fingerprints[node] = _exact_fingerprint(node, fingerprints)
    return fingerprints


def _exact_fingerprint(node: ExpressionNode, fingerprints: dict[ExpressionNode, str]) -> str:
    label, children = _node_form(node, skeleton=False)
    return canonical_sha256((label, tuple(fingerprints[child] for child in children)))


def subtree_index(ast: ParsedExpression | ExpressionNode) -> tuple[dict[str, int], int]:
    """Index complete ordered skeleton subtrees by digest and return total tree size."""
    root = _root(ast)
    subtrees: dict[ExpressionNode, tuple[str, int]] = {}
    stack = [(root, None)]
    while stack:
        node, form = stack.pop()
        if form is None:
            form = _node_form(node, skeleton=True)
            stack.append((node, form))
            stack.extend((child, None) for child in reversed(form[1]))
            continue
        label, children = form
        entries = [subtrees[child] for child in children]
        digest = canonical_sha256((label, tuple(digest for digest, _ in entries)))
        subtrees[node] = digest, 1 + sum(size for _, size in entries)
    return dict(subtrees.values()), subtrees[root][1]


def structural_similarity(left_ast: ParsedExpression | ExpressionNode, right_ast: ParsedExpression | ExpressionNode) -> float:
    left, left_size = subtree_index(left_ast)
    right, right_size = subtree_index(right_ast)
    largest = max((left[key] for key in left.keys() & right.keys()), default=0)
    return largest / min(left_size, right_size)
