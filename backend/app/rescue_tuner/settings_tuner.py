"""Frozen-expression settings domains, local scoring and categorical TPE."""

from __future__ import annotations

from collections import Counter
from datetime import date
from fractions import Fraction
from itertools import product

from app.quality_guards import ast_dedup as ast
from app.submission_hub.service import canonical_sha256

from .clinic import decimal_number, final_signal, finite_number, preflight_eligible


TUNABLE_SETTINGS = ("delay", "universe", "neutralization", "decay", "truncation", "maxTrade")
SELECTOR_VERSION = 1
MAX_SENDS = 24
MIN_CALMAR_DRAWDOWN = 0.000001
_MODES = {"TURNOVER_RESCUE_PRESET", "BRUTE_FORCE", "TPE"}
_OBJECTIVES = {"FITNESS", "NET_CALMAR"}
_ALIASES = {"instrumentType": "instrument", "unit_handling": "unitHandling", "nan_handling": "nanHandling",
            "max_trade": "maxTrade", "test_period": "testPeriod"}
_ENUMS = {"region", "universe", "neutralization", "instrument", "language", "pasteurization",
          "unitHandling", "nanHandling"}


def _setting_value(key, value):
    if key in {"delay", "decay", "truncation"}:
        number = decimal_number(value)
        if number is None or number < 0:
            raise ValueError(f"Invalid {key}")
        if key == "truncation":
            return number
        if number != number.to_integral_value():
            raise ValueError(f"Invalid {key}")
        return int(number)
    if key == "maxTrade":
        if type(value) is bool:
            return "ON" if value else "OFF"
        if not isinstance(value, str) or value.strip().upper() not in {"ON", "OFF"}:
            raise ValueError("Invalid maxTrade")
        return value.strip().upper()
    if key in _ENUMS:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Invalid {key}")
        return value.strip().upper()
    return value


_CANONICAL_DEFAULTS = {
    "testPeriod": "P0Y",
    "pasteurization": "ON",
    "unitHandling": "VERIFY",
    "nanHandling": "OFF",
    "visualization": False,
    "language": "FASTEXPR",
}


def effective_settings(settings):
    """Canonicalize typed fields of an already resolved settings object."""
    normalized = {}
    for raw_key, value in settings.items():
        key = _ALIASES.get(raw_key, raw_key)
        value = _setting_value(key, value)
        if key in normalized and normalized[key] != value:
            raise ValueError(f"Conflicting {key}")
        normalized[key] = value
    for key, default in _CANONICAL_DEFAULTS.items():
        normalized.setdefault(key, default)
    return normalized


def _context(triple):
    region, delay, universe = triple
    return (_setting_value("region", region), _setting_value("delay", delay), _setting_value("universe", universe))


def metadata_intersection(expression, field_metadata, *, region):
    """Intersect verified field triples. Each field record is independent evidence."""
    region = _setting_value("region", region)
    try:
        parsed = ast.parse_fastexpr(expression, known_fields=field_metadata)
        if final_signal(parsed.root) is None or any(node.signature_error for node in ast.walk(parsed.root)):
            raise ValueError("Invalid expression")
    except (TypeError, ValueError):
        return dict(status="UNKNOWN", contexts=[], field_metadata=[], reasons=["INVALID_FASTEXPR"])
    evidence = []
    intersection = None
    for field in sorted(ast.extract_datafields(parsed)):
        row = field_metadata.get(field) or {}
        triples = set()
        status = "VERIFIED"
        try:
            triples = {_context(triple) for triple in row.get("triples", ())}
        except (TypeError, ValueError):
            status = "CONFLICTING"
        if row.get("conflicting") or row.get("status") == "CONFLICTING":
            status = "CONFLICTING"
        elif status == "VERIFIED" and (row.get("verified") is not True or "triples" not in row):
            status = "MISSING"
        evidence.append(dict(field=field, status=status, triples=sorted(triples) if status == "VERIFIED" else [],
                             evidence=row, reason=None if status == "VERIFIED" else status + "_FIELD_METADATA"))
        if status == "VERIFIED":
            scoped = {triple for triple in triples if triple[0] == region}
            intersection = scoped if intersection is None else intersection & scoped
    incomplete = any(row["status"] != "VERIFIED" for row in evidence)
    reasons = (["FIELD_METADATA_INCOMPLETE"] if incomplete else ["NO_REFERENCED_FIELDS"] if not evidence else
               ["EMPTY_METADATA_INTERSECTION"] if not intersection else [])
    return dict(status="UNKNOWN" if incomplete or not evidence else "EMPTY" if reasons else "VERIFIED",
                contexts=sorted(intersection) if not reasons else [], field_metadata=evidence, reasons=reasons)


