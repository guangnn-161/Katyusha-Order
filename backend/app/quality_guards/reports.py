"""Persistence for Direction Radar and diagnostics over scoped offline evidence."""

from decimal import Decimal
from uuid import uuid4

from app.db import models as M

from . import direction_radar, failure_taxonomy, is_ladder
from .service import (
    _encode, _evaluation_result, _hash, _invalid, _iso, _missing, _policy, _policy_view, _project,
    _public_evidence, _replay, _tag, _time, _uuid,
)

_RADAR = M.QualityRadarSnapshot
_REPORT = M.QualityDiagnosticReport
_RADAR_NAMES = {f"{key}_json": key for key in ("input", "metrics", "guards", "comparison")}
_REPORT_NAMES = {"summary_json": "summary", "payload_json": "payload"}
_HIDDEN = ("account_id", "request_id", "request_hash")
_PROVENANCE = ("reference", "source", "as_of", "original_verdict", "region", "alpha_id", "settings", "verified")
_LADDER_METRICS = (
    "delay", "max_weight", "self_corr", "turnover", "correlation", "sharpe", "fitness", "delay1_sharpe",
    "subuniverse_sharpe", "universe_illiquid", "illiquid_after_cost_sharpe",
)
_ERROR_FIELDS = (
    "error_id", "bucket", "code", "reason", "source", "region", "alpha_id", "original_verdict",
    "original_excerpt", "truncated", "warning",
)
_FACT_FIELDS = ("check_code", "count", "denominator", "source", "scope", "original_verdict")


def radar_view(row, *, detail=True):
    excluded = _HIDDEN if detail else (*_HIDDEN, *_RADAR_NAMES)
    return {**_project(row, exclude=excluded, rename=_RADAR_NAMES), "brain_calls": 0}


def diagnostic_view(row, *, detail=True):
    excluded = _HIDDEN if detail else (*_HIDDEN, "payload_json")
    return _project(row, exclude=excluded, rename=_REPORT_NAMES)


def _request_id(value):
    return str(uuid4()) if value is None else _uuid(value)


def _reference(value):
    if isinstance(value, dict):
        if value.keys() == {"kind", "id"}:
            return value
        if "evidence_ref" in value:
            if value.keys() != {"evidence_ref"} or value["evidence_ref"] is None:
                raise _invalid("Expected a single local evidence reference.")
            return value["evidence_ref"]
    return None


def _record(service, db, account, region, value, *, alpha_id=None):
    reference = _reference(value)
    if reference is not None:
        return service._resolve(db, account, region, reference, alpha_id=alpha_id)
    if not isinstance(value, dict):
        raise _invalid("Expected resolved evidence or a local evidence reference.")
    return service._check_evidence_scope(value, account, region, alpha_id=alpha_id)


def _sequence(value, label):
    if not isinstance(value, (list, tuple)):
        raise _invalid(f"Expected an ordered array of {label}.")
    return value


def _provenance(record):
    return {key: record[key] for key in _PROVENANCE if key in record}


def _as_of(records):
    return max((_time(row["as_of"]) for row in records if row.get("as_of") is not None), default=None)


def _engine_values(value):
    # The HTTP canonical decoder uses Decimal, while the engines operate on floats.
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: _engine_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_engine_values(item) for item in value]
    return value


def _metric_number(value):
    if isinstance(value, dict):
        value = {"FINITE": value.get("value"), "NULL": None, "NAN": float("nan"),
                 "POS_INF": float("inf"), "NEG_INF": float("-inf")}.get(value.get("kind"), value)
    return _engine_values(value)


def _unique(identities, label):
    seen = set()
    for value in identities:
        if value is None:
            continue
        if type(value) not in (str, int) or not str(value).strip() or str(value) in seen:
            raise _invalid(f"{label} identities must be distinct and nonempty.")
        seen.add(str(value))


def _identity(record, name):
    return record.get(name) or record.get("id") or (record.get("reference") or {}).get("id")


def _direction_record(service, db, account, region, value, direction):
    record = _record(service, db, account, region, value)
    if any(record.get(key) not in (None, expected) for key, expected in direction.items()):
        raise _missing()
    return record


