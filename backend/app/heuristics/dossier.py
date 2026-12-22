"""Account-scoped alpha dossiers built from saved evidence.

Write operations flush into the caller's transaction. Read operations also work
for legacy library rows that have never been materialized as observations.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import math
import re
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.db import models as M
from app.heuristics.is_protocol import (
    can_read_final,
    compute_slice_metrics,
    redact_final_payload,
    slice_pnl_series,
)


class DossierNotFoundError(LookupError):
    status_code = 404


class _DossierRequestError(ValueError):
    def __init__(self, code, reason, details=None):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.details = {} if details is None else details


class DossierConflictError(_DossierRequestError):
    status_code = 409


class DossierValidationError(_DossierRequestError):
    status_code = 422


_CORRELATIONS = {"SELF_CORRELATION": "SELF_CORR", "PROD_CORRELATION": "PROD_CORR"}
_CHECK_NAMES = {value: key for key, value in _CORRELATIONS.items()}
_UNRESOLVED = {"PENDING", "ERROR", "UNMEASURED"}
_CHECK_STATES = _UNRESOLVED | {"PASS", "WARNING", "FAIL"}
_REGULAR_NON_CORRELATION_CHECKS = {
    "LOW_SHARPE", "LOW_FITNESS", "LOW_TURNOVER", "HIGH_TURNOVER",
    "CONCENTRATED_WEIGHT", "LOW_SUB_UNIVERSE_SHARPE",
}
_PHASES = ("train", "validation", "final_is")
_METRICS = ("sharpe", "fitness", "turnover", "returns", "drawdown")
_FINAL_SCOPES = {"FINAL", "FINAL_IS", "FULL_IS", "WHOLE_IS", "ALL_IS"}
_QUEUE_STATUS = {
    "QUEUED": "queued", "RUNNING": "running", "WAITING_AUTH": "waiting_auth",
    "RETRY_WAIT": "waiting_brain", "SUCCEEDED": "completed", "FAILED": "failed",
}
_OPEN_JOBS = ("QUEUED", "RUNNING", "WAITING_AUTH", "RETRY_WAIT")
_EPOCH = datetime(1970, 1, 1)


def _enum(value):
    return str(value or "").strip().upper().replace("-", "_")


def _decode(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _object(value):
    value = _decode(value)
    return value if isinstance(value, Mapping) else {}


def _array(value):
    value = _decode(value)
    return value if isinstance(value, (list, tuple)) else ()


def _instant(value):
    try:
        if isinstance(value, (int, float)):
            value = datetime.fromtimestamp(value, timezone.utc)
        elif isinstance(value, str):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _time(value):
    instant = _instant(value)
    return instant.replace(tzinfo=timezone.utc).isoformat() if instant is not None else None


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _alpha_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else None


def _number(value):
    if type(value) in (int, float):
        try:
            return value if math.isfinite(value) else None
        except OverflowError:
            pass
    return None


def _check_records(checks):
    checks = _decode(checks)
    if isinstance(checks, Mapping):
        if "name" in checks:
            return [checks]
        return [
            {**(record if isinstance(record, Mapping) else {"status": record}), "name": name}
            for name, record in checks.items()
        ]
    return _array(checks)


def normalize_checks(checks, *, source="brain", updated_at=None, include_missing=True):
    """Normalize saved native checks, optionally filling mandatory correlation slots."""
    normalized = {}
    for record in _check_records(checks):
        if not isinstance(record, Mapping) or not (name := _enum(record.get("name") or record.get("test"))):
            continue
        name = _CHECK_NAMES.get(name, name)
        status = _enum(record.get("status") or record.get("result"))
        status = {"WARN": "WARNING"}.get(status, status)
        threshold = record.get("threshold", record.get("limit"))
        normalized[name] = {
            "name": name,
            "status": status if status in _CHECK_STATES else "UNMEASURED",
            "value": _number(record.get("value")),
            "threshold": dict(threshold) if isinstance(threshold, Mapping) else _number(threshold),
            "source": str(record.get("source") or source),
            "updated_at": _time(record.get("updated_at") or updated_at),
        }
    if include_missing:
        for name in _CORRELATIONS:
            normalized.setdefault(name, {
                "name": name, "status": "UNMEASURED", "value": None,
                "threshold": None, "source": source, "updated_at": None,
            })
    return list(normalized.values())


def evaluate_recheck_eligibility(alpha_id, checks, *, kind="REGULAR"):
    """Return eligible native check names, or raise the contract's 409 or 422."""
    if not _alpha_id(alpha_id):
        raise DossierConflictError("NO_VERIFIED_ALPHA_ID", "A verified BRAIN Alpha ID is required.")

    states = {check["name"]: check["status"] for check in normalize_checks(checks)}
    non_correlation = {name: state for name, state in states.items() if name not in _CORRELATIONS}
    missing = {name for name, state in non_correlation.items() if state in _UNRESOLVED}
    if kind == "REGULAR":
        missing.update(_REGULAR_NON_CORRELATION_CHECKS - non_correlation.keys())
    if missing or not non_correlation:
        raise DossierValidationError(
            "MISSING_NON_CORRELATION_CHECKS", "Non-correlation checks are incomplete.", {"checks": sorted(missing)},
        )
    blocking = sorted(name for name, state in non_correlation.items() if state == "FAIL")
    if blocking:
        raise DossierValidationError(
            "BLOCKING_NON_CORRELATION_CHECKS", "Non-correlation checks failed.", {"checks": blocking},
        )
    eligible = [name for name in _CORRELATIONS if states[name] in _UNRESOLVED]
    if not eligible:
        raise DossierConflictError("NO_RECHECKABLE_CORRELATION", "No correlation check is pending or unmeasured.")
    return eligible


def classify_alpha_status(alpha_id, checks, *, native_status=None, kind="REGULAR"):
    recorded = normalize_checks(checks, include_missing=False)
    states = {check["status"] for check in recorded}
    native = _enum(native_status)
    if "FAIL" in states or native == "FAIL":
        return "fail"
    try:
        evaluate_recheck_eligibility(alpha_id, recorded, kind=kind)
    except _DossierRequestError:
        pass
    else:
        return "corr_only"
    if not states.intersection(_UNRESOLVED) and (
        native == "PASS"
        or (len(recorded) > len(_CORRELATIONS) and
            set(_CORRELATIONS).issubset(check["name"] for check in recorded))
    ):
        return "pass"
    return "pending"


def _write_transaction(db):
    # A SQLite SAVEPOINT opened before BEGIN can otherwise commit on release.
    connection = db.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _bindings(account_id):
    return select(M.AlphaObservation).where(
        M.AlphaObservation.account_id == account_id, M.AlphaObservation.event == "ALPHA_BOUND",
    )


def _links(db, account_id):
    return dict(db.execute(select(M.AlphaObservation.dossier_key, M.AlphaObservation.canonical_dossier_key).where(
        M.AlphaObservation.account_id == account_id, M.AlphaObservation.event == "DOSSIER_LINKED",
    )).all())


def _canonical(key, links):
    seen = set()
    while key in links:
        if key in seen or not links[key]:
            raise DossierNotFoundError(key)
        seen.add(key)
        key = links[key]
    return key