def _window(period):
    if not isinstance(period, (tuple, list)) or len(period) != 2:
        raise ValueError("Two study-window endpoints required")
    start, end = (date.fromisoformat(value) if isinstance(value, str) else value for value in period)
    if type(start) is not date or type(end) is not date or start >= end:
        raise ValueError("Study window must be ordered")
    return start.isoformat(), end.isoformat()


def reuse_key(scope, expression, full_settings, study_window):
    """Exact raw expression and full effective settings in a verified research window."""
    return canonical_sha256(("rescue-settings-reuse", 1, scope, expression,
                             effective_settings(full_settings), _window(study_window)))


def _reusable(evidence, scope, window):
    matches = {}
    for row in evidence:
        if (row.get("verified") is not True or row.get("state") != "COMPLETED" or row.get("scope") != scope
                or row.get("kind") == "HOLDOUT" or not row.get("reference") or not row.get("full_settings")):
            continue
        try:
            if _window(row.get("study_window")) != window:
                continue
            key = reuse_key(scope, row["expression"], row["full_settings"], window)
        except (KeyError, TypeError, ValueError):
            continue
        matches.setdefault(key, []).append(row)
    return {key: min(rows, key=lambda row: canonical_sha256(row["reference"])) for key, rows in matches.items()
            if len({canonical_sha256(tuple(decimal_number(row.get(metric)) for metric in
                    ("fitness", "annual_net_returns", "drawdown"))) for row in rows}) == 1}


def _requested_levels(mode, levels, base):
    if mode == "TURNOVER_RESCUE_PRESET":
        return tuple((base[key],) if key in {"delay", "universe", "maxTrade"} else {
            "neutralization": ("MARKET",), "decay": (12, 13, 14, 15), "truncation": ("0.04", "0.05"),
        }[key] for key in TUNABLE_SETTINGS)
    if levels is None or set(levels) != set(TUNABLE_SETTINGS):
        raise ValueError("All six tunable level lists are required")
    return tuple(levels[key] for key in TUNABLE_SETTINGS)


