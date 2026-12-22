"""Account-scoped orchestration for heuristic research studies."""

from __future__ import annotations

import csv
import hashlib
import inspect
import io
import json
import math
from collections import Counter, defaultdict
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from uuid import uuid4

from sqlalchemy import select, update

from ..db.models import AlphaObservation, ResearchArm, ResearchCandidate, ResearchStudy
from ..ops_center.jobs import JobCenterError, resolve_dispatch
from ..quality_guards import integration as quality
from . import adaptive_allocator as allocator
from . import catalog_guard as guard
from . import dossier, is_protocol as protocol, path_relinking as paths, super_benchmark as super_search, vns


class ServiceError(Exception):
    def __init__(self, status_code, code, reason, details=None):
        super().__init__(reason)
        self.status_code = status_code
        self.code = code
        self.reason = reason
        self.details = details


class NotFoundError(ServiceError):
    def __init__(self, code, reason, details=None):
        super().__init__(404, code, reason, details)


class ConflictError(ServiceError):
    def __init__(self, code, reason, details=None):
        super().__init__(409, code, reason, details)


class ExpiredPreviewError(ServiceError):
    def __init__(self, code, reason, details=None):
        super().__init__(410, code, reason, details)


class ValidationError(ServiceError):
    def __init__(self, code, reason, details=None):
        super().__init__(422, code, reason, details)


class AuthRequiredError(ServiceError):
    def __init__(self, code, reason, details=None):
        super().__init__(401, code, reason, details)


METHODS = {
    "vns": "VNS", "path_relinking": "PATH_RELINKING", "adaptive_allocation": "VNS",
    "evolution": "EVOLUTION", "memetic_legacy": "MEMETIC", "memetic_neworder": "NEWORDER",
    "super_grid": "FINITE_GRID", "super_adaptive": "TPE_MAP_ELITES",
}
PROFILE_KEYS = ("instrument", "region", "universe", "delay", "neutralization")
ACTIVE = {"RESERVED", "SENDING", "RECONCILING", "ACCEPTED", "COMPLETE"}
RECEIVED = {"ACCEPTED", "COMPLETE"}
POLLABLE = {"SENDING", "RECONCILING", "ACCEPTED"}
METRICS = ("sharpe", "fitness", "turnover", "returns", "drawdown")


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _time(value):
    return value.replace(tzinfo=timezone.utc).isoformat()


