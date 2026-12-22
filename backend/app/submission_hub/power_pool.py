"""Evaluate FastExpr budgets and classify Submission Hub candidates."""

from __future__ import annotations

import re
from copy import deepcopy
from math import isfinite
from typing import Any


PP_MAX_OPERATORS = 8
PP_MAX_FIELDS = 3
PP_MIN_SHARPE = 1.0
PP_MAX_PP_CORR = 0.50
REGULAR_MAX_CORR = 0.70
FREE_OPERATORS = frozenset({"ts_backfill", "group_backfill"})
GROUPING_FIELDS = frozenset({"country", "industry", "subindustry", "currency", "market", "sector", "exchange"})
COMBINED_LABELS = (
    "PP+ATOM+REGULAR", "PP+REGULAR", "PP+ATOM", "PURE_PP", "ATOM+REGULAR", "ATOM", "REGULAR", "NONE",
)
_LABEL_BY_TRACKS = dict(zip(
    (
        (True, True, True), (True, False, True), (True, True, False), (True, False, False),
        (False, True, True), (False, True, False), (False, False, True), (False, False, False),
    ),
    COMBINED_LABELS,
    strict=True,
))

Token = tuple[str, str, int]
Check = dict[str, Any]
_TOKEN = re.compile(
    r"(?P<SPACE>\s+)|(?P<COMMENT>//[^\r\n]*|/\*[\s\S]*?\*/|\#[^\r\n]*)"
    r"""|(?P<STRING>"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*')"""
    r"|(?P<NUMBER>(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
    r"|(?P<IDENTIFIER>[A-Za-z_][A-Za-z_0-9]*)"
    r"|(?P<OPERATOR><=|>=|==|!=|&&|\|\||[+\-*/^<>?%!])"
    r"|(?P<DELIMITER>[(),;=:])",
)
_LITERALS = frozenset({"true", "false", "nan", "inf", "none", "null"})
_PRECEDENCE = {
    "?": 1, "||": 2, "&&": 3, "==": 4, "!=": 4, "<": 5, ">": 5, "<=": 5, ">=": 5,
    "+": 6, "-": 6, "*": 7, "/": 7, "%": 7, "^": 8,
}
_UNRESOLVED = frozenset({"PENDING", "MISSING", "ERROR"})


def tokenize_fastexpr(expression: str) -> list[Token]:
    """Return token kind, literal text, and zero-based source offset."""
    tokens: list[Token] = []
    offset = 0
    while offset < len(expression):
        match = _TOKEN.match(expression, offset)
        if match is None or (expression.startswith("/*", offset) and match.lastgroup != "COMMENT"):
            raise ValueError(f"Unrecognized FastExpr token at offset {offset}")
        kind = match.lastgroup
        if kind is not None and kind not in ("SPACE", "COMMENT"):
            tokens.append((kind, match[0], offset))
        offset = match.end()
    return tokens


class _ExpressionBudget:
    def __init__(self, expression: str) -> None:
        self.tokens = [*tokenize_fastexpr(expression), ("END", "", len(expression))]
        self.index = 0
        self.gross = 0
        self.free_calls = dict.fromkeys(sorted(FREE_OPERATORS), 0)
        self.fields: set[str] = set()
        self.variables: set[str] = set()

    @property
    def token(self) -> Token:
        return self.tokens[self.index]

    def _accept(self, value: str) -> bool:
        if self.token[1] != value:
            return False
        self.index += 1
        return True

    def _expect(self, value: str) -> None:
        if not self._accept(value):
            raise ValueError(f"Expected {value!r} at offset {self.token[2]}")

    def _assignment(self) -> bool:
        return self.token[0] == "IDENTIFIER" and self.tokens[self.index + 1][1] == "="

    def parse(self) -> None:
        while True:
            variable = None
            if self._assignment():
                variable = self.token[1]
                self.index += 2
            self._expression()
            if variable is not None:
                self.variables.add(variable)
            if self.token[0] == "END":
                break
            self._expect(";")
            if self.token[0] == "END":
                break

    def _expression(self, minimum: int = 1) -> None:
        self._operand()
        while (precedence := _PRECEDENCE.get(self.token[1], 0)) >= minimum:
            operator = self.token[1]
            self.index += 1
            self.gross += 1
            if operator == "?":
                self._expression()
                self._expect(":")
            self._expression(precedence if operator in {"^", "?"} else precedence + 1)

    def _operand(self) -> None:
        kind, value, offset = self.token
        if value in ("+", "-", "!"):
            self.index += 1
            self.gross += value != "+"
            self._operand()
        elif self._accept("("):
            self._expression()
            self._expect(")")
        elif kind in ("NUMBER", "STRING"):
            self.index += 1
        elif kind == "IDENTIFIER":
            self.index += 1
            if self._accept("("):
                self.gross += 1
                if value in FREE_OPERATORS:
                    self.free_calls[value] += 1
                if not self._accept(")"):
                    while True:
                        if self._assignment():
                            self.index += 2
                        self._expression()
                        if not self._accept(","):
                            break
                    self._expect(")")
            elif value not in self.variables and value.lower() not in _LITERALS:
                self.fields.add(value)
        else:
            raise ValueError(f"Expected operand at offset {offset}")


