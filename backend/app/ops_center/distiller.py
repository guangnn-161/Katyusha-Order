"""Deterministic Spec 027 distillation, exemplar selection and Cost/ROI."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction

from app.analytics import alpha_library
from app.quality_guards import ast_dedup as ast
from app.submission_hub.service import canonical_sha256

RULES_VERSION = "027-gate-fixes-v1"
BRANCHES = ("memetic", "evolution", "heuristics", "osmosis", "rescue_tuner", "submission_hub")
_LEGACY_BRANCHES = tuple("forge" if branch == "osmosis" else branch for branch in BRANCHES)
_RULES = {
    "HIGH_TURNOVER": "Reduce position variability and rerun the same gate on comparable evidence.",
    "LOW_TURNOVER": "Reduce smoothing and rerun the same gate on comparable evidence.",
    "LOW_FITNESS": "Inspect Sharpe, returns and turnover separately before changing the expression.",
    "CONCENTRATION": "Inspect weight dispersion and the names contributing to concentration.",
    "WEIGHT_CONCENTRATION": "Inspect weight dispersion and the names contributing to concentration.",
    "HIGH_WEIGHT_CONCENTRATION": "Inspect weight dispersion and the names contributing to concentration.",
}
_OPERATOR_NODES = {"call", "binary", "unary", "ternary"}
_OUTCOMES = {"SURVIVOR": "survivor_count", "SUBMITTED": "submitted_alpha_count", "ACCEPTED": "accepted_alpha_count"}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _utc(value):
    try:
        if isinstance(value, str) and "T" in value:
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _iso(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _skeleton(parsed):
    rows = []
    bindings = {}
    for role, kind, *payload in ast.canonical_form(parsed, skeleton=True):
        if kind == "numeric_wildcard":
            rows.append((role, kind, payload[0]))
            continue
        literal, value, count = payload
        if kind == "literal":
            value = None
        elif kind == "identifier":
            value = None
        elif kind in {"assignment", "local"}:
            value = bindings.setdefault(value, len(bindings))
        elif kind == "program":
            value = None
        rows.append((role, kind, literal, value, count))
    return tuple(rows)


def operator_skeleton(expression, *, known_fields=()):
    """Serialize an ordered typed FastExpr tree with abstract literals and fields."""
    parsed = ast.parse_fastexpr(expression, known_fields=ast._BASE_FIELDS | set(known_fields))
    return _skeleton(parsed)


def _operator_fields(parsed):
    fields, bindings, operators = {}, {}, []
    for node in ast.walk(parsed.root, postorder=True):
        if node.kind == "local":
            dependencies = bindings.get(node.value, frozenset())
        elif ast._is_datafield(node):
            dependencies = frozenset((node.value,))
        else:
            dependencies = frozenset().union(*(fields[id(child)] for child in node.children))
        fields[id(node)] = dependencies
        if node.kind == "assignment":
            bindings[node.value] = dependencies
        elif node.kind in _OPERATOR_NODES:
            operators.append((node.value, dependencies))
    return operators


def _source_id(row):
    record = row.get("record")
    return row.get("source_id") or (record.get("reference") if isinstance(record, Mapping) else None)


def _cohort(rows, cutoff):
    """Freeze verified verdicts by alpha/context and keep source exclusions separate."""
    cutoff = _utc(cutoff)
    if cutoff is None:
        raise ValueError("Cutoff must include a UTC offset.")
    usable, exclusions = {}, []
    for row in rows:
        source_id, alpha = _source_id(row), row.get("alpha_id")
        stamp = _utc(row.get("as_of", row.get("date")))
        if stamp is not None and stamp > cutoff:
            continue
        reason = row.get("exclusion_reason")
        if reason or row.get("verified") is not True or not all(map(_text, (source_id, alpha, row.get("region")))) or stamp is None:
            exclusions.append(dict(alpha_id=alpha if _text(alpha) else None, source_id=source_id if _text(source_id) else None,
                                   reason=reason if _text(reason) else "SOURCE_EVIDENCE_UNVERIFIED"))
            continue
        context = row.get("context", row.get("settings", {}))
        key = alpha, row["region"], canonical_sha256(context)
        verdict = row.get("verdict")
        if row.get("verdict_verified") is not True or verdict not in ("PASS", "FAIL"):
            verdict = "UNKNOWN"
        candidate = dict(row, source_id=source_id, as_of=_iso(stamp), verdict=verdict)
        # Prefer verified aggregate verdicts, then the latest decision, then a stable source ID.
        order = verdict == "UNKNOWN", -stamp.toordinal(), \
            -(stamp.hour * 3600000000 + stamp.minute * 60000000 + stamp.second * 1000000 + stamp.microsecond), source_id
        previous = usable.get(key)
        if previous is None or order < previous[0]:
            usable[key] = order, candidate
        elif order == previous[0] and candidate != previous[1]:
            # A conflicting projection of the same source never supplies a verdict.
            usable[key] = order, dict(previous[1], exclusion_reason="CONFLICTING_SOURCE_EVIDENCE")
    selected = []
    for _, row in (usable[key] for key in sorted(usable)):
        if row.get("exclusion_reason"):
            exclusions.append({key: row[key] for key in ("alpha_id", "source_id")} | {"reason": row["exclusion_reason"]})
        else:
            selected.append(row)
    return selected, exclusions


def _group_view(groups):
    result = []
    for key, members in sorted(groups.items()):
        verdicts = []
        for records in members.values():
            values = {row["verdict"] for row in records.values()}
            verdicts.append(next(iter(values)) if len(values) == 1 else "UNKNOWN")
        passed, failed = verdicts.count("PASS"), verdicts.count("FAIL")
        denominator = passed + failed
        provenance = [record for alpha in sorted(members) for _, record in sorted(members[alpha].items())]
        result.append(dict(key=key, pass_count=passed, fail_count=failed, unknown_count=verdicts.count("UNKNOWN"),
                           excluded_count=0, denominator=denominator, rate=passed / denominator if denominator else None,
                           reason=None if denominator else "NO_VERIFIED_PASS_OR_FAIL",
                           source_refs=sorted({row["source_id"] for row in provenance}), provenance=provenance))
    return result


def _effectiveness(pairs):
    eligible = {}
    for pair in pairs:
        identity = pair.get("id")
        if (not _text(identity) or pair.get("verified") is not True or pair.get("comparable") is not True
                or pair.get("before") != "FAIL" or pair.get("after") not in ("PASS", "FAIL")):
            continue
        outcomes = eligible.setdefault(identity, set())
        outcomes.add(pair["after"])
    comparable = [next(iter(outcomes)) for outcomes in eligible.values() if len(outcomes) == 1]
    return _ratio(comparable.count("PASS"), len(comparable), "fraction") if comparable else None


def distill(rows, field_metadata, *, cutoff, before_after=()):
    """Group trusted alpha observations by skeleton and transitive operator field roles.

    Field metadata is keyed by exact field ID. Only entries explicitly marked
    verified may attribute dataset/category evidence to an operator occurrence.
    """
    selected, exclusions = _cohort(rows, cutoff)
    skeletons, datasets, categories = (defaultdict(lambda: defaultdict(dict)) for _ in range(3))
    failures = defaultdict(dict)
    unresolved_fields = set()
    ast_versions = (ast.GRAMMAR_VERSION, ast.IDENTIFIER_EQUIVALENCE_VERSION, ast.SIGNATURE_REGISTRY_VERSION)
    for row in selected:
        alpha, source_id, expression = row["alpha_id"], row["source_id"], row.get("expression")
        if not _text(expression):
            exclusions.append(dict(alpha_id=alpha, source_id=source_id, reason="EXPRESSION_MISSING"))
            continue
        try:
            parsed = ast.parse_fastexpr(expression, known_fields=ast._BASE_FIELDS | field_metadata.keys())
        except (ast.FastExprSyntaxError, RecursionError):
            exclusions.append(dict(alpha_id=alpha, source_id=source_id, reason="EXPRESSION_UNPARSEABLE"))
            continue
        skeleton = _skeleton(parsed)
        skeleton_id = canonical_sha256(("ops-027-skeleton", ast_versions, skeleton))
        origin = dict(alpha_id=alpha, source_id=source_id, verdict=row["verdict"], region=row["region"],
                      as_of=row["as_of"], expression=expression)
        origin_key = row["region"], source_id, row["as_of"], expression
        skeletons[skeleton_id][alpha][origin_key] = dict(origin, skeleton=skeleton)
        group_keys = set()
        for operator, field_ids in _operator_fields(parsed):
            for field_id in field_ids:
                meta = field_metadata.get(field_id)
                if not isinstance(meta, Mapping) or meta.get("verified") is not True:
                    unresolved_fields.add(field_id)
                    continue
                for name, groups in (("dataset", datasets), ("category", categories)):
                    value = meta.get(name)
                    if _text(value):
                        groups[operator, value][alpha][origin_key] = origin
                        group_keys.add((name, operator, value))
                    else:
                        unresolved_fields.add(field_id)
        if row["verdict"] == "FAIL":
            for failure in row.get("failures") or ():
                if not isinstance(failure, Mapping) or failure.get("verified") is not True or not _text(failure.get("code")):
                    continue
                code = failure["code"]
                for key in [("skeleton", skeleton_id), *sorted(group_keys)]:
                    failures[code, key][alpha, origin_key] = origin
    patterns = []
    for (code, key), evidence in sorted(failures.items()):
        suggestion = _RULES.get(code)
        pairs = [pair for pair in before_after if pair.get("gate_code") == code and tuple(pair.get("group_key", ())) == key]
        patterns.append(dict(gate_code=code, group_key=key, count=len({alpha for alpha, _ in evidence}),
                             suggestion=suggestion, status="RESEARCH_PROPOSAL" if suggestion else "UNMAPPED",
                             reason=None if suggestion else "NO_VERSIONED_GATE_RULE",
                             rules_version=RULES_VERSION, effectiveness=_effectiveness(pairs) if suggestion else None,
                             source_refs=sorted({row["source_id"] for row in evidence.values()}),
                             evidence=[evidence[k] for k in sorted(evidence)]))
    return dict(skeleton_groups=_group_view(skeletons), operator_dataset_groups=_group_view(datasets),
                operator_category_groups=_group_view(categories), failure_patterns=patterns,
                coverage=dict(as_of=_iso(_utc(cutoff)), verified=len(selected), excluded=len(exclusions),
                              exclusions=sorted(exclusions, key=lambda x: (x["alpha_id"] or "", x["source_id"] or "", x["reason"])),
                              unresolved_fields=sorted(unresolved_fields)),
                rules_version=RULES_VERSION, brain_calls=0)


def _complete_pass(row):
    return row.get("verdict") == "PASS" and row.get("verdict_verified") is True and row.get("gates_complete") is True


def select_playbook_exemplars(rows, *, cutoff, known_fields=(), source_fingerprint=None):
    """Select qualifying verified exemplars and compute the immutable publication basis."""
    selected, exclusions = _cohort(rows, cutoff)
    members = {}
    for row in selected:
        sharpe = alpha_library.score(row.get("sharpe"))
        if sharpe is None or sharpe < 0.50 or not _complete_pass(row) or not _text(row.get("campaign")):
            continue
        try:
            parsed = ast.parse_fastexpr(row.get("expression"), known_fields=ast._BASE_FIELDS | set(known_fields))
            skeleton = _skeleton(parsed)
        except (ast.FastExprSyntaxError, TypeError, RecursionError):
            exclusions.append(dict(alpha_id=row["alpha_id"], source_id=row["source_id"], reason="EXPRESSION_UNPARSEABLE"))
            continue
        op_fields = _operator_fields(parsed)
        operators = sorted({op for op, _ in op_fields})
        datasets = sorted({
            meta["dataset"]
            for _, field_ids in op_fields
            for field_id in field_ids
            for meta in (known_fields.get(field_id) if isinstance(known_fields, Mapping) else None,)
            if isinstance(meta, Mapping) and meta.get("verified") is True and _text(meta.get("dataset"))
        })
        key = row["region"], row["alpha_id"]
        item = dict(alpha_id=row["alpha_id"], region=row["region"], sharpe=sharpe, verdict="PASS",
                    observation_date=row["as_of"], campaign=row["campaign"], skeleton=skeleton,
                    operators=operators, datasets=datasets,
                    expression=row["expression"], source_id=row["source_id"], rule_version=RULES_VERSION)
        previous = members.get(key)
        if (previous is None or item["observation_date"] > previous["observation_date"]
                or (item["observation_date"] == previous["observation_date"] and item["source_id"] < previous["source_id"])):
            members[key] = item
    items = [members[key] for key in sorted(members)]
    exclusions = sorted(exclusions, key=canonical_sha256)
    return dict(items=items, exclusions=exclusions, rules_version=RULES_VERSION, brain_calls=0,
                input_hash=canonical_sha256(("ops-027-playbook", RULES_VERSION, _RULES, source_fingerprint,
                                            (ast.GRAMMAR_VERSION, ast.IDENTIFIER_EQUIVALENCE_VERSION,
                                             ast.SIGNATURE_REGISTRY_VERSION), _iso(_utc(cutoff)), items, exclusions)))


def _identity(row):
    source, identifier = row.get("source"), row.get("id")
    return (source, identifier) if _text(source) and _text(identifier) else None


def _decimal(value):
    if type(value) not in (str, int, Decimal):
        return None
    try:
        amount = Decimal(value)
        return Fraction(amount) if amount.is_finite() and amount >= 0 else None
    except (InvalidOperation, ValueError):
        return None


def _cost(row):
    currency = row.get("currency")
    if not _text(currency) or currency != currency.strip():
        return None
    if row.get("cost_minor") is not None:
        minor, scale = row["cost_minor"], row.get("currency_scale")
        if type(minor) is not int or minor < 0 or type(scale) is not int or scale < 0:
            return None
        return currency, Fraction(minor, 10**scale)
    amount = _decimal(row.get("cost"))
    return None if amount is None else (currency, amount)


def _money(amount, *, quotient=False):
    # Decimal input and FX multiplication produce only factors 2 and 5.
    # Use fixed precision for ratios with a recurring decimal expansion.
    denominator = amount.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        twos += 1
        denominator //= 2
    while denominator % 5 == 0:
        fives += 1
        denominator //= 5
    if denominator == 1:
        scale = max(twos, fives)
        digits = str(amount.numerator * 2**(scale - twos) * 5**(scale - fives)).zfill(scale + 1)
        return (digits[:-scale] + "." + digits[-scale:]).rstrip("0").rstrip(".") if scale else digits
    if not quotient:
        raise ValueError("Cost total lacks a terminating decimal.")
    with localcontext() as context:
        context.prec = 34
        return format(Decimal(amount.numerator) / Decimal(amount.denominator), "f")


def _ratio(numerator, denominator, unit, reason=None):
    if reason is None:
        reason = "INCOMPLETE_INPUTS" if numerator is None or denominator is None else "ZERO_DENOMINATOR" if not denominator else None
    monetary = isinstance(numerator, Fraction)
    value = None
    if reason is None:
        value = _money(numerator / denominator, quotient=True) if monetary else numerator / denominator
    return dict(value=value, reason=reason, status="OK" if reason is None else "UNDEFINED" if reason == "ZERO_DENOMINATOR" else "INCOMPLETE",
                numerator=_money(numerator) if monetary else numerator, denominator=denominator, unit=unit, source_refs=[])


def _unique_in_window(rows, kind, stamp_field, start, end, issues, branches):
    found = defaultdict(list)
    for row in rows:
        instant = _utc(row.get(stamp_field))
        if instant is not None and not start <= instant < end:
            continue
        identity = _identity(row)
        if row.get("verified") is not True or identity is None or instant is None:
            issues.add((kind, row.get("branch") if row.get("branch") in branches else None, identity,
                        "SOURCE_ID_TIME_OR_VERIFICATION_MISSING"))
        else:
            found[identity].append((instant, row))
    fields = ("accepted", "status") if kind == "simulator" else ("tokens", "cost", "cost_minor", "currency_scale", "currency")
    for identity, items in sorted(found.items()):
        instant, first = items[0]
        branch = first.get("branch")
        if any(t != instant or record.get("branch") != branch
               or any(record.get(k) != first.get(k) for k in fields) for t, record in items[1:]):
            issues.add((kind, None, identity, "CONFLICTING_SOURCE_EVIDENCE"))
        elif branch not in branches:
            issues.add((kind, None, identity, "SOURCE_BRANCH_UNATTRIBUTED"))
        else:
            yield branch, identity, first


def _combined_cost(costs, fx):
    if len(costs) == 1:
        currency, value = next(iter(costs.items()))
        return currency, value
    if not costs or not isinstance(fx, Mapping) or fx.get("verified") is not True:
        return None, None
    currency, rates = fx.get("currency"), fx.get("rates")
    if not _text(currency) or not isinstance(rates, Mapping):
        return None, None
    conversions = {key: Fraction(1) if key == currency else _decimal(rates.get(key)) for key in costs}
    if any(not rate for rate in conversions.values()):
        return None, None
    return currency, sum(costs[key] * conversions[key] for key in costs)


def cost_roi(attempts, usage_events, outcomes, *, period_from, period_to, coverage=None, fx=None):
    """Compute a six-branch ledger from trusted records and per-source completeness.

    Records carry a verified source/id/branch and accepted_at, occurred_at, or
    verified_at. Coverage is keyed by branch and attests simulator, usage and
    outcomes independently; expected_usage_ids are optional (source, id) pairs.
    Supply pre-window outcome history to establish first qualifying survivors.
    """
    start, end = _utc(period_from), _utc(period_to)
    if start is None or end is None or start >= end:
        raise ValueError("Expected a nonempty half-open UTC period.")
    attempts, usage_events, outcomes = map(tuple, (attempts, usage_events, outcomes))
    coverage = coverage or {}
    source_branches = set(coverage)
    source_branches.update(
        row["branch"] for rows in (attempts, usage_events, outcomes) for row in rows
        if _text(row.get("branch"))
    )
    # Preserve the Forge partition for legacy ledgers without Osmosis evidence.
    branch_names = _LEGACY_BRANCHES if "forge" in source_branches and "osmosis" not in source_branches else BRANCHES
    issues = set()
    simulations, usage, counts = defaultdict(list), defaultdict(dict), defaultdict(set)
    for branch, _, row in _unique_in_window(attempts, "simulator", "accepted_at", start, end, issues, branch_names):
        simulations[branch].append(row)
    for branch, identity, row in _unique_in_window(usage_events, "usage", "occurred_at", start, end, issues, branch_names):
        usage[branch][identity] = row
    first_survivors = {}
    for row in outcomes:
        stamp, kind, branch, alpha = _utc(row.get("verified_at")), row.get("kind"), row.get("branch"), row.get("alpha_id")
        if stamp is not None and (stamp >= end or (stamp < start and kind != "SURVIVOR")):
            continue
        if row.get("verified") is not True or not _text(alpha) or kind not in _OUTCOMES or stamp is None:
            issues.add(("outcomes", branch if branch in branch_names else None, _identity(row), "OUTCOME_EVIDENCE_UNVERIFIED"))
        elif branch not in branch_names:
            issues.add(("outcomes", None, _identity(row), "SOURCE_BRANCH_UNATTRIBUTED"))
        elif kind == "SURVIVOR" and _complete_pass(row):
            key = branch, alpha
            first_survivors[key] = min(stamp, first_survivors.get(key, stamp))
        elif kind in ("SUBMITTED", "ACCEPTED") and row.get("success") is True:
            counts[branch, kind].add(alpha)
        elif kind != "SURVIVOR" and row.get("success") is not False:
            issues.add(("outcomes", branch, _identity(row), "OUTCOME_DISPOSITION_UNVERIFIED"))
    for (branch, alpha), stamp in first_survivors.items():
        if start <= stamp:
            counts[branch, "SURVIVOR"].add(alpha)

    branches = {}
    for branch in branch_names:
        basis = coverage.get(branch, {})
        complete = {
            kind: basis.get(kind) is True and not any(k == kind and b in (branch, None) for k, b, _, _ in issues)
            for kind in ("simulator", "usage", "outcomes")
        }
        rows = simulations[branch]
        observed_sims = sum(row.get("accepted") is True for row in rows)
        pending = sum(row.get("status") in ("PENDING", "UNRECONCILED", "RECONCILE_REQUIRED")
                      or type(row.get("accepted")) is not bool for row in rows)
        if pending:
            complete["simulator"] = False
        expected_ids = {tuple(identity) for identity in basis.get("expected_usage_ids", ())}
        missing_usage = len(expected_ids - usage[branch].keys())
        missing_tokens = missing_cost = missing_usage
        observed_tokens = 0
        totals = defaultdict(Fraction)
        for row in usage[branch].values():
            tokens = row.get("tokens")
            if type(tokens) is not int or tokens < 0:
                missing_tokens += 1
            else:
                observed_tokens += tokens
            cost = _cost(row)
            if cost is None:
                missing_cost += 1
            else:
                currency, amount = cost
                totals[currency] += amount
        sims = observed_sims if complete["simulator"] else None
        observed_counts = {name: len(counts[branch, kind]) for kind, name in _OUTCOMES.items()}
        denominators = {name: count if complete["outcomes"] else None for name, count in observed_counts.items()}
        money_complete = complete["usage"] and not missing_cost
        currency, combined = _combined_cost(totals, fx) if money_complete else (None, None)
        if money_complete and not totals and _text(basis.get("currency")):
            currency, combined = basis["currency"], Fraction(0)
            totals[currency] = combined
        if not money_complete:
            cost_reason = "COST_EVIDENCE_INCOMPLETE"
        elif combined is None:
            cost_reason = "CURRENCIES_INCOMPATIBLE" if totals else "CURRENCY_UNVERIFIED"
        else:
            cost_reason = None
        reasons = [f"{kind.upper()}_COVERAGE_INCOMPLETE" for kind, verified in complete.items() if not verified]
        if missing_tokens:
            reasons.append("TOKEN_EVIDENCE_INCOMPLETE")
        if cost_reason:
            reasons.append(cost_reason)
        observed_subtotals = [{"currency": key, "amount": _money(value), "status": "OK" if money_complete else "INCOMPLETE"}
                              for key, value in sorted(totals.items())]
        branches[branch] = dict(
            simulation_count=sims, observed_simulation_count=observed_sims, usage_event_count=len(usage[branch]),
            tokens=observed_tokens if complete["usage"] and not missing_tokens else None, observed_tokens=observed_tokens,
            events_missing_tokens=missing_tokens, events_missing_cost=missing_cost, expected_usage_ids_missing=missing_usage,
            pending_count=pending, unreconciled_count=sum(row.get("status") in ("UNRECONCILED", "RECONCILE_REQUIRED") for row in rows),
            **denominators, observed_outcomes=observed_counts,
            monetary_totals=([{"currency": key, "amount": _money(value)} for key, value in sorted(totals.items())]
                             if money_complete and totals else None),
            observed_cost_subtotals=observed_subtotals, reasons=reasons, coverage=complete, metrics=dict(
                sims_per_survivor=_ratio(sims, denominators["survivor_count"], "simulations"),
                sims_per_submitted_alpha=_ratio(sims, denominators["submitted_alpha_count"], "simulations"),
                cost_per_survivor=_ratio(combined, denominators["survivor_count"], currency, cost_reason),
                cost_per_accepted_alpha=_ratio(combined, denominators["accepted_alpha_count"], currency, cost_reason),
            ),
        )
    unattributed = sorted((dict(kind=k, source=(identity or (None, None))[0], id=(identity or (None, None))[1], reason=reason)
                           for k, branch, identity, reason in issues if branch is None), key=canonical_sha256)
    return dict(period={"from": _iso(start), "to": _iso(end)}, branches=branches,
                unattributed=dict(count=len(unattributed), records=unattributed),
                coverage={kind: all(branch["coverage"][kind] for branch in branches.values())
                          for kind in ("simulator", "usage", "outcomes")}, brain_calls=0)