def _instant(value):
    if not value:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _load(value, default=None):
    return json.loads(value) if isinstance(value, str) else value if value is not None else default


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _dict(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return {}


def _count(value, name, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValidationError("INVALID_INPUT", f"{name} must be an integer of at least {minimum}")
    return value


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _call(func, named, *positional):
    """Adapt injected readers and providers without retrying a call after invocation."""
    signature = inspect.signature(func)
    params = signature.parameters
    if any(p.kind == p.VAR_KEYWORD for p in params.values()):
        kwargs = named
    else:
        kwargs = {
            key: value for key, value in named.items()
            if key in params and params[key].kind in (params[key].POSITIONAL_OR_KEYWORD, params[key].KEYWORD_ONLY)
        }
    try:
        signature.bind(**kwargs)
    except TypeError:
        for count in range(len(positional), -1, -1):
            args = positional[:count]
            consumed = set(list(params)[:count])
            extras = {key: value for key, value in kwargs.items() if key not in consumed}
            try:
                signature.bind(*args, **extras)
            except TypeError:
                continue
            return func(*args, **extras)
        raise
    if not kwargs and positional and any(p.kind == p.VAR_POSITIONAL for p in params.values()):
        return func(*positional)
    return func(**kwargs)


def _method(obj, *names):
    for name in names:
        func = getattr(obj, name, None)
        if callable(func):
            return func
    return None


def _rows(db, model, account_id, **filters):
    return db.scalars(select(model).filter_by(account_id=account_id, **filters))


def _study(db, account_id, study_id, *, write=False):
    if write:
        # A write claim also serializes mutations on SQLite, where FOR UPDATE is ignored.
        db.execute(update(ResearchStudy).filter_by(account_id=account_id, id=study_id)
                   .values(updated_at=ResearchStudy.updated_at))
    row = db.scalar(select(ResearchStudy).filter_by(account_id=account_id, id=study_id)
                    .execution_options(populate_existing=True))
    if row is None:
        if write:
            db.rollback()
        raise NotFoundError("STUDY_NOT_FOUND", "Research study or preview was not found")
    return row


def _arms(db, study):
    order = {"SINGLE": 0, "CONTROL": 0, "TREATMENT": 1}
    return sorted(_rows(db, ResearchArm, study.account_id, study_id=study.id),
                  key=lambda arm: (order[arm.role], arm.id))


def _candidates(db, study):
    return list(db.scalars(select(ResearchCandidate)
                           .filter_by(account_id=study.account_id, study_id=study.id)
                           .order_by(ResearchCandidate.created_at, ResearchCandidate.id)))


def _profile(raw):
    if (not isinstance(raw, dict) or not isinstance(raw.get("settings"), dict)
            or any(not isinstance(raw.get(key), str) or not raw[key].strip()
                   for key in PROFILE_KEYS if key != "delay")):
        raise ValidationError("INVALID_PROFILE", "A complete instrument and simulation profile is required")
    _count(raw.get("delay"), "delay")
    normalized = guard.normalize_profile(raw)
    return {**raw, **normalized, "settings": raw["settings"]}


def _dates(window):
    if not isinstance(window, dict):
        raise ValidationError("INVALID_IS_SCHEDULE", "Each IS phase needs a date window")
    try:
        start = date.fromisoformat(window["start"])
        end = date.fromisoformat(window["end"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError("INVALID_IS_SCHEDULE", "IS windows require ISO start and end dates") from exc
    if not 0 <= (end - start).days <= 36600:
        raise ValidationError("INVALID_IS_SCHEDULE", "IS window is reversed or exceeds 100 years")
    return [(start + timedelta(days=offset)).isoformat() for offset in range((end - start).days + 1)]


def _schedule(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("send_batches"), list):
        raise ValidationError("INVALID_IS_SCHEDULE", "A schedule with send_batches is required")
    phases = ("train", "validation", "final_is")
    windows = [raw.get(phase) for phase in phases]
    explicit = ("train_dates", "validation_dates", "final_dates")
    dates = [raw[key] if key in raw else _dates(window) for key, window in zip(explicit, windows)]
    try:
        return protocol.validate_is_schedule(*dates, train_window=windows[0],
                                             validation_window=windows[1], final_window=windows[2])
    except (TypeError, ValueError) as exc:
        raise ValidationError("INVALID_IS_SCHEDULE", str(exc)) from exc


def _points(raw):
    for key in ("pnl_points", "pnl", "pnl_series", "daily_pnl"):
        value = raw.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            return [{"date": day, "pnl": pnl} for day, pnl in value.items()]
    return []


def _point_dates(points):
    days = set()
    for point in points:
        value = point.get("date", point.get("day")) if isinstance(point, dict) else (
            point[0] if isinstance(point, (list, tuple)) and point else None
        )
        try:
            days.add(date.fromisoformat(value).isoformat())
        except (ValueError, TypeError):
            continue
    return days


def _coverage(days, source, missing_reason=None):
    days = sorted(set(days))
    return {"days": len(days), "start": days[0] if days else None, "end": days[-1] if days else None,
            "source": source, "missing_reason": missing_reason or (None if days else "No dated PnL evidence")}


def _probe_rows(runtime, fixture_probes, account_id, query):
    if fixture_probes is not None:
        raw = fixture_probes
    else:
        reader = _method(runtime, "alpha_history")
        raw = _call(reader, {"account_id": account_id, "query": query}, query) if reader else []
    if isinstance(raw, dict):
        raw = raw.get("items", raw.get("alphas", raw.get("rows", [])))
    return raw or []


def _probe(raw, account_id, query, expected_profile, min_days):
    prov = _dict(raw.get("provenance"))
    source = str(prov.get("source") or raw.get("source") or raw.get("engine") or "").lower()
    generation = prov.get("generation", raw.get("generation"))
    if (raw.get("account_id", account_id) != account_id or source != "memetic"
            or str(generation) != "1"):
        return None
    profile = _dict(raw.get("profile")) or _dict(raw.get("settings"))
    profile = {**{key: raw[key] for key in PROFILE_KEYS if key in raw}, **profile}
    profile.setdefault("settings", _dict(raw.get("settings")))
    dataset = raw.get("dataset") or raw.get("dataset_id")
    field = raw.get("field") or raw.get("field_id")
    term_id = raw.get("term_id") or raw.get("probe_id") or raw.get("alpha_id") or raw.get("id")
    expression = raw.get("expression")
    if (not all(isinstance(value, str) and value for value in (term_id, expression, dataset, field))
            or any(profile.get(key) != query[key] for key in PROFILE_KEYS if key in query)
            or (query.get("dataset") and dataset != query["dataset"])):
        return None
    if expected_profile and guard.profile_fingerprint(profile) != guard.profile_fingerprint(expected_profile):
        return None
    evidence_window = prov.get("evidence_window", raw.get("evidence_window"))
    source_run = prov.get("source_run_id") or raw.get("source_run_id") or raw.get("run_id")
    source_ref = prov.get("source_ref") or raw.get("source_ref")
    label = str(prov.get("label") or prov.get("status") or raw.get("provenance_label") or "").upper()
    if label == "FINAL_EXPOSED" or prov.get("final_exposed") or raw.get("final_exposed"):
        label = "FINAL_EXPOSED"
    elif label == "UNVERIFIED" or not (source_run and source_ref and evidence_window):
        label = "UNVERIFIED"
    else:
        label = "CLEAN"
    provenance = {**prov, "source": "memetic", "generation": 1,
                  "source_run_id": str(source_run or "unknown"), "source_ref": str(source_ref or term_id),
                  "label": label}
    if evidence_window:
        provenance["evidence_window"] = evidence_window
    points = _points(raw) or _points(_dict(raw.get("train")))
    days = _point_dates(points) | _point_dates([[day] for day in raw.get("pnl_dates", []) or []])
    supplied = _dict(raw.get("coverage"))
    coverage_source = supplied.get("source") or raw.get("pnl_source") or ("saved_pnl" if days else "estimated")
    if coverage_source not in {"brain", "saved_pnl", "estimated"}:
        coverage_source = "estimated"
    coverage = _coverage(days, coverage_source, supplied.get("missing_reason"))
    if not days and supplied:
        coverage = {**coverage, **{key: supplied[key] for key in ("days", "start", "end") if key in supplied}}
    warnings = []
    if coverage["days"] < min_days:
        warnings.append(f"{term_id}: insufficient PnL coverage for {min_days} days of overlap")
    if label == "UNVERIFIED":
        warnings.append(f"{term_id}: missing verified provenance")
    elif label == "FINAL_EXPOSED":
        warnings.append(f"{term_id}: provenance was exposed to Final IS")
    return {
        "term_id": term_id, "expression": expression, "dataset": dataset, "field": field,
        "profile": profile, "provenance": provenance, "coverage": coverage, "warnings": warnings,
        "account_id": account_id, "source_probe_id": str(raw.get("source_probe_id") or term_id),
        "profile_key": guard.profile_fingerprint(profile), "dataset_id": dataset, "field_id": field,
        "field_type": raw.get("field_type"), "pnl_source_ref": raw.get("pnl_source_ref"),
        "pnl_dates": sorted(days), "pnl": points,
    }


def normalize_campaign_probe(raw, account, profile, points, minimum):
    """Strict projection of period-checked campaign terms into the 022 probe contract."""
    normalized = _probe({**raw, "pnl_points": points, "pnl_dates": [], "coverage": {}},
                        account, {key: profile[key] for key in PROFILE_KEYS}, profile, minimum)
    if (normalized is None or normalized["provenance"]["label"] != "CLEAN"
            or normalized["coverage"]["days"] < minimum):
        return None
    return normalized


def _public_probe(row):
    return {key: row[key] for key in ("term_id", "expression", "dataset", "field", "profile",
                                      "provenance", "coverage", "warnings")}


def _pool_warnings(rows, min_days, cross_dataset, train_dates=None):
    warnings = [warning for row in rows for warning in row["warnings"]]
    if rows and len({guard.structural_family(row["expression"]) for row in rows}) < 2:
        warnings.append("Single-family probe pool")
    if len(rows) > 1 and min_days:
        dates = [set(row["pnl_dates"]) for row in rows]
        if train_dates is not None:
            dates = [days & train_dates for days in dates]
        if not any(len(dates[i] & dates[j]) >= min_days
                   for i, left in enumerate(rows) if len(dates[i]) >= min_days
                   for j in range(i + 1, len(rows))
                   if cross_dataset or left["dataset"] == rows[j]["dataset"]):
            warnings.append(f"Insufficient PnL overlap for {min_days} common days")
    return list(dict.fromkeys(warnings))


def _native_term(raw, account_id):
    """Bind a verified RegularResults term receipt to exactly one saved field."""
    if (raw.get("phase") != "terms" or raw.get("origin") not in {"katyusha", "grand_order"}
            or raw.get("lineage") or raw.get("late") or raw.get("pending_reason")):
        return None, "not_gen1"
    if (raw.get("account_id") != account_id or not raw.get("run_id") or not raw.get("key")
            or not raw.get("alpha_id") or not raw.get("payload_key")):
        return None, "unverified_source"
    fields, terms = raw.get("fields") or [], raw.get("terms") or []
    if len(fields) != 1 or len(terms) != 1 or len(fields[0]) != 2:
        return None, "single_field_required"
    dataset, field = fields[0]
    term = _dict(terms[0])
    if (term.get("term") != raw.get("expression") or term.get("alpha_id") != raw["alpha_id"]
            or term.get("field") != field or term.get("dataset") != dataset
            or raw.get("dataset") != dataset):
        return None, "unverified_source"
    settings = _dict(raw.get("settings"))
    profile = {name: settings.get(name) for name in PROFILE_KEYS}
    profile.update(instrument=settings.get("instrumentType"), settings=settings)
    points = _points(raw)
    days = sorted(_point_dates(points))
    return {
        "account_id": account_id, "term_id": raw["key"], "source_run_id": raw["run_id"],
        "source_ref": raw["alpha_id"], "source": "memetic", "generation": 1,
        "profile": profile, "expression": raw["expression"], "dataset": dataset, "field": field,
        "field_type": term.get("field_type"), "pnl": points, "pnl_source_ref": raw["alpha_id"],
        "evidence_window": {"start": days[0], "end": days[-1]} if days else None,
    }, None


def _probe_snapshot(runtime, fixture_probes, account_id, query, catalog):
    """Seal the whole market before dataset selection or user coverage thresholds."""
    if any(not isinstance(query.get(key), str) or not query[key] for key in ("region", "universe", "neutralization")):
        raise ValidationError("INVALID_PROFILE", "region, universe, delay and neutralization are required")
    _count(query.get("delay"), "delay")
    scope = {key: query.get(key, "EQUITY") for key in PROFILE_KEYS}
    probes, excluded = {}, Counter()
    for source in _probe_rows(runtime, fixture_probes, account_id, scope):
        raw = _dict(source)
        if raw.get("account_id", account_id) != account_id:
            continue
        native = "fields" in raw or raw.get("phase") == "terms"
        if native:
            raw, reason = _native_term(raw, account_id)
            if reason:
                excluded[reason] += 1
                continue
        proof = _dict(raw.get("provenance"))
        if (str(proof.get("generation", raw.get("generation"))) != "1"
                or raw.get("phase") not in (None, "probe") or raw.get("parents") or raw.get("mutation")
                or raw.get("dropped_term") or raw.get("generation", 1) not in (1, "1")):
            excluded["not_gen1"] += 1
            continue
        row = _probe(raw, account_id, scope, None, 0)
        if not row:
            excluded["profile_mismatch" if any(_dict(raw.get("profile")).get(k) != v
                                               for k, v in scope.items()) else "unverified_source"] += 1
            continue
        points = protocol._daily(row["pnl"], set(row["pnl_dates"]))
        if len(points) < 2 or row["coverage"]["source"] == "estimated":
            excluded["missing_pnl"] += 1
            continue
        if len(set(points.values())) < 2:
            excluded["flat_pnl"] += 1
            continue
        if (row["provenance"]["source_run_id"] == "unknown" or not row["provenance"].get("evidence_window")
                or not (proof.get("source_ref") or raw.get("source_ref")) or proof.get("verified") is False):
            excluded["unverified_source"] += 1
            continue
        row["pnl"] = [[day, points[day]] for day in sorted(points)]
        row["pnl_dates"] = sorted(points)
        row["coverage"] = _coverage(points, row["coverage"]["source"])
        if native:
            row["native_term"] = True
        checked_catalog = _catalog(catalog, _catalog_version(catalog), row["profile"], [row])
        checked = guard.validate_regular_proposal(row["expression"], row["profile"], row["profile"],
                                                  checked_catalog, allowed_fields={row["field"]})
        if not checked.valid:
            excluded[checked.reject_reason or "invalid_expression"] += 1
            continue
        if row["term_id"] in probes:
            excluded["duplicate"] += 1
            continue
        probes[row["term_id"]] = row
    rows = [probes[key] for key in sorted(probes)]
    fields = sorted({(row["profile_key"], row["dataset"], row["field"], row["field_type"] or "MATRIX")
                     for row in rows})
    version = _catalog_version(catalog)
    signatures = _dict(catalog) if catalog is not None else guard.default_catalog_snapshot().operators
    catalog_id = "catalog-022-" + _hash([account_id, scope, version, signatures, fields])
    term_id = "terms-022-" + _hash([account_id, scope, catalog_id, rows])
    return rows, term_id, catalog_id, dict(excluded)


def _catalog_version(catalog):
    return _dict(catalog).get("version", "regular-v1")


def list_probes(db, account_id, query: dict, *, runtime=None, fixture_probes=None, catalog=None, brain_provider=None) -> dict:
    rows, term_id, catalog_id, excluded = _probe_snapshot(runtime, fixture_probes, account_id, query, catalog)
    if query.get("dataset"):
        rows = [row for row in rows if row["dataset"] == query["dataset"]]
    minimum = _count(query.get("min_pnl_days", 20), "min_pnl_days")
    for row in rows:
        if row["coverage"]["days"] < minimum:
            row["warnings"].append(f"{row['term_id']}: insufficient PnL coverage for {minimum} days")
    blockers = []
    try:
        _require_brain(runtime, account_id)
    except AuthRequiredError:
        blockers.append("BRAIN_SESSION_REQUIRED")
    if not _brain_sender(brain_provider):
        blockers.append("BRAIN_PROVIDER_REQUIRED")
    return {"items": [_public_probe(row) for row in rows],
            "term_snapshot_id": term_id, "catalog_snapshot_id": catalog_id,
            "excluded": excluded, "live_blockers": blockers,
            "warnings": _pool_warnings(rows, minimum, query.get("cross_dataset", False))}


def _catalog(raw, version, profile, rows=()):
    if isinstance(raw, guard.CatalogSnapshot):
        snapshot = raw
    elif isinstance(raw, dict):
        snapshot = guard.snapshot_from_dict({**raw, "version": raw.get("version", version)}, profile)
    elif raw is None:
        snapshot = guard.default_catalog_snapshot(
            profile, fields={row["field"]: {"field_type": row["field_type"] or "MATRIX",
                                           "dataset": row["dataset"]} for row in rows})
    else:
        raise ValidationError("INVALID_CATALOG_SNAPSHOT", "Catalog snapshot has an unsupported shape")
    if snapshot.version != version or snapshot.profile_key != guard.profile_fingerprint(profile):
        raise ValidationError("INVALID_CATALOG_SNAPSHOT", "Catalog version or profile does not match the request")
    return snapshot


def _design(study_type, arms, factor):
    if study_type == "single":
        return "SINGLE", []
    left, right = arms
    reasons = []
    if left["seed"] != right["seed"]:
        reasons.append("Arms use different seeds")
    for key in sorted((left.keys() | right.keys()) - {"arm_id", "mode", "seed", "allocation"}):
        if left.get(key) != right.get(key):
            reasons.append(f"Arms differ on {key}")
    if study_type == "ab":
        generator_changed = METHODS[left["mode"]] != METHODS[right["mode"]]
        allocation_changed = _allocation(left) != _allocation(right)
        if factor == "ALLOCATION_POLICY":
            if generator_changed or not allocation_changed:
                reasons.append("Allocation comparison requires different policies on the same generator")
        elif factor == "SEARCH_METHOD":
            if not generator_changed or allocation_changed:
                reasons.append("Search method comparison requires different generators and the same allocation")
        else:
            reasons.append("No supported Regular comparison factor was locked")
    return ("DESCRIPTIVE" if reasons else "CONTROLLED_AB"), reasons


def _allocation(arm):
    if arm["mode"].startswith("super_"):
        return None
    return arm.get("allocation", "adaptive" if arm["mode"] == "adaptive_allocation" else "fixed").upper()


def _budget(payload, arms, concurrency):
    concurrency = _count(concurrency, "account_concurrency_cap", 1)
    live = payload["execution"] == "live"
    cap = _count(payload.get("brain_sim_cap", 20), "brain_sim_cap") if live else 0
    shared = _count(payload.get("shared_probe_cap", 0), "shared_probe_cap") if live else 0
    support_multi = payload["profile"]["settings"].get("supports_multi_simulation", True)
    size = 10 if support_multi and not any(a["mode"].startswith("super_") for a in arms) else 1
    batch_count = min(2, concurrency) if size == 10 else concurrency
    cap_limit = batch_count * size
    if cap > cap_limit and "brain_sim_cap" in payload:
        raise ValidationError("INVALID_BUDGET", f"Profile and account allow at most {cap_limit} alpha slots per arm")
    cap = min(cap, cap_limit)
    requested = payload["schedule"]["send_batches"]
    arm_ids = {arm["arm_id"] for arm in arms}
    batches = []
    if live and requested:
        counts = defaultdict(int)
        seen = set()
        for item in requested:
            if not isinstance(item, dict) or item.get("arm_id") not in arm_ids:
                raise ValidationError("INVALID_BATCH_SCHEDULE", "Each send batch must reference a study arm")
            arm_id = item["arm_id"]
            batch = _count(item.get("batch"), "batch", 1)
            slots = _count(item.get("max_alphas"), "max_alphas", 1)
            counts[arm_id] += slots
            if (batch > batch_count or slots > size or counts[arm_id] > cap
                    or (arm_id, batch) in seen):
                raise ValidationError("INVALID_BATCH_SCHEDULE", "Send batches exceed the locked limits")
            seen.add((arm_id, batch))
            batches.append({"arm_id": arm_id, "batch": batch, "max_alphas": slots})
    elif live:
        batches = [{"arm_id": arm["arm_id"], "batch": index + 1, "max_alphas": min(size, cap - offset)}
                   for arm in arms for index, offset in enumerate(range(0, cap, size))]
    budget = {
        "local_eval_cap": _count(payload.get("local_eval_cap", 40), "local_eval_cap"),
        "brain_sim_cap": cap, "batch_count": batch_count if live and cap else 0,
        "shortlist_cap": _count(payload.get("shortlist_cap", 10), "shortlist_cap"),
        "shared_probe_cap": shared, "total_brain_sim_cap": len(arms) * cap + shared,
        "account_concurrency_cap": concurrency,
    }
    return budget, sorted(batches, key=lambda batch: (batch["arm_id"], batch["batch"]))


def _super_control(raw):
    fields = ("factor", "fixed_expression", "component_scope_id", "expected_component_count", "cohort_rule", "trial_cap")
    if not isinstance(raw, dict) or any(key not in raw for key in fields):
        raise ValidationError("INVALID_SUPER_CONTROL", "Super A/B requires a complete locked cohort rule")
    return super_search.SuperControlConfig(
        **{key: raw[key] for key in fields}, eligible_component_ids=raw.get("eligible_component_ids", []),
        expected_component_ids=raw.get("expected_component_ids"), candidate_values=raw.get("candidate_values", []),
    )


def _policies(arms, payload, budget):
    modes = {arm["mode"] for arm in arms}
    cap = budget["local_eval_cap"]
    overlap = payload.get("min_pnl_days", 20)
    cross = payload.get("cross_dataset", False)
    policies = {}
    if modes & {"vns", "adaptive_allocation"}:
        policies["vns"] = vns.build_vns_policy(vns.VnsConfig(local_eval_cap=cap, cross_dataset=cross,
                                                            min_overlap_days=overlap))
    if "path_relinking" in modes:
        policies["path_relinking"] = paths.build_path_relinking_policy(
            paths.PathRelinkingConfig(local_eval_cap=cap, cross_dataset=cross, min_overlap_days=overlap))
    if "adaptive_allocation" in modes or any(_allocation(arm) == "ADAPTIVE" for arm in arms):
        policies["adaptive_allocation"] = allocator.build_allocation_policy(
            allocator.AllocationConfig(total_budget=cap, direction_caps=dict.fromkeys(vns.DEFAULT_NEIGHBORHOOD_ORDER, cap)))
    if "super_grid" in modes:
        policies["super_control"] = asdict(_super_control(payload.get("super_control")))
    return policies


def create_preview(db, account_id, payload: dict, *, runtime=None, catalog=None, fixture_probes=None,
                   account_concurrency_cap: int = 4, ttl_minutes: int = 15) -> dict:
    study_type = payload.get("study_type")
    execution = payload.get("execution")
    arms = payload.get("arms")
    if study_type not in {"single", "ab", "super_ab"} or execution not in {"offline", "live"}:
        raise ValidationError("INVALID_STUDY", "Study type and execution mode are required")
    if not isinstance(arms, list) or len(arms) != (1 if study_type == "single" else 2):
        raise ValidationError("INVALID_ARMS", "The arm count does not match the study type")
    for arm in arms:
        if (not isinstance(arm, dict) or not isinstance(arm.get("arm_id"), str) or not arm["arm_id"]
                or arm.get("mode") not in METHODS or type(arm.get("seed")) is not int
                or not -(2**63) <= arm["seed"] < 2**63
                or arm.get("allocation", "fixed") not in {"fixed", "adaptive"}):
            raise ValidationError("INVALID_ARMS", "Each arm requires an ID, supported mode, and integer seed")
    baseline = payload.get("baseline_arm_id")
    modes = {arm["mode"] for arm in arms}
    super_modes = {"super_grid", "super_adaptive"}
    if (len({arm["arm_id"] for arm in arms}) != len(arms)
            or (study_type != "single" and baseline not in {arm["arm_id"] for arm in arms})
            or (study_type == "super_ab" and (modes != super_modes or
                next(arm["mode"] for arm in arms if arm["arm_id"] == baseline) != "super_grid"))
            or (study_type != "super_ab" and modes & super_modes)):
        raise ValidationError("INVALID_ARMS", "Arms and baseline must match the study design")
    selection = payload.get("selection_rule")
    version = payload.get("catalog_snapshot_id")
    if not isinstance(selection, str) or not selection.strip() or not isinstance(version, str) or not version:
        raise ValidationError("INVALID_STUDY", "A catalog snapshot and selection rule are required")
    tolerance = _number(payload.get("pilot_sharpe_tolerance", 0.05))
    if tolerance is None or tolerance < 0:
        raise ValidationError("INVALID_INPUT", "pilot_sharpe_tolerance must be finite and nonnegative")
    _count(ttl_minutes, "ttl_minutes", 1)
    for name in ("min_pnl_days", "brain_sim_cap", "shared_probe_cap"):
        if name in payload:
            _count(payload[name], name)
    if not isinstance(payload.get("cross_dataset", False), bool):
        raise ValidationError("INVALID_INPUT", "cross_dataset must be boolean")
    arms = sorted(arms, key=lambda arm: arm["arm_id"] != baseline)
    profile = _profile(payload.get("profile"))
    schedule = _schedule(payload.get("schedule"))
    inputs = {**payload, "profile": profile, "arms": arms}
    budget, batches = _budget(inputs, arms, account_concurrency_cap)
    inputs["schedule"] = {**payload["schedule"], "send_batches": batches}
    probes = []
    if study_type == "super_ab":
        control = _super_control(payload.get("super_control"))
        try:
            super_search.validate_super_control(control, guard.profile_fingerprint(profile))
        except ValueError as exc:
            raise ValidationError("INVALID_SUPER_CONTROL", str(exc)) from exc
        factor = str(control.factor).upper()
    else:
        factor = str(payload.get("comparison_factor", "")).upper() or None if study_type == "ab" else None
        ids = payload.get("term_ids")
        if (not isinstance(payload.get("term_snapshot_id"), str) or not payload["term_snapshot_id"]
                or not isinstance(ids, list) or not ids or any(not isinstance(i, str) or not i for i in ids)
                or len(set(ids)) != len(ids)):
            raise ValidationError("INVALID_PROBE_SNAPSHOT", "A snapshot and distinct term IDs are required")
        if "path_relinking" in modes and len(ids) < 2:
            raise ValidationError("PATH_ENDPOINTS_REQUIRED", "Path Relinking requires two distinct Gen1 endpoints.")
        query = {**{key: profile[key] for key in PROFILE_KEYS}, "min_pnl_days": payload.get("min_pnl_days", 20)}
        if payload.get("dataset") and not payload.get("cross_dataset"):
            query["dataset"] = payload["dataset"]
        draft_id = payload.get("campaign_probe_draft")
        if draft_id:
            from app.regular_campaigns.adapters.probes import load as campaign_draft
            from app.regular_campaigns.errors import CampaignError
            try:
                draft = campaign_draft(db, account_id, draft_id, "HEURISTICS", region=profile["region"])
            except CampaignError as exc:
                raise ValidationError("INVALID_PROBE_SNAPSHOT", "Campaign Gen1 draft unavailable.") from exc
            if (payload["term_snapshot_id"] != draft["id"] or version != draft["catalog_ref"]
                    or guard.profile_fingerprint(draft["profile"]) != guard.profile_fingerprint(profile)):
                raise ValidationError("INVALID_PROBE_SNAPSHOT", "Campaign draft, profile or catalog changed.")
            if draft["synthetic"] and payload.get("execution") != "offline":
                raise ValidationError("INVALID_PROBE_SNAPSHOT", "Synthetic campaign drafts support offline studies only.")
            if not set(schedule.train_dates) <= set(draft["schedule"]["train"]):
                raise ValidationError("INVALID_PROBE_SNAPSHOT", "Campaign Gen1 drafts must use their locked Train dates.")
            minimum = max(draft["minimum_train_days"], query["min_pnl_days"])
            eligible = [
                row for row in draft["terms"]
                if (not query.get("dataset") or row["dataset"] == query["dataset"])
                and len(set(row["pnl_dates"]) & set(schedule.train_dates)) >= minimum
            ]
            pool = {row["term_id"]: row for row in eligible}
            if all(term in pool for term in ids):
                common = set(schedule.train_dates)
                for term in ids:
                    common.intersection_update(pool[term]["pnl_dates"])
                if len(common) < minimum:
                    raise ValidationError("INVALID_PROBE_SNAPSHOT", "Selected probes have insufficient common Train PnL.")
            # The draft catalog was checked by the campaign adapter. Native studies
            # still use their normal runtime catalog when explicitly available.
            if draft["synthetic"] and catalog is None:
                catalog = guard.default_catalog_snapshot(profile, version=version,
                    fields={row["field"]: {"field_type": row["field_type"]} for row in eligible})
        else:
            rows, term_id, catalog_id, _ = _probe_snapshot(runtime, fixture_probes, account_id, query, catalog)
            if version != catalog_id:
                raise ValidationError("INVALID_CATALOG_SNAPSHOT", "Catalog changed. Reload the Gen1 probe list.")
            if payload["term_snapshot_id"] != term_id:
                raise ValidationError("INVALID_PROBE_SNAPSHOT", "Gen1 evidence changed. Reload the probe list.")
            version = _catalog_version(catalog)
            pool = {row["term_id"]: row for row in rows
                    if row["profile_key"] == guard.profile_fingerprint(profile)
                    and (not query.get("dataset") or row["dataset"] == query["dataset"])}
        if any(term not in pool for term in ids):
            raise ValidationError("INVALID_PROBE_SNAPSHOT", "Selected terms do not match the locked profile or dataset")
        probes = [pool[term] for term in ids]
        train_dates = set(schedule.train_dates)
        for row in probes:
            if not row.get("native_term"):
                continue
            # Raw history spans all IS periods. Only Train enters the Gen1 evidence.
            points = protocol.slice_pnl_series(row["pnl"], train_dates)
            days = sorted(_point_dates(points))
            if len(days) < max(2, query["min_pnl_days"]) or len({point["pnl"] for point in points}) < 2:
                raise ValidationError("INSUFFICIENT_TRAIN_PNL", "Insufficient dated Train PnL for this term.",
                                      {"term_id": row["term_id"]})
            row.update(pnl=points, pnl_dates=days, coverage=_coverage(days, "saved_pnl"))
            row["provenance"]["evidence_window"] = {"start": days[0], "end": days[-1]}
        if len({row["dataset"] for row in probes}) > 1 and not payload.get("cross_dataset"):
            raise ValidationError("CROSS_DATASET_DISABLED", "Cross-dataset terms require explicit opt-in")
        if "path_relinking" in modes and any(row.get("native_term") for row in probes):
            _check_path_pairs(probes, profile, schedule, payload)
    if catalog is None:
        reader = _method(runtime, "catalog_snapshot", "get_catalog_snapshot")
        if reader:
            catalog = _call(reader, {"snapshot_id": version, "profile": profile}, version, profile)
    snapshot = _catalog(catalog, version, profile, probes)
    for row in probes:
        field = _dict(snapshot.fields.get(row["field"]))
        row["field_type"] = row["field_type"] or field.get("type") or field.get("field_type") or "MATRIX"
        checked = guard.validate_regular_proposal(row["expression"], profile, profile, snapshot,
                                                  origin_terms=[row])
        if not checked.valid:
            raise ValidationError("INVALID_PROBE_SNAPSHOT", checked.detail or checked.reject_reason or "Invalid probe",
                                  {"term_id": row["term_id"]})
    design, reasons = _design(study_type, arms, factor)
    if study_type == "super_ab" and payload.get("comparison_factor") and payload["comparison_factor"].upper() != factor:
        design = "DESCRIPTIVE"
        reasons.append("The declared factor conflicts with the locked Super control")
    sources, warnings = [], _pool_warnings(probes, payload.get("min_pnl_days", 20),
                                           payload.get("cross_dataset", False), set(schedule.train_dates))
    final_start, final_end = schedule.final_dates[0], schedule.final_dates[-1]
    for row in probes:
        p = row["provenance"]
        bounds = _dict(p.get("evidence_window"))
        start, end = bounds.get("start"), bounds.get("end")
        if ((isinstance(start, str) and isinstance(end, str) and start <= final_end and end >= final_start)
                or p["label"] == "FINAL_EXPOSED"):
            p["label"] = "FINAL_EXPOSED"
        if p["label"] != "CLEAN":
            reasons.append(f"{row['term_id']}: {p['label']}")
        public = _public_probe(row)
        public["coverage"] = _coverage(set(row["pnl_dates"]) & set(schedule.train_dates + schedule.validation_dates),
                                       row["coverage"]["source"])
        if p["label"] == "FINAL_EXPOSED":
            public["provenance"] = {key: val for key, val in p.items() if key != "evidence_window"}
        sources.append(public)
    exploratory, reasons = protocol.detect_final_leakage(probes, schedule, extra_reasons=reasons)
    exploratory = bool(exploratory or reasons)
    policies = _policies(arms, payload, budget)
    now = _now()
    study_id = str(uuid4())
    preview = {
        "preview_id": study_id, "study_id": study_id, "expires_at": _time(now + timedelta(minutes=ttl_minutes)),
        "inputs": inputs, "budget": budget, "policies": policies, "source_terms": sources,
        "exploratory": exploratory, "warnings": list(dict.fromkeys(warnings + reasons)),
        "digest": _hash([account_id, inputs, budget, policies, probes, snapshot.catalog_hash]),
    }
    state = {"preview": preview, "catalog": asdict(snapshot), "paused": False}
    db.add(ResearchStudy(
        id=study_id, account_id=account_id, kind="SUPER" if study_type == "super_ab" else "REGULAR",
        design=design, execution_mode=execution.upper(), status="PREVIEWED", is_phase="DEVELOPMENT",
        profile=_json(profile), profile_key=guard.profile_fingerprint(profile), catalog_version=snapshot.version,
        catalog_hash=snapshot.catalog_hash, probe_terms=_json(probes), train_dates=_json(schedule.train_dates),
        validation_dates=_json(schedule.validation_dates), final_dates=_json(schedule.final_dates), seed=arms[0]["seed"],
        comparison_factor=factor, protocol=_json(state), budget=_json(budget), exploratory=exploratory,
        exploratory_reasons=_json(reasons), created_at=now, updated_at=now,
    ))
    db.flush()
    for index, arm in enumerate(arms):
        db.add(ResearchArm(id=str(uuid4()), account_id=account_id, study_id=study_id,
                           role="SINGLE" if len(arms) == 1 else ("CONTROL", "TREATMENT")[index],
                           method=METHODS[arm["mode"]], allocation_policy=_allocation(arm),
                           config=_json({"input": arm, "policies": policies}), checkpoint=_json({})))
    db.commit()
    return preview


def _settings(profile):
    return {**profile["settings"], **{key: profile[key] for key in PROFILE_KEYS}, "settings": profile["settings"]}


def _observe(db, candidate, event, evidence=None, *, key=None, source="LOCAL", phase="UNSCOPED",
             group=None, child=None, alpha=None, canonical=None):
    evidence = evidence or {}
    event_key = _hash([event, key if key is not None else [candidate.id, candidate.attempt_no, phase, evidence]])
    existing = _rows(db, AlphaObservation, candidate.account_id, event_key=event_key).first()
    if existing:
        return existing
    now = _now()
    row = AlphaObservation(
        id=str(uuid4()), account_id=candidate.account_id, event_key=event_key,
        dossier_key=candidate.dossier_key, canonical_dossier_key=canonical, alpha_id=alpha,
        study_id=candidate.study_id, arm_id=candidate.arm_id, candidate_id=candidate.id,
        event=event, source=source, is_slice=phase, provider_group_id=group, provider_child_id=child,
        attempt_no=candidate.attempt_no, evidence=_json(evidence), observed_at=now, recorded_at=now,
    )
    db.add(row)
    db.flush()
    return row


def _candidate_events(db, candidate):
    return list(db.scalars(select(AlphaObservation)
                          .filter_by(account_id=candidate.account_id, candidate_id=candidate.id)
                          .order_by(AlphaObservation.recorded_at, AlphaObservation.id)))


def _safe_value(value):
    """Remove Final-labelled aggregates and unbounded series from search records."""
    if isinstance(value, dict):
        for name in ("phase", "is_slice", "scope", "slice"):
            if str(value.get(name, "")).upper() in {"FINAL", "FINAL_IS", "FULL_IS"}:
                return {}
        return {key: _safe_value(item) for key, item in value.items()
                if key.lower() not in {"final", "final_is", "final_dates", "full_is", "full_is_metrics",
                                       "pnl", "pnl_points", "pnl_series", "daily_pnl", "pnl_dates"}}
    if isinstance(value, list):
        return [_safe_value(item) for item in value]
    return value


def _phase_raw(raw, phase):
    metrics = _dict(raw.get("metrics"))
    scoped = _dict(raw.get(phase)) or _dict(metrics.get(phase))
    scope = str(raw.get("is_slice") or raw.get("phase") or raw.get("scope") or "").lower()
    if scoped:
        return {} if not _safe_value(scoped) and any(
            str(scoped.get(key, "")).upper() in {"FINAL_IS", "FULL_IS", "FINAL"}
            for key in ("phase", "is_slice", "scope", "slice")) else scoped
    if scope and scope != phase:
        return {}
    if not scope and any(key in raw or key in metrics for key in ("full_is", "full_is_metrics")):
        return {}
    return raw


def _measurement(raw, phase, dates, *, explicit=False, source="saved_pnl"):
    scoped = _phase_raw(raw, phase)
    points = protocol.slice_pnl_series(_points(scoped) or _points(raw), set(dates))
    scoped_coverage = _dict(scoped.get("coverage"))
    has_phase = bool(raw.get(phase) or _dict(raw.get("metrics")).get(phase))
    scoped_ok = (explicit or has_phase) and bool(scoped)
    if scoped_ok and (scoped_coverage.get("start") or scoped_coverage.get("end")):
        scoped_ok = scoped_coverage.get("start") in dates and scoped_coverage.get("end") in dates
    if scoped_ok and any(str(scoped.get(k, "")).upper() in {"FINAL", "FINAL_IS", "FULL_IS"}
                         for k in ("phase", "is_slice", "scope", "slice")):
        scoped_ok = False
    metrics = protocol.compute_slice_metrics(
        points, dates, source=source, turnover=_number(scoped.get("turnover")) if scoped_ok else None,
        fitness=_number(scoped.get("fitness")) if scoped_ok else None)
    if scoped_ok:
        scoped_metrics = _dict(scoped.get("metrics"))
        for key in METRICS:
            measured = _number(scoped.get(key, scoped_metrics.get(key)))
            if measured is not None and (not points or metrics.get(key) is None):
                metrics[key] = measured
        if not points and scoped_coverage.get("days") and scoped_coverage.get("start") in dates:
            metrics["coverage"] = {**metrics["coverage"], **{
                key: scoped_coverage[key] for key in ("days", "start", "end", "missing_reason") if key in scoped_coverage
            }}
        score = _number(scoped.get("score"))
        if score is not None:
            metrics["score"] = score
    return {**metrics, "pnl": points, "pnl_points": points}


class _Evaluator:
    def __init__(self, study, evaluator, runtime):
        self.train_dates = _load(study.train_dates)
        self.validation_dates = _load(study.validation_dates)
        self.final_dates = _load(study.final_dates)
        self.phases = {"train": self.train_dates, "validation": self.validation_dates}
        self.account_id = study.account_id
        self.provider = (_method(evaluator, "evaluate") or (evaluator if callable(evaluator) else None)
                         or _method(runtime, "evaluate_offline", "evaluate_candidate"))
        self.fixtures = evaluator if isinstance(evaluator, dict) else {}
        self.cache = {}
        self.final_points = defaultdict(dict)
        self.checks = {}
        self.proposals = {}
        self.cap = _load(study.budget)["local_eval_cap"]
        self.term_points = {}
        for row in _load(study.probe_terms):
            if row["provenance"]["label"] == "CLEAN":
                self.term_points[row["expression"]] = row["pnl"]

    def __call__(self, expression, settings, phase):
        return self.evaluate({"expression": expression, "settings": settings}, phase)

    def evaluate(self, proposal, phase):
        dates = self.phases[phase]
        identity = {key: proposal.get(key) for key in ("expression", "selection", "combo", "settings")}
        settings = _dict(identity["settings"])
        key = _proposal_ref(proposal)
        cache_key = (key, phase)
        if cache_key in self.cache:
            return self.cache[cache_key]
        if key not in self.proposals and len(self.proposals) >= self.cap:
            return _measurement({}, phase, dates)
        self.proposals.setdefault(key, identity)
        formula = identity["expression"] or identity["selection"]
        request = {**identity, "phase": phase, "dates": dates,
                   "train_dates": self.train_dates, "validation_dates": self.validation_dates}
        raw = self.fixtures.get(formula, {})
        if self.provider:
            raw = _call(self.provider, {**request, "account_id": self.account_id,
                                       "candidate": request, "proposal": request},
                        formula, settings, phase, dates)
        if _number(raw) is not None:
            raw = {"score": raw}
        raw = _dict(raw) or {"pnl": self.term_points.get(formula, [])}
        # Keep returned daily evidence for post-lock reporting. Engines receive only the measurement below.
        final_raw = _dict(raw.get("final_is"))
        evidence = _points(raw) or _points(final_raw)
        if evidence:
            self.final_points[key][_hash(evidence)] = evidence
        checked = _phase_raw(raw, phase)
        if checked.get("checks") and phase == "validation":
            self.checks[key] = _dev_checks(checked["checks"], final_dates=self.final_dates)
        result = _measurement(raw, phase, dates, explicit=True)
        self.cache[cache_key] = result
        return result


def _proposal_ref(raw):
    # Engine settings may be represented as a nested profile or as flattened BRAIN settings.
    settings = _dict(raw.get("settings"))
    if isinstance(settings.get("settings"), dict):
        settings = {**settings["settings"], **{key: val for key, val in settings.items() if key != "settings"}}
    return _hash([raw.get("expression"), raw.get("selection"), raw.get("combo"), settings])


def _development_terms(study):
    train = _load(study.train_dates)
    validation = _load(study.validation_dates)
    terms = []
    for stored in _load(study.probe_terms):
        row = _safe_value(stored)
        raw = stored if stored["provenance"]["label"] == "CLEAN" else {}
        train_measure = _measurement(raw, "train", train)
        validation_measure = _measurement(raw, "validation", validation)
        row.update(settings=_settings(stored["profile"]), pnl=train_measure["pnl"],
                   pnl_dates=sorted(_point_dates(train_measure["pnl"])), train=train_measure,
                   validation=validation_measure, metrics={"train": train_measure, "validation": validation_measure},
                   coverage=train_measure["coverage"])
        if row["provenance"]["label"] != "CLEAN":
            row["provenance"].pop("evidence_window", None)
        terms.append(row)
    return terms


def _score(metrics):
    for key in ("score", "sharpe", "fitness"):
        value = _number(metrics.get(key))
        if value is not None:
            return value
    return None


def _decision(raw, stage="train"):
    reason = raw.get("reason") or raw.get("decision_reason") or raw.get("reject_reason") or "Candidate evaluated"
    return {
        "stage": stage, "direction": str(raw.get("direction") or raw.get("group") or raw.get("neighborhood") or "search"),
        "attempts": int(raw.get("attempts", 1)), "excluded": int(raw.get("excluded", 0)),
        "reason": str(reason),
        **{key: raw[key] for key in ("reward", "parent_refs", "origin_term_ids", "pair_overlap_days",
                                     "pnl_correlation", "structural_novelty") if raw.get(key) is not None},
    }


def _run_vns(terms, profile, catalog, evaluate, cfg):
    return vns.run_vns(terms, profile, catalog, evaluate, cfg, settings=_settings(profile),
                       train_dates=evaluate.train_dates)


def _run_allocated(terms, profile, catalog, evaluate, cfg, arm, policy):
    directions = vns.DEFAULT_NEIGHBORHOOD_ORDER
    cap = cfg.local_eval_cap
    direction_caps = _dict(policy.get("direction_caps"))
    config = allocator.AllocationConfig(
        policy=arm.allocation_policy, directions=directions, total_budget=cap, seed=cfg.seed,
        min_observations=policy.get("min_observations", 2),
        exploration_share=policy.get("exploration_share", 0.20),
        direction_caps={name: min(cap, direction_caps.get(name, cap)) for name in directions},
    )
    adaptive = allocator.AdaptiveAllocator(config)
    candidates, decisions = [], []
    used = 0
    engine_checkpoint = None
    while used < cap:
        allocation = adaptive.allocate_round(cap - used)
        quotas = allocation.get("allocations", allocation.get("allocation", allocation.get("quotas", allocation)))
        quotas = {name: quotas.get(name, 0) for name in directions}
        slots = sum(quotas.values())
        if not slots:
            break
        result = vns.run_vns(
            terms, profile, catalog, evaluate,
            vns.VnsConfig(**{**asdict(cfg), "group_caps": quotas}), settings=_settings(profile),
            train_dates=evaluate.train_dates, checkpoint=engine_checkpoint, max_steps=slots,
        )
        fresh = result.candidates
        if engine_checkpoint and fresh[:len(candidates)] == candidates:
            fresh = fresh[len(candidates):]
        engine_checkpoint = result.checkpoint
        candidates.extend(fresh)
        for raw in fresh:
            direction = raw.get("group") or raw.get("direction") or _dict(raw.get("lineage")).get("group")
            if direction in directions:
                train = _dict(raw.get("train")) or _dict(_dict(raw.get("metrics")).get("train"))
                excluded = _excluded(raw)
                adaptive.observe(direction, quality_delta=_score(train), excluded=excluded,
                                 missing_feedback=_score(train) is None and not excluded)
        decisions.append(_decision({"direction": "allocation", "attempts": slots,
                                    "reason": allocation.get("reason", "Allocated neighborhood quotas")}))
        used += slots
    return candidates, {"allocator": adaptive.to_checkpoint(), "generator": engine_checkpoint,
                        "decisions": decisions}


def _excluded(raw):
    status = str(raw.get("decision") or raw.get("status") or "").upper()
    return (status in {"REJECTED", "EXCLUDED", "INVALID", "FILTERED"}
            or bool(raw.get("reject_reason")) or raw.get("valid") is False)


def _generate(study, arm, state, catalog, evaluate, runtime):
    details = _load(arm.config)["input"]
    mode, seed = details["mode"], details["seed"]
    preview = state["preview"]
    profile, inputs, policies = _load(study.profile), preview["inputs"], preview["policies"]
    settings = _settings(profile)
    cap = preview["budget"]["local_eval_cap"]
    if not cap:
        return [], {}
    terms = _development_terms(study)
    overlap, cross = inputs.get("min_pnl_days", 20), inputs.get("cross_dataset", False)
    config = vns.VnsConfig(local_eval_cap=cap, seed=seed, min_overlap_days=overlap, cross_dataset=cross)
    if mode == "adaptive_allocation" or (mode == "vns" and "adaptive_allocation" in policies):
        return _run_allocated(terms, profile, catalog, evaluate, config, arm, policies["adaptive_allocation"])
    if mode == "vns":
        result = _run_vns(terms, profile, catalog, evaluate, config)
        return result.candidates, {"generator": result.checkpoint, "decisions": result.decisions}
    if mode == "path_relinking":
        result = paths.run_path_relinking(
            terms, profile=profile, catalog=catalog, train_dates=evaluate.train_dates,
            validation_dates=evaluate.validation_dates, evaluator=evaluate,
            config=paths.PathRelinkingConfig(local_eval_cap=cap, seed=seed, min_overlap_days=overlap, cross_dataset=cross),
        )
        return result.candidates, {"decisions": result.pair_decisions, "local_evals": result.local_evals}
    if study.kind == "SUPER":
        control = _super_control(policies["super_control"])
        if control.trial_cap > cap:
            control = _super_control({**asdict(control), "trial_cap": cap})
        args = {"profile": profile, "base_settings": settings}
        engine = _method(runtime, "run_super_grid" if mode == "super_grid" else "run_super_adaptive")
        if engine:
            result = _call(engine, {**args, "control": control, "seed": seed,
                                   "train_dates": evaluate.train_dates, "validation_dates": evaluate.validation_dates,
                                   "evaluator": lambda trial: evaluate.evaluate(trial, "train")}, control)
            return _result(result)
        if mode == "super_grid":
            return super_search.build_finite_grid_trials(control, **args), {}
        return super_search.build_tpe_map_elites_trials(
            control, **args, seed=seed, evaluator=lambda trial: evaluate.evaluate(trial, "train")), {}
    runner = _method(runtime, f"run_{mode}", "run_heuristic")
    if runner:
        return _result(_call(runner, {
            "mode": mode, "probe_terms": terms, "profile": profile, "catalog": catalog, "settings": settings,
            "train_dates": evaluate.train_dates, "validation_dates": evaluate.validation_dates,
            "evaluator": evaluate, "seed": seed, "local_eval_cap": cap, "allocation": arm.allocation_policy,
        }, terms, evaluate))
    return _local_population(mode, terms, profile, catalog, evaluate, config)


def _result(result):
    if isinstance(result, (list, tuple)):
        return list(result), {}
    data = _dict(result)
    return data.get("candidates", data.get("trials", [])), _dict(data.get("checkpoint"))


def _local_population(mode, terms, profile, catalog, evaluate, cfg):
    """Bounded offline population search when a native generator is unavailable."""
    settings = _settings(profile)
    ranked = sorted(terms, key=lambda row: (-(_score(row["train"]) or 0),
                                            _hash([cfg.seed, row["term_id"]])))
    pool = ranked[:cfg.local_eval_cap]
    if mode == "memetic_neworder":
        families = {}
        for row in pool:
            families.setdefault(guard.structural_family(row["expression"]), row)
        leaders = list(families.values())
        pool = leaders + [row for row in pool if row not in leaders]
    proposals = []
    if mode == "evolution":
        for left, right in zip(pool, pool[1:]):
            if not cfg.cross_dataset and left["dataset"] != right["dataset"]:
                continue
            if left["dataset"] != right["dataset"] and len(set(left["pnl_dates"]) & set(right["pnl_dates"])) < cfg.min_overlap_days:
                continue
            for step in paths.generate_path_steps(left["expression"], right["expression"], step_cap=2):
                expression = step.get("expression") or step.get("after_expression")
                if expression:
                    proposals.append({**step, "expression": expression, "settings": settings,
                                      "origin_term_ids": [left["term_id"], right["term_id"]],
                                      "parent_refs": [left["source_probe_id"], right["source_probe_id"]]})
                if len(proposals) >= cfg.local_eval_cap:
                    return proposals, {}
        return proposals + _seed_proposals(pool[:cfg.local_eval_cap - len(proposals)], settings), {}
    if not pool:
        return [], {}
    result = vns.run_vns(pool, profile, catalog, evaluate, cfg, settings=settings,
                         train_dates=evaluate.train_dates, initial_term_id=pool[0]["term_id"])
    return result.candidates or _seed_proposals(pool, settings), {"generator": result.checkpoint}


def _seed_proposals(terms, settings):
    return [{"expression": row["expression"], "settings": settings, "origin_term_ids": [row["term_id"]],
             "parent_refs": [row["source_probe_id"]], "direction": "probe_seed"} for row in terms]


def _settings_match(settings, profile):
    expected = _settings(profile)
    expected["instrumentType"] = expected["instrument"]
    values = {**_dict(settings.get("settings")), **{key: value for key, value in settings.items() if key != "settings"}}
    return all(key in expected and expected[key] == value for key, value in values.items())


def _record_proposal(db, study, arm, raw, catalog, evaluate, profile, terms):
    expression, selection, combo = (raw.get(key) for key in ("expression", "selection", "combo"))
    if not any(isinstance(value, str) and value for value in (expression, selection, combo)):
        return None
    settings = {**_settings(profile), **_dict(raw.get("settings"))}
    lineage = _safe_value({**_dict(raw.get("lineage")), **{
        key: raw[key] for key in ("parent_refs", "origin_term_ids", "direction", "group", "step", "before",
                                  "after", "trial_key", "neighborhood", "pair_overlap_days", "structural_novelty")
        if raw.get(key) is not None
    }})
    origins = lineage.get("origin_term_ids") or []
    origin_terms = [terms[term] for term in origins if term in terms]
    reason = raw.get("reject_reason") or raw.get("decision_reason") or raw.get("reason")
    if study.kind == "SUPER":
        checked = guard.validate_super_proposal(selection or "", combo or "", settings, profile)
    else:
        checked = guard.validate_regular_proposal(expression or "", settings, profile, catalog,
                                                  origin_terms=origin_terms)
    invalid_profile = not _settings_match(settings, profile)
    valid = checked.valid and not invalid_profile and not _excluded(raw)
    key = checked.candidate_key or guard.candidate_key(study.kind, expression, selection, combo, settings)
    eval_key = guard.evaluation_key(
        study.account_id, study.kind, key, study.profile_key, study.catalog_hash,
        _hash([evaluate.train_dates, evaluate.validation_dates]),
    ) if valid else None
    candidate = _rows(db, ResearchCandidate, study.account_id, arm_id=arm.id, candidate_key=key).first()
    if candidate is None:
        now = _now()
        candidate = ResearchCandidate(
            id=str(uuid4()), account_id=study.account_id, study_id=study.id, arm_id=arm.id,
            candidate_key=key, evaluation_key=eval_key, dossier_key="heuristic:" + _hash([study.account_id, key]),
            expression=expression, selection=selection, combo=combo, settings=_json(settings), lineage=_json(lineage),
            decision="PROPOSED", simulation_use="NONE", simulation_state="NONE", attempt_no=0,
            created_at=now, updated_at=now,
        )
        db.add(candidate)
        db.flush()
    proposal = {**lineage, "expression": expression, "selection": selection, "combo": combo,
                "settings": settings, "evaluation_key": eval_key}
    _observe(db, candidate, "DOSSIER_OPENED", proposal, key=candidate.dossier_key)
    _observe(db, candidate, "PROPOSED", proposal)
    if not valid:
        reason = "PROFILE_MISMATCH" if invalid_profile else (checked.reject_reason or reason or "REJECTED")
        if candidate.decision != "ELIGIBLE":
            candidate.decision, candidate.decision_reason = "REJECTED", reason
        _observe(db, candidate, "FILTERED", {**proposal, "reason": reason}, phase="TRAIN")
        return candidate
    candidate.evaluation_key = eval_key
    ref = _proposal_ref(proposal)
    for phase, dates in evaluate.phases.items():
        metrics = evaluate.evaluate(proposal, phase)
        engine_scope = _dict(raw.get(phase)) or _dict(_dict(raw.get("metrics")).get(phase))
        if not metrics["coverage"]["days"] and engine_scope:
            metrics = _measurement({phase: engine_scope}, phase, dates)
        _observe(db, candidate, "PNL_RECORDED", {"metrics": metrics, "pnl": metrics["pnl"],
                                               "start": dates[0], "end": dates[-1]},
                 source="STORED_PNL", phase=phase.upper())
    if evaluate.checks.get(ref):
        _observe(db, candidate, "CHECK_UPDATED", {"checks": evaluate.checks[ref]}, phase="VALIDATION")
    for points in evaluate.final_points.get(ref, {}).values():
        _observe(db, candidate, "PNL_RECORDED", {"pnl": points}, source="STORED_PNL", phase="FULL_IS")
    if study.kind == "SUPER":
        _record_super(db, study, candidate, raw)
    candidate.decision, candidate.decision_reason = "ELIGIBLE", None
    _observe(db, candidate, "FILTERED", {"decision": "ELIGIBLE", **lineage}, phase="VALIDATION")
    return candidate


def _materialize(db, study, state, catalog, evaluator, runtime):
    profile = _load(study.profile)
    terms = {row["term_id"]: row for row in _development_terms(study)}
    for arm in _arms(db, study):
        evaluate = _Evaluator(study, evaluator, runtime)
        raw, checkpoint = _generate(study, arm, state, catalog, evaluate, runtime)
        proposals = [_dict(item) for item in raw]
        known = {_proposal_ref(item) for item in proposals}
        proposals.extend(item for ref, item in evaluate.proposals.items() if ref not in known)
        decisions = [_decision(_dict(item)) for item in checkpoint.get("decisions", [])]
        for proposal in proposals:
            candidate = _record_proposal(db, study, arm, proposal, catalog, evaluate, profile, terms)
            if candidate is not None:
                decisions.append(_decision({**_dict(proposal.get("lineage")), **proposal,
                                            "reason": candidate.decision_reason,
                                            "excluded": int(candidate.decision == "REJECTED")}))
        arm.checkpoint = _json({
            **_safe_value(checkpoint), "decisions": decisions,
            "local_evals": min(evaluate.cap, max(len(evaluate.proposals), checkpoint.get("local_evals", 0))),
            "generation_done": True,
        })
        db.flush()


def _check_path_pairs(probes, profile, schedule, payload):
    from itertools import combinations
    config = paths.PathRelinkingConfig(cross_dataset=payload.get("cross_dataset", False),
                                       min_overlap_days=max(2, payload.get("min_pnl_days", 20)))
    terms = [dict(row, train=_measurement(row, "train", schedule.train_dates)) for row in probes]
    reasons = Counter()
    for left, right in combinations(terms, 2):
        result = paths.evaluate_pair_eligibility(left, right, profile=profile,
                                                 schedule_train_dates=schedule.train_dates, config=config)
        if result.eligible:
            if paths.generate_path_steps(left["expression"], right["expression"], step_cap=1):
                return
            reasons["incompatible_expression"] += 1
        else:
            reasons[result.reason] += 1
    raise ValidationError("NO_ELIGIBLE_PATH", "No compatible Gen1 pair for Path Relinking.", dict(reasons))


def _brain_sender(provider):
    return _method(provider, "submit_batch", "simulate_batch", "submit", "simulate", "submit_simulation") or (
        provider if callable(provider) else None)


def _require_brain(runtime, account_id):
    if (getattr(runtime, "account_id", account_id) != account_id
            or getattr(getattr(runtime, "scope", None), "account", account_id) != account_id):
        raise AuthRequiredError("BRAIN_SESSION_REQUIRED", "A verified BRAIN session for this account is required")
    for name in ("has_verified_brain_session", "verify_brain_session", "brain_session_verified",
                 "is_brain_authenticated", "brain_authenticated", "brain_session"):
        signal = getattr(runtime, name, None)
        try:
            value = _call(signal, {"account_id": account_id}, account_id) if callable(signal) else signal
        except PermissionError:
            break
        if value is None:
            continue
        details = _dict(value)
        if value is True or (details.get("verified") is True and details.get("account_id", account_id) == account_id
                             and (not details.get("expires_at") or _instant(details["expires_at"]) > _now())):
            return
        break
    raise AuthRequiredError("BRAIN_SESSION_REQUIRED", "A verified BRAIN session for this account is required")


def confirm_study(db, account_id, payload: dict, *, runtime=None, brain_provider=None,
                  offline_evaluator=None, catalog=None, dispatch_resolver=None) -> tuple[dict, int]:
    study = _study(db, account_id, payload.get("preview_id"), write=True)
    try:
        state = _load(study.protocol)
        preview = state["preview"]
        live = study.execution_mode == "LIVE"
        http_status = 202 if live else 201
        if payload.get("digest") != preview["digest"]:
            raise ConflictError("DIGEST_MISMATCH", "Digest does not match the locked preview")
        if study.config_locked_at is not None:
            db.commit()
            return get_study(db, account_id, study.id), http_status
        if study.status != "PREVIEWED":
            raise ConflictError("INVALID_STUDY_STATE", "Study is no longer a confirmable preview")
        if _instant(preview["expires_at"]) <= _now():
            raise ExpiredPreviewError("PREVIEW_EXPIRED", "Preview expired before confirmation")
        if live:
            if payload.get("confirmed_live") is not True:
                raise ValidationError("LIVE_CONFIRMATION_REQUIRED", "Live confirmation requires confirmed_live=true")
            _require_brain(runtime, account_id)
            if not _brain_sender(brain_provider):
                raise ConflictError("BRAIN_PROVIDER_REQUIRED", "A BRAIN dispatch provider is required for Live.")
        frozen_catalog = guard.CatalogSnapshot(**state["catalog"])
        if catalog is not None:
            supplied = _catalog(catalog, study.catalog_version, _load(study.profile))
            if supplied.catalog_hash != study.catalog_hash:
                raise ConflictError("CATALOG_MISMATCH", "Catalog differs from the locked preview")
        study.config_locked_at = study.updated_at = _now()
        if live:
            study.live_confirmed_at = study.config_locked_at
        study.status = "RUNNING"
        _materialize(db, study, state, frozen_catalog, offline_evaluator, runtime)
        _link_candidates(db, study, allow_share=live)
        study.status = "RUNNING" if live else "COMPLETED"
        db.commit()
    except Exception:
        db.rollback()
        raise
    if live:
        _dispatch(db, account_id, study.id, brain_provider, runtime=runtime, dispatch_resolver=dispatch_resolver)
    return get_study(db, account_id, study.id), http_status


def _dev_checks(checks, *, final_dates=()):
    clean = protocol.redact_final_payload(
        {"phase": "validation", "final_dates": list(final_dates), "checks": checks}, False
    ).get("checks")
    return [check for check in dossier.normalize_checks(clean, include_missing=False)
            if not any(label in f"_{check['name'].replace('-', '_').replace(' ', '_')}_"
                       for label in ("_FINAL_", "_FULL_IS_", "_WHOLE_IS_"))]


def _record_super(db, study, candidate, raw, *, phase="VALIDATION"):
    source = _dict(raw.get("super_trial")) or _dict(raw.get("component_evidence")) or raw
    control = _super_control(_load(study.protocol)["preview"]["policies"]["super_control"])
    trial = super_search.verify_super_trial_evidence(
        trial_key=str(source.get("trial_key") or candidate.id), account_id=study.account_id,
        candidate_id=candidate.id, control=control, locked_profile_key=study.profile_key,
        observed_profile_key=source.get("observed_profile_key") or source.get("profile_key") or study.profile_key,
        selection=candidate.selection or "", combo=candidate.combo or "",
        verified_component_ids=source.get("verified_component_ids"), verified_component_count=source.get("verified_component_count"),
        source_ref=source.get("source_ref"),
    )
    components = {
        "expected_count": control.expected_component_count,
        "verified_ids": trial["verified_component_ids"] if trial["evidence_status"] == "VERIFIED" else [],
    }
    _observe(db, candidate, "COMPONENT_VERIFIED", {"super_trial": trial, "super_components": components}, phase=phase)


def _reusable(db, study, candidate):
    if not candidate.evaluation_key:
        return None
    query = (select(AlphaObservation).join(
        ResearchCandidate, (AlphaObservation.account_id == ResearchCandidate.account_id)
        & (AlphaObservation.candidate_id == ResearchCandidate.id))
        .filter(AlphaObservation.account_id == study.account_id,
                AlphaObservation.study_id != study.id, ResearchCandidate.evaluation_key == candidate.evaluation_key,
                AlphaObservation.event.in_(("SIM_RESULT", "RECONCILED")),
                AlphaObservation.source == "BRAIN")
        .order_by(AlphaObservation.recorded_at.desc(), AlphaObservation.id))
    for observation in db.scalars(query):
        evidence = _load(observation.evidence)
        owner = _rows(db, ResearchCandidate, study.account_id, id=observation.candidate_id).first()
        if (owner and owner.simulation_state == "COMPLETE" and observation.alpha_id
                and evidence.get("verified") is not False and evidence.get("state", "COMPLETE") == "COMPLETE"):
            return observation
    # Standalone stored evidence has to carry its own exact evaluation identity and verification.
    for observation in db.scalars(select(AlphaObservation).filter_by(account_id=study.account_id)
                                  .filter(AlphaObservation.study_id != study.id,
                                          AlphaObservation.event.in_(("PNL_RECORDED", "SIM_RESULT", "RECONCILED")))
                                  .order_by(AlphaObservation.recorded_at.desc(), AlphaObservation.id)):
        evidence = _load(observation.evidence)
        if (evidence.get("evaluation_key") == candidate.evaluation_key and evidence.get("verified") is True
                and evidence.get("state", "COMPLETE") == "COMPLETE"):
            return observation
    return None


def _link_candidates(db, study, *, allow_share):
    candidates = _candidates(db, study)
    arms = _arms(db, study)
    ordered = {arm.id: index for index, arm in enumerate(arms)}
    schedule = _load(study.protocol)["preview"]["inputs"]["schedule"]["send_batches"]
    per_arm = defaultdict(int)
    for batch in schedule:
        per_arm[batch["arm_id"]] += batch["max_alphas"]
    quota = {arm.id: per_arm[_load(arm.config)["input"]["arm_id"]] for arm in arms}
    allocated = defaultdict(int)
    by_eval = {}
    for candidate in candidates:
        if candidate.simulation_use == "NEW" and candidate.simulation_state in ACTIVE:
            by_eval[candidate.evaluation_key] = candidate
            allocated[candidate.arm_id] += 1
        elif candidate.simulation_use == "SHARED":
            allocated[candidate.arm_id] += 1
    # Decide ownership in arm order, independent of the provider's response order.
    for candidate in sorted(candidates, key=lambda row: (ordered[row.arm_id], row.created_at, row.id)):
        if candidate.decision != "ELIGIBLE" or candidate.simulation_use not in {"NONE", "SHARED"}:
            continue
        if candidate.simulation_use == "SHARED":
            continue
        observation = _reusable(db, study, candidate)
        if observation:
            candidate.simulation_use, candidate.reused_observation_id = "REUSED", observation.id
            _observe(db, candidate, "REUSED", {"evaluation_key": candidate.evaluation_key,
                                              "observation_id": observation.id, "study_id": observation.study_id},
                     alpha=observation.alpha_id)
        elif allow_share and candidate.evaluation_key and allocated[candidate.arm_id] < quota[candidate.arm_id]:
            owner = by_eval.setdefault(candidate.evaluation_key, candidate)
            allocated[candidate.arm_id] += 1
            if owner.id != candidate.id:
                candidate.simulation_use, candidate.simulation_owner_id = "SHARED", owner.id
                _observe(db, candidate, "SHARED", {"evaluation_key": candidate.evaluation_key,
                                                   "simulation_owner_id": owner.id,
                                                   "owner_arm_id": owner.arm_id})
    db.flush()


def _status(study, status, reason=None):
    state = _load(study.protocol)
    state["status_reason"] = reason
    study.protocol = _json(state)
    study.status, study.updated_at = status, _now()


def _request(study, candidate):
    return {
        "account_id": study.account_id, "study_id": study.id, "candidate_id": candidate.id,
        "evaluation_key": candidate.evaluation_key, "group_key": candidate.group_key,
        "child_index": candidate.child_index, "attempt_no": candidate.attempt_no, "expression": candidate.expression,
        "selection": candidate.selection, "combo": candidate.combo, "settings": _load(candidate.settings),
        "train_dates": _load(study.train_dates), "validation_dates": _load(study.validation_dates),
    }


def _lock_account(db, account_id):
    # Account-wide claims serialize budget decisions across studies, including on PostgreSQL.
    first = db.scalar(select(ResearchStudy.id).filter_by(account_id=account_id)
                      .order_by(ResearchStudy.id).limit(1))
    if first is not None:
        db.execute(update(ResearchStudy).filter_by(account_id=account_id, id=first)
                   .values(updated_at=ResearchStudy.updated_at))


def _quality_guards(db, account_id, runtime):
    identity = None
    scope = getattr(runtime, "scope", None)
    if getattr(scope, "windows_user", None) and not getattr(runtime, "offline", False):
        def identity():
            if runtime.verify() is False:
                return None
            return runtime.scope.account, runtime.scope.windows_user
    return quality.BranchGuards("heuristics", account=account_id, db=db, identity_provider=identity)


def _refinement_baseline(db, study, candidate, lineage):
    parent = vns.refinement_parent(lineage)
    if parent is None:
        return None
    key, expression = parent
    row = _rows(db, ResearchCandidate, study.account_id, arm_id=candidate.arm_id,
                candidate_key=key, expression=expression).first()
    if row is None:
        return None
    if row.reused_observation_id:
        saved = _rows(db, AlphaObservation, study.account_id, id=row.reused_observation_id).first()
        return saved.id if saved and saved.event == "SIM_RESULT" else None
    if row.simulation_owner_id:
        row = _rows(db, ResearchCandidate, study.account_id, id=row.simulation_owner_id).first()
    if row is not None and row.simulation_state == "COMPLETE":
        saved = _rows(db, AlphaObservation, study.account_id, candidate_id=row.id,
                      event="SIM_RESULT", source="BRAIN", attempt_no=row.attempt_no).first()
        return saved.id if saved else None
    return None


def _claim_batch(db, account_id, study_id, *, multi, runtime=None):
    _lock_account(db, account_id)
    study = _study(db, account_id, study_id, write=True)
    state = _load(study.protocol)
    if (state.get("paused") or study.shortlist_locked_at is not None
            or study.status in {"CANCELLED", "COMPLETED", "FAILED", "WAITING_AUTH"}):
        db.commit()
        return []
    _link_candidates(db, study, allow_share=True)
    candidates = _candidates(db, study)
    arms = _arms(db, study)
    budget = _load(study.budget)
    schedule = state["preview"]["inputs"]["schedule"]["send_batches"]
    owners = [c for c in candidates if c.simulation_use == "NEW" and c.simulation_state in ACTIVE]
    all_active = list(db.scalars(select(ResearchCandidate).filter_by(account_id=account_id, simulation_use="NEW")
                                 .filter(ResearchCandidate.simulation_state.in_(POLLABLE | {"RESERVED"}))))
    occupied_groups = {row.group_key or row.id for row in all_active}
    guards = _quality_guards(db, account_id, runtime) if study.kind == "REGULAR" else None
    remaining = budget["total_brain_sim_cap"] - budget["shared_probe_cap"] - len(owners)
    due = []
    now = _now()
    cooling = {row.id for row in candidates if row.simulation_state == "RELEASED"
               and (retry_at := _instant(_load(row.lineage).get("retry_at"))) and retry_at > now}
    blocked = False
    for arm in arms:
        arm_id = _load(arm.config)["input"]["arm_id"]
        owned = [c for c in owners if c.arm_id == arm.id]
        shared = [c for c in candidates if c.arm_id == arm.id and c.simulation_use == "SHARED"]
        options = [c for c in candidates if c.arm_id == arm.id and c.evaluation_key and c.id not in cooling and
                   ((c.simulation_use == "NONE" and c.decision == "ELIGIBLE")
                    or (c.simulation_use == "NEW" and c.simulation_state == "RELEASED"))]
        groups = [batch for batch in schedule if batch["arm_id"] == arm_id]
        sent = defaultdict(int)
        for own in owned:
            sent[_load(own.lineage).get("batch")] += 1
        for batch in groups:
            slots = min(batch["max_alphas"] - sent[batch["batch"]],
                        sum(group["max_alphas"] for group in groups) - len(owned) - len(shared), remaining)
            if not multi:
                slots = min(slots, 1)
            if slots <= 0:
                continue
            available = []
            for candidate in options:
                if candidate.decision != "ELIGIBLE":
                    continue
                active = db.scalar(select(ResearchCandidate)
                                   .filter_by(account_id=account_id, evaluation_key=candidate.evaluation_key,
                                              simulation_use="NEW")
                                   .filter(ResearchCandidate.simulation_state.in_(ACTIVE)))
                if active:
                    blocked = True
                    continue
                available.append(candidate)
            if available and len(occupied_groups) >= budget["account_concurrency_cap"]:
                _status(study, "WAITING_BRAIN", "Account concurrency cap is occupied")
                db.commit()
                return []
            while available and len(due) < slots:
                count = slots - len(due)
                planned, available = available[:count], available[count:]
                verdicts = guards.preflight(_load(study.profile)["region"], [
                    quality.candidate(row.id, row.expression, _load(row.settings)) for row in planned
                ]) if guards and guards.identity else {}
                for row in planned:
                    verdict = verdicts.get(row.id)
                    if verdict:
                        row.lineage = _json({**_load(row.lineage), "preflight": verdict})
                    if verdict and verdict["status"] in quality.BLOCKED:
                        for member in [row, *(c for c in candidates if c.simulation_owner_id == row.id)]:
                            member.decision, member.decision_reason = "REJECTED", verdict["status"]
                            member.lineage = _json({**_load(member.lineage), "preflight": verdict})
                            _observe(db, member, "FILTERED", {"preflight": verdict}, phase="VALIDATION")
                    else:
                        due.append(row)
            if due:
                group_key = _hash([study.id, arm.id, batch["batch"], [c.id for c in due],
                                   [c.attempt_no + 1 for c in due]])
                for index, candidate in enumerate(due):
                    candidate.simulation_use, candidate.simulation_state = "NEW", "RESERVED"
                    candidate.attempt_no += 1
                    candidate.group_key, candidate.child_index = group_key, index
                    candidate.updated_at = _now()
                    lineage = _load(candidate.lineage)
                    baseline_id = _refinement_baseline(db, study, candidate, lineage) if guards and guards.identity else None
                    candidate.lineage = _json({**lineage, "batch": batch["batch"],
                                                "baseline_observation_id": baseline_id,
                                               "retry_at": None, "provider_group_id": None, "provider_child_id": None})
                requests = [_request(study, candidate) for candidate in due]
                _status(study, "RUNNING")
                db.commit()
                return requests
    if any(c.simulation_state in {"RECONCILING", "SENDING"} for c in owners):
        _status(study, "RECONCILING", "Simulation receipt requires reconciliation")
    elif cooling:
        _status(study, "WAITING_BRAIN", "Waiting for the provider retry window")
    elif blocked or any(c.simulation_state in {"ACCEPTED", "RESERVED"} for c in owners):
        _status(study, "WAITING_BRAIN", "Simulation evidence is pending")
    else:
        _status(study, "COMPLETED")
    db.commit()
    return []


def _start_send(db, account_id, study_id, requests):
    study = _study(db, account_id, study_id, write=True)
    selected = []
    candidates = {row.id: row for row in _candidates(db, study)}
    state = _load(study.protocol)
    for request in requests:
        row = candidates[request["candidate_id"]]
        if row.simulation_state != "RESERVED" or row.attempt_no != request["attempt_no"]:
            continue
        if (study.status in {"CANCELLED", "WAITING_AUTH"} or state.get("paused")
                or study.shortlist_locked_at is not None):
            row.simulation_state = "RELEASED"
            continue
        row.simulation_state = "SENDING"
        row.updated_at = _now()
        row.lineage = _json({**_load(row.lineage), "retry_at": _time(row.updated_at + timedelta(minutes=1))})
        _observe(db, row, "SIM_SENT", {"group_key": row.group_key, "child_index": row.child_index,
                                       "evaluation_key": row.evaluation_key}, source="BRAIN")
        selected.append(request)
    db.commit()
    return selected


def _receipt(raw):
    if not isinstance(raw, dict) and callable(getattr(raw, "json", None)):
        try:
            data = _dict(raw.json())
        except (TypeError, ValueError):
            data = {}
        return {**data, "headers": dict(getattr(raw, "headers", {}))}
    value = _dict(raw)
    receipt = _dict(value.get("receipt"))
    return {**receipt, **value}


def _receipt_parts(raw, requests):
    reply = _receipt(raw)
    children = raw if isinstance(raw, (list, tuple)) else reply.get("children", reply.get("results"))
    if not isinstance(children, (list, tuple)):
        return [reply] if len(requests) == 1 else [reply] * len(requests)
    result = []
    for request in requests:
        child = next((data for item in children if (data := _receipt(item)) and
                      (data.get("candidate_id") == request["candidate_id"]
                       or data.get("child_index", data.get("index")) == request["child_index"])), None)
        parent = {key: reply[key] for key in ("headers", "retry_after", "retry_at", "provider_group_id", "group_id")
                  if key in reply}
        if child is None and len(children) == len(requests) and len(requests) == 1:
            child = _receipt(children[0])
        result.append({**parent, **(child or {})})
    return result


def _retry_at(reply):
    headers = {str(key).lower(): value for key, value in _dict(reply.get("headers")).items()}
    value = reply.get("retry_after", headers.get("retry-after"))
    if value is None:
        try:
            return _time(retry_at) if (retry_at := _instant(reply.get("retry_at"))) else None
        except (TypeError, ValueError):
            return None
    try:
        seconds = float(value)
        if math.isfinite(seconds):
            return _time(_now() + timedelta(seconds=max(0, seconds)))
    except (TypeError, ValueError, OverflowError):
        try:
            return _time(_instant(parsedate_to_datetime(value)))
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def _native_id(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _bind_alpha(db, candidate, alpha_id, evidence):
    previous = _rows(db, AlphaObservation, candidate.account_id, event="ALPHA_BOUND", alpha_id=alpha_id).first()
    if previous is not None and previous.dossier_key != candidate.dossier_key:
        if not _rows(db, AlphaObservation, candidate.account_id, event="ALPHA_BOUND",
                     dossier_key=candidate.dossier_key).first():
            _observe(db, candidate, "DOSSIER_LINKED", evidence, key=candidate.dossier_key,
                     canonical=previous.dossier_key, source="BRAIN", alpha=alpha_id)
    elif previous is None and not _rows(db, AlphaObservation, candidate.account_id, event="ALPHA_BOUND",
                                        dossier_key=candidate.dossier_key).first():
        _observe(db, candidate, "ALPHA_BOUND", evidence, key=candidate.dossier_key, source="BRAIN", alpha=alpha_id)


def _store_result(db, study, candidate, reply, group, child, alpha, evidence, *, runtime=None):
    observed = {}
    if (candidate.expression and alpha and evidence["provider_status"] not in {"FAILED", "ERROR"}
            and reply.get("verified") is not False):
        # Train and validation are measured on their locked dates with one metric implementation.
        observed = {key: value for key, value in
                    _measurement(reply, "validation", _load(study.validation_dates), source="brain").items()
                    if key in ("sharpe", "fitness") and value is not None}
    receipt = _observe(db, candidate, "SIM_RESULT", {**evidence, "refinement_metrics": observed},
                       source="BRAIN", group=group, child=child, alpha=alpha)
    if observed and (baseline_id := _load(candidate.lineage).get("baseline_observation_id")):
        guards = _quality_guards(db, study.account_id, runtime)
        baseline = _rows(db, AlphaObservation, study.account_id, id=baseline_id, event="SIM_RESULT",
                         source="BRAIN").first()
        before = baseline and _rows(db, ResearchCandidate, study.account_id, id=baseline.candidate_id).first()
        before_study = before and _rows(db, ResearchStudy, study.account_id, id=before.study_id).first()
        if guards.identity and before_study and baseline.alpha_id != alpha:
            def local(row, observation, metrics, dates):
                return {**metrics, "account_id": study.account_id, "verified": True,
                        "reference": observation.id, "settings": quality.simulation_settings(_load(row.settings)),
                        "expression": row.expression, "context": dates}
            guards.complete(
                quality.attempt_id("heuristics", candidate.id, candidate.attempt_no),
                local(before, baseline, _load(baseline.evidence).get("refinement_metrics", {}),
                      _load(before_study.validation_dates)),
                local(candidate, receipt, observed, _load(study.validation_dates)),
                metric_version="heuristic-validation-v1",
            )
    scoped = _phase_raw(reply, "validation")
    dates_by_phase = {"train": _load(study.train_dates), "validation": _load(study.validation_dates)}
    for phase, dates in dates_by_phase.items():
        metrics = _measurement(reply, phase, dates, source="brain")
        if metrics["coverage"]["days"] or any(metrics[key] is not None for key in METRICS):
            _observe(db, candidate, "PNL_RECORDED", {"pnl": metrics["pnl"], "metrics": metrics,
                                                   "start": dates[0], "end": dates[-1]},
                     source="BRAIN", phase=phase.upper(), alpha=alpha)
    points = _points(reply) or _points(_dict(reply.get("final_is")))
    if points:
        _observe(db, candidate, "PNL_RECORDED", {"pnl": points}, source="BRAIN", phase="FULL_IS", alpha=alpha)
    scope = str(reply.get("is_slice") or reply.get("phase") or reply.get("scope") or "").upper()
    if scope in {"FINAL_IS", "FULL_IS", "FINAL"}:
        _observe(db, candidate, "CHECK_UPDATED", {"checks": dossier.normalize_checks(reply.get("checks"),
                 include_missing=False)}, source="BRAIN", phase="FULL_IS", alpha=alpha)
    else:
        _observe(db, candidate, "CHECK_UPDATED", {"checks": _dev_checks(scoped.get("checks"), final_dates=_load(study.final_dates))},
                 source="BRAIN", phase="VALIDATION", alpha=alpha)
    if alpha:
        _bind_alpha(db, candidate, alpha, evidence)
    if study.kind == "SUPER":
        _record_super(db, study, candidate, reply)


def _apply_receipt(db, study, candidate, reply, *, reconcile=False, runtime=None):
    state = str(reply.get("state") or reply.get("status") or "").upper()
    existing = _load(candidate.lineage)
    group = _native_id(reply.get("provider_group_id") or reply.get("group_id")) or existing.get("provider_group_id")
    child = _native_id(reply.get("provider_child_id") or reply.get("child_id") or reply.get("receipt_id"))
    child = child or existing.get("provider_child_id")
    alpha = _native_id(reply.get("alpha_id") or _dict(reply.get("alpha")).get("id"))
    confirmed = reply.get("verified") is not False
    exact_child = (reply.get("child_index", reply.get("index")) == candidate.child_index
                   or reply.get("candidate_id") == candidate.id)
    accepted = confirmed and (child or alpha or (group and exact_child)) and (
        state in {"ACCEPTED", "COMPLETE", "COMPLETED", "SUCCESS", "FAILED", "ERROR", "PENDING", "RUNNING"}
        or reply.get("accepted") is True
    )
    if accepted and candidate.simulation_state not in RECEIVED:
        duplicate = False
        receipts = _rows(db, AlphaObservation, study.account_id, event="SIM_ACCEPTED")
        for other in receipts:
            if other.candidate_id == candidate.id:
                continue
            prior = _load(other.evidence)
            if ((child and child == other.provider_child_id) or (group and group == other.provider_group_id
                    and candidate.child_index == prior.get("child_index"))):
                duplicate = True
                break
        accepted = not duplicate
    candidate.lineage = _json({**existing, "retry_at": _retry_at(reply), "provider_group_id": group,
                               "provider_child_id": child})
    candidate.updated_at = _now()
    if reconcile and state in {"UNRECEIVED", "NOT_RECEIVED", "RELEASED"} and confirmed:
        if candidate.simulation_state not in RECEIVED:
            candidate.simulation_state = "RELEASED"
            _observe(db, candidate, "RECONCILED", {"state": "RELEASED", "evaluation_key": candidate.evaluation_key},
                     source="BRAIN", group=group, child=child)
        return
    if not accepted:
        if candidate.simulation_state not in RECEIVED:
            candidate.simulation_state = "RECONCILING"
        return
    completed = state in {"COMPLETE", "COMPLETED", "SUCCESS", "FAILED", "ERROR"} or reply.get("completed") is True
    objective = {"evaluation_key": candidate.evaluation_key, "group_key": candidate.group_key,
                 "child_index": candidate.child_index, "verified": True}
    if candidate.simulation_state not in RECEIVED:
        _observe(db, candidate, "SIM_ACCEPTED", {**objective, "state": "ACCEPTED"},
                 key=candidate.id, source="BRAIN", group=group, child=child, alpha=alpha)
    candidate.simulation_state = "COMPLETE" if completed else "ACCEPTED"
    evidence = {**objective, "state": candidate.simulation_state, "provider_status": state}
    if completed:
        _store_result(db, study, candidate, reply, group, child, alpha, evidence, runtime=runtime)
    elif alpha:
        _bind_alpha(db, candidate, alpha, evidence)
    if reconcile:
        _observe(db, candidate, "RECONCILED", evidence, source="BRAIN", group=group, child=child, alpha=alpha)


def _apply_responses(db, account_id, study_id, requests, raw=None, *, reconcile=False, auth=False, runtime=None):
    study = _study(db, account_id, study_id, write=True)
    candidates = {row.id: row for row in _candidates(db, study)}
    for request, reply in zip(requests, _receipt_parts(raw, requests)):
        row = candidates[request["candidate_id"]]
        if row.attempt_no != request["attempt_no"] or row.simulation_state not in POLLABLE:
            continue
        if auth:
            if row.simulation_state == "SENDING":
                row.simulation_state = "RECONCILING"
            row.lineage = _json({**_load(row.lineage), "retry_at": None})
        else:
            _apply_receipt(db, study, row, reply, reconcile=reconcile, runtime=runtime)
    if study.status != "CANCELLED":
        pending = {row.simulation_state for row in candidates.values()}
        if auth:
            _status(study, "WAITING_AUTH", "BRAIN session expired while processing a simulation")
        elif not reconcile and "RECONCILING" in pending:
            _status(study, "RECONCILING", "Simulation receipt requires reconciliation")
        elif reconcile and study.status != "WAITING_AUTH":
            if pending & {"RECONCILING", "SENDING"}:
                _status(study, "RECONCILING", "Simulation receipt requires reconciliation")
            elif pending & {"ACCEPTED", "RESERVED"} or (
                study.shortlist_locked_at is None and any(
                    row.simulation_state == "RELEASED" or
                    (row.simulation_use == "NONE" and row.decision == "ELIGIBLE")
                    for row in candidates.values()
                )
            ):
                _status(study, "WAITING_BRAIN", "Simulation evidence or dispatch is pending")
            else:
                _status(study, "COMPLETED")
    db.commit()


def _dispatch(db, account_id, study_id, provider, *, runtime=None, dispatch_resolver=None):
    """An Ops Center provider must return its first response before polling."""
    from app.core.config import get_settings

    if provider is not None and get_settings().campaign_live_enabled:
        # This route cannot yet prove account-wide ownership and pending groups.
        # Leave proposals queued for coordinated dispatch.
        study = _study(db, account_id, study_id, write=True)
        if study.status == "RUNNING":
            _status(study, "WAITING_BRAIN", "Awaiting coordinated simulation ownership")
        db.commit()
        return
    bulk = _method(provider, "submit_batch", "simulate_batch")
    single = _method(provider, "submit", "simulate", "submit_simulation") or (provider if callable(provider) else None)
    if not bulk and not single:
        study = _study(db, account_id, study_id, write=True)
        if study.status == "RUNNING":
            _status(study, "WAITING_BRAIN", "Awaiting a BRAIN dispatch provider")
        db.commit()
        return
    while requests := _claim_batch(db, account_id, study_id, multi=bool(bulk), runtime=runtime):
        requests = _start_send(db, account_id, study_id, requests)
        if not requests:
            return
        first = requests[0]
        def post_once():
            if bulk:
                return _call(bulk, {"requests": requests, "candidates": requests, "batch": requests,
                                    "group_key": first["group_key"], "account_id": account_id}, requests)
            return _call(single, {**first, "candidate": first, "request": first, "payload": first},
                         first, first["settings"])

        try:
            if dispatch_resolver is None:
                response = post_once()
            else:
                payload = requests if bulk else first
                dispatch = resolve_dispatch(dispatch_resolver, payload)
                if dispatch.scope.account_id != account_id:
                    raise JobCenterError("AUTH_REQUIRED", "The Heuristics attempt belongs to another account.")
                response = dispatch.send("HEURISTICS", payload, post_once)
        except PermissionError:
            _apply_responses(db, account_id, study_id, requests, auth=True)
            return
        except Exception:
            # Once SENDING is durable the outcome is ambiguous, including on a transport timeout.
            _apply_responses(db, account_id, study_id, requests)
            if dispatch_resolver is not None:
                return
            continue
        _apply_responses(db, account_id, study_id, requests, response, runtime=runtime)



def _study_observations(db, study, candidates):
    events = defaultdict(list)
    query = select(AlphaObservation).filter_by(account_id=study.account_id)
    reused_ids = {row.reused_observation_id for row in candidates if row.reused_observation_id}
    reused = {row.id: row for row in db.scalars(query.filter(AlphaObservation.id.in_(reused_ids)))} if reused_ids else {}
    source_ids = {row.candidate_id for row in reused.values() if row.candidate_id}
    scope = AlphaObservation.study_id == study.id
    if source_ids:
        scope |= AlphaObservation.candidate_id.in_(source_ids)
    for event in db.scalars(query.filter(scope).order_by(AlphaObservation.recorded_at, AlphaObservation.id)):
        events[event.candidate_id].append(event)
    for candidate in candidates:
        if source := reused.get(candidate.reused_observation_id):
            events[candidate.id] = (events.get(source.candidate_id) or [source]) + events[candidate.id]
    return events


def _candidate_view(study, row, events, *, allow_final, dates):
    metrics, checks, native_checks, final_points = {}, [], [], []
    alpha_id = trial = None
    final_source = "saved_pnl"
    for event in events:
        phase = event.is_slice.lower()
        final = phase in {"final", "final_is", "full_is"}
        if final and not allow_final:
            continue
        if event.alpha_id and event.event in {"ALPHA_BOUND", "DOSSIER_LINKED", "SIM_ACCEPTED", "SIM_RESULT",
                                              "RECONCILED", "REUSED", "PNL_RECORDED"}:
            alpha_id = event.alpha_id
        evidence = _load(event.evidence, {})
        if not final:
            evidence = protocol.redact_final_payload(
                {"final_dates": dates["final_is"], "record": {**evidence, "phase": phase}}, False
            ).get("record", {})
        source = "brain" if event.source == "BRAIN" else "saved_pnl"
        if event.event == "PNL_RECORDED":
            if final:
                points = protocol.slice_pnl_series(_points(evidence), set(dates["final_is"]))
                if points:
                    final_points.extend(points)
                    if source == "brain":
                        final_source = source
            elif phase in {"train", "validation"} and evidence:
                record = _dict(evidence.get("metrics"))
                coverage = _dict(record.get("coverage"))
                if not coverage or any(coverage.get(bound) not in dates[phase] for bound in ("start", "end")
                                       if coverage.get(bound)):
                    record = protocol.compute_slice_metrics(_points(evidence), dates[phase], source=source)
                if phase not in metrics or record["coverage"]["days"] or any(record.get(key) is not None for key in METRICS):
                    metrics[phase] = {key: record.get(key) for key in ("coverage", *METRICS)}
        elif event.event == "CHECK_UPDATED" and (phase in {"train", "validation"} or final):
            recorded = evidence.get("checks")
            scoped = (dossier.normalize_checks(recorded, include_missing=False) if final
                      else _dev_checks(recorded, final_dates=dates["final_is"]))
            checks.extend(scoped)
            if event.source == "BRAIN":
                native_checks.extend(scoped)
        elif event.event == "COMPONENT_VERIFIED" and _dict(evidence.get("super_trial")):
            trial = evidence["super_trial"]
    if allow_final:
        # Keep the latest observation of each day, then measure only the sealed Final window.
        pnl = list({point["date"]: point for point in final_points}.values())
        final_metrics = protocol.compute_slice_metrics(pnl, dates["final_is"], source=final_source)
        metrics["final_is"] = {**final_metrics, "pnl": pnl} if pnl else {**final_metrics, "value": None}

    checks = dossier.normalize_checks(checks)
    native_checks = dossier.normalize_checks(native_checks)
    has_receipt = row.simulation_state in RECEIVED
    status = dossier.classify_alpha_status(alpha_id, native_checks if has_receipt else checks)
    if row.decision == "REJECTED":
        status = "excluded"
    elif row.simulation_state in {"RECONCILING", "SENDING"}:
        status = "reconciling"
    elif row.simulation_state == "ACCEPTED" or status == "corr_only":
        status = "pending"
    elif status == "pending" and not alpha_id and row.simulation_state not in ACTIVE and row.simulation_use != "REUSED":
        status = "proposed"
    return {
        "candidate_id": row.id, "kind": study.kind, "alpha_id": alpha_id, "status": status,
        "reason": row.decision_reason, "candidate_key": row.candidate_key,
        "settings": _load(row.settings), "checks": checks, "metrics": metrics,
        **({"preflight": verdict} if (verdict := _load(row.lineage).get("preflight")) else {}),
        **{key: value for key in ("expression", "selection", "combo") if (value := getattr(row, key)) is not None},
    }, native_checks, trial


def _study_dates(study):
    return {"train": _load(study.train_dates), "validation": _load(study.validation_dates),
            "final_is": _load(study.final_dates)}


def _arm_views(arms, groups, owner_by_id, *, locked):
    result = []
    for arm in arms:
        info = _load(arm.config)["input"]
        checkpoint = _load(arm.checkpoint, {})
        shortlist = [{**item, "candidate_id": owner_by_id.get(item["candidate_id"], item["candidate_id"])}
                     for item in _load(arm.shortlist, [])] if locked else []
        members = [(owner, rows) for owner, rows in groups.items() if any(row.arm_id == arm.id for row in rows)]
        result.append({
            "arm_id": info["arm_id"], "mode": info["mode"], "shortlist": shortlist,
            "candidate_ids": [owner for owner, _ in members],
            "local_evals": checkpoint.get("local_evals", 0), "local_eval_ms": checkpoint.get("local_eval_ms", 0),
            "brain_slots_allocated": sum(rows[0].simulation_state in ACTIVE for _, rows in members),
            "decisions": checkpoint.get("decisions", []), "shortlist_hash": arm.shortlist_hash,
        })
    return result


def _study_projection(db, study):
    state = _load(study.protocol)
    preview = state["preview"]
    arms = _arms(db, study)
    allow_final = bool(arms) and all(protocol.can_read_final(
        study.is_phase, study.shortlist_locked_at, arm_shortlist_hash=arm.shortlist_hash) for arm in arms)
    ids = {arm.id: _load(arm.config)["input"]["arm_id"] for arm in arms}
    order = {arm_id: index for index, arm_id in enumerate(ids.values())}
    candidates = _candidates(db, study)
    by_id = {row.id: row for row in candidates}
    owner_by_id = {row.id: row.simulation_owner_id if row.simulation_owner_id in by_id else row.id
                   for row in candidates}
    groups = defaultdict(list)
    for row in candidates:
        groups[owner_by_id[row.id]].append(row)
    for owner_id, members in groups.items():
        members.sort(key=lambda row: row.id != owner_id)
    events = _study_observations(db, study, candidates)
    dates = _study_dates(study)
    arm_views = _arm_views(arms, groups, owner_by_id, locked=allow_final)
    budget = _load(study.budget)
    ledger = {
        "caps": budget, "local_evals": sum(arm["local_evals"] for arm in arm_views),
        "alpha_slots_allocated": sum(row.simulation_state in ACTIVE for row in candidates),
        "batches_sent": 0, "fresh_received": 0, "shared": 0, "reused": 0, "pending": 0,
        "reconciling": 0, "entries": [],
    }
    sent_batches = set()
    views, comparison_candidates = [], []
    super_trials = defaultdict(list)
    pending_checks = defaultdict(int)
    control = preview["policies"].get("super_control") if study.kind == "SUPER" else None
    super_study = study.kind == "SUPER"
    for owner_id, members in groups.items():
        owner = members[0]
        observations = events[owner_id]
        view, native_checks, trial = _candidate_view(study, owner, observations, allow_final=allow_final, dates=dates)
        lineages = [_load(row.lineage, {}) for row in members]
        arm_ids = sorted({ids[row.arm_id] for row in members}, key=order.__getitem__)
        view["arm_ids"] = arm_ids
        view["origin_refs"] = list(dict.fromkeys(
            ref for lineage in lineages for key in ("origin_term_ids", "parent_refs")
            for ref in lineage.get(key, []) if isinstance(ref, str) and ref))
        views.append(view)
        comparison_view = {**view, **{key: lineages[0][key] for key in ("field_family", "template_family")
                                      if key in lineages[0]}}
        comparison_candidates.append(comparison_view)
        received = owner.simulation_state in RECEIVED
        matched = True
        if super_study:
            trial = trial or {"evidence_state": "missing_components", "evidence_status": "INCOMPLETE",
                              "evidence_reason": "missing_component_evidence"}
            matched = trial["evidence_state"] == "matched" and trial.get("evidence_status") == "VERIFIED"
            view["super_trial"] = {
                "selection": owner.selection or "", "combo": owner.combo or "",
                "expected_component_count": trial.get("expected_component_count", (control or {}).get("expected_component_count", 0)),
                "verified_component_count": trial.get("verified_component_count") or 0,
                "verified_component_ids": trial.get("verified_component_ids") or [],
                "evidence_state": trial["evidence_state"], "reason": trial.get("evidence_reason"),
            }
            for arm_id in arm_ids:
                super_trials[arm_id].append({**trial, "brain_accepted": received})
            if not matched:
                comparison_view.update(status="pending", checks=[], metrics={})

        for event in observations:
            if event.study_id == study.id and event.event == "SIM_SENT":
                sent_batches.add(_load(event.evidence, {}).get("group_key") or event.provider_group_id or event.id)
        reused = owner.simulation_use == "REUSED"
        if not reused and owner.simulation_use != "NEW":
            continue
        ledger_state = {
            "RESERVED": "reserved", "RECONCILING": "reconciling", "SENDING": "reconciling",
            "ACCEPTED": "received", "COMPLETE": "received", "RELEASED": "released",
        }.get(owner.simulation_state, "pending")
        if reused:
            ledger_state = "reused"
        credit = 1.0 / len(arm_ids) if received else 0
        pass_credit = credit if matched and view["status"] == "pass" else 0
        lineage = lineages[0]
        receipt = next((event for event in reversed(observations) if event.event == "SIM_ACCEPTED"
                        and event.study_id == study.id), None)
        group = (receipt.provider_group_id if receipt else None) or lineage.get("provider_group_id")
        child = (receipt.provider_child_id if receipt else None) or lineage.get("provider_child_id")
        if received and not child:
            child = f"{group}:{owner.child_index}" if group else view["alpha_id"]
        entry = {
            "candidate_id": owner_id, "arm_ids": arm_ids, "receipt_id": child,
            "batch_id": group or owner.group_key, "state": ledger_state,
            "fresh_credit_by_arm": dict.fromkeys(arm_ids, credit),
            "fresh_pass_credit_by_arm": dict.fromkeys(arm_ids, pass_credit),
        }
        if reused:
            prior = next((event for event in observations if event.id == owner.reused_observation_id), None)
            if prior is not None and prior.study_id:
                entry["reused_from_study_id"] = prior.study_id
        ledger["entries"].append(entry)
        ledger["fresh_received"] += received
        ledger["shared"] += received and len(arm_ids) > 1
        ledger["reused"] += reused
        ledger["reconciling"] += ledger_state == "reconciling"
        check_pending = received and (view["status"] == "pending" or any(
            check["status"] in {"PENDING", "ERROR", "UNMEASURED"} for check in native_checks))
        ledger["pending"] += ledger_state in {"pending", "reserved"} or check_pending
        if check_pending:
            for arm_id in arm_ids:
                pending_checks[arm_id] += 1

    ledger["batches_sent"] = len(sent_batches)
    exploratory = bool(study.exploratory)
    provisional = bool(ledger["pending"] or ledger["reconciling"])
    comparison = None
    if len(arms) > 1:
        comparison = protocol.compute_ab_comparison(
            arm_views, comparison_candidates, ledger["entries"], allow_final=allow_final, exploratory=exploratory,
            pilot_sharpe_tolerance=preview["inputs"].get("pilot_sharpe_tolerance", 0.05),
        )
        for row in comparison["rows"]:
            row["pending"] += pending_checks[row["arm_id"]]
        if super_study:
            grid, adaptive = (super_trials[next(arm["arm_id"] for arm in arm_views if arm["mode"] == mode)]
                              for mode in ("super_grid", "super_adaptive"))
            comparison["super_comparison"] = super_search.summarize_super_comparison(
                grid, adaptive, trial_cap=(control or {}).get("trial_cap", budget["brain_sim_cap"]))
        provisional |= comparison["provisional"]
        comparison["provisional"] = provisional
    else:
        selected = {item["candidate_id"] for arm in arm_views for item in arm["shortlist"]}
        provisional |= any(row["candidate_id"] in selected and row["status"] not in {"pass", "fail"} for row in views)

    for view in views:
        view.pop("candidate_key")
        if final_metrics := view["metrics"].get("final_is"):
            final_metrics.pop("pnl", None)
    for arm in arm_views:
        arm.pop("shortlist_hash")
        arm.pop("local_eval_ms")
        for item in arm["shortlist"]:
            for key in ("candidate_key", "expression", "selection", "combo"):
                if key == "candidate_key" or item.get(key) is None:
                    item.pop(key, None)
    payload = {
        "study_id": study.id, "status": {"DRAFT": "preview", "PREVIEWED": "preview"}.get(study.status, study.status.lower()),
        "status_reason": state.get("status_reason"), "paused": bool(state.get("paused")),
        "preview": preview, "shortlist_locked": allow_final, "arms": arm_views, "candidates": views,
        "ledger": ledger, "comparison": comparison, "provisional": provisional, "exploratory": exploratory,
    }
    if not allow_final:
        payload = protocol.redact_final_payload({**payload, "final_dates": dates["final_is"]}, False)
        payload.pop("final_dates", None)
        payload["preview"]["inputs"]["schedule"].pop("final_is", None)
    return payload


def _pilot_scope(study, payload):
    inputs = payload["preview"]["inputs"]
    super_control = payload["preview"]["policies"].get("super_control") or {}
    term_ids = sorted(term["term_id"] for term in payload["preview"]["source_terms"])
    caps = defaultdict(int)
    for batch in inputs["schedule"]["send_batches"]:
        caps[batch["arm_id"]] += batch["max_alphas"]
    return {
        "scope_id": study.id, "execution_mode": study.execution_mode, "live_confirmed_at": study.live_confirmed_at,
        "design": study.design, "exploratory": payload["exploratory"], "comparison": payload["comparison"],
        "baseline_arm_id": inputs.get("baseline_arm_id"), "brain_sim_cap_by_arm": dict(caps),
        "profile_key": study.profile_key,
        "pool_id": _hash(term_ids) if term_ids else super_control.get("component_scope_id"),
    }


def list_studies(db, account_id) -> dict:
    studies = list(db.scalars(select(ResearchStudy).filter_by(account_id=account_id)
                              .order_by(ResearchStudy.created_at.desc(), ResearchStudy.id.desc())))
    return {"items": [get_study(db, account_id, study.id) for study in studies]}


def get_study(db, account_id, study_id) -> dict:
    study = _study(db, account_id, study_id)
    payload = _study_projection(db, study)
    inputs = payload["preview"]["inputs"]
    scopes = []
    if study.live_confirmed_at is not None and payload["comparison"] is not None:
        scopes.append(_pilot_scope(study, payload))
        if payload["shortlist_locked"] and study.design == "CONTROLLED_AB" and not payload["exploratory"]:
            peers = select(ResearchStudy).filter_by(
                account_id=account_id, design=study.design, kind=study.kind, comparison_factor=study.comparison_factor,
                execution_mode="LIVE", exploratory=False,
            ).filter(ResearchStudy.id != study.id, ResearchStudy.live_confirmed_at.is_not(None),
                     ResearchStudy.shortlist_locked_at.is_not(None))
            modes = [(arm["mode"], arm.get("allocation")) for arm in inputs["arms"]]
            for peer in db.scalars(peers):
                other = _load(peer.protocol)["preview"]["inputs"]
                if ([(arm["mode"], arm.get("allocation")) for arm in other["arms"]] == modes
                        and other["selection_rule"] == inputs["selection_rule"]):
                    prior = _study_projection(db, peer)
                    if prior["shortlist_locked"]:
                        scopes.append(_pilot_scope(peer, prior))
    payload["pilot_gate"] = protocol.evaluate_pilot_gate(
        scopes, pilot_sharpe_tolerance=inputs.get("pilot_sharpe_tolerance", 0.05))
    return payload


def lock_shortlist(db, account_id, study_id) -> dict:
    study = _study(db, account_id, study_id, write=True)
    try:
        if study.shortlist_locked_at is None:
            if study.status in {"DRAFT", "PREVIEWED"}:
                raise ConflictError("STUDY_NOT_LOCKABLE", "Confirm the study before locking its shortlist")
            rows = _candidates(db, study)
            events = _study_observations(db, study, rows)
            dates = _study_dates(study)
            inputs = _load(study.protocol)["preview"]["inputs"]
            cap = _load(study.budget)["shortlist_cap"]
            now = _now()
            has_final = False
            for arm in _arms(db, study):
                pool = []
                by_key = {}
                for candidate in rows:
                    if candidate.arm_id == arm.id:
                        observations = events[candidate.id] + events.get(candidate.simulation_owner_id, [])
                        view, _, _ = _candidate_view(study, candidate, observations, allow_final=False, dates=dates)
                        by_key[candidate.candidate_key] = candidate
                        # Seal the ranking by candidate identity across independent runs.
                        pool.append({**view, "candidate_id": candidate.candidate_key})
                try:
                    shortlist, arm.shortlist_hash = protocol.build_shortlist(pool, cap, inputs["selection_rule"])
                except ValueError as exc:
                    raise ValidationError("INVALID_SELECTION_RULE", str(exc)) from exc
                for item in shortlist:
                    row = by_key[item["candidate_id"]]
                    item["candidate_id"] = row.id
                    row.decision, row.updated_at = "SHORTLISTED", now
                    _observe(db, row, "SHORTLISTED", {"rank": item["rank"], "shortlist_hash": arm.shortlist_hash},
                             key=row.id, phase="VALIDATION")
                arm.shortlist = _json(shortlist)
            # Check availability only after every arm's selection has been frozen.
            for observations in events.values():
                if any(event.is_slice in {"FULL_IS", "FINAL_IS", "FINAL"} and event.event == "PNL_RECORDED"
                       and protocol.slice_pnl_series(_points(_load(event.evidence, {})), set(dates["final_is"]))
                       for event in observations):
                    has_final = True
                    break
            study.shortlist_locked_at = study.updated_at = now
            study.is_phase = "FINAL_REPORTED" if has_final else "SHORTLIST_LOCKED"
        db.commit()
    except Exception:
        db.rollback()
        raise
    return get_study(db, account_id, study_id)


def pause_study(db, account_id, study_id) -> dict:
    study = _study(db, account_id, study_id, write=True)
    study.protocol = _json({**_load(study.protocol), "paused": True})
    study.updated_at = _now()
    db.commit()
    return get_study(db, account_id, study_id)


def cancel_study(db, account_id, study_id) -> dict:
    study = _study(db, account_id, study_id, write=True)
    study.protocol = _json({**_load(study.protocol), "paused": True})
    _status(study, "CANCELLED")
    db.commit()
    return get_study(db, account_id, study_id)


def resume_study(db, account_id, study_id, *, runtime=None, brain_provider=None, dispatch_resolver=None) -> dict:
    study = _study(db, account_id, study_id, write=True)
    try:
        if study.status == "CANCELLED":
            raise ConflictError("STUDY_CANCELLED", "A cancelled study cannot be resumed")
        if study.status in {"DRAFT", "PREVIEWED"}:
            raise ConflictError("STUDY_NOT_CONFIRMED", "Confirm the study before resuming it")
        live = study.execution_mode == "LIVE"
        if live:
            _require_brain(runtime, account_id)
        study.protocol = _json({**_load(study.protocol), "paused": False})
        study.updated_at = _now()
        dispatch = live and study.status not in {"COMPLETED", "FAILED"} and study.shortlist_locked_at is None
        if dispatch:
            _status(study, "RUNNING")
            # RESERVED is durable before a send starts. Reclaim it under the study write lock.
            for row in _candidates(db, study):
                if row.simulation_state == "RESERVED":
                    row.simulation_state, row.updated_at = "RELEASED", study.updated_at
        elif live and study.status == "WAITING_AUTH":
            _status(study, "WAITING_BRAIN", "Simulation evidence is pending")
        db.commit()
    except Exception:
        db.rollback()
        raise
    if dispatch:
        _dispatch(db, account_id, study_id, brain_provider, runtime=runtime, dispatch_resolver=dispatch_resolver)
    return get_study(db, account_id, study_id)


def reconcile_study(db, account_id, study_id, *, brain_provider=None, runtime=None) -> dict:
    study = _study(db, account_id, study_id)
    poll = _method(brain_provider, "reconcile", "poll", "check_receipt")
    if poll is None:
        return get_study(db, account_id, study_id)

    due = []
    now = _now()
    for row in _candidates(db, study):
        lineage = _load(row.lineage, {})
        retry_at = _instant(lineage.get("retry_at"))
        if row.simulation_state in POLLABLE and (retry_at is None or retry_at <= now):
            child_id = lineage.get("provider_child_id")
            group_id = lineage.get("provider_group_id")
            due.append({**_request(study, row), "provider_group_id": group_id, "group_id": group_id,
                        "provider_child_id": child_id, "child_id": child_id, "receipt_id": child_id})
    for request in due:
        try:
            response = _call(poll, {**request, "request": request, "candidate": request, "payload": request,
                                    "requests": [request]}, request)
        except PermissionError:
            _apply_responses(db, account_id, study_id, [request], reconcile=True, auth=True)
            break
        except Exception:
            response = {"retry_after": 60}
        if getattr(response, "status_code", None) in {401, 403}:
            _apply_responses(db, account_id, study_id, [request], reconcile=True, auth=True)
            break
        reply = _receipt_parts(response, [request])[0]
        candidate_id = reply.get("candidate_id")
        child_index = reply.get("child_index", reply.get("index"))
        child_id = _native_id(reply.get("provider_child_id") or reply.get("child_id") or reply.get("receipt_id"))
        if ((candidate_id is not None and candidate_id != request["candidate_id"])
                or (child_index is not None and child_index != request["child_index"])
                or (child_id and request["provider_child_id"] and child_id != request["provider_child_id"])):
            reply = {key: reply[key] for key in ("headers", "retry_after", "retry_at") if key in reply}
        _apply_responses(db, account_id, study_id, [request], reply, reconcile=True, runtime=runtime)
    return get_study(db, account_id, study_id)


def export_study(db, account_id, study_id, *, fmt="json", arm_id=None, status=None, kind=None, q=None) -> tuple[dict | str, str]:
    study = get_study(db, account_id, study_id)
    if fmt not in {"json", "csv"}:
        raise ValidationError("INVALID_EXPORT_FORMAT", "Export format must be csv or json")
    entries = defaultdict(list)
    for entry in study["ledger"]["entries"]:
        entries[entry["candidate_id"]].append(entry)
    query = q.strip().casefold() if q else ""
    rows = []
    for candidate in study["candidates"]:
        if status is not None and candidate["status"] != status.lower():
            continue
        if kind is not None and candidate["kind"] != kind.upper():
            continue
        if query and query not in " ".join(str(candidate.get(key) or "") for key in (
            "candidate_id", "alpha_id", "expression", "selection", "combo", "reason"
        )).casefold() and not any(query in ref.casefold() for ref in candidate["origin_refs"]):
            continue
        for member in candidate["arm_ids"]:
            if arm_id is None or arm_id == member:
                accounting = [entry for entry in entries[candidate["candidate_id"]] if member in entry["arm_ids"]]
                rows.append({"arm_id": member, "candidate": candidate, "accounting": accounting})
    if fmt == "json":
        return {"study_id": study_id, "rows": rows}, "application/json"

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    columns = ("candidate_id", "kind", "alpha_id", "status", "expression", "selection", "combo", "reason",
               "arm_ids", "origin_refs", "settings", "checks", "metrics", "super_trial")
    writer.writerow(("arm_id", *columns, "fresh_credit", "fresh_pass_credit", "accounting"))
    for row in rows:
        member, candidate, accounting = row["arm_id"], row["candidate"], row["accounting"]
        cells = [member, *(candidate.get(key) for key in columns),
                 sum(entry["fresh_credit_by_arm"].get(member, 0) for entry in accounting),
                 sum(entry["fresh_pass_credit_by_arm"].get(member, 0) for entry in accounting), accounting]
        writer.writerow(_export_cell(cell) for cell in cells)
    return "\ufeff" + buffer.getvalue(), "text/csv; charset=utf-8"


def _export_cell(value):
    if isinstance(value, (dict, list)):
        value = _json(value)
    if isinstance(value, str):
        stripped = value.lstrip()
        whitespace = value[:len(value) - len(stripped)]
        if stripped.startswith(("=", "+", "-", "@")) or any(char in whitespace for char in "\t\r\n"):
            return "'" + value
    return value


def save_candidate_to_library(db, account_id, study_id, candidate_id) -> dict:
    study = _study(db, account_id, study_id, write=True)
    try:
        candidate = _rows(db, ResearchCandidate, account_id, study_id=study.id, id=candidate_id).first()
        if candidate is None:
            raise NotFoundError("CANDIDATE_NOT_FOUND", "The candidate was not found in this study")
        if candidate.decision not in {"ELIGIBLE", "SHORTLISTED"}:
            raise ConflictError("CANDIDATE_NOT_ELIGIBLE", "Only eligible candidates can be saved to the library")
        evidence = {
            "expression": candidate.expression, "selection": candidate.selection, "combo": candidate.combo,
            "settings": _load(candidate.settings), "evaluation_key": candidate.evaluation_key, "saved_to_library": True,
        }
        _observe(db, candidate, "DOSSIER_OPENED", evidence, key=candidate.dossier_key)
        _observe(db, candidate, "PROPOSED", evidence, key=["saved_to_library", candidate.id])
        result = {"dossier_key": candidate.dossier_key, "candidate_id": candidate.id, "saved": True}
        db.commit()
    except Exception:
        db.rollback()
        raise
    return result
