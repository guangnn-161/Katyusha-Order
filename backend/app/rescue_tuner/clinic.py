"""Offline clinic decisions over frozen library, catalog and Preflight evidence.

The caller resolves scope and provenance. A verified row is explicit about
which measurements, settings, windows and gate outcomes were established.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from decimal import Decimal, InvalidOperation, localcontext
from math import exp, isfinite, log1p, sqrt
from operator import eq, ge, gt, le, lt

from app.quality_guards import ast_dedup as ast
from app.submission_hub.service import canonical_json_bytes, canonical_sha256


TURNOVER_FLOOR = 0.125
_COMPARE = {">": gt, ">=": ge, "<": lt, "<=": le, "==": eq}


def decimal_number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def finite_number(value):
    number = decimal_number(value)
    result = float(number) if number is not None else None
    return result if result is not None and isfinite(result) else None


def fitness(sharpe, returns, turnover):
    sharpe, returns, turnover = map(finite_number, (sharpe, returns, turnover))
    if None in (sharpe, returns, turnover) or turnover < 0:
        return None
    value = sharpe * sqrt(abs(returns) / max(turnover, TURNOVER_FLOOR))
    return value if isfinite(value) else None


def final_signal(root):
    node = root.children[-1] if root.kind == "program" else root
    return None if node.kind == "assignment" else node


def replace_signal(parsed, render):
    signal = final_signal(parsed.root)
    if signal is None:
        raise ValueError("FINAL_SIGNAL_MISSING")
    start, end = signal.span_start, signal.span_end
    source = parsed.raw_expression
    return source[:start] + render(source[start:end]) + source[end:]


def preflight_eligible(evidence):
    if not evidence or evidence.get("status") not in {"PASS", "WARN"}:
        return False
    if evidence.get("mandatory_evaluated") is not True:
        return False
    return evidence.get("status") == "PASS" or evidence.get("warnings_acknowledged") is True


def evaluate_gates(gates):
    """Resolve raw gate records grouped by code, including duplicate conflicts."""
    grouped = defaultdict(list)
    for record in gates or ():
        grouped[record.get("code")].append(record)
    results = []
    for code, records in sorted(grouped.items(), key=lambda item: str(item[0])):
        resolved = []
        for row in records:
            kind = row.get("kind", "QUALITY")
            applies = row.get("applicability")
            observed, threshold = map(decimal_number, (row.get("observed"), row.get("threshold")))
            comparator = row.get("comparator")
            verdict = row.get("verdict")
            reason = row.get("reason")
            margin = None
            if kind in {"TECHNICAL", "PERMISSION"}:
                reason = reason or kind + "_ERROR"
            elif not code or row.get("verified") is not True or applies not in {"APPLICABLE", "NOT_APPLICABLE"}:
                verdict, reason = "UNKNOWN", reason or "GATE_APPLICABILITY_OR_OUTCOME_UNVERIFIED"
            elif applies == "NOT_APPLICABLE":
                if verdict in {"PASS", "FAIL"}:
                    verdict, reason = "UNKNOWN", "CONFLICTING_GATE_EVIDENCE"
                else:
                    verdict = "NOT_APPLICABLE"
            elif verdict not in {"PASS", "FAIL"}:
                verdict, reason = "UNKNOWN", reason or "GATE_OUTCOME_UNVERIFIED"
            if applies == "APPLICABLE" and observed is not None and threshold is not None and comparator in _COMPARE:
                if row.get("verified") is True and row.get("threshold_verified") is not False:
                    margin = threshold - observed if comparator.startswith("<") else observed - threshold
                    if comparator == "==":
                        margin = -abs(margin)
                    if verdict in {"PASS", "FAIL"} and _COMPARE[comparator](observed, threshold) != (verdict == "PASS"):
                        verdict, reason = "UNKNOWN", "CONFLICTING_GATE_EVIDENCE"
            if applies == "APPLICABLE" and margin is None:
                reason = reason or "GATE_MARGIN_EVIDENCE_MISSING"
            resolved.append(dict(code=code, kind=kind, applicability=applies, verdict=verdict,
                                 observed=observed, threshold=threshold, comparator=comparator,
                                 margin=margin, reason=reason))
        first = resolved[0]
        if any(row != first for row in resolved[1:]):
            first = {**first, "kind": "QUALITY", "verdict": "UNKNOWN", "margin": None,
                     "reason": "CONFLICTING_GATE_EVIDENCE"}
        results.append({**first, "evidence": list(records)})
    return results


def turnover_trap(sharpe, returns, turnover, gate, *, sharpe_cutoff=1.25):
    s, r, t = map(decimal_number, (sharpe, returns, turnover))
    target = decimal_number(gate.get("threshold")) if gate else None
    comparator = gate.get("comparator") if gate else None
    result = dict(recomputed_fitness=fitness(sharpe, returns, turnover),
                  floor_fitness=fitness(sharpe, returns, TURNOVER_FLOOR), target_fitness=target,
                  target_max_turnover=None, turnover_reduction=None, comparator=comparator,
                  strict_target=comparator == ">", assumptions=["SHARPE_AND_RETURNS_HELD_FIXED"],
                  rescuable=False, reason=None)
    floor = Decimal("0.125")
    if not gate or gate.get("verdict") != "FAIL" or gate.get("applicability") != "APPLICABLE":
        reason = "VERIFIED_FAILED_FITNESS_GATE_MISSING"
    elif target is None or target <= 0 or comparator not in {">", ">="} or any(
        item.get("threshold_verified") is False for item in gate.get("evidence", [gate])
    ):
        reason = "VERIFIED_POSITIVE_FITNESS_TARGET_MISSING"
    elif None in (s, r, t, result["recomputed_fitness"], result["floor_fitness"]):
        reason = "FINITE_METRICS_REQUIRED"
    elif s <= 0 or s <= decimal_number(sharpe_cutoff):
        reason = "SHARPE_NOT_ABOVE_CUTOFF"
    elif t <= floor:
        reason = "TURNOVER_AT_OR_BELOW_FLOOR"
    else:
        with localcontext() as context:
            context.prec = max(50, sum(len(n.as_tuple().digits) for n in (s, r, t, target)) * 2)
            numerator = abs(r) * s * s
            target_squared = target * target
            passes = _COMPARE[comparator]
            if not passes(numerator, floor * target_squared):
                reason = "FITNESS_FAILS_AT_FLOOR"
            elif passes(numerator, t * target_squared):
                reason = "RECOMPUTED_FITNESS_PASSES"
            else:
                maximum = numerator / target_squared
                return {**result, "rescuable": True, "target_max_turnover": maximum,
                        "turnover_reduction": t - maximum}
    return {**result, "reason": reason}


def _levels(domain):
    if not domain or domain.get("verified") is not True or domain.get("conflicting"):
        return ()
    return tuple(domain.get("levels", ()))


def rescue_suggestions(parsed, settings, domains):
    """Domains contain verified legal levels for the frozen candidate context."""
    result = []
    for key in ("decay", "hump", "neutralization"):
        domain = domains.get(key)
        levels = _levels(domain)
        current = settings.get(key) if key != "hump" else None
        change = None
        reason = None
        if not levels:
            reason = "VERIFIED_DOMAIN_MISSING_OR_EMPTY"
        elif key == "decay":
            old = decimal_number(current)
            change = next((v for v in range(12, 16) if v in levels and old is not None and v > old), None)
            reason = "CURRENT_VALUE_MISSING" if old is None else "NO_HIGHER_PRESET_DECAY"
        elif key == "neutralization":
            change = "MARKET" if isinstance(current, str) and current != "MARKET" and "MARKET" in levels else None
            reason = "CURRENT_VALUE_MISSING" if current is None else "MARKET_UNAVAILABLE_OR_ALREADY_USED"
        else:
            current = domain.get("current")
            if any(node.kind == "call" and node.value == "hump" for node in ast.walk(parsed.root)):
                reason = "EXISTING_HUMP_REQUIRES_VERIFIED_REPLACEMENT"
            else:
                positive = [value for value in map(decimal_number, levels) if value is not None and value > 0]
                change = min(positive, default=None)
                reason = "NO_POSITIVE_HUMP_LEVEL"
        proposal = None
        if change is not None:
            expression = parsed.raw_expression
            updated = dict(settings)
            if key == "hump":
                expression = replace_signal(parsed, lambda signal: f"hump(({signal}), hump={change})")
            else:
                updated[key] = change
            proposal = {"value": change, "expression": expression, "settings": updated}
        result.append(dict(parameter=key, current=current, change=proposal, reason=reason if proposal is None else None))
    return result


def evaluate_near_miss(alpha, *, known_fields=None, sharpe_cutoff=1.25, fitness_cutoff=1.0, domains=None):
    expression = alpha.get("expression", "")
    settings = alpha.get("settings") or {}
    gates = evaluate_gates(alpha.get("gates"))
    failures = [gate for gate in gates if gate["kind"] == "QUALITY" and gate["verdict"] == "FAIL"]
    sharpe, observed_fitness = map(decimal_number, (alpha.get("sharpe"), alpha.get("fitness")))
    reasons = []
    parsed = None
    try:
        parsed = ast.parse_fastexpr(expression, **({} if known_fields is None else {"known_fields": known_fields}))
        if final_signal(parsed.root) is None or any(node.signature_error for node in ast.walk(parsed.root)):
            reasons.append("INVALID_FASTEXPR")
        if parsed.coverage_gaps and alpha.get("expression_verified") is not True:
            reasons.append("FASTEXPR_COVERAGE_UNVERIFIED")
    except (TypeError, ValueError):
        reasons.append("INVALID_FASTEXPR")
    if alpha.get("verified") is not True or alpha.get("status") != "FAIL":
        reasons.append("VERIFIED_NON_PASSING_STATUS_REQUIRED")
    if alpha.get("submitted") is not False or alpha.get("skipped") is not False:
        reasons.append("UNSUBMITTED_UNSKIPPED_STATUS_REQUIRED")
    if alpha.get("gates_complete") is not True or any(
        gate["kind"] == "QUALITY" and gate["verdict"] not in {"PASS", "FAIL", "NOT_APPLICABLE"} for gate in gates
    ):
        reasons.append("QUALITY_GATE_COVERAGE_INCOMPLETE")
    if not 1 <= len(failures) <= 2:
        reasons.append("REQUIRES_ONE_OR_TWO_QUALITY_FAILURES")
    if alpha.get("metrics_verified") is False or not (
        (sharpe is not None and sharpe > decimal_number(sharpe_cutoff))
        or (observed_fitness is not None and observed_fitness > decimal_number(fitness_cutoff))
    ):
        reasons.append("VERIFIED_SHARPE_OR_FITNESS_ABOVE_CUTOFF_REQUIRED")
    trap = turnover_trap(sharpe, alpha.get("returns"), alpha.get("turnover"),
                         next((gate for gate in failures if gate["code"] in {"FITNESS", "LOW_FITNESS"}), None),
                         sharpe_cutoff=sharpe_cutoff) if not reasons else None
    return dict(alpha_id=alpha.get("alpha_id"), expression=expression, settings=dict(settings),
                eligibility="NEAR_MISS" if not reasons else "INELIGIBLE", sharpe=sharpe,
                fitness=observed_fitness, failed_gate_count=len(failures), gates=gates, turnover_trap=trap,
                suggestions=rescue_suggestions(parsed, settings, domains or {}) if trap and trap["rescuable"] else [],
                reasons=reasons)


def _identity(root, signal):
    if root.kind == "program" and len(root.children) > 1:
        root = replace(root, value=False, children=(*root.children[:-1], replace(signal, role="statement")))
    else:
        root = replace(signal, role="root")
    return ast.canonical_expr_hash(root)


def _side(rows):
    ids = sorted({row["alpha_id"] for row in rows})
    sharpes = {decimal_number(row.get("sharpe")) for row in rows if row.get("metrics_verified") is not False}
    if len(sharpes - {None}) > 1:
        return ids, None, "CONFLICTING_SHARPE"
    if not rows or len(sharpes) != 1 or None in sharpes or any(row.get("metrics_verified") is False for row in rows):
        return ids, None, "MISSING_VERIFIED_SHARPE"
    return ids, next(iter(sharpes)), None


def negation_sweep(alphas, *, known_fields=None, preflights=None, dead_zone_min_pairs=3, dead_zone_sharpe=1.0):
    positive = defaultdict(list)
    negative = defaultdict(list)
    contexts = {}
    unresolved = defaultdict(list)
    for row in sorted(alphas, key=lambda item: item.get("alpha_id") or ""):
        try:
            parsed = ast.parse_fastexpr(row.get("expression", ""), **(
                {} if known_fields is None else {"known_fields": known_fields}))
        except (TypeError, ValueError):
            unresolved[None].append({"alpha_id": row.get("alpha_id"), "reason": "INVALID_FASTEXPR"})
            continue
        fields = tuple(sorted(ast.extract_datafields(parsed)))
        signal = final_signal(parsed.root)
        settings, window = row.get("settings"), row.get("measurement_window")
        if (not signal or any(node.signature_error for node in ast.walk(parsed.root))
                or not row.get("alpha_id") or row.get("verified") is not True
                or row.get("settings_verified") is not True or row.get("window_verified") is not True
                or not settings or not window):
            for field in fields or (None,):
                unresolved[field].append({"alpha_id": row.get("alpha_id"), "reason": "UNVERIFIED_PAIR_CONTEXT"})
            continue
        context = canonical_json_bytes((row.get("scope"), settings, window))
        key = (_identity(parsed.root, signal), context, fields)
        positive[key].append(row)
        contexts[key] = (settings, window)
        if signal.kind == "unary" and signal.value == "-":
            key = (_identity(parsed.root, signal.children[0]), context, fields)
            negative[key].append(row)
            contexts[key] = (settings, window)

    pairs = defaultdict(list)
    proposals = []
    for key in sorted(contexts):
        pos, neg = positive[key], negative[key]
        if not neg and pos and all(any(row is item for item in values) for row in pos for values in [
            [item for items in negative.values() for item in items]
        ]):
            continue
        pos_ids, old, pos_issue = _side(pos)
        neg_ids, new, neg_issue = _side(neg)
        with localcontext() as context:
            context.prec = max(50, sum(len(n.as_tuple().digits) for n in (old, new) if n is not None) + 20)
            gap = new - old if old is not None and new is not None and pos_ids != neg_ids and not set(pos_ids) & set(neg_ids) else None
        pair_id = canonical_sha256((key[0], key[1].decode("utf-8"), key[2]))
        dominant = gap is not None and gap > Decimal("0.30") and new >= 1
        reasons = [reason for reason in (pos_issue, neg_issue) if reason]
        if set(pos_ids) & set(neg_ids):
            reasons.append("CONFLICTING_ALPHA_ID")
        settings, window = contexts[key]
        pair = dict(id=pair_id, pos_alpha_ids=pos_ids, neg_alpha_ids=neg_ids,
                    pos_sharpe=old, neg_sharpe=new, gap=gap, settings=settings, period=window,
                    status="OK" if gap is not None else "UNKNOWN", reasons=reasons)
        for field in key[2]:
            pairs[field].append(pair)
        if dominant and key[2]:
            preflight = (preflights or {}).get(pair_id)
            proposals.append(dict(id=pair_id, expression=neg[0]["expression"], settings=settings,
                                  alpha_refs=[pos_ids[0], neg_ids[0]], preflight=preflight,
                                  status="ELIGIBLE" if preflight_eligible(preflight) else "REFERENCE"))
    fields = []
    for field in sorted(pairs.keys() | (unresolved.keys() - {None})):
        valid = [pair for pair in pairs[field] if pair["status"] == "OK"]
        incomplete = bool(unresolved[field]) or len(valid) != len(pairs[field])
        dominant = any(pair["gap"] > Decimal("0.30") and pair["neg_sharpe"] >= 1 for pair in valid)
        all_low = all(max(pair["pos_sharpe"], pair["neg_sharpe"]) < decimal_number(dead_zone_sharpe)
                      for pair in valid)
        fields.append(dict(id=field, pairs=pairs[field], valid_pair_count=len(valid), unresolved=unresolved[field],
                           negation_dominant=True if dominant else None if incomplete else False,
                           dead_zone=False if not all_low else None if incomplete or len(valid) < dead_zone_min_pairs else True,
                           reasons=["PAIR_EVIDENCE_INCOMPLETE"] if incomplete else
                                   ["INSUFFICIENT_VALID_PAIRS"] if len(valid) < dead_zone_min_pairs else []))
    return dict(fields=fields, proposals=proposals, unresolved=unresolved[None], brain_calls=0)


def _ratio(numerator, denominator, verified):
    return dict(numerator=numerator, denominator=denominator, value=numerator / denominator if verified and denominator else None,
                status="OK" if verified and denominator else "UNKNOWN",
                reason=None if verified and denominator else "UNVERIFIED_COUNTS" if not verified else "EMPTY_CATALOG_GROUP")


def field_usage(catalog, submitted, os_members, *, catalog_verified, submitted_complete, os_complete,
                crowded_threshold=3, saturation_threshold=3, groups=(), dead_zones=None):
    """Catalog maps field IDs to groups. Submitted/OS rows carry verified expressions."""
    ids_by_field = defaultdict(set)
    references = defaultdict(set)
    field_sets = defaultdict(set)
    reasons = set()
    for name, rows, complete in (("SUBMITTED", submitted, submitted_complete), ("OS", os_members, os_complete)):
        if rows is None or complete is not True:
            reasons.add(name + "_MEMBERSHIP_INCOMPLETE")
        for row in rows or ():
            alpha_id = row.get("alpha_id")
            if not alpha_id or row.get("verified") is not True:
                reasons.add(name + "_ALPHA_UNVERIFIED")
                continue
            try:
                parsed = ast.parse_fastexpr(row.get("expression", ""), known_fields=catalog)
                if final_signal(parsed.root) is None or any(node.signature_error for node in ast.walk(parsed.root)):
                    raise ValueError("INVALID_FASTEXPR")
                fields = ast.extract_datafields(parsed)
                if parsed.coverage_gaps or fields - catalog.keys():
                    reasons.add(name + "_FIELD_COVERAGE_INCOMPLETE")
            except (TypeError, ValueError):
                reasons.add(name + "_EXPRESSION_UNVERIFIED")
                continue
            field_sets[alpha_id].add(fields)
            for field in fields & catalog.keys():
                references[field].add((alpha_id, name))
    for alpha_id, sets in field_sets.items():
        if len(sets) > 1:
            reasons.add("CONFLICTING_ALPHA_FIELDS")
        for field in set.intersection(*(set(fields) for fields in sets)) & catalog.keys():
            ids_by_field[field].add(alpha_id)
    if not catalog_verified:
        reasons.add("CATALOG_UNVERIFIED")
    complete = not reasons
    fields = [dict(id=field, group=group, uses=len(ids_by_field[field]),
                   usage_status="VERIFIED" if complete else "LOWER_BOUND",
                   crowded=len(ids_by_field[field]) >= crowded_threshold if complete or len(ids_by_field[field]) >= crowded_threshold else None,
                   saturated=len(ids_by_field[field]) >= saturation_threshold if complete or len(ids_by_field[field]) >= saturation_threshold else None,
                   dead_zone=(dead_zones or {}).get(field), provenance=sorted(references[field]))
              for field, group in sorted(catalog.items())]
    counts = sorted(field["uses"] for field in fields)
    total = sum(counts)
    gini = None
    if complete and counts:
        gini = sum((2 * i - len(counts) + 1) * count for i, count in enumerate(counts)) / (len(counts) * total) if total else 0.0
    coverage = []
    for group in sorted(set(groups) | set(catalog.values())):
        cohort = [field for field in fields if field["group"] == group]
        used = sum(field["uses"] > 0 for field in cohort)
        unused = len(cohort) - used if complete else None
        coverage.append(dict(id=group, used=used, unused=unused, total=len(cohort),
                             coverage=_ratio(used, len(cohort), complete), gap=_ratio(unused, len(cohort), complete)))
    return dict(fields=fields, groups=coverage, gini=gini, reasons=sorted(reasons), brain_calls=0,
                gini_reason=None if gini is not None else "INCOMPLETE_USAGE" if not complete else "EMPTY_CATALOG",
                portfolio_status="INCOMPLETE" if not complete else "VERIFIED_EMPTY" if not field_sets else "COMPLETE")


def sample_field_gaps(usage, templates, *, blacklist=(), temperature=1.0, cap=10, include_low_usage=False,
                      evaluate=None):
    """Rank fields and inspect concrete, scope-verified template instances."""
    if not isfinite(temperature) or temperature <= 0 or type(cap) is not int or cap < 0:
        raise ValueError("Expected positive temperature and nonnegative sample cap")
    blocked = set(blacklist)
    fields = [dict(field, weight=None, reasons=["FIELD_BLACKLIST"] if field["id"] in blocked else [])
              for field in usage["fields"]]
    cohort = [f for f in fields if f["id"] not in blocked and f["usage_status"] == "VERIFIED"]
    logs = {field["id"]: log1p(field["uses"]) for field in cohort}
    if logs:
        lo, hi = min(logs.values()), max(logs.values())
        weights = {key: exp(-((value - lo) / (hi - lo)) / temperature) if hi != lo else 1.0
                   for key, value in logs.items()}
        total = sum(weights.values())
        for field in cohort:
            field["weight"] = weights[field["id"]] / total
    proposals = []
    accepted = 0
    for field in sorted(cohort, key=lambda f: (f["uses"] != 0, -f["weight"], f["id"])):
        if accepted >= cap or (field["uses"] and not include_low_usage):
            break
        field_id = field["id"]
        options = sorted(templates.get(field_id, ()), key=lambda row: row.get("template_ref") or "")
        for item in options or [{}]:
            reasons = []
            expression = item.get("expression")
            if item.get("verified") is not True or not item.get("settings"):
                reasons.append("SCOPED_TEMPLATE_UNVERIFIED")
            try:
                parsed = ast.parse_fastexpr(expression, known_fields=logs.keys() | blocked)
                refs = ast.extract_datafields(parsed)
                if field_id not in refs or final_signal(parsed.root) is None:
                    reasons.append("TARGET_FIELD_OR_SIGNAL_MISSING")
                if refs & blocked:
                    reasons.append("FIELD_BLACKLIST")
            except (TypeError, ValueError):
                reasons.append("INVALID_FASTEXPR")
            if item.get("quarantined"):
                reasons.append("DEAD_CORE")
            if evaluate is not None and item.get("verified") is True and item.get("settings") and expression:
                item = {**item, "preflight": evaluate(item)}
            if not preflight_eligible(item.get("preflight")):
                reasons.append("PREFLIGHT_INELIGIBLE_OR_MISSING")
            proposals.append({**item, "field_id": field_id, "status": "REFERENCE" if reasons else "ELIGIBLE", "reasons": reasons})
            if not reasons:
                accepted += 1
                break
    return {**usage, "fields": fields, "weighting": dict(cohort=sorted(logs), temperature=temperature,
            include_low_usage=include_low_usage), "sample_cap": cap, "proposal_count": accepted, "proposals": proposals}