def _compute_budget(
    expression: str, language: str, platform_count: int | None, field_datasets: dict[str, str | None] | None,
    *, count_is_net: bool = False,
) -> dict[str, Any]:
    platform = platform_count if type(platform_count) is int else None
    budget: dict[str, Any] = {
        "pp_budget_ok": False, "operators_pp": None, "operator_count_source": "unknown",
        "local_gross": None, "platform_operator_count": platform, "platform_count_is_net": count_is_net,
        "free_operators_json": {}, "fields_json": [], "n_fields": None,
        "excluded_grouping_fields_json": [], "datasets_json": {}, "single_dataset": False, "issues": [],
    }
    if language.upper() == "PYTHON":
        return {**budget, "operator_count_source": "na_python", "issues": ["PYTHON_INELIGIBLE_FOR_POWER_POOL"]}
    if language.upper() != "FASTEXPR":
        return {**budget, "issues": ["UNSUPPORTED_EXPRESSION_LANGUAGE"]}
    try:
        parsed = _ExpressionBudget(expression)
        parsed.parse()
    except ValueError as error:
        return {**budget, "issues": ["FASTEXPR_SYNTAX_UNKNOWN"], "syntax_error": str(error)}
    except RecursionError:
        return {**budget, "issues": ["FASTEXPR_SYNTAX_UNKNOWN"], "syntax_error": "Expression nesting is too deep"}

    gross = parsed.gross if platform is None else platform
    net = gross if platform is not None and count_is_net else gross - sum(parsed.free_calls.values())
    fields = sorted(parsed.fields - GROUPING_FIELDS)
    field_datasets = field_datasets or {}
    datasets = {field: field_datasets.get(field) or None for field in fields}
    known_datasets = {dataset for dataset in datasets.values() if dataset is not None}
    issues = []
    if net < 0:
        issues.append("INVALID_OPERATOR_COUNT")
    elif net > PP_MAX_OPERATORS:
        issues.append("PP_OPERATOR_LIMIT_EXCEEDED")
    if len(fields) > PP_MAX_FIELDS:
        issues.append("PP_FIELD_LIMIT_EXCEEDED")
    return {
        **budget, "pp_budget_ok": not issues, "operators_pp": net if net >= 0 else None,
        "operator_count_source": "unknown" if net < 0 else "local" if platform is None else "platform",
        "local_gross": parsed.gross, "free_operators_json": parsed.free_calls, "fields_json": fields,
        "n_fields": len(fields), "excluded_grouping_fields_json": sorted(parsed.fields & GROUPING_FIELDS),
        "datasets_json": datasets, "single_dataset": len(known_datasets) == 1 and None not in datasets.values(),
        "issues": issues,
    }


