"""Transactional staging, sealed review, and single-attempt BRAIN dispatch."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from datetime import date
from threading import Lock
from uuid import uuid4

import requests
from sqlalchemy import func, select, update

from app.db.models import (
    SubmissionClassification as Classification,
    SubmissionOsPoolSnapshot as Snapshot,
    SubmissionReceipt as Receipt,
    SubmissionReviewBatch as Batch,
    SubmissionStagingItem as Item,
)

from app.ops_center.jobs import DispatchContext, JobCenterError, acknowledged_receipt

from . import os_pool, staging
from .history import _STAGING_NAMES, pyramid_matrix
from .service import (
    SubmissionHubError,
    _TRACKS,
    _alpha_scope,
    _dump,
    _enum_filter,
    _identifier,
    _invalid,
    _page_rows,
    _project,
    _region,
    _scoped_row,
    _set_order,
    _timestamp,
    begin_immediate,
    canonical_sha256,
    parse_strict_json,
    sanitize_evidence,
)

_ACTIVE = ("QUEUED", "RUNNING", "VERIFYING", "NEEDS_RECONCILE")
_DISPATCH = _ACTIVE[:-1]
_BATCH_STATES = ("SEALED", "BLOCKED", *_ACTIVE, "SUBMITTED", "PARTIAL_SUBMITTED", "ABORTED")
_UNRESOLVED = ("SENT", "AMBIGUOUS")
_RULES = {"version": 1, "safety": staging.SAFETY_MAX_CORR,
          "diversity": staging.DIVERSITY_SOFT_CORR, "pp": staging.PP_MAX_CORR}
_RUNNING = set()
_RUNNING_LOCK = Lock()
_BATCH_NAMES = {f"{key}_json": key for key in (
    "selected_alpha_ids", "selection", "quota", "blockers",
)}


def _conflict(code, message, **details):
    return SubmissionHubError(code, message, details, status_code=409)


@contextmanager
def _write(service, account_id, actor_id):
    _identifier(account_id, "account_id")
    _identifier(actor_id, "actor_id")
    with service._session_factory() as db, begin_immediate(db):
        yield db


def _staging_view(row):
    return sanitize_evidence(_project(row, rename=_STAGING_NAMES))


def _items(db, account_id):
    return [_project(row) for row in db.scalars(select(Item).where(
        Item.account_id == account_id, Item.status == "STAGED",
    ).order_by(Item.id))]


def _nonnegative_int(value, field):
    if type(value) is not int or not 0 <= value < 2**63:
        raise _invalid(f"{field} must be a nonnegative integer.")
    return value


def _pyramid_values(pyramid, multiplier):
    if pyramid is not None and pyramid not in staging.PYRAMID_CATEGORIES:
        raise _invalid("Invalid pyramid.")
    if multiplier is not None and (type(multiplier) not in (int, float)
                                  or not 0 <= multiplier <= 1.7976931348623157e308):
        raise _invalid("pyramid_multiplier must be finite and nonnegative.")
    return {"pyramid": pyramid, "pyramid_multiplier": multiplier}


def _validate_override(allow, reason):
    if type(allow) is not bool or reason is not None and not isinstance(reason, str):
        raise _invalid("Invalid diversity override or reason.")


def _item_lock(db, row):
    owner = db.scalar(select(Batch.id).join(Receipt, (
        (Receipt.account_id == Batch.account_id) & (Receipt.batch_id == Batch.id)
    )).where(Receipt.account_id == row.account_id, Receipt.staging_item_id == row.id,
             Batch.status.in_(_ACTIVE)).limit(1))
    if owner is not None:
        raise _conflict("BATCH_SCOPE_LOCKED", "An active review owns this staging item.", batch_id=owner)


def _revision(row, expected):
    if type(expected) is not int or row.revision != expected:
        raise _conflict("REVISION_CONFLICT", "The staging revision changed.", current_revision=row.revision)


def _editable(db, row, expected, status="STAGED"):
    _revision(row, expected)
    _item_lock(db, row)
    if row.status != status:
        raise _conflict("BATCH_BLOCKED", "The staging lifecycle does not permit this operation.")


def _cas_item(db, row, revision, **values):
    changed = db.execute(update(Item).where(
        Item.account_id == row.account_id, Item.id == row.id, Item.revision == revision,
    ).values(**values, revision=revision + 1))
    if changed.rowcount != 1:
        raise _conflict("REVISION_CONFLICT", "The staging revision changed.", current_revision=row.revision)


def _saved_pairs(items, supplied, pnl):
    """Use the latest recorded pair unless fresh pair or PnL evidence is provided."""
    pairs = {}
    for item in sorted(items, key=lambda entry: (entry["updated_at"], entry["id"])):
        for peer, evidence in item["mutual_corr_json"].items():
            key = tuple(sorted((item["alpha_id"], peer)))
            if pnl and all(alpha_id in pnl for alpha_id in key):
                continue
            pairs[key] = evidence
    for key, value in (supplied or {}).items():
        pairs[tuple(sorted(key))] = value
    return pairs


def _admission(classification, track, items, pairs, pnl, allow, reason):
    return staging.evaluate_staging_admission(
        classification, track, items, account_id=classification["account_id"], pairwise_corr=pairs,
        pnl_by_id=pnl, allow_diversity_override=allow, diversity_override_reason=reason,
    )


def _admission_values(classification, decision):
    return dict(
        native_checks_json=_dump(classification["native_checks_json"]),
        local_corr_json=_dump(classification["local_corr_json"]),
        mutual_corr_json=_dump(sanitize_evidence(decision["mutual_corr_json"])),
        diversity_override=decision["diversity_override"],
        diversity_override_reason=decision["diversity_override_reason"],
    )


def _staging_audit(service, db, actor_id, classification, row, action, *, decision=None, reason=None):
    blocked = decision is not None and not decision["admitted"]
    evidence = {"operation": action, "revision": row.revision if row is not None else None}
    if decision is not None:
        evidence["admission"] = decision
    event_type = "STAGING_REMOVE" if action == "REMOVE" else "STAGING_ADD"
    references = dict(account_id=classification.account_id, actor_id=actor_id,
                      region=classification.region, alpha_id=classification.alpha_id,
                      classification_id=classification.id, staging_item_id=row.id if row is not None else None)
    service._audit(db, **references, event_type=event_type, status="BLOCKED" if blocked else "OK",
                   reason=reason, evidence=evidence)
    if decision is not None and decision["diversity_override"] and not blocked:
        service._audit(db, **references, event_type="DIVERSITY_OVERRIDE",
                       reason=decision["diversity_override_reason"], evidence=evidence)


def _reject_admission(decision):
    if decision is not None and not decision["admitted"]:
        code = decision["blockers"][0]["code"]
        raise SubmissionHubError(code, "The staging admission gates rejected this alpha.",
                                 sanitize_evidence(decision), status_code=422)


def add_staging_item(self, account_id, *, classification_id, track, priority_order=None, pyramid=None,
                     pyramid_multiplier=None, metrics=None, pairwise_corr=None, pnl_by_id=None,
                     allow_diversity_override=False, diversity_override_reason=None, actor_id):
    if track not in _TRACKS:
        raise _invalid("Invalid submission track.")
    _validate_override(allow_diversity_override, diversity_override_reason)
    values = _pyramid_values(pyramid, pyramid_multiplier)
    if metrics is not None and not isinstance(metrics, dict):
        raise _invalid("metrics must be an object.")
    try:
        values["metrics_json"] = _dump(sanitize_evidence(metrics or {}))
    except (TypeError, ValueError, OverflowError):
        raise _invalid("Invalid staging metrics.") from None

    with _write(self, account_id, actor_id) as db:
        source = _scoped_row(db, Classification, account_id, classification_id)
        row = db.scalar(select(Item).where(Item.account_id == account_id, Item.alpha_id == source.alpha_id))
        if row is not None:
            _editable(db, row, row.revision, status="REMOVED")
            if (source.region, source.delay) != (row.region, row.delay):
                raise _invalid("Classification must match the staging item's region and delay.")
        if priority_order is None:
            priority_order = row.priority_order if row is not None else (db.scalar(select(
                func.max(Item.priority_order),
            ).where(Item.account_id == account_id, Item.status == "STAGED")) or 0) + 1
        values["priority_order"] = _nonnegative_int(priority_order, "priority_order")
        items = _items(db, account_id)
        classification = _project(source)
        decision = _admission(classification, track, items, _saved_pairs(items, pairwise_corr, pnl_by_id),
                              pnl_by_id, allow_diversity_override, diversity_override_reason)
        action = "READMIT" if row is not None else "ADD"
        if decision["admitted"]:
            now = self._now()
            values.update(_admission_values(classification, decision), track=track, status="STAGED",
                          classification_id=source.id, staged_at=now, updated_at=now, removed_at=None)
            if row is None:
                row = Item(id=str(uuid4()), account_id=account_id, alpha_id=source.alpha_id,
                           region=source.region, delay=source.delay, revision=1, created_at=now, **values)
                db.add(row)
                db.flush()
            else:
                _cas_item(db, row, row.revision, **values)
            result = _staging_view(row)
        _staging_audit(self, db, actor_id, source, row, action, decision=decision)
    _reject_admission(decision)
    return result


def update_staging_item(self, account_id, item_id, *, expected_revision, track=None, priority_order=None,
                        pyramid=None, pyramid_multiplier=None, allow_diversity_override=None,
                        diversity_override_reason=None, pairwise_corr=None, pnl_by_id=None, actor_id,
                        classification_id=None):
    changes = {key: value for key, value in {
        "track": track, "priority_order": priority_order, "pyramid": pyramid,
        "pyramid_multiplier": pyramid_multiplier, "classification_id": classification_id,
    }.items() if value is not None}
    decision = None
    with _write(self, account_id, actor_id) as db:
        row = _scoped_row(db, Item, account_id, item_id)
        _editable(db, row, expected_revision)
        if not changes and allow_diversity_override is None and diversity_override_reason is None:
            raise _invalid("At least one staging change is required.")
        source = _scoped_row(db, Classification, account_id,
                             row.classification_id if classification_id is None else classification_id)
        if (source.alpha_id, source.region, source.delay) != (row.alpha_id, row.region, row.delay):
            raise _invalid("Classification must match the staging alpha, region, and delay.")
        if track is not None and track not in _TRACKS:
            raise _invalid("Invalid submission track.")
        if priority_order is not None:
            _nonnegative_int(priority_order, "priority_order")
        _pyramid_values(pyramid, pyramid_multiplier)
        allow = row.diversity_override if allow_diversity_override is None else allow_diversity_override
        reason = row.diversity_override_reason if diversity_override_reason is None else diversity_override_reason
        _validate_override(allow, reason)
        if track not in (None, row.track) or source.id != row.classification_id or (
            allow_diversity_override is not None or diversity_override_reason is not None
        ):
            items = _items(db, account_id)
            pair_items = items if source.id == row.classification_id else [
                item for item in items if item["id"] != row.id
            ]
            classification = _project(source)
            decision = _admission(classification, track or row.track, items,
                                  _saved_pairs(pair_items, pairwise_corr, pnl_by_id), pnl_by_id, allow, reason)
            if decision["admitted"]:
                changes.update(_admission_values(classification, decision))
        if decision is None or decision["admitted"]:
            _cas_item(db, row, expected_revision, **changes, updated_at=self._now())
            result = _staging_view(row)
        _staging_audit(self, db, actor_id, source, row, "UPDATE", decision=decision)
    _reject_admission(decision)
    return result


def remove_staging_item(self, account_id, item_id, *, expected_revision, reason=None, actor_id):
    reason = _identifier(reason, "reason").strip()
    with _write(self, account_id, actor_id) as db:
        row = _scoped_row(db, Item, account_id, item_id)
        _editable(db, row, expected_revision)
        now = self._now()
        _cas_item(db, row, expected_revision, status="REMOVED", removed_at=now, updated_at=now)
        source = _scoped_row(db, Classification, account_id, row.classification_id)
        _staging_audit(self, db, actor_id, source, row, "REMOVE", reason=reason)
        return _staging_view(row)


def reorder_staging_items(self, account_id, items_with_revisions, *, actor_id):
    if not isinstance(items_with_revisions, (list, tuple)) or not items_with_revisions:
        raise _invalid("A nonempty list of staging items and revisions is required.")
    with _write(self, account_id, actor_id) as db:
        result, seen = [], set()
        now = self._now()
        for priority, entry in enumerate(items_with_revisions):
            if not isinstance(entry, dict):
                raise _invalid("Each reorder entry must contain an item ID and expected revision.")
            item_id = _identifier(entry.get("item_id", entry.get("id")), "item_id")
            if item_id in seen:
                raise _invalid("A reorder item may appear only once.")
            seen.add(item_id)
            row = _scoped_row(db, Item, account_id, item_id)
            revision = entry.get("expected_revision", entry.get("revision"))
            _editable(db, row, revision)
            _cas_item(db, row, revision, priority_order=_nonnegative_int(
                entry.get("priority_order", priority), "priority_order",
            ), updated_at=now)
            source = _scoped_row(db, Classification, account_id, row.classification_id)
            _staging_audit(self, db, actor_id, source, row, "REORDER")
            result.append(_staging_view(row))
        return result


def get_staging_item(self, account_id, item_id):
    with self._read(account_id) as db:
        return _staging_view(_scoped_row(db, Item, account_id, item_id))


def _block(code, message, **details):
    return {"code": code, "message": message, **details}


def _quota(raw, account_id, region, now):
    """Normalize BRAIN-day evidence. Bucket keys are stable across regions."""
    if (not isinstance(raw, dict) or raw.get("account_id", account_id) != account_id
            or raw.get("region", region) != region or raw.get("verified", True) is not True):
        raise ValueError("Verify the quota account and region.")
    day = raw.get("brain_day")
    day = date.fromisoformat(day) if isinstance(day, str) else day
    if type(day) is not date or not isinstance(raw.get("buckets"), dict) or not raw["buckets"]:
        raise ValueError("BRAIN day and per-bucket quota are required.")
    normalized = {"brain_day": day.isoformat(), "buckets": {}}
    for key in ("starts_at", "ends_at", "expires_at", "as_of"):
        if raw.get(key) is not None:
            normalized[key] = _timestamp(raw[key])
    if (normalized.get("starts_at", now) > now
            or any(normalized[key] <= now for key in ("ends_at", "expires_at") if key in normalized)):
        raise ValueError("The quota window is no longer current.")
    if isinstance(raw.get("source"), str):
        normalized["source"] = raw["source"]
    if raw.get("daily_submit_cap") is not None:
        normalized["daily_submit_cap"] = _nonnegative_int(raw["daily_submit_cap"], "daily_submit_cap")
    by_track = raw.get("bucket_keys_by_track", raw.get("track_buckets"))
    if by_track is not None and (
        not isinstance(by_track, dict) or by_track.keys() - set(_TRACKS)
        or any(not isinstance(keys, (list, tuple)) or any(
            not isinstance(key, str) or key not in raw["buckets"] for key in keys
        ) for keys in by_track.values())
    ):
        raise ValueError("Invalid track quota routing.")
    explicit_tracks = by_track or {}
    for key, bucket in raw["buckets"].items():
        if not isinstance(key, str) or not key.strip() or not isinstance(bucket, dict):
            raise ValueError("Invalid quota bucket.")
        cap = _nonnegative_int(bucket.get("cap", bucket.get("limit")), "bucket cap")
        remaining = _nonnegative_int(bucket.get("remaining"), "bucket remaining")
        tracks = bucket.get("tracks", [
            track for track in _TRACKS if key in explicit_tracks.get(track, ())
        ] if by_track is not None else ([key] if key in _TRACKS else _TRACKS))
        if (remaining > cap or not isinstance(tracks, (list, tuple)) or not tracks
                or any(track not in _TRACKS for track in tracks)):
            raise ValueError("Invalid quota limits or track coverage.")
        entry = {"cap": cap, "remaining": remaining, "tracks": sorted(set(tracks))}
        reflected = bucket.get("reflected_alpha_ids", bucket.get("submitted_alpha_ids"))
        if reflected is not None:
            if (not isinstance(reflected, list) or any(not isinstance(alpha_id, str) or not alpha_id.strip()
                                                       for alpha_id in reflected)
                    or len(set(reflected)) > cap - remaining):
                raise ValueError("Invalid quota reflection evidence.")
            entry["reflected_alpha_ids"] = sorted(set(reflected))
        normalized["buckets"][key] = entry
    return normalized


def _quota_basis(quota):
    return {key: value for key, value in quota.items() if key not in ("as_of", "source", "expires_at")}


def _cached_quota(db, account_id, region, now):
    rows = db.scalars(select(Batch.quota_json).where(
        Batch.account_id == account_id, Batch.region == region, Batch.brain_day.is_not(None),
    ).order_by(Batch.sealed_at.desc(), Batch.id.desc()))
    for raw in rows:
        try:
            return _quota(parse_strict_json(raw), account_id, region, now)
        except (SubmissionHubError, TypeError, ValueError, OverflowError):
            continue
    return {}


def _bucket_keys(quota, track):
    return sorted(key for key, value in quota.get("buckets", {}).items() if track in value["tracks"])


def _available(db, account_id, quota, *, exclude_batch=None):
    buckets = quota.get("buckets", {})
    if not buckets:
        return {}
    brain_day = date.fromisoformat(quota["brain_day"])
    remaining = Counter({key: bucket["remaining"] for key, bucket in buckets.items()})
    query = select(Receipt).join(Batch, (
        (Batch.account_id == Receipt.account_id) & (Batch.id == Receipt.batch_id)
    )).where(
        Receipt.account_id == account_id, Batch.brain_day == brain_day,
        (Receipt.status == "CONFIRMED") | (
            Batch.status.in_(_ACTIVE) & Receipt.status.in_(("PENDING", *_UNRESOLVED))
        ),
    )
    if exclude_batch is not None:
        query = query.where(Batch.id != exclude_batch)
    for receipt in db.scalars(query):
        if receipt.status == "PENDING" and receipt.error_code is not None:
            continue
        for key in parse_strict_json(receipt.quota_bucket_keys_json):
            if key in buckets and not (receipt.status in ("CONFIRMED", *_UNRESOLVED) and (
                receipt.alpha_id in buckets[key].get("reflected_alpha_ids", ())
            )):
                remaining[key] -= 1
    return dict(remaining)


def _quota_blockers(selection, available):
    blockers = [_block("QUOTA_EVIDENCE_MISSING", "No verified quota bucket covers this track.",
                       alpha_id=item["alpha_id"]) for item in selection if not item["quota_bucket_keys"]]
    counts = Counter(key for item in selection for key in item["quota_bucket_keys"])
    blockers.extend(_block("DAILY_QUOTA_EXCEEDED", "Selection exceeds a BRAIN-day quota bucket.",
                           details={"bucket": key, "required": count, "remaining": available.get(key, 0)})
                    for key, count in counts.items() if count > available.get(key, 0))
    return blockers


def _daily_cap(requested, quota, selection, available):
    if not quota or any(not item["quota_bucket_keys"] for item in selection):
        return requested
    keys = {key for item in selection for key in item["quota_bucket_keys"]}
    shared = set.intersection(*(set(item["quota_bucket_keys"]) for item in selection))
    bounds = [sum(max(0, available[key]) for key in keys), *(max(0, available[key]) for key in shared)]
    bounds.extend(cap for cap in (requested, quota.get("daily_submit_cap")) if cap is not None)
    return min(*bounds, 2**63 - 1)


def _classifications(db, account_id, items):
    query = select(Classification).where(
        Classification.account_id == account_id,
        Classification.alpha_id.in_([item["alpha_id"] for item in items]),
    ).order_by(Classification.evaluated_at.desc(), Classification.created_at.desc(), Classification.id.desc())
    result = {}
    for row in db.scalars(query):
        if row.alpha_id not in result:
            result[row.alpha_id] = _project(row)
    return result


def _member_basis(items, classifications):
    return [{
        **{key: item[key] for key in ("id", "alpha_id", "region", "delay", "track", "revision",
                                      "classification_id")},
        "classification_hash": classifications[item["alpha_id"]]["evidence_hash"],
        "native_checks": _native_basis(classifications[item["alpha_id"]]["native_checks_json"].get("raw")),
        "ac10_submit_locked": classifications[item["alpha_id"]]["ac10_submit_locked"],
    } for item in items]


def _native_basis(raw):
    if not isinstance(raw, list) or any(not isinstance(check, dict) for check in raw):
        return None
    return _set_order([sanitize_evidence({
        key: value for key, value in check.items()
        if key not in ("fetched_at", "retrieved_at", "request_id", "requestId")
    }) for check in raw])


def _os_members(rows, account_id, region):
    members = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid OS member.")
        alpha_id, code = _alpha_scope(row)
        track, verified = os_pool._track_evidence(row)
        if (not isinstance(alpha_id, str) or not alpha_id.strip() or alpha_id in members
                or row.get("account_id") != account_id or code != region or row.get("stage") != "OS"
                or not verified):
            raise ValueError("OS membership or track is unverified.")
        members[alpha_id] = track
    return members


def _os_basis(service, db, account_id, region, snapshot_id, now, *, use_latest=False):
    latest = service._latest_os(db, account_id, region)
    snapshot_id = latest if use_latest and snapshot_id is None else snapshot_id
    if snapshot_id is None:
        return None
    row = _scoped_row(db, Snapshot, account_id, snapshot_id)
    if row.region != region:
        raise SubmissionHubError("NOT_FOUND", "OS snapshot was not found in this region.")
    fresh = not os_pool.compute_snapshot_freshness(row.as_of, row.ttl_hours, now)["expired"]
    return {"id": row.id, "hash": row.snapshot_hash, "latest_id": latest,
            "usable": fresh and row.status == "COMPLETE",
            "members": _os_members(parse_strict_json(row.alphas_json), account_id, region)
            if fresh and row.status == "COMPLETE" else {}}


def _correlation_baselines(classifications):
    names = {"PROD_CORRELATION": "prod_corr", "SELF_CORRELATION": "self_corr",
             "POWER_POOL_CORRELATION": "pp_corr"}
    return {alpha_id: {
        names[name]: max(checks, key=lambda check: abs(check["value"] or 0))
        for name, checks in staging._native_evidence(classification).items() if name in names
    } for alpha_id, classification in classifications.items()}


def _batch_view(db, row, *, detail=True):
    batch = sanitize_evidence(_project(row, rename=_BATCH_NAMES, exclude=("seal_basis_json",)))
    if detail:
        batch["receipts"] = [_receipt_view(receipt) for receipt in _receipts(db, row.account_id, row.id)]
    preflight = batch["preflight_json"]
    batch["diff"] = preflight.get("diff") or [
        {"alpha_id": receipt["alpha_id"], "track": receipt["track"],
         "status": receipt["status"], "error_code": receipt["error_code"]}
        for receipt in batch.get("receipts", []) if receipt["status"] != "CONFIRMED"
    ]
    batch["stop_reason"] = preflight.get("stop_reason")
    return batch


def _receipt_view(row):
    return sanitize_evidence(_project(row, exclude=("request_json",)))


def create_review_preview(self, account_id, *, region, selected_alpha_ids, daily_submit_cap=None,
                          os_pool_snapshot_id=None, quota_snapshot=None, pairwise_corr=None,
                          pnl_by_id=None, actor_id):
    region = _region(region)
    if (not isinstance(selected_alpha_ids, (list, tuple)) or not selected_alpha_ids
            or any(not isinstance(value, str) or not value.strip() for value in selected_alpha_ids)
            or len(set(selected_alpha_ids)) != len(selected_alpha_ids)):
        raise _invalid("Select a nonempty ordered list of distinct alpha IDs.")
    if daily_submit_cap is not None:
        _nonnegative_int(daily_submit_cap, "daily_submit_cap")
    with _write(self, account_id, actor_id) as db:
        now = self._now()
        items = _items(db, account_id)
        by_id = {item["alpha_id"]: item for item in items if item["region"] == region}
        if any(alpha_id not in by_id for alpha_id in selected_alpha_ids):
            raise _invalid("Every selected alpha must be staged in this account and region.")
        selected = [by_id[alpha_id] for alpha_id in selected_alpha_ids]
        classifications = _classifications(db, account_id, items)
        pairs = _saved_pairs(items, pairwise_corr, pnl_by_id)
        blockers = []
        os = _os_basis(self, db, account_id, region, os_pool_snapshot_id, now, use_latest=True)
        if os is None or not os["usable"]:
            blockers.append(_block("OS_POOL_EVIDENCE_MISSING", "A fresh, complete OS snapshot is required."))
        for item in selected:
            alpha_id = item["alpha_id"]
            classification = classifications[alpha_id]
            if (classification["region"], classification["delay"]) != (region, item["delay"]):
                blockers.append(_block("CLASSIFICATION_SCOPE_CHANGED", "Classification scope changed.",
                                       alpha_id=alpha_id))
            if os is not None and alpha_id in os["members"]:
                blockers.append(_block("ALREADY_SUBMITTED", "The alpha is already in the OS pool.",
                                       alpha_id=alpha_id))
            decision = _admission(classification, item["track"], items, pairs, pnl_by_id,
                                  item["diversity_override"], item["diversity_override_reason"])
            blockers.extend(_block(blocker["code"], "The staged alpha failed an admission gate.",
                                   alpha_id=alpha_id, details=blocker) for blocker in decision["blockers"])
        try:
            quota = (_cached_quota(db, account_id, region, now) if quota_snapshot is None
                     else _quota(quota_snapshot, account_id, region, now))
        except (SubmissionHubError, TypeError, ValueError, OverflowError):
            quota = {}
        selection = [{
            "alpha_id": item["alpha_id"], "staging_item_id": item["id"], "revision": item["revision"],
            "delay": item["delay"], "track": item["track"], "quota_bucket_keys": _bucket_keys(quota, item["track"]),
        } for item in selected]
        available = _available(db, account_id, quota)
        blockers.extend(_quota_blockers(selection, available))
        cap = _daily_cap(daily_submit_cap, quota, selection, available)
        if cap is not None and len(selection) > cap:
            blockers.append(_block("DAILY_QUOTA_EXCEEDED", "Selection exceeds the daily submit cap.",
                                   details={"selected": len(selection), "daily_submit_cap": cap}))
        projection = staging.project_submission_batch(
            selected, _correlation_baselines(classifications), pairwise_corr=pairs, pnl_by_id=pnl_by_id,
            pyramid_matrix=pyramid_matrix(db, account_id, now, region=region),
            remaining_items=[item for item in items if item["alpha_id"] not in selected_alpha_ids],
        )
        pyramid = {key: projection.pop(f"pyramid_{key}") for key in ("before", "after", "reason")}
        basis = {"schema_version": 1, "kind": "review_pool", "account_id": account_id, "region": region,
                 "members": _member_basis(items, classifications), "os": os,
                 "quota": _quota_basis(quota), "rules": _RULES}
        pool_hash = canonical_sha256(basis)
        batch_hash = canonical_sha256({
            "schema_version": 1, "kind": "review_batch", "account_id": account_id, "region": region,
            "pool_hash": pool_hash, "selection": selection, "daily_submit_cap": cap,
            "projected_impact_json": projection, "pyramid_after_json": pyramid,
        })
        row = Batch(
            id=str(uuid4()), account_id=account_id, region=region, created_by=actor_id,
            status="BLOCKED" if blockers else "SEALED", os_pool_snapshot_id=os["id"] if os else None,
            sealed_at=now, updated_at=now, finished_at=now if blockers else None, daily_submit_cap=cap,
            brain_day=date.fromisoformat(quota["brain_day"]) if quota else None,
            pool_hash=pool_hash, batch_hash=batch_hash, expected_pool_hash=pool_hash,
            quota_json=_dump(quota), selection_json=_dump(selection), seal_basis_json=_dump(basis),
            selected_alpha_ids_json=_dump(selected_alpha_ids), projected_impact_json=_dump(projection),
            pyramid_after_json=_dump(pyramid), blockers_json=_dump(blockers), preflight_json="{}",
        )
        db.add(row)
        db.flush()
        self._audit(db, account_id=account_id, actor_id=actor_id, event_type="REVIEW_PREVIEW", region=region,
                    batch_id=row.id, os_pool_snapshot_id=row.os_pool_snapshot_id,
                    status="BLOCKED" if blockers else "OK",
                    evidence={"pool_hash": pool_hash, "batch_hash": batch_hash, "blockers": blockers})
        return _batch_view(db, row)


def list_review_batches(self, account_id, region=None, status=None):
    query = select(Batch).where(Batch.account_id == account_id)
    if region is not None:
        query = query.where(Batch.region == _region(region))
    if _enum_filter(status, _BATCH_STATES, "status") is not None:
        query = query.where(Batch.status == status)
    with self._read(account_id) as db:
        return [_batch_view(db, row, detail=False) for row in db.scalars(
            query.order_by(Batch.sealed_at.desc(), Batch.id.desc()),
        )]


def get_review_batch(self, account_id, batch_id):
    with self._read(account_id) as db:
        return _batch_view(db, _scoped_row(db, Batch, account_id, batch_id))


def _receipts(db, account_id, batch_id):
    return list(db.scalars(select(Receipt).where(
        Receipt.account_id == account_id, Receipt.batch_id == batch_id,
    ).order_by(Receipt.sequence_no)))


def _reserve(service, db, batch, confirmation_id, actor):
    scope_owner = db.scalar(select(Batch.id).where(
        Batch.account_id == batch.account_id, Batch.region == batch.region, Batch.status.in_(_ACTIVE),
    ))
    if scope_owner is not None:
        raise _conflict("BATCH_SCOPE_LOCKED", "An active batch already owns this region.", batch_id=scope_owner)
    quota = parse_strict_json(batch.quota_json)
    selection = parse_strict_json(batch.selection_json)
    blockers = _quota_blockers(selection, _available(db, batch.account_id, quota))
    if blockers:
        raise _conflict("DAILY_QUOTA_EXCEEDED", "The sealed quota can no longer be reserved.", blockers=blockers)
    now = service._now()
    batch.status, batch.confirmation_id, batch.confirmed_by = "QUEUED", confirmation_id, actor
    batch.confirmed_at = batch.updated_at = now
    db.flush()  # The partial unique index is the durable scope lock.
    for sequence, item in enumerate(selection, 1):
        db.add(Receipt(
            id=str(uuid4()), account_id=batch.account_id, region=batch.region, batch_id=batch.id,
            staging_item_id=item["staging_item_id"], alpha_id=item["alpha_id"], delay=item["delay"],
            track=item["track"], staging_revision=item["revision"], sequence_no=sequence,
            status="PENDING", send_attempts=0, quota_bucket_keys_json=_dump(item["quota_bucket_keys"]),
            request_json=_dump({"alpha_id": item["alpha_id"], "track": item["track"], "payload": {}}),
            response_json="{}", readback_json="{}", created_at=now, updated_at=now,
        ))
    service._audit(db, account_id=batch.account_id, actor_id=actor, event_type="REVIEW_CONFIRM",
                   region=batch.region, batch_id=batch.id, status="PENDING",
                   evidence={"confirmation_id": confirmation_id, "pool_hash": batch.pool_hash,
                             "batch_hash": batch.batch_hash, "selection": selection})


def confirm_review_batch(self, account_id, batch_id, *, expected_pool_hash, expected_batch_hash,
                         confirmation_id, actor_id):
    actor = self._reverify(account_id)
    if actor != actor_id:
        raise SubmissionHubError("AUTH_REQUIRED", "The confirmation actor does not match the live session.")
    _identifier(confirmation_id, "confirmation_id")
    key = (account_id, batch_id)
    with _RUNNING_LOCK:
        with _write(self, account_id, actor) as db:
            replay = db.scalar(select(Batch).where(
                Batch.account_id == account_id, Batch.confirmation_id == confirmation_id,
            ))
            if replay is not None:
                if (replay.id, replay.pool_hash, replay.batch_hash) != (
                    batch_id, expected_pool_hash, expected_batch_hash,
                ):
                    raise _conflict("CONFIRMATION_CONFLICT", "This confirmation ID is bound to a different seal.")
                return _batch_view(db, replay)
            batch = _scoped_row(db, Batch, account_id, batch_id)
            if batch.status != "SEALED":
                raise _conflict("BATCH_BLOCKED", "Only a sealed batch can be confirmed.")
            if (batch.pool_hash, batch.batch_hash) != (expected_pool_hash, expected_batch_hash):
                raise _conflict("HASH_MISMATCH", "The confirmation does not match the review seal.")
            _reserve(self, db, batch, confirmation_id, actor)
        _RUNNING.add(key)
    try:
        return _dispatch(self, account_id, batch_id, actor)
    finally:
        with _RUNNING_LOCK:
            _RUNNING.remove(key)


def _stop_reason(exc):
    code = exc.code
    http_status = exc.details.get("http_status")
    if http_status in (401, 403) and code != "CAPTCHA_REQUIRED":
        code = "AUTH_REQUIRED"
    elif http_status == 429:
        code = "RATE_LIMITED"
    messages = {
        "POOL_CHANGED": "The live or staged pool changed after sealing.",
        "RATE_LIMITED": "BRAIN rate-limited the request.",
        "AUTH_REQUIRED": "The verified BRAIN session is unavailable.",
        "CAPTCHA_REQUIRED": "BRAIN requires human verification.",
        "AMBIGUOUS_SUBMIT": "The effect of the submission could not be verified.",
        "BRAIN_UNAVAILABLE": "BRAIN evidence is unavailable.",
        "INVALID_INPUT": "BRAIN rejected the submission.",
        "NOT_FOUND": "BRAIN could not find the scoped alpha.",
        "DISPATCH_INTERRUPTED": "Dispatch stopped before this receipt was sent.",
    }
    if code not in messages:
        code = "BRAIN_UNAVAILABLE"
    result = _block(code, messages[code])
    if type(http_status) is int:
        result["http_status"] = http_status
    if type(exc.retry_after) is int and exc.retry_after >= 0:
        result["retry_after"] = exc.retry_after
    return result


def _pool_drift(fields):
    return SubmissionHubError("POOL_CHANGED", "The sealed submission pool changed.",
                              {"diff": fields}, status_code=409)


def _same(left, right):
    return canonical_sha256(left) == canonical_sha256(right)


def _live_quota_matches(baseline, live, confirmed):
    expected = deepcopy(baseline)
    for key, bucket in expected["buckets"].items():
        consumers = {receipt["alpha_id"] for receipt in confirmed if key in receipt["quota_bucket_keys_json"]}
        reflected = bucket.get("reflected_alpha_ids")
        if reflected is not None:
            consumers -= set(reflected)
            bucket["reflected_alpha_ids"] = sorted(set(reflected) | consumers)
        bucket["remaining"] -= len(consumers)
    return _same(expected, live)


def _native_matches(expected, live, prefix):
    if _same(expected, live):
        return True
    if not prefix or expected is None or live is None or len(expected) != len(live):
        return False
    # Only a native check explicitly attributed to a confirmed prefix member can change.
    unmatched = list(expected)
    for check in live:
        same = next((old for old in unmatched if _same(check, old)), None)
        if same is not None:
            unmatched.remove(same)
            continue
        name = check.get("name")
        comparator = check.get("comparator_alpha_id", check.get("matched_alpha_id"))
        limit = staging._NATIVE_LIMITS.get(name)
        value = staging._corr(check.get("value"))
        if (limit is None or comparator not in prefix or value is None or abs(value) >= limit
                or name == "POWER_POOL_CORRELATION" and prefix[comparator] != "POWER_POOL"
                or (check.get("result") or check.get("status")) != "PASS"):
            return False
        changed_keys = {"value", "comparator_alpha_id", "matched_alpha_id", "as_of", "evaluated_at"}
        stable = {key: value for key, value in check.items() if key not in changed_keys}
        old = next((item for item in unmatched if _same(
            stable, {key: value for key, value in item.items() if key not in changed_keys},
        )), None)
        if old is None:
            return False
        unmatched.remove(old)
    return not unmatched


def _live_alpha(service, account_id, member, classification, selected, prefix):
    alpha_id = member["alpha_id"]
    detail = sanitize_evidence(service._gateway.fetch_alpha_detail(account_id, alpha_id))
    if not isinstance(detail, dict) or detail.get("account_id") != account_id or _alpha_scope(detail) != (
        alpha_id, member["region"],
    ):
        raise _pool_drift([{"field": "alpha_scope", "alpha_id": alpha_id}])
    settings = detail.get("settings")
    settings = settings if isinstance(settings, dict) else {}
    delay = detail.get("delay", settings.get("delay"))
    if (type(delay) is not int or delay != member["delay"] or settings.get("delay", delay) != delay
            or detail.get("stage") != "IS" or detail.get("submitted") is True
            or detail.get("submission_status") == "SUBMITTED"
            or detail.get("status") in ("ACTIVE", "SUBMITTED", "OS", "DELETED", "FAILED")):
        raise _pool_drift([{"field": "alpha_state", "alpha_id": alpha_id}])
    metrics = detail.get("is")
    metrics = metrics if isinstance(metrics, dict) else {}
    live_native = _native_basis(detail.get("native_checks", detail.get("checks", metrics.get("checks"))))
    if not _native_matches(member["native_checks"], live_native, prefix):
        raise _pool_drift([{"field": "native_checks", "alpha_id": alpha_id}])
    if not selected:
        return live_native
    regular = detail.get("regular")
    expression = detail.get("expression", regular.get("code") if isinstance(regular, dict) else None)
    live_hash = canonical_sha256(expression) if isinstance(expression, str) else None
    if live_hash != classification["expression_hash"]:
        raise _pool_drift([{"field": "expression", "alpha_id": alpha_id}])
    # Dataset mapping is saved evidence for the unchanged expression.
    detail.setdefault("field_datasets", classification["datasets_json"])
    live = service._evaluate_alpha(account_id, member["region"], None, detail, alpha_id)
    computed = _project_classification(live)
    decision = _admission({**computed, "account_id": account_id}, member["track"], (), {}, None, False, None)
    if not decision["admitted"]:
        raise _pool_drift([{"field": "native_eligibility", "alpha_id": alpha_id,
                            "blockers": decision["blockers"]}])
    return live_native


def _project_classification(values):
    return {key: parse_strict_json(value) if key.endswith("_json") else value for key, value in values.items()}


def _read_local_pool(service, db, batch):
    items = _items(db, batch.account_id)
    classifications = _classifications(db, batch.account_id, items)
    members = _member_basis(items, classifications)
    os = _os_basis(service, db, batch.account_id, batch.region, batch.os_pool_snapshot_id, service._now())
    return members, os, classifications


def _check_local_pool(basis, members, os, prefix):
    expected = [member for member in basis["members"] if member["alpha_id"] not in prefix]
    diffs = []
    if not _same(expected, members):
        diffs.append({"field": "staging_or_classification"})
    if not _same(os, basis["os"]):
        diffs.append({"field": "os_snapshot"})
    if not _same(_RULES, basis["rules"]):
        diffs.append({"field": "rules"})
    if diffs:
        raise _pool_drift(diffs)


def _preflight(service, account_id, batch_id, actor):
    if service._reverify(account_id) != actor:
        raise SubmissionHubError("AUTH_REQUIRED", "The verified BRAIN actor changed.")
    with service._read(account_id) as db:
        batch = _scoped_row(db, Batch, account_id, batch_id)
        region = batch.region
        basis = parse_strict_json(batch.seal_basis_json)
        receipts = [_receipt_view(row) for row in _receipts(db, account_id, batch_id)]
        members, os, classifications = _read_local_pool(service, db, batch)
    confirmed = [receipt for receipt in receipts if receipt["status"] == "CONFIRMED"]
    prefix = {receipt["alpha_id"]: receipt["track"] for receipt in confirmed}
    _check_local_pool(basis, members, os, prefix)
    gateway = service._gateway
    pages = gateway.fetch_os_alphas(account_id, region)
    if isinstance(pages, dict) and pages.get("error_code") == "RATE_LIMITED":
        raise SubmissionHubError("RATE_LIMITED", "BRAIN rate-limited OS evidence.", retry_after=pages.get("retry_after"))
    if (not isinstance(pages, dict) or pages.get("complete") is not True
            or pages.get("account_id", account_id) != account_id or pages.get("region", region) != region):
        raise _pool_drift([{"field": "os_membership", "reason": "unverified_scope_or_coverage"}])
    try:
        live_os = _os_members(_page_rows(pages), account_id, region)
    except (TypeError, ValueError):
        raise _pool_drift([{"field": "os_membership", "reason": "unverified_member"}]) from None
    if ({key: track for key, track in live_os.items() if key not in prefix} != os["members"]
            or any(live_os[key] != prefix[key] for key in live_os.keys() & prefix.keys())):
        raise _pool_drift([{"field": "os_membership",
                            "added": sorted(live_os.keys() - os["members"].keys() - prefix.keys()),
                            "removed": sorted(os["members"].keys() - live_os.keys())}])
    try:
        quota = _quota(gateway.fetch_submission_quota(account_id, region), account_id, region, service._now())
    except (TypeError, ValueError, OverflowError):
        raise _pool_drift([{"field": "quota", "reason": "unverified_quota"}]) from None
    except SubmissionHubError as exc:
        if exc.code != "INVALID_INPUT":
            raise
        raise _pool_drift([{"field": "quota", "reason": "unverified_quota"}]) from None
    if not _live_quota_matches(basis["quota"], _quota_basis(quota), confirmed):
        raise _pool_drift([{"field": "quota", "expected": basis["quota"], "observed": _quota_basis(quota)}])
    pending = {receipt["alpha_id"] for receipt in receipts if receipt["status"] == "PENDING"}
    live_members = [{**member, "native_checks": _live_alpha(
        service, account_id, member, classifications[member["alpha_id"]], member["alpha_id"] in pending, prefix,
    )} for member in members]
    expected = {**basis, "members": live_members, "os": {**os, "members": live_os},
                "quota": _quota_basis(quota)}
    return basis, quota, prefix, canonical_sha256(expected)


def _mark_sent(service, account_id, batch_id, actor, receipt_id, preflight):
    basis, quota, prefix, expected_hash = preflight
    with _write(service, account_id, actor) as db:
        batch = _scoped_row(db, Batch, account_id, batch_id)
        if batch.status not in _DISPATCH:
            return False
        members, os, _ = _read_local_pool(service, db, batch)
        _check_local_pool(basis, members, os, prefix)
        pending = [row for row in _receipts(db, account_id, batch_id) if row.status == "PENDING"]
        if not pending or pending[0].id != receipt_id or any(row.error_code is not None for row in pending):
            return False
        selection = [{"alpha_id": row.alpha_id, "quota_bucket_keys": parse_strict_json(row.quota_bucket_keys_json)}
                     for row in pending]
        available = _available(db, account_id, quota, exclude_batch=batch_id)
        if _quota_blockers(selection, available):
            raise _pool_drift([{"field": "quota_reservation"}])
        now = service._now()
        claimed = db.execute(update(Receipt).where(
            Receipt.account_id == account_id, Receipt.batch_id == batch_id, Receipt.id == receipt_id,
            Receipt.status == "PENDING", Receipt.send_attempts == 0,
        ).values(status="SENT", send_attempts=1, sent_at=now, updated_at=now))
        if claimed.rowcount != 1:
            return False
        batch.status, batch.updated_at = "RUNNING", now
        batch.expected_pool_hash = expected_hash
        batch.preflight_json = _dump({"status": "PASS", "checks_completed": True, "expected_pool_hash": expected_hash,
                                      "quota": quota, "verified_prefix": list(prefix)})
        service._audit(db, account_id=account_id, actor_id=actor, event_type="SUBMISSION_RECEIPT",
                       region=batch.region, batch_id=batch.id, receipt_id=receipt_id, status="PENDING",
                       alpha_id=pending[0].alpha_id, staging_item_id=pending[0].staging_item_id,
                       evidence={"operation": "SEND_CLAIMED", "sequence_no": pending[0].sequence_no})
        return True


def _readback(service, receipt):
    def unknown(reason):
        return "AMBIGUOUS", {"status": "UNKNOWN", "stop_reason": reason}

    account_id, region, alpha_id, track = (receipt[key] for key in ("account_id", "region", "alpha_id", "track"))
    try:
        raw = service._gateway.readback_alpha_submission(account_id, region, alpha_id)
    except SubmissionHubError as exc:
        return unknown(_stop_reason(exc))
    except (requests.RequestException, OSError):
        return unknown(_block("BRAIN_UNAVAILABLE", "Scoped submission readback is unavailable."))
    if (not isinstance(raw, dict) or raw.get("account_id") != account_id
            or _alpha_scope(raw) != (alpha_id, region)):
        return unknown(_block("AMBIGUOUS_SUBMIT", "The readback scope could not be verified."))
    observed_track, verified = os_pool._track_evidence(raw)
    if not verified or observed_track != track:
        return unknown(_block("AMBIGUOUS_SUBMIT", "The readback track could not be verified."))
    proof = {"account_id": account_id, "region": region, "alpha_id": alpha_id, "track": track,
             "stage": raw.get("stage") if isinstance(raw.get("stage"), str) else None,
             "track_verified": True}
    reference = raw.get("platform_receipt_id", raw.get("submission_id"))
    if isinstance(reference, str) and reference.strip():
        proof["platform_receipt_id"] = reference
    if (raw.get("stage") == "OS" or raw.get("submitted") is True or raw.get("submission_status") == "SUBMITTED"):
        return "CONFIRMED", {**proof, "status": "CONFIRMED"}
    if raw.get("definitive") is True and (
        raw.get("submitted") is False or raw.get("submission_status") in ("NOT_SUBMITTED", "REJECTED")
    ):
        return "FAILED", {**proof, "status": "NOT_SUBMITTED", "definitive": True}
    return "AMBIGUOUS", {**proof, "status": "UNKNOWN"}


def _submit_alpha(service, receipt):
    return service._gateway.submit_alpha(
        receipt["account_id"], receipt["region"], receipt["alpha_id"], receipt["track"], {},
    )


def dispatch_submission_write(service, receipt, *, dispatch: DispatchContext):
    """Persist the acceptance of one reserved submission before native readback."""
    if (receipt["account_id"], receipt["region"]) != (dispatch.scope.account_id, dispatch.scope.region):
        raise JobCenterError("AUTH_REQUIRED", "The submission attempt belongs to another account or region.")
    payload = {key: receipt[key] for key in ("account_id", "region", "alpha_id", "track")}
    return dispatch.send(
        "SUBMISSION_HUB", payload, lambda: _submit_alpha(service, receipt),
        receipt_from=lambda raw: acknowledged_receipt(raw, f"submission-{receipt['id']}"),
    )


def _submit_once(service, receipt):
    response, rejection = {}, None
    try:
        raw = _submit_alpha(service, receipt)
        if isinstance(raw, dict):
            status = raw.get("http_status", raw.get("status_code"))
            if type(status) is int:
                response["http_status"] = status
                if not 200 <= status < 300:
                    code = {401: "AUTH_REQUIRED", 403: "AUTH_REQUIRED", 429: "RATE_LIMITED"}.get(
                        status, "INVALID_INPUT" if 400 <= status < 500 and status not in (408, 425)
                        else "AMBIGUOUS_SUBMIT",
                    )
                    rejection = _stop_reason(SubmissionHubError(
                        code, "", {"http_status": status}, retry_after=raw.get("retry_after"),
                    ))
    except SubmissionHubError as exc:
        rejection = _stop_reason(exc)
    except (requests.RequestException, OSError):
        rejection = _block("AMBIGUOUS_SUBMIT", "BRAIN did not return a submission result.")

    status, proof = _readback(service, receipt)
    reason = rejection or proof.get("stop_reason")
    if status == "AMBIGUOUS" and rejection is not None and rejection["code"] in {
        "INVALID_INPUT", "NOT_FOUND",
    }:
        status = "FAILED"
    if status != "CONFIRMED" and reason is None:
        reason = (_block("AMBIGUOUS_SUBMIT", "The effect of submission could not be verified.")
                  if status == "AMBIGUOUS" else _block("INVALID_INPUT", "Readback proved non-submission."))
    if rejection is not None:
        response["error"] = rejection
    stop = reason if reason and reason["code"] in {
        "AUTH_REQUIRED", "CAPTCHA_REQUIRED", "RATE_LIMITED", "AMBIGUOUS_SUBMIT", "BRAIN_UNAVAILABLE",
    } else None
    return status, proof, reason, response, stop


def _record_readback(service, db, batch, receipt, actor, status, proof, reason=None, response=None):
    if receipt.status not in _UNRESOLVED:
        return
    now = service._now()
    receipt.status, receipt.updated_at = status, now
    receipt.resolved_at = now if status in ("CONFIRMED", "FAILED") else None
    receipt.error_code = reason["code"] if reason and status != "CONFIRMED" else None
    receipt.readback_json = _dump(proof)
    if response is not None:
        receipt.response_json = _dump(response)
    if status == "CONFIRMED":
        receipt.platform_receipt_id = proof.get("platform_receipt_id")
        item = _scoped_row(db, Item, batch.account_id, receipt.staging_item_id)
        _revision(item, receipt.staging_revision)
        _cas_item(db, item, receipt.staging_revision, status="SUBMITTED", submitted_at=now, updated_at=now)
    service._audit(
        db, account_id=batch.account_id, actor_id=actor, event_type="SUBMISSION_RECEIPT", region=batch.region,
        batch_id=batch.id, receipt_id=receipt.id, alpha_id=receipt.alpha_id, staging_item_id=receipt.staging_item_id,
        status={"CONFIRMED": "OK", "FAILED": "FAILED", "AMBIGUOUS": "AMBIGUOUS"}[status],
        reason=receipt.error_code, evidence={"operation": "RECONCILE" if response is None else "READBACK",
                                             "status": status, "readback": proof, "error": reason},
    )


def _finish(service, db, batch, actor, *, reason=None, diff=None):
    if batch.status not in _ACTIVE:
        return _batch_view(db, batch)
    receipts = _receipts(db, batch.account_id, batch.id)
    now = service._now()
    preflight = parse_strict_json(batch.preflight_json)
    if reason is not None:
        preflight.update(stop_reason=reason, error_code=reason["code"])
    if diff is not None:
        preflight.update(status="DRIFT", diff=diff)

    for receipt in receipts:
        if receipt.status == "PENDING" and receipt.error_code is None:
            # The receipt CHECK reserves terminal receipt states for attempted sends.
            receipt.error_code = preflight.get("error_code", "DISPATCH_INTERRUPTED")
            receipt.response_json = _dump({"dispatch_status": "CANCELLED", "error_code": receipt.error_code})
            receipt.updated_at = now
            service._audit(
                db, account_id=batch.account_id, actor_id=actor, event_type="SUBMISSION_RECEIPT",
                region=batch.region, batch_id=batch.id, receipt_id=receipt.id, alpha_id=receipt.alpha_id,
                staging_item_id=receipt.staging_item_id, status="BLOCKED", reason=receipt.error_code,
                evidence={"operation": "CANCEL_UNSENT", "sequence_no": receipt.sequence_no},
            )

    confirmed = sum(receipt.status == "CONFIRMED" for receipt in receipts)
    if any(receipt.status in _UNRESOLVED for receipt in receipts):
        status = "NEEDS_RECONCILE"
    elif preflight.get("error_code") == "POOL_CHANGED" and not any(receipt.send_attempts for receipt in receipts):
        status = "BLOCKED"
    elif receipts and confirmed == len(receipts):
        status = "SUBMITTED"
    else:
        status = "PARTIAL_SUBMITTED" if confirmed else "ABORTED"
    changed = status != batch.status or reason is not None
    batch.status, batch.updated_at = status, now
    batch.finished_at = None if status == "NEEDS_RECONCILE" else now
    batch.preflight_json = _dump(preflight)
    if changed:
        service._audit(
            db, account_id=batch.account_id, actor_id=actor, event_type="REVIEW_CONFIRM",
            region=batch.region, batch_id=batch.id,
            status={"SUBMITTED": "OK", "NEEDS_RECONCILE": "AMBIGUOUS",
                    "PARTIAL_SUBMITTED": "PARTIAL", "ABORTED": "BLOCKED", "BLOCKED": "BLOCKED"}[status],
            reason=preflight.get("error_code"),
            evidence={"operation": "FINALIZE", "status": status, "preflight": preflight},
        )
    return _batch_view(db, batch)


def _dispatch(service, account_id, batch_id, actor):
    with service._read(account_id) as db:
        receipts = [_receipt_view(receipt) for receipt in _receipts(db, account_id, batch_id)]
    for receipt in receipts:
        try:
            preflight = _preflight(service, account_id, batch_id, actor)
            if not _mark_sent(service, account_id, batch_id, actor, receipt["id"], preflight):
                return get_review_batch(service, account_id, batch_id)
        except (SubmissionHubError, requests.RequestException, OSError, TypeError, ValueError, OverflowError) as exc:
            if isinstance(exc, (TypeError, ValueError, OverflowError)):
                exc = _pool_drift([{"field": "live_evidence", "reason": "malformed"}])
            if not isinstance(exc, SubmissionHubError):
                exc = SubmissionHubError("BRAIN_UNAVAILABLE", "Live preflight could not complete.")
            if exc.code in ("NOT_FOUND", "INVALID_INPUT"):
                exc = _pool_drift([{"field": "live_evidence", "reason": exc.code}])
            reason = _stop_reason(exc)
            with _write(service, account_id, actor) as db:
                batch = _scoped_row(db, Batch, account_id, batch_id)
                outcome = _finish(service, db, batch, actor, reason=reason, diff=exc.details.get("diff"))
            if receipt["sequence_no"] == 1 and reason["code"] == "POOL_CHANGED":
                raise _conflict("POOL_CHANGED", reason["message"], batch=outcome, diff=outcome["diff"]) from None
            return outcome

        status, proof, reason, response, stop = _submit_once(service, receipt)
        with _write(service, account_id, actor) as db:
            batch = _scoped_row(db, Batch, account_id, batch_id)
            current = _scoped_row(db, Receipt, account_id, receipt["id"])
            _record_readback(service, db, batch, current, actor, status, proof, reason, response)
            if stop is not None or status == "AMBIGUOUS" or receipt["sequence_no"] == len(receipts):
                return _finish(service, db, batch, actor, reason=stop or reason)
            batch.status, batch.updated_at = "VERIFYING", service._now()


def reconcile_review_batch(self, account_id, batch_id, *, actor_id):
    actor = self._reverify(account_id)
    if actor != actor_id:
        raise SubmissionHubError("AUTH_REQUIRED", "The reconciliation actor does not match the live session.")
    key = (account_id, batch_id)
    with _RUNNING_LOCK:
        with self._read(account_id) as db:
            batch = _scoped_row(db, Batch, account_id, batch_id)
            if key in _RUNNING or batch.status not in _ACTIVE:
                return _batch_view(db, batch)
        _RUNNING.add(key)
    try:
        with self._read(account_id) as db:
            unresolved = [_receipt_view(row) for row in _receipts(db, account_id, batch_id)
                          if row.status in _UNRESOLVED]
        outcomes = []
        for receipt in unresolved:
            status, proof = _readback(self, receipt)
            outcomes.append((receipt, status, proof))
            if proof.get("stop_reason", {}).get("code") in ("AUTH_REQUIRED", "CAPTCHA_REQUIRED", "RATE_LIMITED"):
                break
        with _write(self, account_id, actor) as db:
            batch = _scoped_row(db, Batch, account_id, batch_id)
            for receipt, status, proof in outcomes:
                row = _scoped_row(db, Receipt, account_id, receipt["id"])
                reason = proof.get("stop_reason")
                if status == "AMBIGUOUS" and reason is None:
                    reason = _block("AMBIGUOUS_SUBMIT", "The effect of submission remains unresolved.")
                if status == "FAILED":
                    reason = _block("INVALID_INPUT", "Readback proved non-submission.")
                _record_readback(self, db, batch, row, actor, status, proof, reason)
            stop = outcomes[-1][2].get("stop_reason") if outcomes else None
            return _finish(self, db, batch, actor, reason=stop)
    finally:
        with _RUNNING_LOCK:
            _RUNNING.remove(key)