def _dossier_keys(key, links):
    children = {}
    for alias, canonical in links.items():
        children.setdefault(canonical, []).append(alias)
    keys, pending = {key}, [key]
    while pending:
        aliases = set(children.get(pending.pop(), ())) - keys
        keys.update(aliases)
        pending.extend(aliases)
    return keys


def _library_key(alpha_id):
    return f"library:{alpha_id}"


def _saved_library_rows(db, account_id, alpha_id):
    sim_results = db.scalars(select(M.SimResult).where(
        M.SimResult.alpha_owner == account_id, M.SimResult.alpha_id == alpha_id,
    ))
    for row in sim_results:
        settings = dict(_object(row.configuration_json))
        selection, combo = settings.pop("selection", ""), settings.pop("combo", "")
        settings.update(region=row.region, universe=row.universe, delay=row.delay, neutralization=row.neutralization)
        source = row.alpha_source or "simulation"
        yield {
            "alpha_id": alpha_id, "alpha_type": "SUPER" if source == "super" else "REGULAR",
            "source": source, "expression": row.expression, "selection": selection, "combo": combo,
            "settings": settings, "date": _time(row.created_at), "reference": str(row.id),
            "checks": _object(row.evidence_json).get("submission_tests"),
        }

    trials = (select(M.SearchTrial, M.SearchRun.kind, M.SearchRun.created_at)
              .join(M.SearchRun, (M.SearchRun.run_id == M.SearchTrial.run_id)
                    & (M.SearchRun.owner == M.SearchTrial.owner))
              .where(M.SearchTrial.owner == account_id, M.SearchRun.kind.in_(("evolution", "super-adaptive"))))
    for trial, kind, created in db.execute(trials.execution_options(yield_per=256)):
        data = _object(trial.data_json)
        if data.get("alpha_id") != alpha_id:
            continue
        saved = {key: data[key] for key in (
            "settings", "expression", "selection", "combo", "performance", "super_components",
        ) if key in data}
        yield {
            **saved, "alpha_id": alpha_id, "alpha_type": "SUPER" if kind == "super-adaptive" else "REGULAR",
            "source": kind, "date": _time(data.get("created_at") or created),
            "record": {"run_id": str(trial.run_id), "reference": str(trial.ordinal), "reused": trial.source == "cache",
                       "status": trial.status, "checks": data.get("checks")},
        }


def _account_library_rows(account_id, rows):
    # Ownerless 021 rows are already scoped by the verified runtime's library call.
    for row in rows or ():
        if not isinstance(row, Mapping) or any(
            row.get(key) not in (None, account_id) for key in ("account_id", "owner", "alpha_owner")
        ) or row.get("verified") is False or row.get("verified_alpha_id") is False:
            continue
        if not _alpha_id(row.get("alpha_id")):
            continue
        if "method" in row and "measurements" in row:
            source = {"legacy": "memetic_legacy", "neworder": "memetic_neworder"}.get(row["method"], "memetic")
            yield {
                "alpha_id": row["alpha_id"], "alpha_type": "REGULAR", "source": source,
                "settings": _object(row.get("settings")), "expression": row.get("expression"),
                "date": _time(row.get("at")),
                "record": {"run_id": row.get("run_id"), "reference": row.get("key"), "reused": row.get("reused"),
                           "status": row.get("status"), "checks": row.get("checks")},
            }
        else:
            yield row


@dataclass
class _Dossier:
    key: str
    alpha_id: str | None
    candidates: list
    observations: list
    library_rows: list


def _resolve(db, account_id, ref, library_rows=None, *, include_library=True):
    if not isinstance(ref, str) or not ref:
        raise DossierNotFoundError(ref)
    candidate_query = select(M.ResearchCandidate).where(M.ResearchCandidate.account_id == account_id)
    observation_query = select(M.AlphaObservation).where(M.AlphaObservation.account_id == account_id)
    links = _links(db, account_id)
    candidate_key = db.scalar(candidate_query.with_only_columns(M.ResearchCandidate.dossier_key).where(
        M.ResearchCandidate.id == ref,
    ))
    key = candidate_key or ref
    if candidate_key is None and key not in links:
        known = db.scalar(candidate_query.with_only_columns(M.ResearchCandidate.dossier_key).where(
            M.ResearchCandidate.dossier_key == key,
        ).limit(1)) or db.scalar(observation_query.with_only_columns(M.AlphaObservation.dossier_key).where(
            M.AlphaObservation.dossier_key == key,
        ).limit(1))
        if not known:
            alpha_id = _alpha_id(ref.removeprefix("library:"))
            if alpha_id is None:
                raise DossierNotFoundError(ref)
            bound_key = db.scalar(_bindings(account_id).with_only_columns(M.AlphaObservation.dossier_key).where(
                M.AlphaObservation.alpha_id == alpha_id,
            ))
            key = bound_key or _library_key(alpha_id)
    key = _canonical(key, links)
    keys = _dossier_keys(key, links)
    candidates = list(db.scalars(candidate_query.where(M.ResearchCandidate.dossier_key.in_(keys)).order_by(
        M.ResearchCandidate.created_at, M.ResearchCandidate.id,
    )))
    observations = list(db.scalars(observation_query.where(M.AlphaObservation.dossier_key.in_(keys)).order_by(
        M.AlphaObservation.recorded_at, M.AlphaObservation.id,
    )))
    if key in links.values() and not any(row.dossier_key == key for row in (*candidates, *observations)):
        raise DossierNotFoundError(ref)
    binding = next((row for row in observations if row.event == "ALPHA_BOUND" and row.dossier_key == key), None)
    alpha_id = _alpha_id(binding.alpha_id) if binding else None
    legacy = []
    if include_library:
        lookup_id = alpha_id
        if lookup_id is None and key.startswith("library:"):
            lookup_id = _alpha_id(key.removeprefix("library:"))
        if lookup_id:
            legacy = [
                row for row in _account_library_rows(account_id, library_rows) if row["alpha_id"] == lookup_id
            ]
            if not legacy and not any("library_row" in _object(row.evidence) for row in observations):
                legacy = list(_saved_library_rows(db, account_id, lookup_id))
            if legacy:
                alpha_id = lookup_id
    if not (candidates or observations or legacy):
        raise DossierNotFoundError(ref)
    return _Dossier(key, alpha_id, candidates, observations, legacy)


def resolve_dossier_key(db, account_id, ref, *, library_rows=None):
    """Resolve a candidate, verified Alpha ID, or historic dossier key."""
    with db.no_autoflush:
        return _resolve(db, account_id, ref, library_rows).key


def _new_observation(db, account_id, key, event, *, now=None, event_key=None, source="local",
                     alpha_id=None, canonical=None, study_id=None, arm_id=None, candidate_id=None,
                     evidence=None):
    now = now or _now()
    row = M.AlphaObservation(
        id=uuid4().hex, account_id=account_id, event_key=event_key or uuid4().hex, dossier_key=key,
        event=event, source=source, is_slice="UNSCOPED", alpha_id=alpha_id, canonical_dossier_key=canonical,
        study_id=study_id, arm_id=arm_id, candidate_id=candidate_id,
        evidence=json.dumps(evidence or {}, allow_nan=False), observed_at=now, recorded_at=now,
    )
    db.add(row)
    return row