def _radar_values(service, db, account, region, values, direction, key, id_key, *, referenced_only=False):
    evidence, resolved = [], []
    for item in values:
        if not isinstance(item, dict) or (key == "sharpe" and "kind" in item and "id" not in item):
            resolved.append(_metric_number(item) if key != "expression" else item)
            evidence.append({})
            continue
        row = _direction_record(service, db, account, region, item, direction)
        if referenced_only and row.get("evidence_type") not in (None, id_key):
            raise _missing()
        metrics = row.get("metrics") or {}
        value = row.get(key, metrics.get(key)) if isinstance(metrics, dict) else row.get(key)
        provenance = {**_provenance(row), id_key: _identity(row, id_key)}
        evidence.append(provenance)
        if row.get("verified") is False or row.get("conflicting"):
            value = None
            provenance["reason"] = "Saved evidence is unverified or conflicting."
        if key == "mean":
            value = {**provenance, "mean": _metric_number(value),
                     "comparable": row.get("comparable", True) is True and value is not None}
        resolved.append(_metric_number(value) if key == "sharpe" else value)
    if key == "sharpe":
        _unique((row.get(id_key) for row in evidence), "Observation")
    return resolved, evidence


def _radar_counts(service, db, account, region, pass_counts, direction):
    if pass_counts is None:
        return None, None
    if not isinstance(pass_counts, dict):
        raise _invalid("Pass counts must be an object.")
    counts = {key: pass_counts[key] for key in ("passed", "total") if key in pass_counts}
    ref = pass_counts.get("evidence_ref")
    if ref is None:
        return counts | {"verified": pass_counts.get("verified") is True}, None
    row = _direction_record(service, db, account, region, {"evidence_ref": ref}, direction)
    saved = row.get("pass_counts", row)
    verified = (isinstance(saved, dict) and row.get("verified") is True and not row.get("conflicting")
                and all(type(counts.get(key)) is int and type(saved.get(key)) is int and counts[key] == saved[key]
                        for key in ("passed", "total")))
    return counts | {"verified": verified}, _provenance(row)