def preview_settings(expression, base_settings, *, scope, study_window, holdout_window, field_metadata,
                     context_domains, mode, levels=None, allow_none=False, objective="NET_CALMAR", seed=0,
                     send_cap=MAX_SENDS, policy_cap=MAX_SENDS, used_sends=0, evidence=(), preflights=None):
    """Build a fixed or adaptive catalog of legal settings using local evidence.

    Context domains are keyed by exact triples and contain verified levels and
    optional allowed/excluded six-axis tuples for operator or settings policy.
    """
    if mode not in _MODES or objective not in _OBJECTIVES or type(seed) is not int or not 0 <= seed < 2**53:
        raise ValueError("Invalid study mode, objective or seed")
    if any(type(value) is not int or value < 0 for value in (send_cap, policy_cap, used_sends)):
        raise ValueError("Expected nonnegative send counts")
    study, holdout = _window(study_window), _window(holdout_window)
    base = effective_settings(base_settings)
    region = _setting_value("region", scope["region"])
    metadata = metadata_intersection(expression, field_metadata, region=region)
    blockers = list(metadata["reasons"])
    if not (study[1] < holdout[0] or holdout[1] < study[0]):
        blockers.append("STUDY_AND_HOLDOUT_OVERLAP")
    if base.get("region") != region or any(key not in base for key in TUNABLE_SETTINGS):
        blockers.append("BASE_SETTINGS_OR_REGION_UNVERIFIED")
    cap = min(send_cap, policy_cap, MAX_SENDS)
    remaining = max(0, cap - used_sends)
    reused = _reusable(evidence, scope, study)
    legal = []
    excluded = []
    if not blockers:
        requested = _requested_levels(mode, levels, base)
        typed = tuple(sorted({_setting_value(key, value) for value in values})
                      for key, values in zip(TUNABLE_SETTINGS, requested))
        for values in product(*typed):
            settings = dict(zip(TUNABLE_SETTINGS, values))
            triple = (region, settings["delay"], settings["universe"])
            domain = context_domains.get(triple) or {}
            reason = None
            if settings["neutralization"] == "NONE" and allow_none is not True:
                reason = "NONE_OPT_IN_REQUIRED"
            elif triple not in metadata["contexts"]:
                reason = "CONTEXT_OUTSIDE_FIELD_INTERSECTION"
            elif domain.get("verified") is not True or domain.get("conflicting"):
                reason = "CONTEXT_SETTING_DOMAIN_UNVERIFIED"
            else:
                permitted = domain.get("levels", {})
                for key in TUNABLE_SETTINGS[2:]:
                    if settings[key] not in {_setting_value(key, level) for level in permitted.get(key, ())}:
                        reason = "SETTING_OUTSIDE_VERIFIED_DOMAIN"
                        break
                if not reason and (("allowed_tuples" in domain and values not in domain["allowed_tuples"])
                                   or values in domain.get("excluded_tuples", ())):
                    reason = "OPERATOR_OR_SETTINGS_RESTRICTION"
            if reason:
                excluded.append(dict(values=values, reason=reason))
                continue
            full = {**base_settings}
            for key in TUNABLE_SETTINGS:
                if key == "maxTrade":
                    full.pop("max_trade", None)
                full[key] = settings[key]
            key = reuse_key(scope, expression, full, study)
            saved = reused.get(key)
            preflight = (preflights or {}).get(key)
            status = "REUSE" if saved else "ELIGIBLE" if preflights is None or preflight_eligible(preflight) else "BLOCKED"
            legal.append(dict(tuple_id=key, ordinal=len(legal), values=values, settings=full, status=status,
                              reuse_ref=saved["reference"] if saved else None, preflight=preflight,
                              reasons=["PREFLIGHT_INELIGIBLE_OR_MISSING"] if status == "BLOCKED" else []))
    domain_levels = {key: sorted({row["values"][index] for row in legal}) for index, key in enumerate(TUNABLE_SETTINGS)}
    eligible = [row for row in legal if row["status"] != "BLOCKED"]
    new = sum(row["status"] == "ELIGIBLE" for row in eligible)
    if not eligible:
        blockers.append("NO_ELIGIBLE_SETTINGS_TUPLES")
    if mode != "TPE" and new > remaining:
        blockers.append("FIXED_SWEEP_EXCEEDS_SEND_CAP")
    if mode == "TPE" and not remaining and new == len(eligible) and new:
        blockers.append("SEND_CAP_EXHAUSTED")
    result = dict(**metadata, expression=expression, base_settings=dict(base_settings), scope=scope,
                  study_window=study, holdout_window=holdout, mode=mode, objective=objective, seed=seed,
                  levels=domain_levels, tuples=legal, excluded=excluded, reuse_count=len(eligible) - new,
                  send_cap=cap, remaining=remaining, max_new_sends=min(remaining, new),
                  required_new_sends=new if mode != "TPE" else None, blockers=blockers, can_confirm=not blockers,
                  planned_order=[row["tuple_id"] for row in eligible] if mode != "TPE" else None, brain_calls=0)
    if mode == "TPE":
        result.update(selector_version=SELECTOR_VERSION, chosen_prefix=[], selection_rules={
            "startup_scored_completions": 5, "good_fraction": 0.2, "smoothing": "ADD_ONE",
            "tie_break": "ASCENDING_SHA256_OF_VERSION_SEED_AND_TUPLE_ID_THEN_ORDINAL",
            "acquisition": "SUM_LOG_GOOD_BAD_CATEGORICAL_MARGINAL_RATIOS",
        })
    return result