def _merge_watch(db, account_id, alias, canonical):
    old = db.get(M.AlphaWatchlist, (account_id, alias))
    if old is None:
        return
    current = db.get(M.AlphaWatchlist, (account_id, canonical))
    if current is None:
        current = M.AlphaWatchlist(account_id=account_id, dossier_key=canonical)
        db.add(current)
    if current.changed_at is None or old.changed_at > current.changed_at:
        current.is_watched, current.note = old.is_watched, old.note
        current.pinned_at, current.changed_at = old.pinned_at, old.changed_at
    db.delete(old)


def bind_alpha_id(db, account_id, dossier_key, alpha_id, *, source="brain", study_id=None,
                  arm_id=None, candidate_id=None, evidence=None):
    """Record an Alpha ID verified by the caller and return the canonical key."""
    if not _alpha_id(alpha_id):
        raise DossierValidationError("INVALID_ALPHA_ID", "A valid BRAIN Alpha ID is required.")
    _write_transaction(db)
    for attempt in range(2):
        subject = _resolve(db, account_id, dossier_key, include_library=False)
        if subject.alpha_id == alpha_id:
            return subject.key
        if subject.alpha_id:
            raise DossierConflictError("ALPHA_ALREADY_BOUND", "This dossier already has a different Alpha ID.")
        target = db.scalar(_bindings(account_id).where(M.AlphaObservation.alpha_id == alpha_id))
        canonical = _canonical(target.dossier_key, _links(db, account_id)) if target else subject.key
        if target and canonical == subject.key:
            return canonical
        try:
            with db.begin_nested():
                event = "DOSSIER_LINKED" if target else "ALPHA_BOUND"
                _new_observation(
                    db, account_id, subject.key, event, event_key=f"{event}:{subject.key}",
                    source=source, alpha_id=alpha_id, canonical=canonical if target else None,
                    study_id=study_id, arm_id=arm_id, candidate_id=candidate_id, evidence=evidence,
                )
                if target:
                    _merge_watch(db, account_id, subject.key, canonical)
            return canonical
        except IntegrityError:
            if attempt:
                raise


def _materialize_library(db, account_id, subject):
    if not subject.library_rows:
        return subject.key
    _write_transaction(db)
    key = subject.key
    for attempt in range(2):
        try:
            with db.begin_nested():
                rows = list(db.scalars(select(M.AlphaObservation).where(
                    M.AlphaObservation.account_id == account_id, M.AlphaObservation.dossier_key == key,
                )))
                opened = any(row.event == "DOSSIER_OPENED" for row in rows)
                saved = {row.event_key for row in rows}
                for row in subject.library_rows:
                    fingerprint = sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
                    event_key = f"library:{subject.alpha_id}:{fingerprint}"
                    if event_key in saved:
                        continue
                    _new_observation(
                        db, account_id, key, "SIM_RECEIVED" if opened else "DOSSIER_OPENED",
                        event_key=event_key, source=str(row.get("source") or "library"),
                        evidence={"library_row": row},
                    )
                    opened = True
                    saved.add(event_key)
                return bind_alpha_id(db, account_id, key, subject.alpha_id)
        except IntegrityError:
            if attempt:
                raise


def ensure_dossier_from_library(db, account_id, library_item, *, read_only=True):
    """Resolve a verified 021 row, persisting it only for an explicit write."""
    rows = list(_account_library_rows(account_id, [library_item]))
    if not rows:
        raise DossierNotFoundError("Library alpha was not found")
    if not read_only:
        _write_transaction(db)
    with db.no_autoflush:
        subject = _resolve(db, account_id, rows[0]["alpha_id"], rows)
    return subject.key if read_only else _materialize_library(db, account_id, subject)


backfill_library_alpha = ensure_dossier_from_library

_EVENT_NAMES = {
    "DOSSIER_OPENED": "created", "DOSSIER_LINKED": "created", "ALPHA_BOUND": "received",
    "CANDIDATE_CREATED": "created", "PROPOSED": "created", "CANDIDATE_FILTERED": "filtered",
    "FILTERED": "filtered", "SIM_SENT": "sent", "SIM_ACCEPTED": "sent", "SENT": "sent",
    "SIM_RECONCILING": "reconciling", "RECONCILING": "reconciling",
    "SIM_RECEIVED": "received", "SIM_COMPLETED": "received", "SIM_FAILED": "received",
    "SIM_REUSED": "reused", "REUSED": "reused", "CHECK_UPDATED": "check_changed",
}
_SIM_PHASE = {
    "PROPOSED": "proposed", "FILTERED": "filtered", "RESERVED": "queued", "QUEUED": "queued",
    "SENDING": "pending", "SENT": "pending", "PENDING": "pending", "ACCEPTED": "received",
    "RECONCILING": "reconciling", "RECEIVED": "received", "COMPLETE": "completed",
    "COMPLETED": "completed", "FAILED": "failed", "ERROR": "failed",
}


def _phase_name(value):
    label = _enum(value).lower()
    return "final_is" if label == "final" else label


def _date_string(value):
    try:
        return value if isinstance(value, str) and date.fromisoformat(value).isoformat() == value else None
    except ValueError:
        return None


def _dates(values):
    return {day for value in _array(values) if (day := _date_string(value))}


def _schedule(study):
    if study is None:
        return {}
    return {phase: _dates(getattr(study, f"{phase.removesuffix('_is')}_dates")) for phase in _PHASES}


def _allow_study_final(study, arms):
    return bool(study and arms and all(
        can_read_final(study.is_phase, study.shortlist_locked_at, arm_shortlist_hash=arm.shortlist_hash)
        for arm in arms
    ))


def _safe_evidence(payload, scope, allow_final, final_dates):
    if allow_final:
        return payload
    if _enum(scope) in _FINAL_SCOPES:
        return {}
    envelope = {**payload, "final_dates": sorted(final_dates | _dates(payload.get("final_dates")))}
    if _phase_name(scope) in _PHASES:
        envelope["is_slice"] = scope
    return redact_final_payload(envelope, False)


def _intersect_schedules(left, right):
    return {
        phase: left[phase] & right[phase] if phase in left and phase in right else left.get(phase, right.get(phase))
        for phase in left.keys() | right.keys()
    }


def _series_points(raw, allowed):
    points = []
    for point in _array(raw):
        if isinstance(point, Mapping):
            points.append(point)
        elif isinstance(point, (list, tuple)) and len(point) >= 2:
            points.append(point)
    possible = {
        day for point in points if (day := _date_string(point.get("date") if isinstance(point, Mapping) else point[0]))
    }
    values, conflicts = {}, set()
    for point in slice_pnl_series(points, possible if allowed is None else possible & allowed):
        day, value = point["date"], point["pnl"]
        if day in values and values[day] != value:
            conflicts.add(day)
        values[day] = value
    return {day: value for day, value in values.items() if day not in conflicts}


def _evidence_source(value, default):
    return value if value in ("brain", "saved_pnl", "estimated") else default


def _coverage(days, source, missing_reason=None):
    return {
        "source": source, "start": min(days, default=None), "end": max(days, default=None),
        "observed_days": len(days), "missing_reason": missing_reason,
    }


def _series(kind, values, coverage):
    return {"kind": kind, "points": [{"date": day, "value": value} for day, value in values.items()], **coverage}