def evaluate_radar(service, account_id, region, *, direction_key, direction_kind, observations, sharpe_threshold,
                   seed, pass_counts, previous_observations, rounds, attempted_expressions, expressions_complete,
                   as_of, request_id, actor_id, source, include_replay=False, referenced_only=False):
    direction = {"direction_kind": direction_kind, "direction_key": direction_key}
    request_id = _request_id(request_id)
    as_of = _time(as_of) if as_of is not None else None
    seed = 0 if seed is None else seed
    request_hash = _hash("radar/request", _tag({
        "account_id": account_id, "region": region, **direction, "source": source, "as_of": as_of,
        "observations": observations, "sharpe_threshold": sharpe_threshold, "seed": seed, "pass_counts": pass_counts,
        "previous_observations": previous_observations, "rounds": rounds,
        "attempted_expressions": attempted_expressions, "expressions_complete": expressions_complete,
    }))
    service._authorize(account_id, actor_id)
    with service._read(account_id) as db:
        replay = _replay(db, _RADAR, account_id, request_id, request_hash)
        if replay is not None:
            service._authorize(account_id, actor_id)
            return _evaluation_result(radar_view(replay), include_replay=include_replay, replayed=True)
        capture_time = service._now()
        policy = _policy_view(_policy(db, account_id, region), region)
        threshold = policy["radar_sharpe_threshold"] if sharpe_threshold is None else _engine_values(sharpe_threshold)
        current, current_sources = _radar_values(
            service, db, account_id, region, _sequence(observations, "observations"), direction, "sharpe", "observation_id",
            referenced_only=referenced_only,
        )
        previous, previous_sources = _radar_values(
            service, db, account_id, region, _sequence(previous_observations, "previous observations"),
            direction, "sharpe", "observation_id",
            referenced_only=referenced_only,
        )
        means, round_sources = _radar_values(
            service, db, account_id, region, _sequence(rounds, "rounds"), direction, "mean", "round_id",
            referenced_only=referenced_only,
        )
        expressions, expression_sources = _radar_values(
            service, db, account_id, region, _sequence(attempted_expressions, "attempted expressions"),
            direction, "expression", "attempt_id",
            referenced_only=referenced_only,
        )
        counts, count_source = _radar_counts(service, db, account_id, region, pass_counts, direction)
    if type(expressions_complete) is not bool:
        raise _invalid("Expression coverage must be a boolean.")
    if not direction_radar._finite(threshold) or type(seed) is not int or not 0 <= seed <= 2**53 - 1:
        raise _invalid("Expected a finite Sharpe threshold and a seed in 0..2^53-1.")
    for mean in means:
        if isinstance(mean, dict):
            mean["as_of"] = _iso(_time(mean["as_of"])) if mean.get("as_of") is not None else None
            if mean["round_id"] is not None and type(mean["round_id"]) not in (str, int):
                mean["comparable"] = False
                mean["round_id"] = None
    result = direction_radar.evaluate_direction_radar(
        current, sharpe_threshold=threshold, seed=seed, pass_counts=counts, previous_observations=previous,
        rounds=means, attempted_expressions=expressions, expressions_complete=expressions_complete,
    )
    evidence_time = as_of or _as_of([
        *current_sources, *previous_sources, *round_sources, *expression_sources, count_source or {},
    ])
    if not current and not observations:
        raise _invalid("Radar requires at least one observation.")
    frozen = _public_evidence({
        **result["input"], "region": region, **direction, "as_of": evidence_time,
        "policy_revision": policy["revision"] if sharpe_threshold is None else None,
        "expressions_complete": expressions_complete,
        "sources": {"observations": current_sources, "previous_observations": previous_sources,
                    "rounds": round_sources, "attempted_expressions": expression_sources, "pass_counts": count_source},
    })
    digest = _hash("radar/input", {"account_id": account_id, **frozen})
    with service._write(account_id, actor_id) as db:
        replay = _replay(db, _RADAR, account_id, request_id, request_hash)
        if replay is not None:
            return _evaluation_result(radar_view(replay), include_replay=include_replay, replayed=True)
        now = service._now()
        _policy(db, account_id, region, now)
        row = _RADAR(
            id=str(uuid4()), account_id=account_id, region=region, **direction, request_id=request_id,
            request_hash=request_hash, input_hash=digest, as_of=evidence_time or capture_time, created_at=now,
            signal=result["signal"], dsi=result["dsi"], input_json=_encode(frozen),
            metrics_json=_encode(_public_evidence(result["metrics"])), guards_json=_encode(_public_evidence(result["guards"])),
            comparison_json=_encode(_public_evidence(result["comparison"])),
        )
        db.add(row)
        db.flush()
        service._audit(db, account_id, region, actor_id, now, "RADAR_SNAPSHOT", "Direction Radar evaluated.",
                       status=row.signal, source=source, radar_snapshot_id=row.id,
                       evidence={**direction, "input_hash": digest, "dsi": row.dsi, "as_of": row.as_of})
        return _evaluation_result(radar_view(row), include_replay=include_replay, replayed=False)


