"""Build Spec 026 robustness obligations and evaluate frozen evidence offline."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime, time, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from operator import ge, gt, le, lt
from random import Random
from statistics import median
from sys import version_info

from app.quality_guards import ast_dedup as ast
from app.submission_hub.power_pool import tokenize_fastexpr
from app.submission_hub.service import canonical_sha256

from .clinic import decimal_number, final_signal, finite_number, replace_signal
from .combo_planner import MIN_COMMON_INTERVALS, daily_intervals, daily_sharpe
from .settings_tuner import effective_settings


WINDOW_LADDER = (5, 10, 22, 44, 66, 126, 252, 504, 1008, 1260)
DECAY_LADDER = (0, 1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30)
MAX_SPIKE = 0.15
MEDIUM_SHARPE_RATIO = 0.85
MIN_GATE_GAP = 0.30
MAX_FILTER_DROP = 0.50
MAX_FLIP_RATIO = 0.70
MIN_LAG1_RATIO = 0.60
MIN_OTHER_NEUT_RATIO = 0.60
MIN_DROP_YEAR_RATIO = 0.70
MIN_HALF_RATIO = 0.40
MAX_P_SHARPE_BELOW_1 = 0.10
PC_LIMIT = 0.70
BATCH_LIMIT = 8
MAX_SENDS = 48
BOOTSTRAP_BLOCK = 20
BOOTSTRAP_DRAWS = 1000

_SETTINGS = ("decay", "truncation", "neutralization", "maxTrade")
_DEFAULT_DOMAINS = {"window": {"min": 1}, "decay": {"min": 0}, "truncation": {"min": 0, "max": 1},
                    "maxTrade": {"levels": ["OFF", "ON"]}}
_COMPARE = {"<", "<=", ">", ">=", "==", "!="}
_COMPARE_CALLS = {"less", "less_equal", "greater", "greater_equal", "equal", "not_equal"}
_LOGIC_CALLS = {"and": 2, "or": 2, "not": 1, "is_nan": 1}
# These positional signatures are documented FastExpr control operators that
# have no slot registry in Spec 025. Other unverified signatures stay unknown.
_CONTROL_ARITY = {"trade_when": 3, "if_else": 3, **_LOGIC_CALLS, **dict.fromkeys(_COMPARE_CALLS, 2)}
_FLAGS = {Decimal(-1), Decimal(0), Decimal(1)}


def fingerprint(expression, base_settings, *, scope=None):
    """Bind the raw Unicode source and complete effective settings to the scope."""
    return canonical_sha256(("rescue-robustness", 1, scope, expression, effective_settings(base_settings)))


def variant_hash(base_fingerprint, expression, settings):
    return canonical_sha256(("rescue-robustness-variant", 1, base_fingerprint, expression, effective_settings(settings)))


def _control(node):
    return (node.kind == "call" and node.value in _CONTROL_ARITY and len(node.children) == _CONTROL_ARITY[node.value]
            and all(child.kind != "named_argument" for child in node.children))


def _comparison(node):
    return ((node.kind == "binary" and node.value in _COMPARE) or (_control(node) and node.value in _COMPARE_CALLS))


def _numeric(node):
    literal = ast.numeric_literal(node)
    if literal is None or not isinstance(literal.value, Decimal):
        return None, None
    return literal, literal.value.copy_negate() if node.kind == "unary" and node.value == "-" else literal.value


def _operand_roles(node):
    if _comparison(node):
        return ("threshold", "threshold")
    if node.kind == "ternary" or (_control(node) and node.value == "if_else"):
        return ("flag", "flag", "flag")
    if _control(node) and node.value == "trade_when":
        return ("flag", "constant", "flag")
    if ((node.kind == "binary" and node.value in {"&&", "||"}) or (node.kind == "unary" and node.value == "!")
            or (_control(node) and node.value in _LOGIC_CALLS and node.value != "is_nan")):
        return ("flag",) * len(node.children)
    if node.kind == "named_argument":
        return ("flag" if node.value in {"dense", "useStd"} else
                "threshold" if node.value in {"limit", "std"} else "constant",)
    if node.kind == "binary" and node.value == "*" and any(_comparison(child) for child in node.children):
        return ("flag", "flag")
    return ("constant",) * len(node.children)


def _number_span(node, literal, tokens, offsets):
    start = bisect_left(offsets, node.span_start)
    while tokens[start][1] == "(":
        start += 1
    if node is literal:
        return offsets[start], offsets[start] + len(tokens[start][1])
    # Keep a sign and any parentheses inside the signed operand together.
    end = bisect_left(offsets, literal.span_end) - 1
    return offsets[start], offsets[end] + len(tokens[end][1])


def _parameters(parsed, settings, domains):
    tokens = list(tokenize_fastexpr(parsed.raw_expression))
    offsets = [token[2] for token in tokens]
    parameters = []
    pending = [(parsed.root, "constant", None)]
    while pending:
        node, role, reason = pending.pop()
        if node.role == "lookback":
            role = "window"
        elif node.role == "group":
            role = "flag"
        literal, value = _numeric(node)
        if literal is not None:
            if role == "flag" and value in _FLAGS:
                continue
            role = "constant" if role == "flag" else role
            start, end = _number_span(node, literal, tokens, offsets)
            identifier = f"literal:{start}:{end}"
            parameters.append(dict(id=identifier, role=role, token_start=start, token_end=end,
                                   original_value=int(value) if literal.literal_type == "integer" else value,
                                   literal_type=literal.literal_type, reason=reason))
            continue
        if node.role == "lookback" and node.kind != "named_argument":
            parameters.append(dict(id=f"window:{node.span_start}:{node.span_end}", role="window",
                                   token_start=node.span_start, token_end=node.span_end, original_value=None,
                                   literal_type=None, reason="WINDOW_LITERAL_UNVERIFIED"))
        for child, child_role in reversed(list(zip(node.children, _operand_roles(node)))):
            unverified = ((child.role == "unverified" and not _control(node)) or
                          (node.kind == "call" and node.signature_error))
            child_reason = "OPERAND_ROLE_UNVERIFIED" if unverified else reason if node.kind == "named_argument" else None
            pending.append((child, child_role, child_reason))
    for key in _SETTINGS:
        parameters.append(dict(id=f"setting:{key}", role=key, token_start=None, token_end=None,
                               original_value=settings.get(key), literal_type=None,
                               reason=None if key in settings else "BASE_SETTING_MISSING"))
    for parameter in parameters:
        role, identifier = parameter["role"], parameter["id"]
        domain = domains.get(identifier, domains.get(role, {}))
        parameter.update(domain={**_DEFAULT_DOMAINS.get(role, {}), **domain}, rationale_required=True)
    return parameters


def validate_rationales(parameters, rationales, *, fingerprint=None, rationale_fingerprint=None):
    """Return exact missing, short, and unknown occurrence IDs for the draft."""
    required = {row["id"] for row in parameters if row["rationale_required"]}
    rationales = rationales or {}
    mismatch = rationale_fingerprint is not None and rationale_fingerprint != fingerprint
    missing = sorted(required if mismatch else required - rationales.keys())
    short = sorted(key for key in required & rationales.keys() if not mismatch and (
        not isinstance(rationales[key], str) or sum(not char.isspace() for char in rationales[key]) < 15
    ))
    unknown = sorted(rationales.keys() - required)
    return dict(valid=not (missing or short or unknown or mismatch), missing_param_ids=missing,
                short_param_ids=short, unknown_param_ids=unknown, fingerprint=fingerprint,
                reason="RATIONALE_FINGERPRINT_MISMATCH" if mismatch else "UNKNOWN_PARAMETER_ID" if unknown else
                "RATIONALE_REQUIRED" if missing or short else None)


def extract_parameters(expression, base_settings, *, domains=None, rationales=None):
    parameters = _parameters(ast.parse_fastexpr(expression), effective_settings(base_settings), domains or {})
    result = validate_rationales(parameters, rationales)
    for row in parameters:
        row["rationale_status"] = ("MISSING" if row["id"] in result["missing_param_ids"] else
                                   "SHORT" if row["id"] in result["short_param_ids"] else "VALID")
    return parameters


def _numeric_domain(domain, integral):
    def number(value):
        value = decimal_number(value)
        if value is None:
            raise ValueError("INVALID_PARAMETER_DOMAIN")
        return value

    low, high = (number(domain[key]) if key in domain else None for key in ("min", "max"))
    if low is not None and high is not None and low > high:
        raise ValueError("INVALID_PARAMETER_DOMAIN")
    levels = sorted({number(level) for level in domain.get("levels", ())}) if "levels" in domain else None
    if levels is not None:
        levels = [level for level in levels if (low is None or level >= low) and (high is None or level <= high)
                  and (not integral or level == level.to_integral_value())]
    return low, high, levels


def _neighbours(parameter, allow_none):
    """Yield (direction, value, state, reason), including excluded directions."""
    role, value, domain = (parameter[key] for key in ("role", "original_value", "domain"))
    if parameter["reason"] or domain.get("verified") is False:
        yield "UNKNOWN", None, "UNKNOWN", parameter["reason"] or "PARAMETER_DOMAIN_UNVERIFIED"
        return
    if role in {"neutralization", "maxTrade"}:
        if role == "neutralization" and "levels" not in domain:
            yield "UNKNOWN", None, "UNKNOWN", "NEUTRALIZATION_DOMAIN_UNVERIFIED"
            return
        levels = sorted({effective_settings({role: level})[role] for level in domain["levels"]})
        alternatives = (level for level in (levels if role == "neutralization" else ("OFF" if value == "ON" else "ON",))
                        if level != value)
        for level in alternatives:
            reason = ("OUTSIDE_DOMAIN" if level not in levels else
                      "NONE_REQUIRES_OPT_IN" if level == "NONE" and not allow_none else None)
            yield level, level, "EXCLUDED" if reason else "PENDING", reason
        return
    value = decimal_number(value)
    integral = role in {"window", "decay"} or parameter["literal_type"] == "integer"
    if value is None or (integral and value != value.to_integral_value()):
        yield "UNKNOWN", None, "UNKNOWN", "NUMERIC_PARAMETER_UNVERIFIED"
        return
    low, high, levels = _numeric_domain(domain, integral)
    ladder = WINDOW_LADDER if role == "window" else DECAY_LADDER if role == "decay" else None
    if ladder:
        legal = [level for level in ladder if (low is None or level >= low) and (high is None or level <= high)
                 and (levels is None or level in levels)]
        for direction, candidates in (("LOWER", [level for level in legal if level < value]),
                                      ("HIGHER", [level for level in legal if level > value])):
            if candidates:
                yield direction, candidates[-1 if direction == "LOWER" else 0], "PENDING", None
            else:
                yield direction, None, "EXCLUDED", "NO_IN_DOMAIN_LADDER_NEIGHBOUR"
        return
    with localcontext() as context:
        context.prec = max(context.prec, len(value.as_tuple().digits) + 4)
        step = abs(value) / 10 if value else Decimal("0.01")
        if integral:
            step = max(Decimal(1), step)
        for direction, target in (("LOWER", value - step), ("HIGHER", value + step)):
            if levels is not None:
                chosen = min(levels, key=lambda level: (abs(level - target), level), default=None)
            elif integral:
                lower = target.to_integral_value(rounding=ROUND_FLOOR)
                chosen = lower + int(target - lower > Decimal("0.5"))
                if low is not None:
                    chosen = max(chosen, low.to_integral_value(rounding=ROUND_CEILING))
                if high is not None:
                    chosen = min(chosen, high.to_integral_value(rounding=ROUND_FLOOR))
            else:
                chosen = max(target, low) if low is not None else target
                chosen = min(chosen, high) if high is not None else chosen
            if chosen is None or chosen == value or (low is not None and chosen < low) or (high is not None and chosen > high):
                yield direction, chosen, "EXCLUDED", "NO_DISTINCT_IN_DOMAIN_LEVEL"
            else:
                yield direction, int(chosen) if integral else chosen, "PENDING", None


def _gate_edits(parsed):
    """Yield the exact inversion/removal edits of each recognized control site."""
    source = parsed.raw_expression
    for node in ast.walk(parsed.root):
        if node.kind == "ternary" or (_control(node) and node.value == "if_else"):
            condition, signal, _ = node.children
            yield condition, (node, f"({source[signal.span_start:signal.span_end]})"), None
        elif _control(node) and node.value == "trade_when":
            for index, off in ((0, "1"), (2, "-1")):
                condition = node.children[index]
                if _numeric(condition)[1] not in _FLAGS and condition.literal_type != "boolean":
                    yield condition, (condition, off), None
        elif node.kind == "binary" and node.value == "*":
            for operand in node.children:
                if _comparison(operand):
                    yield operand, (operand, "1"), None
        elif node.kind == "call" and not _control(node) and (
            node.value not in ast.OPERATOR_SIGNATURES or node.signature_error
        ):
            yield node, None, "GATE_TRANSFORMATION_UNVERIFIED"


def generate_variants(expression, base_settings, *, scope=None, domains=None, allow_none=False,
                      rationales=None, rationale_fingerprint=None, baseline_required=False, evidence=None,
                      holdout_period=None, send_cap=MAX_SENDS):
    """Return the deterministic preview manifest. Evidence is keyed by exact variant ID."""
    if type(send_cap) is not int or not 0 <= send_cap <= MAX_SENDS:
        raise ValueError("INVALID_ROBUSTNESS_SEND_CAP")
    parsed = ast.parse_fastexpr(expression)
    settings = effective_settings(base_settings)
    base = fingerprint(expression, settings, scope=scope)
    rationales_status = validate_rationales(
        parameters := _parameters(parsed, settings, domains or {}), rationales,
        fingerprint=base, rationale_fingerprint=rationale_fingerprint,
    )
    for row in parameters:
        row["rationale_status"] = ("MISSING" if row["id"] in rationales_status["missing_param_ids"] else
                                   "SHORT" if row["id"] in rationales_status["short_param_ids"] else "VALID")
    variants, obligations, blocked = {}, [], []

    def add(kind, subject, direction, *, parameter_id=None, changed=expression, options=None, change=None,
            state="PENDING", reason=None):
        options = settings if options is None else options
        obligation_id = f"{kind}:{subject}:{direction}"
        identity = variant_hash(base, changed, options) if state == "PENDING" else None
        obligation = dict(id=obligation_id, kind=kind, parameter_id=parameter_id, state=state, reason=reason,
                          variant_id=identity, change=change)
        obligations.append(obligation)
        row = dict(variant_id=identity, kind=kind, parameter_id=parameter_id, expression=changed, settings=options,
                   changes=[] if change is None else [change], obligation_ids=[obligation_id], preflight=None,
                   reuse_ref=None, state=state, reasons=[reason] if reason else [])
        if identity is None:
            blocked.append(row)
        elif identity in variants:
            variants[identity]["obligation_ids"].append(obligation_id)
            if change is not None and change not in variants[identity]["changes"]:
                variants[identity]["changes"].append(change)
        else:
            variants[identity] = row

    if baseline_required:
        add("BASELINE", "base", "original")
    for parameter in parameters:
        key, start, end, old = (parameter[name] for name in ("id", "token_start", "token_end", "original_value"))
        kind = "OTHER_NEUTRALIZATION" if parameter["role"] == "neutralization" else "NEIGHBOUR"
        for direction, value, state, reason in _neighbours(parameter, allow_none):
            changed, options = expression, settings
            if state == "PENDING" and start is None:
                options = {**settings, parameter["role"]: value}
            elif state == "PENDING":
                rendered = str(value)
                if parameter["literal_type"] == "real" and "." not in rendered and "E" not in rendered:
                    rendered += ".0"
                changed = expression[:start] + rendered + expression[end:]
            change = dict(parameter_id=key, token_start=start, token_end=end, before=old, after=value)
            add(kind, key, direction, parameter_id=key, changed=changed, options=options, change=change,
                state=state, reason=reason)
            if kind == "OTHER_NEUTRALIZATION" and state != "EXCLUDED":
                add("NEIGHBOUR", key, direction, parameter_id=key, changed=changed, options=options,
                    change=change, state=state, reason=reason)
    signal = final_signal(parsed.root)
    for kind, render in (("LAG1", lambda text: f"ts_delay(({text}), 1)"), ("FLIP", lambda text: f"-({text})")):
        if signal is None:
            add(kind, "signal", "placebo", state="UNKNOWN", reason="FINAL_SIGNAL_MISSING")
        else:
            add(kind, "signal", "placebo", changed=replace_signal(parsed, render),
                change=dict(token_start=signal.span_start, token_end=signal.span_end,
                            before=expression[signal.span_start:signal.span_end], after=render(expression[signal.span_start:signal.span_end])))
    gate_edits = list(_gate_edits(parsed))
    for condition, removal, reason in gate_edits:
        start, end = condition.span_start, condition.span_end
        subject = f"{start}:{end}"
        if reason:
            for kind in ("GATE_INVERSION", "FILTER_REMOVAL"):
                add(kind, subject, "placebo", state="UNKNOWN", reason=reason)
            continue
        for kind, (target, replacement) in (("GATE_INVERSION", (condition, f"!({expression[start:end]})")),
                                            ("FILTER_REMOVAL", removal)):
            left, right = target.span_start, target.span_end
            add(kind, subject, "placebo", changed=expression[:left] + replacement + expression[right:],
                change=dict(token_start=left, token_end=right, before=expression[left:right], after=replacement))
    for identity, row in variants.items():
        saved = (evidence or {}).get(identity)
        if _verified_result(saved, base, identity, holdout_period) and saved.get("reference"):
            row.update(state="REUSED", reuse_ref=saved["reference"])
    reuse_count = sum(row["state"] == "REUSED" for row in variants.values())
    sends = len(variants) - reuse_count
    blockers = ([rationales_status["reason"]] if not rationales_status["valid"] else [])
    if sends > send_cap:
        blockers.append("BUDGET_EXHAUSTED")
    return dict(expression=expression, base_settings=settings, fingerprint=base, scope=scope, parameters=parameters,
                holdout_period=holdout_period, gate_status="UNKNOWN" if any(item[2] for item in gate_edits) else
                "PRESENT" if gate_edits else "ABSENT", variants=[*variants.values(), *blocked], obligations=obligations,
                rationale_validation=rationales_status, batch_limit=BATCH_LIMIT, required_new_sends=sends,
                reuse_count=reuse_count, send_cap=send_cap, can_confirm=not blockers, blockers=blockers, brain_calls=0)


def _verified_result(row, base, identity, period):
    return (isinstance(row, dict) and row.get("verified") is True and row.get("state") == "COMPLETED"
            and period is not None and row.get("fingerprint") == base and row.get("variant_id") == identity
            and canonical_sha256(row.get("period")) == canonical_sha256(period))


def _period_endpoints(period, calendar):
    # A local date pair names the prior and final endpoints directly. API
    # periods select ending dates with half-open UTC bounds.
    if not isinstance(period, dict):
        return period
    try:
        start, end = (datetime.fromisoformat(period[key]) for key in ("from", "to"))
        if start.utcoffset() is None or end.utcoffset() is None or start >= end or not period.get("calendar_ref"):
            return None
        days = [datetime.combine(date.fromisoformat(day), time(), timezone.utc) for day in calendar]
        first, after = bisect_left(days, start), bisect_left(days, end)
        if 0 < first < after < len(days):
            return calendar[first - 1], calendar[after - 1]
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def _rule(code, comparator, threshold, observed=None, *, obligation=None, coverage=None, reason=None,
          evidence=None, applicable=True):
    obligation = obligation or {}
    if not applicable:
        status = "NOT_APPLICABLE"
    elif observed is None:
        status, reason = "INCOMPLETE", reason or "MISSING_REQUIRED_EVIDENCE"
    else:
        status = "PASS" if {"<=": le, ">=": ge, "<": lt, ">": gt}[comparator](observed, threshold) else "FAIL"
        if status == "FAIL" and reason is None:
            reason = "THRESHOLD_NOT_MET"
    return dict(code=code, obligation_id=obligation.get("id"), parameter_id=obligation.get("parameter_id"),
                variant_ids=obligation.get("variant_ids", [obligation["variant_id"]] if obligation.get("variant_id") else []),
                status=status, observed=observed, comparator=comparator, threshold=threshold, coverage=coverage or {},
                reason=reason, evidence=evidence or {})


def _ratio(numerator, denominator):
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return finite_number(Decimal(str(numerator)) / Decimal(str(denominator)))


def _drop(ratio):
    return float(max(0, 1 - Decimal(str(ratio)))) if ratio is not None else None


def _intervals(row, calendar, endpoints):
    try:
        return daily_intervals(row.get("pnl"), calendar, endpoints)
    except (KeyError, TypeError, ValueError, OverflowError):
        return dict(increments={}, status="UNKNOWN", reason="INVALID_DAILY_PNL_EVIDENCE")


def _matched(base, other, period):
    base_values, values = base["increments"], other["increments"]
    shared = sorted(base_values.keys() & values.keys())
    coverage = dict(period=period, matched_intervals=len(shared), minimum=MIN_COMMON_INTERVALS,
                    baseline_intervals=len(base_values), variant_intervals=len(values),
                    observed_period=[shared[0][0], shared[-1][1]] if shared else None)
    if len(shared) < MIN_COMMON_INTERVALS:
        return None, None, coverage, other.get("reason") or base.get("reason") or "INSUFFICIENT_MATCHED_INTERVALS"
    baseline = daily_sharpe([base_values[pair] for pair in shared])
    variant = daily_sharpe([values[pair] for pair in shared])
    reason = ("MATCHED_BASELINE_SHARPE_NOT_POSITIVE" if baseline is None or baseline <= 0 else
              "VARIANT_SHARPE_UNDEFINED" if variant is None else None)
    return baseline, variant, coverage, reason


def _year_groups(calendar, endpoints, complete_years):
    # To include a boundary year, the calendar must establish its first and
    # last trading days or the caller must supply verified complete years.
    start, end = endpoints
    by_year = defaultdict(list)
    for day in calendar:
        by_year[int(day[:4])].append(day)
    complete = set(complete_years) if complete_years is not None else {
        year for year in by_year if int(calendar[0][:4]) < year < int(calendar[-1][:4])
    }
    previous = dict(zip(calendar[1:], calendar))
    return sorted(year for year in complete & by_year.keys()
                  if by_year[year][0] in previous and start <= previous[by_year[year][0]] and by_year[year][-1] <= end)


def _bootstrap(increments, seed, draws):
    pairs = sorted(increments)
    blocks = []
    run_length = 0
    previous_end = None
    for index, (start, end) in enumerate(pairs):
        run_length = run_length + 1 if start == previous_end else 1
        previous_end = end
        if run_length >= BOOTSTRAP_BLOCK:
            blocks.append([increments[pair] for pair in pairs[index - BOOTSTRAP_BLOCK + 1:index + 1]])
    coverage = dict(intervals=len(pairs), block_size=BOOTSTRAP_BLOCK, contiguous_blocks=len(blocks), draws=draws,
                    draws_evaluated=0)
    if len(pairs) < MIN_COMMON_INTERVALS or not blocks:
        return None, coverage, "INSUFFICIENT_BOOTSTRAP_COVERAGE"
    rng = Random(seed)
    below = 0
    for _ in range(draws):
        sample = []
        while len(sample) < len(pairs):
            sample.extend(blocks[rng.randrange(len(blocks))])
        sharpe = daily_sharpe(sample[:len(pairs)])
        if sharpe is None:
            return None, coverage, "BOOTSTRAP_DRAW_SHARPE_UNDEFINED"
        coverage["draws_evaluated"] += 1
        below += sharpe < 1
    return below / draws, coverage, None


def judge(manifest, baseline, evidence, *, calendar_dates, holdout_period=None, complete_years=None,
          seed=0, draws=BOOTSTRAP_DRAWS, production_neighbours=False):
    """Judge the manifest using verified COMPLETED results with exact period and PnL.

    Each variant result carries fingerprint, variant_id, period, verified,
    state and pnl. The native baseline may omit variant_id and state. Supply
    complete_years only when the region calendar verifies those whole years.
    Production correlation rows also require prod_corr_verified=True.
    """
    if type(seed) is not int or not 0 <= seed < 2**53 or type(draws) is not int or draws <= 0:
        raise ValueError("INVALID_BOOTSTRAP_CONFIGURATION")
    frozen = manifest.get("holdout_period")
    period = frozen if holdout_period is None else holdout_period
    same_period = period is not None and (frozen is None or canonical_sha256(frozen) == canonical_sha256(period))
    calendar = sorted(set(calendar_dates or ()))
    endpoints = _period_endpoints(period, calendar)
    base = manifest["fingerprint"]
    baseline_id = variant_hash(base, manifest["expression"], manifest["base_settings"])
    obligations = manifest["obligations"]
    baseline_required = any(row["kind"] == "BASELINE" for row in obligations)
    if baseline_required:
        baseline = (evidence or {}).get(baseline_id) or baseline
    baseline = baseline or {}
    if not baseline_required:
        baseline = {"state": "COMPLETED", "variant_id": baseline_id, **baseline}
    baseline_verified = same_period and _verified_result(baseline, base, baseline_id, period)
    base_intervals = (_intervals(baseline, calendar, endpoints) if baseline_verified else
                      dict(increments={}, reason="BASELINE_EVIDENCE_UNVERIFIED"))
    increments = base_intervals["increments"]
    pairs = sorted(increments)
    endpoints_verified = bool(pairs and endpoints and (pairs[0][0], pairs[-1][1]) == tuple(endpoints))
    full_coverage = endpoints_verified and not base_intervals.get("missing_intervals")
    full_sharpe = daily_sharpe([increments[pair] for pair in pairs]) if endpoints_verified else None
    positive = full_sharpe is not None and full_sharpe > 0
    coverage = dict(period=period, intervals=len(pairs), endpoints_verified=endpoints_verified,
                    missing_intervals=base_intervals.get("missing_intervals", []))
    baseline_reason = (base_intervals.get("reason") or "HOLDOUT_ENDPOINTS_UNVERIFIED" if not endpoints_verified else
                       "BASELINE_SHARPE_NOT_POSITIVE" if not positive else None)
    baseline_obligation = next((row for row in obligations if row["kind"] == "BASELINE"), None)
    rules = [_rule("BASELINE", ">", 0, obligation=baseline_obligation, coverage=coverage, reason=baseline_reason,
                   observed=full_sharpe if positive else None, evidence={"sharpe": full_sharpe})]

    matched = {}
    for row in obligations:
        identity = row["variant_id"]
        if identity is None or identity in matched or row["kind"] == "BASELINE":
            continue
        saved = (evidence or {}).get(identity)
        if same_period and _verified_result(saved, base, identity, period):
            other = _intervals(saved, calendar, endpoints)
        else:
            state = saved.get("state") if isinstance(saved, dict) else None
            other = dict(increments={}, reason=state if state in {"CANCELLED", "FAILED"} else "VARIANT_EVIDENCE_UNVERIFIED")
        matched[identity] = _matched(base_intervals, other, period)

    def comparison(row):
        baseline_sharpe, sharpe, overlap, reason = matched.get(
            row["variant_id"], (None, None, {}, row["reason"] or "VARIANT_UNAVAILABLE"),
        )
        observed = None if reason else _ratio(sharpe, baseline_sharpe)
        return observed, overlap, reason, dict(baseline_sharpe=baseline_sharpe, variant_sharpe=sharpe)

    by_kind, by_parameter = defaultdict(list), defaultdict(list)
    for row in obligations:
        by_kind[row["kind"]].append(row)
        by_parameter[row["parameter_id"]].append(row)
    for parameter in manifest["parameters"]:
        key = parameter["id"]
        rows = [row for row in by_parameter[key] if row["kind"] == "NEIGHBOUR"]
        if parameter["role"] == "neutralization":
            if not by_parameter[key]:
                rules.append(_rule("OTHER_NEUTRALIZATION", ">=", MIN_OTHER_NEUT_RATIO, applicable=False,
                                   obligation={"parameter_id": key}, reason="NO_PERMITTED_ALTERNATIVE_NEUTRALIZATION"))
            if not rows:
                continue
        required = [row for row in rows if row["state"] != "EXCLUDED"]
        all_excluded = bool(rows) and not required
        comparisons = [(row, *comparison(row)) for row in required]
        ratios = [ratio for _, ratio, _, _, _ in comparisons if ratio is not None]
        reasons = {row["id"]: reason for row, ratio, _, reason, _ in comparisons if ratio is None}
        ready = bool(required) and len(ratios) == len(required)
        group = dict(id=f"NEIGHBOURS:{key}", parameter_id=key,
                     variant_ids=list(dict.fromkeys(row["variant_id"] for row in required if row["variant_id"])))
        # Equivalent variants count once in the median while covering all obligations.
        distinct = {row["variant_id"]: ratio for row, ratio, _, _, _ in comparisons if ratio is not None}
        details = dict(comparisons=[dict(obligation_id=row["id"], ratio=ratio, coverage=overlap, reason=reason, **inputs)
                                    for row, ratio, overlap, reason, inputs in comparisons], missing=reasons)
        for code, comparator, threshold, observed in (
            ("NEIGHBOUR_SPIKE", "<=", MAX_SPIKE, _drop(max(ratios)) if ready else None),
            ("MEDIUM_SHARPE_RATIO", ">=", MEDIUM_SHARPE_RATIO, median(distinct.values()) if ready else None),
        ):
            rules.append(_rule(code, comparator, threshold, observed, obligation=group, evidence=details,
                               coverage=dict(required=len(required), measured=len(ratios)),
                               applicable=not all_excluded,
                               reason=(rows[0].get("reason") or "NO_DISTINCT_IN_DOMAIN_LEVEL") if all_excluded else (
                                   None if ready else "REQUIRED_NEIGHBOURS_MISSING")))

    for kind, comparator, threshold in (
        ("GATE_INVERSION", ">=", MIN_GATE_GAP), ("FILTER_REMOVAL", "<=", MAX_FILTER_DROP),
        ("FLIP", "<=", MAX_FLIP_RATIO), ("LAG1", ">=", MIN_LAG1_RATIO),
        ("OTHER_NEUTRALIZATION", ">=", MIN_OTHER_NEUT_RATIO),
    ):
        if not by_kind[kind] and kind != "OTHER_NEUTRALIZATION":
            absent = kind in {"GATE_INVERSION", "FILTER_REMOVAL"} and manifest.get("gate_status") == "ABSENT"
            rules.append(_rule(kind, comparator, threshold, applicable=not absent,
                               reason="GATE_ABSENCE_VERIFIED" if absent else "REQUIRED_PLACEBO_MISSING"))
        for row in by_kind[kind]:
            ratio, overlap, reason, inputs = comparison(row)
            observed = ratio
            if kind == "FILTER_REMOVAL":
                observed = _drop(ratio)
            if kind == "GATE_INVERSION" and reason is None:
                observed = finite_number(Decimal(str(inputs["baseline_sharpe"])) - Decimal(str(inputs["variant_sharpe"])))
            rules.append(_rule(kind, comparator, threshold, observed, obligation=row, coverage=overlap, reason=reason,
                               evidence=inputs, applicable=row["state"] != "EXCLUDED"))

    years = _year_groups(calendar, endpoints, complete_years) if endpoints_verified else []
    subset_ready = positive and full_coverage
    if len(years) < 2:
        rules.append(_rule("DROP_YEAR", ">=", MIN_DROP_YEAR_RATIO, coverage={**coverage, "complete_years": years, "minimum": 2},
                           reason="TWO_COMPLETE_TRADING_YEARS_REQUIRED"))
    for year in years if len(years) >= 2 else ():
        kept = [increments[pair] for pair in pairs if int(pair[1][:4]) != year]
        sharpe = daily_sharpe(kept) if subset_ready else None
        rules.append(_rule("DROP_YEAR", ">=", MIN_DROP_YEAR_RATIO, _ratio(sharpe, full_sharpe),
                           obligation={"id": f"DROP_YEAR:{year}"}, coverage={**coverage, "subset_intervals": len(kept)},
                           evidence=dict(omitted_year=year, sharpe=sharpe, baseline_sharpe=full_sharpe),
                           reason=None if subset_ready else "FULL_HOLDOUT_COVERAGE_REQUIRED"))
    midpoint = len(pairs) // 2
    for index, half in enumerate((pairs[:midpoint], pairs[midpoint:]), 1):
        sharpe = daily_sharpe([increments[pair] for pair in half]) if subset_ready and len(half) >= 125 else None
        rules.append(_rule("HALF_SAMPLE", ">=", MIN_HALF_RATIO, _ratio(sharpe, full_sharpe),
                           obligation={"id": f"HALF_SAMPLE:{index}"}, coverage={**coverage, "subset_intervals": len(half), "minimum": 125},
                           evidence=dict(sharpe=sharpe, baseline_sharpe=full_sharpe),
                           reason=None if subset_ready and len(half) >= 125 else "HALF_SAMPLE_COVERAGE_INCOMPLETE"))
    observed, boot_coverage, boot_reason = (_bootstrap(increments, seed, draws) if positive else
                                            (None, {}, baseline_reason))
    rules.append(_rule("BOOTSTRAP", "<=", MAX_P_SHARPE_BELOW_1, observed, reason=boot_reason,
                       coverage={**coverage, **boot_coverage}, evidence=dict(seed=seed, sharpe_cutoff=1,
                       algorithm_version=1, python_version=list(version_info[:3]))))

    def prod_corr(row):
        value = finite_number(row.get("prod_corr")) if row.get("prod_corr_verified") is True else None
        return value if value is not None and -1 <= value <= 1 else None

    pc = prod_corr(baseline) if baseline_verified else None
    if not production_neighbours or (pc is not None and not 0.60 <= pc < PC_LIMIT):
        rules.append(_rule("PRODUCTION_NEIGHBOUR", "<", PC_LIMIT, applicable=False, evidence={"base_prod_corr": pc},
                           reason="PRODUCTION_CHECK_DISABLED" if not production_neighbours else "BASE_OUTSIDE_NEAR_LIMIT_BAND"))
    else:
        neighbours = [row for row in by_kind["NEIGHBOUR"] if row["state"] != "EXCLUDED"]
        for row in neighbours or [None]:
            identity = row["variant_id"] if row else None
            saved = (evidence or {}).get(identity)
            verified = pc is not None and _verified_result(saved, base, identity, period)
            value = prod_corr(saved) if verified else None
            rules.append(_rule("PRODUCTION_NEIGHBOUR", "<", PC_LIMIT, value, obligation=row,
                               coverage=dict(verified=int(value is not None), required=1), evidence={"base_prod_corr": pc},
                               reason="BASE_PRODUCTION_CORRELATION_UNVERIFIED" if pc is None else
                               "NEIGHBOUR_PRODUCTION_CORRELATION_UNVERIFIED" if value is None else None))
    statuses = {rule["status"] for rule in rules}
    return dict(verdict="INCOMPLETE" if "INCOMPLETE" in statuses else "FAIL" if "FAIL" in statuses else "PASS",
                rules=rules, fingerprint=base, holdout_period=period, brain_calls=0)