def _performance(raw, allowed=None, *, compare=False):
    coverage = _object(raw.get("coverage"))
    rows = _array(raw.get("pnl", raw.get("series")))
    series = {row["kind"]: row for row in rows if isinstance(row, Mapping) and row.get("kind") in {
        "daily", "cumulative",
    }}
    daily = _object(series.get("daily"))
    cumulative = _object(series.get("cumulative"))
    daily_points = daily.get("points", raw.get("pnl_points", raw.get("daily_pnl", raw.get("points", rows if not series else []))))
    cumulative_points = cumulative.get("points", raw.get("cumulative_pnl"))
    daily_values = _series_points(daily_points, allowed)
    cumulative_values = _series_points(cumulative_points, allowed)
    pnl = []
    for kind, values, metadata in (("daily", daily_values, daily), ("cumulative", cumulative_values, cumulative)):
        if values:
            source = _evidence_source(metadata.get("source", raw.get("source")), "saved_pnl")
            missing = "partial_pnl" if allowed is not None and len(values) < len(allowed) else metadata.get("missing_reason")
            pnl.append(_series(kind, values, _coverage(values, source, missing)))
    if daily_values and (not cumulative_values or compare):
        running = 0.0
        accumulated = {}
        for day, value in daily_values.items():
            running += value
            if math.isfinite(running):
                accumulated[day] = running
        pnl = [series for series in pnl if series["kind"] != "cumulative"]
        pnl.append(_series("cumulative", accumulated, _coverage(accumulated, "estimated")))

    days = daily_values.keys() | cumulative_values.keys()
    target_dates = sorted(days if allowed is None else allowed)
    computed = compute_slice_metrics(list(daily_values.items()), target_dates, source="estimated")
    measured = _object(raw.get("metrics")) or raw
    metrics = {}
    original_window = _series_points(daily_points, None).keys() | _series_points(cumulative_points, None).keys()
    for name in _METRICS:
        value = measured.get(name)
        meta = _object(value)
        if meta:
            value = meta.get("value")
        bounds = {**coverage, **meta}
        start, end = _date_string(bounds.get("start")), _date_string(bounds.get("end"))
        cropped = allowed is not None and (
            bool(original_window - allowed)
            or (start is not None and start not in allowed) or (end is not None and end not in allowed)
        )
        native = _number(value) if not (compare or cropped) else None
        if native is not None:
            evidence = _coverage(days, _evidence_source(bounds.get("source", raw.get("source")), "brain"))
            evidence["start"] = start or evidence["start"]
            evidence["end"] = end or evidence["end"]
            known_days = bounds.get("observed_days", bounds.get("days"))
            if type(known_days) is int and known_days >= 0:
                evidence["observed_days"] = known_days
            evidence["missing_reason"] = bounds.get("missing_reason")
            value = native
        else:
            value = computed[name]
            reason = computed["coverage"]["missing_reason"] if value is None else None
            evidence = _coverage(daily_values, "estimated", reason or ("missing_metric" if value is None else None))
        metrics[name] = {"value": value, **evidence}
    return {"pnl": pnl, "metrics": metrics}


def _project_performance(payload, scope, schedule, allow_final):
    by_phase = {}
    for container in (payload, *(_object(payload.get(key)) for key in ("pnl_performance", "performance", "phases"))):
        if _phase_name(scope) in _PHASES and any(
            key in container for key in (*_METRICS, "pnl", "pnl_points", "daily_pnl", "metrics", "coverage")
        ):
            by_phase.setdefault(_phase_name(scope), {}).update(container)
        for name, value in container.items():
            phase = _phase_name(name)
            if phase in _PHASES and isinstance(value, Mapping):
                by_phase.setdefault(phase, {}).update(value)
        for phase, values in _object(container.get("metrics")).items():
            phase = _phase_name(phase)
            if phase in _PHASES and isinstance(values, Mapping):
                by_phase.setdefault(phase, {})["metrics"] = values
    if allow_final and _enum(scope) in _FINAL_SCOPES - {"FINAL", "FINAL_IS"}:
        series = {key: payload[key] for key in ("pnl", "pnl_points", "daily_pnl", "source") if key in payload}
        if series:
            for phase, allowed in schedule.items():
                if allowed:
                    by_phase.setdefault(phase, series)
    return {
        phase: _performance(raw, schedule.get(phase)) for phase, raw in by_phase.items()
        if allow_final or phase != "final_is"
    }


def _observation(row, payload, source, performance, checks, *, attribution=None):
    attribution = str(attribution or payload.get("attribution") or "").lower()
    if attribution not in ("fresh", "shared", "reused", "local"):
        if row.event in ("SIM_REUSED", "REUSED") or _enum(source) in ("REUSED", "CACHE"):
            attribution = "reused"
        elif _enum(source) in ("SHARED", "SHARED_LIVE") or "SHARED" in row.event:
            attribution = "shared"
        elif _enum(source) in ("BRAIN", "LIVE", "FRESH") or row.event in ("SIM_SENT", "SIM_ACCEPTED", "SIM_RECEIVED"):
            attribution = "fresh"
        else:
            attribution = "local"
    return {
        "observation_id": row.id, "study_id": row.study_id, "arm_id": row.arm_id,
        "event": _EVENT_NAMES.get(row.event, "received" if row.alpha_id else "created"),
        "attribution": attribution, "source": source,
        "observed_at": _time(row.observed_at or row.recorded_at),
        "reason": str(reason) if (reason := payload.get("reason", payload.get("decision_reason"))) is not None else None,
        "performance": performance, "checks": checks,
    }


def _legacy_evidence(row):
    records = row.get("records")
    if records is None:
        records = [row.get("record") or {
            key: row.get(key) for key in ("checks", "status", "date", "source", "reference")
        }]
    for record in records:
        if not isinstance(record, Mapping):
            continue
        yield {
            "date": record.get("date") or row.get("date"),
            "source": record.get("source") or row.get("source") or "library",
            "checks": record.get("checks"), "native_status": record.get("status"),
            "reference": record.get("reference"), "run_id": record.get("run_id"),
            "performance": row.get("performance"), "attribution": "reused" if record.get("reused") else "local",
            "super_components": row.get("super_components"),
        }


def _study_context(db, account_id, subject, requested):
    study_ids = {row.study_id for row in (*subject.candidates, *subject.observations) if row.study_id}
    if requested is not None:
        study_ids.add(requested)
    studies, arms = {}, {}
    if study_ids:
        studies = {row.id: row for row in db.scalars(select(M.ResearchStudy).where(
            M.ResearchStudy.account_id == account_id, M.ResearchStudy.id.in_(study_ids),
        ))}
        for arm in db.scalars(select(M.ResearchArm).where(
            M.ResearchArm.account_id == account_id, M.ResearchArm.study_id.in_(study_ids),
        )):
            arms.setdefault(arm.study_id, {})[arm.id] = arm
    return studies, arms