def compute_expression_budget(
    expression: str, *, language: str = "FASTEXPR", platform_operator_count: int | None = None,
    field_datasets: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Count the local expression, optionally using the platform's gross count."""
    return _compute_budget(expression, language, platform_operator_count, field_datasets)


def _check_name(check: Check) -> str:
    return str(check.get("name") or "").strip().upper()


def _check_status(check: Check) -> str:
    return str(check.get("result") or check.get("status") or "MISSING").strip().upper()


def check_pp_description(
    description: str | None, native_checks: list[Check] | None = None,
) -> dict[str, Any]:
    length = len((description or "").strip())
    checks = [check for check in native_checks or [] if _check_name(check).startswith("POWER_POOL_DESCRIPTION")]
    states = [_check_status(check) for check in checks]
    return {
        "ok": length >= 100 and all(state == "PASS" for state in states),
        "length_ok": length >= 100, "character_count": length, "minimum_characters": 100,
        "native_checks": deepcopy(checks), "native_statuses": states,
        "source": "user_description", "description_missing": length < 100,
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


def _corr_blockers(
    checks: list[Check], name: str, limit: float, estimate: Any,
) -> list[str]:
    if not checks:
        checks = [{"result": "MISSING"}]
    blockers = []
    for check in checks:
        status = _check_status(check)
        value = _number(check.get("value"))
        if status in _UNRESOLVED and isinstance(estimate, dict) and estimate.get("status") == "OK":
            local_value = _number(estimate.get("abs_value"))
            if local_value is not None and 0 <= local_value < limit:
                continue
        if status != "PASS":
            blockers.append(f"{name}:{status}")
        elif check.get("value") is not None and (value is None or abs(value) >= limit):
            blockers.append(f"{name}:CORRELATION_LIMIT")
    return blockers


def _track_checks(checks: list[Check], track: str) -> list[Check]:
    return [check for check in checks if (
        str(check.get("track") or "").upper() in ({"PP", "POWER_POOL"} if track == "POWER_POOL" else {track})
        or _check_name(check) == track
        or _check_name(check).startswith(f"{track}_")
        or _check_name(check) == f"MATCHES_{track}"
    )]


def _themes(payload: dict[str, Any], checks: list[Check]) -> list[Any]:
    native_theme_checks = [
        check for check in checks
        if _check_name(check) == "MATCHES_POWER_POOL" or "THEME" in _check_name(check)
    ]
    passed = [check for check in native_theme_checks if _check_status(check) == "PASS"]
    supplied = payload.get("pp_themes_matched", payload.get("pp_themes_matched_json"))
    themes = []
    if isinstance(supplied, list) and (not native_theme_checks or passed):
        themes.extend(theme for theme in supplied if theme)
    for check in passed:
        matches = check.get("themes", check.get("matches"))
        evidence = matches if isinstance(matches, list) else [check.get("theme") or _check_name(check)]
        for item in evidence:
            if item and item not in themes:
                themes.append(item)
    return themes


def evaluate_classification(
    alpha_payload: dict[str, Any], *, local_corr: dict[str, Any] | None = None,
    field_datasets: dict[str, str | None] | None = None, atom_live_rules_verified: bool = True,
) -> dict[str, Any]:
    """Classify three independent tracks and report unresolved native submission gates."""
    regular = alpha_payload.get("regular")
    regular = regular if isinstance(regular, dict) else {}
    settings = alpha_payload.get("settings")
    settings = settings if isinstance(settings, dict) else {}
    metrics = alpha_payload.get("is")
    metrics = metrics if isinstance(metrics, dict) else {}
    expression = alpha_payload.get("expression", regular.get("code"))
    language = str(alpha_payload.get("language") or settings.get("language") or "FASTEXPR").upper()
    platform_count = alpha_payload.get("platform_operator_count", regular.get("operatorCount"))
    count_source = alpha_payload.get("operator_count_source", regular.get("operatorCountSource"))
    budget = _compute_budget(
        expression if isinstance(expression, str) else "", language, platform_count, field_datasets,
        count_is_net=count_source == "BRAIN_PP_NET",
    )
    raw_checks = alpha_payload.get("native_checks", alpha_payload.get("checks", metrics.get("checks", [])))
    checks = [check for check in raw_checks if isinstance(check, dict)] if isinstance(raw_checks, list) else []
    by_name: dict[str, list[Check]] = {}
    for check in checks:
        by_name.setdefault(_check_name(check), []).append(check)

    local_corr = local_corr or {}
    pp_checks = _track_checks(checks, "POWER_POOL")
    atom_checks = _track_checks(checks, "ATOM")
    regular_checks = [
        check for check in checks
        if check not in pp_checks and check not in atom_checks
        and str(check.get("track") or "REGULAR").upper() == "REGULAR"
        and _check_name(check) not in {"SELF_CORRELATION", "PROD_CORRELATION"}
    ]
    regular_blockers = [
        f"{_check_name(check)}:{_check_status(check)}"
        for check in regular_checks if _check_status(check) != "PASS"
    ]
    regular_blockers.extend(_corr_blockers(
        by_name.get("SELF_CORRELATION", []), "SELF_CORRELATION", REGULAR_MAX_CORR, local_corr.get("local_self_corr"),
    ))
    regular_blockers.extend(_corr_blockers(
        by_name.get("PROD_CORRELATION", []), "PROD_CORRELATION", REGULAR_MAX_CORR, None,
    ))

    sharpe = _number(alpha_payload.get("sharpe", metrics.get("sharpe")))
    themes = _themes(alpha_payload, pp_checks)
    pp_blockers = list(budget["issues"])
    if sharpe is None:
        pp_blockers.append("PP_SHARPE_MISSING")
    elif sharpe < PP_MIN_SHARPE:
        pp_blockers.append("PP_SHARPE_BELOW_MINIMUM")
    if not themes:
        pp_blockers.append("PP_THEME_UNVERIFIED")
    pp_blockers.extend(
        f"{_check_name(check)}:{_check_status(check)}"
        for check in pp_checks
        if _check_name(check) not in {"POWER_POOL_CORRELATION", "MATCHES_POWER_POOL"}
        and not _check_name(check).startswith("POWER_POOL_DESCRIPTION")
        and "THEME" not in _check_name(check)
        and _check_status(check) != "PASS"
    )
    pp_applicable = not pp_blockers
    pp_blockers.extend(_corr_blockers(
        by_name.get("POWER_POOL_CORRELATION", []), "POWER_POOL_CORRELATION", PP_MAX_PP_CORR,
        local_corr.get("local_pp_corr"),
    ))

    atom_blockers = []
    if not budget["single_dataset"]:
        atom_blockers.append("ATOM_SINGLE_DATASET_UNVERIFIED")
    if not (alpha_payload.get("atom_candidate") is True or any(_check_status(check) == "PASS" for check in atom_checks)):
        atom_blockers.append("ATOM_CANDIDATE_EVIDENCE_MISSING")
    atom_blockers.extend(
        f"{_check_name(check)}:{_check_status(check)}"
        for check in atom_checks if _check_status(check) != "PASS"
    )

    pp_ok, atom_ok, regular_ok = not pp_blockers, not atom_blockers, not regular_blockers
    label = _LABEL_BY_TRACKS[pp_ok, atom_ok, regular_ok]
    description = alpha_payload.get("description")
    description_check = check_pp_description(description if isinstance(description, str) else None, checks)
    description_check["required"] = label == "PURE_PP"
    if label == "PURE_PP" and not description_check["ok"]:
        if description_check["description_missing"]:
            pp_blockers.append("PURE_PP_DESCRIPTION_TOO_SHORT")
        for state in description_check["native_statuses"]:
            if state != "PASS":
                pp_blockers.append(f"POWER_POOL_DESCRIPTION:{state}")
    if not atom_live_rules_verified:
        atom_blockers.append("ATOM_LIVE_RULES_UNVERIFIED")

    native_correlations = ["SELF_CORRELATION", "PROD_CORRELATION"]
    requested_track = str(alpha_payload.get("track") or "").upper()
    if pp_applicable or "POWER_POOL_CORRELATION" in by_name or requested_track in {"PP", "POWER_POOL"}:
        native_correlations.append("POWER_POOL_CORRELATION")
    lock_reasons = []
    for name in native_correlations:
        states = [_check_status(check) for check in by_name.get(name, [])] or ["MISSING"]
        lock_reasons.extend(f"{name}:{state}" for state in states if state not in {"PASS", "FAIL", "WARNING"})

    count_provenance = {
        "platform": "BRAIN_PP_NET" if budget["platform_count_is_net"] else "BRAIN_GROSS",
        "local": "LOCAL",
    }.get(budget["operator_count_source"], "UNKNOWN")
    return {
        "language": language, "expression_budget_json": budget,
        "operator_count_source": count_provenance,
        "operators_pp": budget["operators_pp"], "n_fields": budget["n_fields"],
        "free_operators_json": budget["free_operators_json"], "fields_json": budget["fields_json"],
        "excluded_grouping_fields_json": budget["excluded_grouping_fields_json"],
        "datasets_json": budget["datasets_json"],
        "single_dataset": budget["single_dataset"] if None not in budget["datasets_json"].values() else None,
        "combined_label": label, "atom_estimated": True,
        "track_results_json": {
            "REGULAR": {"eligible": regular_ok}, "POWER_POOL": {"eligible": pp_ok},
            "ATOM": {"eligible": atom_ok, "atom_estimated": True, "live_rules_verified": atom_live_rules_verified},
        },
        "native_checks_json": {
            "raw": deepcopy(raw_checks),
            "normalized_statuses": {name: [_check_status(check) for check in items] for name, items in by_name.items()},
        },
        "local_corr_json": deepcopy(local_corr),
        "ac10_submit_locked": bool(lock_reasons), "ac10_lock_reasons": sorted(set(lock_reasons)),
        "regular_blockers_json": sorted(set(regular_blockers)), "pp_blockers_json": sorted(set(pp_blockers)),
        "atom_blockers_json": sorted(set(atom_blockers)), "pp_themes_matched_json": deepcopy(themes),
        "description_missing": label == "PURE_PP" and description_check["description_missing"],
        "description_check_json": description_check,
    }