def score_trial(result, *, objective, scope, study_window):
    if objective not in _OBJECTIVES:
        raise ValueError("Invalid study objective")
    same_window = False
    try:
        same_window = _window(result.get("study_window")) == _window(study_window)
    except (TypeError, ValueError):
        pass
    value, reason = None, None
    if (result.get("verified") is not True or result.get("state") != "COMPLETED" or result.get("scope") != scope
            or not same_window or result.get("kind") == "HOLDOUT"):
        reason = "VERIFIED_MATCHED_STUDY_RESULT_REQUIRED"
    elif objective == "FITNESS":
        value = finite_number(result.get("fitness"))
        reason = "VERIFIED_FITNESS_UNDEFINED" if value is None else None
    else:
        returns, drawdown = map(finite_number, (result.get("annual_net_returns"), result.get("drawdown")))
        if returns is not None and drawdown is not None and drawdown >= 0:
            value = finite_number(returns / max(drawdown, MIN_CALMAR_DRAWDOWN))
        reason = "NET_CALMAR_UNDEFINED" if value is None else None
    return {**result, "score": value, "reason": reason}


def rank_trials(preview, results):
    ordinals = {row["tuple_id"]: row["ordinal"] for row in preview["tuples"]}
    rows = []
    for row in results:
        key = row.get("tuple_id")
        if key not in ordinals:
            raise ValueError("Trial is outside the published tuple domain")
        scored = score_trial(row, objective=preview["objective"], scope=preview["scope"], study_window=preview["study_window"])
        rows.append({**scored, "ordinal": ordinals[key]})
    rows.sort(key=lambda row: (row["score"] is None, -(row["score"] or 0), row["ordinal"]))
    return dict(ranking=[row for row in rows if row["score"] is not None],
                unranked=[row for row in rows if row["score"] is None])


def tpe_next(preview, results, *, chosen_prefix=None, remaining=None, active=False):
    """Select one tuple and return its auditable prefix without mutating the study."""
    if preview.get("mode") != "TPE" or preview.get("selector_version") != SELECTOR_VERSION:
        raise ValueError("Expected a supported TPE preview")
    prefix = list(preview["chosen_prefix"] if chosen_prefix is None else chosen_prefix)
    remaining = preview["remaining"] if remaining is None else remaining
    if active:
        return dict(selection=None, chosen_prefix=prefix, reason="PREVIOUS_STEP_UNSETTLED")
    seen = {row["tuple_id"] for row in prefix}
    seen.update(row["tuple_id"] for row in results)
    available = [row for row in preview["tuples"] if row["tuple_id"] not in seen and
                 (row["status"] == "REUSE" or (remaining > 0 and row["status"] == "ELIGIBLE"))]
    if not available or preview["blockers"]:
        return dict(selection=None, chosen_prefix=prefix, reason="NO_ELIGIBLE_UNSEEN_TUPLE")
    ranking = rank_trials(preview, results)["ranking"]
    if len({row["tuple_id"] for row in ranking}) != len(ranking):
        raise ValueError("Multiple scored completions for the same tuple")
    values = {row["tuple_id"]: row["values"] for row in preview["tuples"]}
    tie = lambda row: (canonical_sha256(("rescue-categorical-tpe", SELECTOR_VERSION, preview["seed"], row["tuple_id"])), row["ordinal"])
    if len(ranking) < 5:
        choice = min(available, key=tie)
    else:
        n_good = min(len(ranking) - 1, max(1, (len(ranking) + 4) // 5))
        populations = [ranking[:n_good], ranking[n_good:]]
        marginals = [[Counter(values[row["tuple_id"]][index] for row in group)
                      for index in range(len(TUNABLE_SETTINGS))] for group in populations]

        def acquisition(row):
            # The product of the smoothed ratios has the same maximizer as
            # the sum of logs and preserves exact ties between categories.
            ratio = Fraction(1)
            for index, (key, value) in enumerate(zip(TUNABLE_SETTINGS, row["values"])):
                size = len(preview["levels"][key])
                ratio *= Fraction((marginals[0][index][value] + 1) * (len(populations[1]) + size),
                                  (marginals[1][index][value] + 1) * (len(populations[0]) + size))
            return -ratio, tie(row)

        choice = min(available, key=acquisition)
    selection = dict(tuple_id=choice["tuple_id"], selection_ordinal=len(prefix), tuple_ordinal=choice["ordinal"],
                     observed_completion_prefix=[dict(tuple_id=row["tuple_id"], score=row["score"])
                                                 for row in map(lambda r: score_trial(r, objective=preview["objective"],
                                                     scope=preview["scope"], study_window=preview["study_window"]), results)
                                                 if row.get("state") == "COMPLETED" and row.get("verified") is True])
    return dict(selection=selection, chosen_prefix=[*prefix, selection], reason=None)