def _visible_events(subject, requested_study, requested_final, studies, arms):
    requested_schedule = _schedule(requested_study)
    candidates = {row.id: row for row in subject.candidates}
    events = []
    seen_library_records = set()
    legacy = list(subject.library_rows)
    for row in subject.observations:
        payload = _object(row.evidence)
        if result := _object(payload.get("result")):
            payload = {**result, **payload}
        if row.event == "CHECK_UPDATED" and "checks" not in payload and "check_name" in payload:
            payload = {**payload, "checks": [{**payload, "name": payload["check_name"]}]}
        if library_row := _object(payload.get("library_row")):
            legacy.append(library_row)
            continue
        source_study = studies.get(row.study_id)
        source_arms = arms.get(row.study_id, {})
        specific_arm = row.arm_id or getattr(candidates.get(row.candidate_id), "arm_id", None)
        source_final = (row.study_id is None and requested_study is not None) or _allow_study_final(
            source_study, [source_arms[specific_arm]] if specific_arm in source_arms else (
                list(source_arms.values()) if specific_arm is None else []
            ),
        )
        source_schedule = _schedule(source_study)
        allow_final = requested_final and source_final
        final_dates = source_schedule.get("final_is", set()) | requested_schedule.get("final_is", set())
        visible = _safe_evidence(payload, row.is_slice, allow_final, final_dates)
        performance = _project_performance(
            visible, row.is_slice, _intersect_schedules(source_schedule, requested_schedule), allow_final,
        )
        observed = row.observed_at or row.recorded_at
        checks = normalize_checks(visible.get("checks", visible.get("check")), source=row.source,
                                  updated_at=observed, include_missing=False)
        use = _enum(getattr(candidates.get(row.candidate_id), "simulation_use", None))
        attribution = visible.get("attribution") or {
            "NEW": "fresh", "SHARED": "shared", "REUSED": "reused", "LOCAL": "local",
        }.get(use)
        events.append((_instant(observed) or _EPOCH, _observation(
            row, visible, row.source, performance, checks, attribution=attribution,
        ), visible))

    for entry in legacy:
        for raw in _legacy_evidence(entry):
            identity = (entry.get("alpha_id"), raw["source"], str(raw["run_id"]), str(raw["reference"]), raw["date"])
            if identity in seen_library_records:
                continue
            seen_library_records.add(identity)
            fingerprint = sha256(json.dumps(identity, default=str).encode()).hexdigest()
            legacy_final = requested_study is not None and requested_final
            raw = _safe_evidence(raw, "", legacy_final, requested_schedule.get("final_is", set()))
            if not requested_final:
                raw.pop("checks", None)
                raw.pop("native_status", None)
            instant = _instant(raw.get("date")) or _EPOCH
            checks = normalize_checks(raw.get("checks"), source=raw.get("source", "library"),
                                      updated_at=instant, include_missing=False)
            performance = _project_performance(raw, "", requested_schedule, legacy_final)
            events.append((instant, {
                "observation_id": f"library:{fingerprint}",
                "study_id": None, "arm_id": None, "event": "received", "attribution": raw.get("attribution", "local"),
                "source": raw.get("source", "library"), "observed_at": _time(instant), "reason": None,
                "performance": performance, "checks": checks,
            }, raw))
    return sorted(events, key=lambda item: item[0])


def _aggregate(events, alpha_id, bound_at, kind):
    performance, checks = {}, {}
    status, changed_at, native_status = "pending", None, None
    for instant, event, payload in events:
        for phase, values in event["performance"].items():
            current = performance.setdefault(phase, {"pnl": [], "metrics": {}})
            if values["pnl"]:
                series = {row["kind"]: row for row in (*current["pnl"], *values["pnl"])}
                current["pnl"] = list(series.values())
            for name, metric in values["metrics"].items():
                if metric["value"] is not None or name not in current["metrics"]:
                    current["metrics"][name] = metric
        for check in event["checks"]:
            old = checks.get(check["name"])
            if (old and check["name"] in _CORRELATIONS and old["status"] in {"PASS", "WARNING", "FAIL"}
                    and old["value"] is not None and (check["status"] in _UNRESOLVED or check["value"] is None)):
                continue
            if old is None or (check["updated_at"] or "") >= (old["updated_at"] or ""):
                checks[check["name"]] = check
        label = _enum(payload.get("native_status") or payload.get("check_status"))
        if label in ("PASS", "FAIL", "PENDING"):
            native_status = label
        state = classify_alpha_status(
            alpha_id if bound_at is None or instant >= bound_at else None, list(checks.values()),
            native_status=native_status, kind=kind,
        )
        if state != status:
            status, changed_at = state, instant
    return performance, normalize_checks(list(checks.values())), status, changed_at

def _formulas(candidate, legacy):
    return {
        name: getattr(candidate, name, None) or legacy.get(name) or ""
        for name in ("expression", "selection", "combo")
    }


def _profile(study, candidate, legacy):
    profile = _object(getattr(study, "profile", None))
    settings = _object(profile.get("settings")) or _object(getattr(candidate, "settings", None))
    settings = settings or _object(legacy.get("settings"))
    context = {**legacy, **settings, **profile}
    delay = context.get("delay")
    return {
        "instrument": str(context.get("instrument") or context.get("instrumentType") or ""),
        "region": str(context.get("region") or ""), "universe": str(context.get("universe") or ""),
        "delay": delay if type(delay) is int and delay >= 0 else 0,
        "neutralization": str(context.get("neutralization") or ""),
        "settings": {key: value for key, value in settings.items() if key not in {
            "instrument", "instrumentType", "region", "universe", "delay", "neutralization",
        }},
    }


def _origins(candidate, study, formulas, kind, allow_final):
    raw = _decode(candidate.lineage) if candidate is not None else {}
    entries = raw if isinstance(raw, list) else [raw]
    origins = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        entry = _safe_evidence(entry, "", allow_final, _schedule(study).get("final_is", set()))
        refs = list(_array(entry.get("parent_refs", entry.get("parents"))))
        for field in ("parent_candidate_id", "parent_dossier_key", "parent_expression", "parent"):
            ref = entry.get(field)
            if isinstance(ref, str):
                refs.append(ref)
        terms = []
        for term in _array(entry.get("probe_terms", getattr(study, "probe_terms", None))):
            if isinstance(term, Mapping) and (term_id := term.get("term_id", term.get("id"))):
                terms.append({
                    "term_id": str(term_id), "dataset": str(term.get("dataset", term.get("dataset_id")) or ""),
                    "field": str(term.get("field", term.get("field_id")) or ""),
                })
        changes = [
            {"field": diff["field"], "before": diff.get("before"), "after": diff.get("after")}
            for diff in _array(entry.get("changes", entry.get("diff")))
            if isinstance(diff, Mapping) and isinstance(diff.get("field"), str)
            and all(value is None or type(value) in (str, int, float) for value in (diff.get("before"), diff.get("after")))
        ]
        reason = entry.get("reason", getattr(candidate, "decision_reason", None) if allow_final else None)
        origin = {
            "parent_refs": list(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref)),
            "probe_terms": terms, "changes": changes, "reason": str(reason) if reason is not None else None,
        }
        if kind == "SUPER":
            origin.update(selection=formulas["selection"], combo=formulas["combo"])
        if any(origin.values()):
            origins.append(origin)
    return origins