def _delay_table(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _invalid("A minimum threshold table must be keyed by delay.")
    result = {}
    for delay, minimum in value.items():
        if type(delay) is str and delay in ("0", "1"):
            delay = int(delay)
        if type(delay) is not int or delay < 0 or delay in result:
            raise _invalid("Threshold tables require distinct nonnegative integer delays.")
        result[delay] = minimum
    return result


def _select(row, fields):
    return {key: row[key] for key in fields if key in row}


def evaluate_is_ladder_report(service, account_id, region, *, metrics, alpha_id, weight_bands, sharpe_min, fitness_min,
                              self_corr_max, subuniverse_rule, correlation_equivalent, as_of, request_id,
                              actor_id, source, include_replay=False):
    kind = "IS_LADDER"
    as_of = _time(as_of) if as_of is not None else None
    request_id = _request_id(request_id)
    weight_fields = ("pass_max", "is_max", "pass_comparator", "is_comparator", "source", "version", "verified", "conflicting")
    sub_fields = ("threshold", "comparator", "verdict", "source", "version", "verified", "conflicting")
    rules = {"weight_bands": weight_bands, "sharpe_min": _delay_table(sharpe_min), "fitness_min": _delay_table(fitness_min),
             "self_corr_max": self_corr_max, "subuniverse_rule": subuniverse_rule,
             "correlation_equivalent": correlation_equivalent}
    intent = {"account_id": account_id, "region": region, "alpha_id": alpha_id, "as_of": as_of, "source": source}
    request_hash = _hash("is-ladder/request", _tag({**intent, "metrics": metrics, **rules}))
    service._authorize(account_id, actor_id)
    with service._read(account_id) as db:
        replay = _replay(db, _REPORT, account_id, request_id, request_hash, kind=kind)
        if replay is not None:
            service._authorize(account_id, actor_id)
            return _evaluation_result(diagnostic_view(replay), include_replay=include_replay, replayed=True)
        capture_time = service._now()
        row = _record(service, db, account_id, region, metrics, alpha_id=alpha_id)
        if row.get("evidence_type") not in (None, "observation_id", "check_bundle"):
            raise _missing()
        bundle = row.get("metrics", row)
        if not isinstance(bundle, dict):
            raise _invalid("Expected an IS metric bundle.")
    alpha_id = row.get("alpha_id") or alpha_id
    evidence_time = _as_of([row]) or as_of
    for key, fields in (("weight_bands", weight_fields), ("subuniverse_rule", sub_fields)):
        rule = rules[key] if rules[key] is not None else row.get(key)
        if rule is not None and not isinstance(rule, dict):
            raise _invalid("Expected an object for the IS comparison rule.")
        rules[key] = _select(rule, fields) if rule is not None else None
    if type(correlation_equivalent) is not bool:
        raise _invalid("Correlation equivalence must be a boolean.")
    for key in ("sharpe_min", "fitness_min"):
        if rules[key] is None:
            rules[key] = _delay_table(row.get(key))
    measured = _select(bundle, _LADDER_METRICS)
    admitted = measured if row.get("verified") is not False and not row.get("conflicting") else {}
    result = is_ladder.evaluate_is_ladder(
        _engine_values(admitted), source=_public_evidence(row.get("source") or source), **_engine_values(rules),
    )
    summary = _select(result["summary"], ("first_failed_step", "highest_sharpe_grade", "next_requirement"))
    status = {"COMPLETE": "PASS", "FAIL": "FAIL", "NOT_EVALUATED": "NOT_EVALUATED"}[summary["next_requirement"]["status"]]
    payload = result["payload"]
    payload["evidence"].update(provenance=_provenance(row), metrics=measured)
    if measured and not admitted:
        payload["evidence"]["reason"] = "Saved metrics are unverified or conflicting."
    return _persist_report(
        service, account_id, region, alpha_id, kind, request_id, request_hash, evidence_time, capture_time,
        summary, payload, status, actor_id, source, include_replay=include_replay,
    )


def evaluate_failure_taxonomy_report(service, account_id, *, region, errors, check_results, alpha_id, as_of, request_id,
                                     actor_id, source, include_replay=False, evidence_refs=None):
    kind = "FAILURE_TAXONOMY"
    as_of = _time(as_of) if as_of is not None else None
    request_id = _request_id(request_id)
    request_hash = _hash("failure-taxonomy/request", _tag({
        "account_id": account_id, "region": region, "alpha_id": alpha_id, "as_of": as_of, "source": source,
        "errors": errors, "check_results": check_results,
        **({"evidence_refs": evidence_refs} if evidence_refs is not None else {}),
    }))
    service._authorize(account_id, actor_id)
    with service._read(account_id) as db:
        replay = _replay(db, _REPORT, account_id, request_id, request_hash, kind=kind)
        if replay is not None:
            service._authorize(account_id, actor_id)
            return _evaluation_result(diagnostic_view(replay), include_replay=include_replay, replayed=True)
        capture_time = service._now()
        failures = [_record(service, db, account_id, region, row, alpha_id=alpha_id)
                    for row in _sequence(errors, "errors")]
        checks = [_record(service, db, account_id, region, row, alpha_id=alpha_id)
                  for row in _sequence(check_results, "check results")]
        if evidence_refs is not None:
            for ref in evidence_refs:
                row = _record(service, db, account_id, region, ref, alpha_id=alpha_id)
                if row.get("evidence_type") == "check_bundle":
                    for index, check in enumerate(row.get("submission_tests") or ()):
                        if not isinstance(check, dict) or not isinstance(check.get("name"), str):
                            continue
                        verdict = check.get("result")
                        if not isinstance(verdict, str):
                            continue
                        result_id = f'{row["reference"]["id"]}/{index}'
                        item = {**row, "check_code": check["name"], "original_verdict": verdict,
                                "native_quality_check": True, "result_id": result_id, "error_id": result_id}
                        (failures if verdict.upper() in ("FAIL", "WARN", "WARNING") else checks).append(item)
                elif row.get("evidence_type") not in (None, "failure", "check_result"):
                    raise _missing()
                elif row.get("check_code") and row.get("original_verdict") == "PASS":
                    checks.append(row)
                else:
                    failures.append(row)
    if not failures and not checks:
        raise _invalid("Failure Taxonomy requires saved failure or check evidence.")
    references = [(row["reference"]["kind"], row["reference"]["id"]) for row in (*failures, *checks)
                  if isinstance(row.get("reference"), dict) and row["reference"].keys() == {"kind", "id"}]
    if evidence_refs is None and len(set(references)) != len(references):
        raise _invalid("Failure and check evidence references must be distinct.")
    _unique((_identity(row, "error_id") for row in failures), "Error")
    failures = [{**row, "error_id": _identity(row, "error_id")} for row in failures]
    checks = [{**row, "result_id": _identity(row, "result_id")} for row in checks]
    result = failure_taxonomy.evaluate_failure_taxonomy(failures, check_results=checks)
    payload = result["payload"]
    payload["errors"] = [_select(row, _ERROR_FIELDS) for row in payload["errors"]]
    payload["fact_channel"] = [_select(row, _FACT_FIELDS) for row in payload["fact_channel"]]
    classifier_fields = ("check_code", "result_id", "code", "http_status", "native_quality_check", "conflicting",
                         "denominator", "scope", "transport_envelope")
    payload["evidence"] = {
        "errors": [_provenance(row) | _select(row, classifier_fields) for row in failures],
        "check_results": [_provenance(row) | _select(row, classifier_fields) for row in checks],
    }
    return _persist_report(
        service, account_id, region, alpha_id, kind, request_id, request_hash, _as_of([*failures, *checks]) or as_of,
        capture_time, result["summary"], payload, "OK", actor_id, source, include_replay=include_replay,
    )


def _persist_report(service, account, region, alpha_id, kind, request_id, request_hash, evidence_time,
                    capture_time, summary, payload, status, actor, source, *, include_replay=False):
    summary, payload = _public_evidence(summary), _public_evidence(payload)
    digest = _hash("diagnostic/evidence", {
        "account_id": account, "region": region, "alpha_id": alpha_id, "report_kind": kind,
        "as_of": evidence_time, "payload": payload,
    })
    with service._write(account, actor) as db:
        replay = _replay(db, _REPORT, account, request_id, request_hash, kind=kind)
        if replay is not None:
            return _evaluation_result(diagnostic_view(replay), include_replay=include_replay, replayed=True)
        now = service._now()
        if region is not None:
            _policy(db, account, region, now)
        row = _REPORT(
            id=str(uuid4()), account_id=account, region=region, alpha_id=alpha_id, report_kind=kind,
            request_id=request_id, request_hash=request_hash, evidence_hash=digest, as_of=evidence_time or capture_time,
            created_at=now, summary_json=_encode(summary), payload_json=_encode(payload),
        )
        db.add(row)
        db.flush()
        service._audit(db, account, region, actor, now, kind, "Diagnostic report evaluated.",
                       status=status, source=source, alpha_id=alpha_id, diagnostic_report_id=row.id,
                       evidence={"evidence_hash": digest, "summary": summary, "as_of": row.as_of})
        ensured_regions = {region}
        for error in payload.get("errors", ()):
            error_region = error["region"]
            if error_region not in ensured_regions:
                _policy(db, account, error_region, now)
                ensured_regions.add(error_region)
            service._audit(db, account, error_region, actor, now, "FAILURE_CLASSIFIED", error["reason"],
                           status=error["bucket"], source=source, alpha_id=error["alpha_id"],
                           diagnostic_report_id=row.id, evidence=error)
        return _evaluation_result(diagnostic_view(row), include_replay=include_replay, replayed=False)