def _components(events, formulas):
    expected = 0
    verified = {}
    for _, _, payload in events:
        components = _object(payload.get("super_components")) or _object(payload.get("components"))
        count = components.get("expected_count", payload.get("expected_count"))
        if type(count) is int and count >= 0:
            expected = count
        ids = components.get("verified_ids", payload.get("verified_ids"))
        verified.update(dict.fromkeys(aid for aid in _array(ids) if _alpha_id(aid)))
    count = len(verified)
    state = "incomplete" if count else "missing"
    if expected and count >= expected:
        state = "verified"
    return {
        "selection": formulas["selection"], "combo": formulas["combo"], "expected_count": expected,
        "verified_count": count, "verified_ids": list(verified),
        "state": state,
    }


def _watch_row(db, account_id, key, kind, status, changed_at):
    row = db.get(M.AlphaWatchlist, (account_id, key))
    watched = bool(row and row.is_watched)
    return {
        "dossier_key": key, "kind": kind, "watched": watched,
        "pinned_at": _time(row.pinned_at) if watched else None, "status": status,
        "status_changed_at": _time(changed_at), "note": row.note if row else None,
    }


def _view(db, account_id, subject, study_id=None, *, require_membership=True, selected_final=None):
    studies, arms = _study_context(db, account_id, subject, study_id)
    requested = studies.get(study_id)
    if study_id is not None and requested is None:
        raise DossierNotFoundError(study_id)
    rows = [row for row in (*subject.candidates, *subject.observations) if row.study_id == study_id]
    if requested is not None and require_membership and not rows:
        raise DossierNotFoundError(study_id)
    requested_arms = list(arms.get(study_id, {}).values())
    arm_ids = {row.arm_id for row in rows if row.arm_id}
    if arm_ids:
        requested_arms = [arm for arm in requested_arms if arm.id in arm_ids]
    requested_final = requested is None or _allow_study_final(requested, requested_arms)
    if selected_final is not None:
        requested_final = selected_final
    events = _visible_events(subject, requested, requested_final, studies, arms)
    stored_library = [_object(row.evidence).get("library_row") for row in subject.observations]
    legacy = [row for row in (*subject.library_rows, *stored_library) if isinstance(row, Mapping)]
    latest = max(legacy, key=lambda row: _instant(row.get("date")) or _EPOCH, default={})
    candidates = subject.candidates
    candidate = next((row for row in reversed(candidates) if row.study_id == study_id), None)
    if candidate is None:
        candidate = next((row for row in candidates if row.dossier_key == subject.key), None)
    if candidate is None and candidates:
        candidate = candidates[0]
    source_study = studies.get(getattr(candidate, "study_id", None))
    formulas = _formulas(candidate, latest)
    is_super = bool(formulas["selection"] or formulas["combo"]) or _enum(
        getattr(source_study, "kind", None) or latest.get("alpha_type", latest.get("kind")),
    ).startswith("SUPER")
    kind = "SUPER" if is_super else "REGULAR"
    binding_at = next((
        _instant(row.recorded_at) for row in subject.observations
        if row.event == "ALPHA_BOUND" and row.dossier_key == subject.key
    ), None)
    performance, checks, status, changed_at = _aggregate(events, subject.alpha_id, None if legacy else binding_at, kind)
    sources = {event["source"] for _, event, _ in events}
    for row in legacy:
        sources.update(row.get("sources") or ())
    sources.update({"heuristics"} if candidates or any(event["study_id"] for _, event, _ in events) else ())
    updated = max(
        [instant for instant, _, _ in events]
        + [instant for row in candidates if (instant := _instant(row.updated_at))],
        default=_EPOCH,
    )
    simulation_phase = _SIM_PHASE.get(_enum(getattr(candidate, "simulation_state", None)), "proposed")
    if _enum(getattr(candidate, "decision", None)) == "FILTERED":
        simulation_phase = "filtered"
    if candidate is None and (subject.alpha_id or performance):
        simulation_phase = "completed"
    overview = {
        "candidate_id": candidate.id if candidate is not None else subject.key, "alpha_id": subject.alpha_id,
        "brain_url": "https://platform.worldquantbrain.com/alpha/" + subject.alpha_id if subject.alpha_id else None,
        "kind": kind, "profile": _profile(source_study, candidate, latest), "sources": sorted(sources),
        "simulation_phase": simulation_phase, "updated_at": _time(updated),
        **({name: formulas[name] for name in ("selection", "combo")} if is_super else {"expression": formulas["expression"]}),
    }
    origins = []
    for row in candidates or [None]:
        study = studies.get(getattr(row, "study_id", None))
        arm = arms.get(getattr(row, "study_id", None), {}).get(getattr(row, "arm_id", None))
        allow_final = requested_final and (row is None or _allow_study_final(study, [arm] if arm else []))
        origins.extend(_origins(row, study, _formulas(row, latest), kind, allow_final))
    result = {
        "dossier_key": subject.key, "overview": overview, "pnl_performance": performance, "checks": checks,
        "lineage": origins, "observations": [event for _, event, _ in events],
        "watchlist": _watch_row(db, account_id, subject.key, kind, status, changed_at),
    }
    if is_super:
        result["super_components"] = _components(events, formulas)
    return result, requested_final


def _comparison(current, baseline, ref):
    phases = {}
    profiles_match = current["overview"]["profile"] == baseline["overview"]["profile"]
    for phase in _PHASES:
        left = current["pnl_performance"].get(phase)
        right = baseline["pnl_performance"].get(phase)
        if phase == "final_is" and (left is None or right is None):
            continue
        dates = [
            {point["date"] for series in (side or {}).get("pnl", ()) for point in series["points"]}
            for side in (left, right)
        ]
        overlap = dates[0] & dates[1]
        overlap_days = len(overlap)
        reason = None
        if not profiles_match:
            reason = "profile_mismatch"
        elif not all(dates):
            reason = "missing_pnl"
        elif overlap_days < 2:
            reason = "insufficient_overlap"
        phases[phase] = {
            "overlap_days": overlap_days, "missing_reason": reason,
            "current": _performance(left, overlap, compare=True) if reason is None else None,
            "baseline": _performance(right, overlap, compare=True) if reason is None else None,
        }
    return {"ref": ref, "phases": phases}


def campaign_performance(raw, days):
    """Project scoped campaign evidence using the existing 022 display schema."""
    output = _performance(raw, days)
    if raw.get("source") == "synthetic_fixture":
        for entry in [*output["pnl"], *output["metrics"].values()]:
            entry["source"] = "synthetic_fixture"
    return output


def compare_campaign_performance(current, baseline, ref, *, profiles_match):
    result = _comparison(
        {"overview": {"profile": "campaign"}, "pnl_performance": current},
        {"overview": {"profile": "campaign" if profiles_match else None}, "pnl_performance": baseline}, ref,
    )
    return result


def get_alpha_dossier(db, account_id, ref, *, study_id=None, compare_to=None, library_rows=None):
    """Read saved dossier evidence without dispatching BRAIN work or flushing writes."""
    if isinstance(ref, str) and ref.startswith("campaign:"):
        from app.regular_campaigns import dossier as campaign_dossier
        from app.regular_campaigns.errors import CampaignError
        try:
            campaign, candidate = campaign_dossier.by_reference(db, account_id, ref.removeprefix("campaign:"))
            if study_id is not None:
                raise DossierNotFoundError(ref)
            baseline = None
            if compare_to:
                baseline = campaign_dossier.find(db, campaign, compare_to.removeprefix("campaign:"), arm=candidate.arm)
            return campaign_dossier.view(db, campaign, candidate, compare_to=baseline)
        except CampaignError as exc:
            raise DossierNotFoundError(ref) from exc
    library_rows = tuple(library_rows or ())
    with db.no_autoflush:
        subject = _resolve(db, account_id, ref, library_rows)
        result, allow_final = _view(db, account_id, subject, study_id)
        if compare_to is not None:
            baseline = _resolve(db, account_id, compare_to, library_rows)
            comparison, _ = _view(db, account_id, baseline, study_id, require_membership=False, selected_final=allow_final)
            result["comparison"] = _comparison(result, comparison, compare_to)
        return result


def _queue_item(row, canonical=None):
    return {
        "queue_id": row.id, "dossier_key": canonical or row.dossier_key, "alpha_id": row.alpha_id,
        "requested_checks": [_CHECK_NAMES[row.check_type]], "status": _QUEUE_STATUS[row.status],
        "attempts": row.attempt_count, "updated_at": _time(row.updated_at), "next_retry_at": _time(row.retry_at),
    }


def _open_job(db, account_id, alpha_id, check_type):
    return db.scalar(select(M.CorrelationRecheckJob).where(
        M.CorrelationRecheckJob.account_id == account_id, M.CorrelationRecheckJob.alpha_id == alpha_id,
        M.CorrelationRecheckJob.check_type == check_type, M.CorrelationRecheckJob.status.in_(_OPEN_JOBS),
    ))


def _ops_queue_items(db, account_id, *, queue_id=None, canonical=None):
    from app.regular_campaigns.correlation import NAMES

    queue, job = M.OpsCorrelationQueueItem, M.OpsDurableJob
    query = select(queue, job.sends_used).outerjoin(job, (
        (job.id == queue.job_id) & (job.account_id == queue.account_id) & (job.region == queue.region)
    )).where(queue.account_id == account_id, queue.check_kind.in_(NAMES))
    if queue_id:
        query = query.where(queue.id == queue_id)
    keys = {} if canonical else dict(db.execute(_bindings(account_id).with_only_columns(
        M.AlphaObservation.alpha_id, M.AlphaObservation.dossier_key)).all())
    links = {} if canonical else _links(db, account_id)
    for row, attempts in db.execute(query):
        key = canonical or _canonical(keys.get(row.alpha_id, _library_key(row.alpha_id)), links)
        yield {
            "queue_id": row.id, "dossier_key": key, "alpha_id": row.alpha_id,
            "requested_checks": [NAMES[row.check_kind]], "status": row.status.lower(),
            "attempts": attempts or 0, "updated_at": _time(row.updated_at),
            "next_retry_at": _time(row.retry_not_before),
        }


def request_correlation_recheck(db, account_id, ref, *, library_rows=None):
    _write_transaction(db)
    subject = _resolve(db, account_id, ref, library_rows)
    view, _ = _view(db, account_id, subject)
    names = evaluate_recheck_eligibility(subject.alpha_id, view["checks"], kind=view["overview"]["kind"])
    key = _materialize_library(db, account_id, subject)
    response = {"queued_checks": [], "existing_checks": [], "items": []}
    from app.regular_campaigns.schema import schema_ready

    profile = view["overview"].get("profile") or {}
    region = profile.get("region")
    shared = schema_ready(db.connection())
    if shared and not (isinstance(region, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,11}", region)):
        raise DossierConflictError("SCOPE_UNVERIFIED", "The alpha's region must be verified before queuing a recheck.")
    for name in names:
        if shared:
            from app.regular_campaigns.correlation import enqueue

            result = enqueue(db, account_id, region, subject.alpha_id,
                             "SELF" if name == "SELF_CORRELATION" else "PRODUCTION",
                             source="HEURISTICS", reference=key, now=_now())
            response["existing_checks" if result["deduplicated"] else "queued_checks"].append(name)
            if result["source"] == "LEGACY_022":
                response["items"].append(_queue_item(_open_job(db, account_id, subject.alpha_id, _CORRELATIONS[name]), key))
            elif result["id"]:
                response["items"].extend(_ops_queue_items(db, account_id, queue_id=result["id"], canonical=key))
            continue
        check_type = _CORRELATIONS[name]
        job = _open_job(db, account_id, subject.alpha_id, check_type)
        outcome = "existing_checks"
        if job is None:
            try:
                with db.begin_nested():
                    now = _now()
                    job = M.CorrelationRecheckJob(
                        id=uuid4().hex, account_id=account_id, dossier_key=key, alpha_id=subject.alpha_id,
                        check_type=check_type, status="QUEUED", attempt_count=0, requested_at=now, updated_at=now,
                    )
                    db.add(job)
                outcome = "queued_checks"
            except IntegrityError:
                job = _open_job(db, account_id, subject.alpha_id, check_type)
                if job is None:
                    raise
        response[outcome].append(name)
        response["items"].append(_queue_item(job, key))
    return response


def list_recheck_queue(db, account_id):
    from app.regular_campaigns.schema import schema_ready

    with db.no_autoflush:
        links = _links(db, account_id)
        rows = db.scalars(select(M.CorrelationRecheckJob).where(
            M.CorrelationRecheckJob.account_id == account_id,
        ).order_by(M.CorrelationRecheckJob.requested_at.desc(), M.CorrelationRecheckJob.id))
        items = [_queue_item(row, _canonical(row.dossier_key, links)) for row in rows]
        if schema_ready(db.connection()):
            items.extend(_ops_queue_items(db, account_id))
        return {"items": sorted(items, key=lambda item: item["updated_at"], reverse=True)}


def _retry_time(value, now):
    seconds = _number(value)
    if isinstance(value, str):
        try:
            seconds = _number(float(value))
        except ValueError:
            try:
                value = parsedate_to_datetime(value)
            except (ValueError, TypeError):
                pass
    try:
        if seconds is not None:
            return now + timedelta(seconds=max(0, seconds))
        return _instant(value) or now + timedelta(minutes=1)
    except OverflowError:
        return now + timedelta(minutes=1)


def _fetch_check(fetcher, alpha_id, check_type, name):
    try:
        response = fetcher(alpha_id, check_type)
    except PermissionError:
        return "WAITING_AUTH", None, "authentication_required"
    except Exception as error:
        response = getattr(error, "response", None)
        status_code = getattr(error, "status_code", None) or getattr(response, "status_code", None)
        if status_code in (401, 403):
            return "WAITING_AUTH", None, "authentication_required"
        retry_at = _instant(getattr(error, "retry_at", None))
        retry_after = getattr(error, "retry_after", None)
        if status_code == 429 or retry_at is not None or retry_after is not None:
            if retry_after is None:
                retry_after = (getattr(response, "headers", None) or {}).get("Retry-After")
            return "RETRY_WAIT", retry_at or _retry_time(retry_after, _now()), "rate_limited"
        return "FAILED", None, type(error).__name__
    result = _object(response)
    status = _enum(result.get("status"))
    if status in ("WAITING_AUTH", "AUTH_REQUIRED") or result.get("status_code") in (401, 403):
        return "WAITING_AUTH", None, "authentication_required"
    if status in ("RETRY_WAIT", "RATE_LIMITED", "RETRY_LATER") or result.get("status_code") == 429:
        return "RETRY_WAIT", _instant(result.get("retry_at")) or _retry_time(result.get("retry_after"), _now()), "rate_limited"
    check = normalize_checks({**(_object(result.get("check")) or result), "name": name}, include_missing=False)[0]
    if check["status"] in ("PASS", "WARNING", "FAIL"):
        return "SUCCEEDED", check, None
    return "FAILED", None, "invalid_or_incomplete_correlation_result"


def process_recheck_job(db, account_id, job_id, fetcher):
    """Claim a due job, revalidate saved gates, and append one correlation result."""
    _write_transaction(db)
    job = db.scalar(select(M.CorrelationRecheckJob).where(
        M.CorrelationRecheckJob.id == job_id, M.CorrelationRecheckJob.account_id == account_id,
    ).execution_options(populate_existing=True))
    if job is None:
        raise DossierNotFoundError(job_id)
    now = _now()
    if (
        job.status not in _OPEN_JOBS
        or (job.status == "RUNNING" and (job.lease_until is None or job.lease_until > now))
        or (job.status == "RETRY_WAIT" and job.retry_at is not None and job.retry_at > now)
    ):
        return _queue_item(job)
    from app.regular_campaigns.schema import schema_ready
    from app.regular_campaigns.correlation import legacy_can_dispatch, record_settlement

    shared = schema_ready(db.connection())
    if shared and not legacy_can_dispatch(db, account_id, job, now):
        return _queue_item(job)
    name = _CHECK_NAMES[job.check_type]
    try:
        subject = _resolve(db, account_id, job.dossier_key)
        if subject.alpha_id != job.alpha_id:
            raise DossierConflictError("NO_VERIFIED_ALPHA_ID", "The job's BRAIN Alpha ID is no longer verified.")
        view, _ = _view(db, account_id, subject)
        eligible = evaluate_recheck_eligibility(subject.alpha_id, view["checks"], kind=view["overview"]["kind"])
        if name not in eligible:
            raise DossierConflictError("NO_RECHECKABLE_CORRELATION", "This correlation check is already resolved.")
    except (DossierNotFoundError, _DossierRequestError) as error:
        job.status, job.last_error, job.updated_at = "FAILED", getattr(error, "code", "DOSSIER_NOT_FOUND"), now
        job.lease_until = job.retry_at = None
        db.flush()
        return _queue_item(job)

    claimed = db.execute(update(M.CorrelationRecheckJob).where(
        M.CorrelationRecheckJob.id == job_id, M.CorrelationRecheckJob.account_id == account_id,
        M.CorrelationRecheckJob.status == job.status, M.CorrelationRecheckJob.attempt_count == job.attempt_count,
    ).values(
        status="RUNNING", attempt_count=job.attempt_count + 1, updated_at=now,
        retry_at=None, lease_until=now + timedelta(minutes=5), dossier_key=subject.key,
    ), execution_options={"synchronize_session": False})
    db.refresh(job)
    if not claimed.rowcount:
        return _queue_item(job)

    state, result, error = _fetch_check(fetcher, job.alpha_id, job.check_type, name)
    job.status, job.last_error, job.updated_at = state, error, _now()
    job.retry_at, job.lease_until = result if state == "RETRY_WAIT" else None, None
    if state in ("SUCCEEDED", "FAILED"):
        check = result if state == "SUCCEEDED" else {"name": name, "status": "ERROR", "source": "brain"}
        _new_observation(
            db, account_id, subject.key, "CHECK_UPDATED", now=job.updated_at, source="brain",
            event_key=f"recheck:{job.id}:{job.attempt_count}", alpha_id=job.alpha_id,
            evidence={"checks": [{**check, "updated_at": _time(job.updated_at)}], "reason": error},
        )
        if state == "SUCCEEDED" and shared:
            profile = view["overview"].get("profile") or {}
            region = profile.get("region")
            kind = "SELF" if job.check_type == "SELF_CORR" else "PRODUCTION"
            if isinstance(region, str):
                record_settlement(db, account_id, region, job.alpha_id, kind,
                                  {"verified": True, "alpha_id": job.alpha_id, "check_kind": kind, "check": check},
                                  job.id, job.updated_at)
    db.flush()
    return _queue_item(job)


def upsert_watchlist(db, account_id, ref, note=None, *, library_rows=None):
    _write_transaction(db)
    subject = _resolve(db, account_id, ref, library_rows)
    key = _materialize_library(db, account_id, subject)
    row = db.get(M.AlphaWatchlist, (account_id, key))
    if row is None:
        row = M.AlphaWatchlist(account_id=account_id, dossier_key=key)
        db.add(row)
    if not row.is_watched:
        row.is_watched = True
        row.pinned_at = row.changed_at = _now()
    row.note = note
    db.flush()
    return _view(db, account_id, _resolve(db, account_id, key, include_library=False))[0]["watchlist"]


def delete_watchlist(db, account_id, ref, *, library_rows=None):
    _write_transaction(db)
    subject = _resolve(db, account_id, ref, library_rows)
    row = db.get(M.AlphaWatchlist, (account_id, subject.key))
    if row is not None and row.is_watched:
        row.is_watched = False
        row.changed_at = _now()
        db.flush()


def list_watchlist(db, account_id, *, status="all", kind=None, q=None, library_rows=None):
    """Filter watched dossiers using persisted observations as the evidence source."""
    if status not in ("all", "pending", "corr_only", "fail", "pass", "changed"):
        raise DossierValidationError("INVALID_WATCH_STATUS", "Unknown watchlist status.")
    if kind not in (None, "REGULAR", "SUPER"):
        raise DossierValidationError("INVALID_WATCH_KIND", "Unknown alpha kind.")
    query = (q or "").strip().casefold()
    with db.no_autoflush:
        rows = db.scalars(select(M.AlphaWatchlist).where(
            M.AlphaWatchlist.account_id == account_id, M.AlphaWatchlist.is_watched.is_(True),
        ).order_by(M.AlphaWatchlist.pinned_at.desc(), M.AlphaWatchlist.dossier_key))
        items, seen = [], set()
        for row in rows:
            try:
                subject = _resolve(db, account_id, row.dossier_key, include_library=False)
            except DossierNotFoundError:
                continue
            if subject.key in seen:
                continue
            seen.add(subject.key)
            view, _ = _view(db, account_id, subject)
            watch, overview = view["watchlist"], view["overview"]
            if not watch["watched"] or (kind is not None and kind != watch["kind"]):
                continue
            if status == "changed":
                pinned, changed = _instant(watch["pinned_at"]), _instant(watch["status_changed_at"])
                if pinned is None or changed is None or changed <= pinned:
                    continue
            elif status != "all" and watch["status"] != status:
                continue
            text = " ".join(str(overview.get(field) or "") for field in (
                "alpha_id", "candidate_id", "expression", "selection", "combo",
            ))
            aliases = " ".join(candidate.id for candidate in subject.candidates)
            note = watch["note"] or ""
            if query and query not in f"{subject.key} {aliases} {text} {note}".casefold():
                continue
            items.append(watch)
        return {"items": items}
