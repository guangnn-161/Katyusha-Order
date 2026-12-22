from __future__ import annotations

import json
import time
import threading
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed

from sqlalchemy import and_, delete, desc, func, or_, select

from app.brain import engine
from app.db import models as M
from app.db.base import SessionLocal


def _ctx(instrument, region, delay, universe):
    return f"{instrument}|{region}|{int(delay)}|{universe}"


def _parse_ctx(key):
    instrument, region, delay, universe = key.split("|", 3)
    return instrument, region, int(delay), universe


def cached_account_options() -> list[dict]:
    """Last successfully observed BRAIN option matrix, usable during transient API failures."""
    with SessionLocal() as db:
        row = db.get(M.AccountOptionCache, "active")
        try:
            return json.loads(row.payload_json or "[]") if row else []
        except Exception:
            return []


def account_options(refresh: bool = False) -> list[dict]:
    """Prefer a fresh/cached engine result and fall back to the durable database snapshot."""
    try:
        rows = engine.get_options(refresh=refresh).get("records", [])
        if rows:
            with SessionLocal() as db:
                row = db.get(M.AccountOptionCache, "active")
                payload = json.dumps(rows)
                if row:
                    row.payload_json = payload; row.updated_at = time.time()
                else:
                    db.add(M.AccountOptionCache(key="active", payload_json=payload, updated_at=time.time()))
                db.commit()
            return rows
    except Exception:
        pass
    return cached_account_options()


def _num(v, default=0.0):
    try: return float(v if v is not None else default)
    except (TypeError, ValueError): return default


# Bumped when dataset discovery itself changes. Rev 2: no theme filter + pagination (earlier
# scans could miss whole categories). Older scans still list their datasets but are re-discovered.
DISCOVERY_REV = 2


def _full_dataset_sync_at(db, context_key: str, current_only: bool = False):
    """Newest complete, unfiltered catalog scan for a context (partial Explorer caches do not count).

    ``current_only`` ignores scans made by an older discovery revision."""
    rows = db.execute(select(M.CatalogSyncTask.updated_at, M.CatalogSyncRun.scope_json).join(
        M.CatalogSyncRun, M.CatalogSyncRun.id == M.CatalogSyncTask.run_id).where(
        M.CatalogSyncTask.kind == "datasets", M.CatalogSyncTask.context_key == context_key,
        M.CatalogSyncTask.status.in_(["complete", "empty"])).order_by(desc(M.CatalogSyncTask.updated_at))).all()
    for updated_at, raw_scope in rows:
        try: scope = json.loads(raw_scope or "{}")
        except Exception: continue
        # A global category crawl always performs a complete *dataset discovery* for the
        # context and only limits the subsequent field downloads by category.  Therefore
        # its dataset task is a valid full catalog bootstrap even when the run has selected
        # categories.  Older category runs (before this flag existed) remain partial.
        if current_only and int(scope.get("_discovery_rev") or 1) < DISCOVERY_REV:
            continue
        if (not scope.get("categories") or scope.get("_global_discovery_full_catalog")) and not _num(scope.get("coverage_min")) and not _num(scope.get("value_min")):
            return updated_at
    return None


def ingest_datasets(instrument, region, delay, universe, rows):
    now = time.time()
    rows = [r for r in (rows or []) if str(r.get("id") or "").strip()]
    ids = {str(r.get("id") or "").strip() for r in rows}
    with SessionLocal() as db:
        concepts = {x.dataset_id: x for x in db.scalars(
            select(M.DatasetConcept).where(M.DatasetConcept.dataset_id.in_(ids))).all()} if ids else {}
        availability = {x.dataset_id: x for x in db.scalars(select(M.DatasetAvailability).where(
            M.DatasetAvailability.dataset_id.in_(ids), M.DatasetAvailability.instrument == instrument,
            M.DatasetAvailability.region == region, M.DatasetAvailability.delay == int(delay),
            M.DatasetAvailability.universe == universe)).all()} if ids else {}
        for r in rows:
            did = str(r.get("id") or "").strip()
            c = concepts.get(did)
            if not c:
                c = M.DatasetConcept(dataset_id=did); db.add(c); concepts[did] = c
            c.name = str(r.get("name") or c.name or "")
            c.description = str(r.get("description") or c.description or "")
            c.category = str(r.get("category_id") or r.get("category_name") or c.category or "")
            c.subcategory = str(r.get("subcategory_id") or r.get("subcategory_name") or c.subcategory or "")
            c.last_seen = now
            a = availability.get(did)
            if not a:
                a = M.DatasetAvailability(dataset_id=did, instrument=instrument, region=region,
                    delay=int(delay), universe=universe); db.add(a); availability[did] = a
            a.coverage = _num(r.get("coverage")); a.value_score = _num(r.get("valueScore"))
            a.alpha_count = int(_num(r.get("alphaCount"))); a.available = True; a.last_verified = now
        db.commit()


def ingest_fields(instrument, region, delay, universe, dataset_id, rows):
    from app.generation.service import _field_nature
    now = time.time()
    rows = [r for r in (rows or []) if str(r.get("id") or "").strip()]
    ids = {str(r.get("id") or "").strip() for r in rows}
    with SessionLocal() as db:
        concepts = {x.field_id: x for x in db.scalars(
            select(M.FieldConcept).where(M.FieldConcept.field_id.in_(ids))).all()} if ids else {}
        availability = {x.field_id: x for x in db.scalars(select(M.FieldAvailability).where(
            M.FieldAvailability.field_id.in_(ids), M.FieldAvailability.instrument == instrument,
            M.FieldAvailability.region == region, M.FieldAvailability.delay == int(delay),
            M.FieldAvailability.universe == universe)).all()} if ids else {}
        for r in rows:
            fid = str(r.get("id") or "").strip()
            c = concepts.get(fid)
            payload = {"id": fid, "description": r.get("description", ""), "type": r.get("type", "MATRIX")}
            if not c:
                c = M.FieldConcept(field_id=fid, dataset_id=str(r.get("dataset_id") or dataset_id),
                    prefix=fid.split("_", 1)[0].lower() if "_" in fid else "general"); db.add(c); concepts[fid] = c
            c.dataset_id = str(r.get("dataset_id") or dataset_id or c.dataset_id)
            c.description = str(r.get("description") or c.description or "")
            c.type = str(r.get("type") or c.type or "MATRIX").upper(); c.nature = _field_nature(payload); c.last_seen = now
            a = availability.get(fid)
            if not a:
                a = M.FieldAvailability(field_id=fid, instrument=instrument, region=region,
                    delay=int(delay), universe=universe); db.add(a); availability[fid] = a
            a.coverage = _num(r.get("coverage")); a.date_coverage = _num(r.get("dateCoverage"))
            a.alpha_count = int(_num(r.get("alphaCount")))
            a.is_virgin = bool(r.get("is_virgin")); a.available = True; a.last_verified = now
        db.commit()



def _account_contexts(scope: dict | None = None) -> list[tuple[str, str, int, str]]:
    """Return every account-valid catalog context in a deterministic order."""
    scope = scope or {}
    records = account_options()
    instruments = set(scope.get("instruments") or [])
    regions = set(scope.get("regions") or [])
    delays = {int(x) for x in (scope.get("delays") or [])}
    universes = set(scope.get("universes") or [])
    exact = {str(x) for x in scope.get("contexts") or []}
    contexts: list[tuple[str, str, int, str]] = []
    for row in records:
        instrument = str(row.get("instrument") or "")
        region = str(row.get("region") or "")
        delay = int(row.get("delay") or 0)
        if instruments and instrument not in instruments: continue
        if regions and region not in regions: continue
        if delays and delay not in delays: continue
        for universe in row.get("universes", []) or []:
            universe = str(universe)
            if universes and universe not in universes: continue
            candidate = (instrument, region, delay, universe)
            if exact and _ctx(*candidate) not in exact: continue
            contexts.append(candidate)
    # Category-wide crawls should be reproducible regardless of the order returned by BRAIN.
    return sorted(set(contexts), key=lambda x: (x[1].casefold(), x[0].casefold(), x[2], x[3].casefold()))


def _field_sync_times(db, context_keys: list[str]) -> dict[tuple[str, str], float]:
    if not context_keys: return {}
    rows = db.execute(select(
        M.CatalogSyncTask.context_key,
        M.CatalogSyncTask.target_id,
        func.max(M.CatalogSyncTask.updated_at),
    ).where(
        M.CatalogSyncTask.kind == "fields",
        M.CatalogSyncTask.context_key.in_(context_keys),
        M.CatalogSyncTask.status.in_(["complete", "empty"]),
    ).group_by(M.CatalogSyncTask.context_key, M.CatalogSyncTask.target_id)).all()
    return {(str(key), str(target)): float(updated or 0) for key, target, updated in rows}


def _field_ids_for_dataset_context(db, context_key: str, dataset_id: str) -> set[str]:
    instrument, region, delay, universe = _parse_ctx(context_key)
    return set(str(x) for x in db.scalars(select(M.FieldAvailability.field_id).join(
        M.FieldConcept, M.FieldConcept.field_id == M.FieldAvailability.field_id).where(
        M.FieldConcept.dataset_id == str(dataset_id), M.FieldAvailability.instrument == instrument,
        M.FieldAvailability.region == region, M.FieldAvailability.delay == int(delay),
        M.FieldAvailability.universe == universe, M.FieldAvailability.available == True)).all())  # noqa: E712


def _reuse_verified_local_fields(db, run_id: int, context_key: str, dataset_id: str) -> bool:
    """Reuse only field availability that already exists for the target context and matches a completed donor.

    This never assumes two universes are equivalent. It merely repairs missing sync metadata when the exact
    target field set is already local and has previously matched a completed same-dataset field set.
    """
    target=_field_ids_for_dataset_context(db,context_key,dataset_id)
    if not target:return False
    donors=db.scalars(select(M.CatalogSyncTask).where(M.CatalogSyncTask.kind=="fields",
        M.CatalogSyncTask.target_id==str(dataset_id),M.CatalogSyncTask.status.in_(["complete","empty"]),
        M.CatalogSyncTask.context_key!=context_key).order_by(desc(M.CatalogSyncTask.updated_at)).limit(20)).all()
    for donor in donors:
        other=_field_ids_for_dataset_context(db,str(donor.context_key),dataset_id)
        if other and other==target:
            db.add(M.CatalogSyncTask(run_id=run_id,kind="fields",context_key=context_key,target_id=str(dataset_id),
                status="complete",records=len(target),attempts=0,error="reused verified local field fingerprint",updated_at=time.time()))
            return True
    return False


def plan_preview(scope: dict) -> dict:
    """Local-only estimate of incremental work before a run is created."""
    contexts=_account_contexts(scope)
    refresh=str(scope.get("refresh_mode") or "missing").lower()
    if refresh not in {"missing","verify","stale","all"}:refresh="missing"
    stale_before=time.time()-max(0,int(scope.get("stale_days",30)))*86400
    complete_contexts=0;dataset_requests=0;missing_field_requests=0;known_datasets=0
    with SessionLocal() as db:
        for c in contexts:
            key=_ctx(*c);last=_full_dataset_sync_at(db,key,current_only=True)
            fresh=last is not None and (refresh!="stale" or last>=stale_before)
            if refresh in {"all","verify"} or not fresh:dataset_requests+=1
            else:complete_contexts+=1
            if scope.get("include_fields",True):
                instrument,region,delay,universe=c
                ids=set(db.scalars(select(M.DatasetAvailability.dataset_id).where(
                    M.DatasetAvailability.instrument==instrument,M.DatasetAvailability.region==region,
                    M.DatasetAvailability.delay==delay,M.DatasetAvailability.universe==universe,
                    M.DatasetAvailability.available==True)).all())  # noqa: E712
                known_datasets+=len(ids)
                done=_field_sync_times(db,[key])
                for did in ids:
                    lastf=done.get((key,str(did)))
                    needs=(refresh=="all" or lastf is None or (refresh=="stale" and lastf<stale_before))
                    if refresh=="verify":needs=lastf is None
                    if needs:missing_field_requests+=1
    total_known=dataset_requests+missing_field_requests
    baseline=max(1,len(contexts)+known_datasets)
    return {"contexts":len(contexts),"complete_contexts":complete_contexts,"dataset_discovery_requests":dataset_requests,
        "known_missing_field_requests":missing_field_requests,"known_datasets":known_datasets,
        "known_remote_requests":total_known,"estimated_remote_work_pct":round(100*total_known/baseline,1),
        "refresh_mode":refresh,"delays":sorted({c[2] for c in contexts})}


def global_category_preview(refresh_mode: str = "missing", stale_days: int = 30, delays: list[int] | None = None) -> dict:
    """Describe the account-wide category crawl before the user commits to it.

    Exact field-request volume is unknowable until the discovery phase sees the latest datasets,
    so the preview intentionally reports a *known minimum* rather than inventing a wall-clock ETA.
    """
    refresh_mode = refresh_mode if refresh_mode in {"all", "missing", "verify", "stale"} else "missing"
    stale_days = max(0, min(int(stale_days), 3650))
    stale_before = time.time() - stale_days * 86400
    contexts = _account_contexts({"delays": list(delays or [])})
    keys = [_ctx(*c) for c in contexts]
    known: list[tuple[str, str, str]] = []  # context, dataset, category
    discovery_requests = 0
    with SessionLocal() as db:
        done_fields = _field_sync_times(db, keys)
        for c, key in zip(contexts, keys):
            last = _full_dataset_sync_at(db, key)
            fresh = last is not None and (refresh_mode != "stale" or last >= stale_before)
            if refresh_mode in {"all", "verify"} or not fresh:
                discovery_requests += 1
            rows = db.execute(select(M.DatasetAvailability.dataset_id, M.DatasetConcept.category).join(
                M.DatasetConcept, M.DatasetConcept.dataset_id == M.DatasetAvailability.dataset_id).where(
                M.DatasetAvailability.instrument == c[0], M.DatasetAvailability.region == c[1],
                M.DatasetAvailability.delay == c[2], M.DatasetAvailability.universe == c[3],
                M.DatasetAvailability.available == True)).all()  # noqa: E712
            for did, category in rows:
                known.append((key, str(did), str(category or "")))
        known_field_requests = 0
        for key, did, _ in set(known):
            last = done_fields.get((key, did))
            if refresh_mode == "all" or last is None or (refresh_mode == "stale" and last < stale_before):
                known_field_requests += 1
    category_counts = Counter(category or "Uncategorized" for _, _, category in set(known))
    category_order = sorted(category_counts, key=lambda x: (x == "Uncategorized", x.casefold()))
    known_min = discovery_requests + known_field_requests
    if known_min >= 1500: scale = "very large"
    elif known_min >= 500: scale = "large"
    elif known_min >= 150: scale = "medium"
    else: scale = "small"
    return {
        "mode": "global-category",
        "regions": len({c[1] for c in contexts}),
        "contexts": len(contexts),
        "universes": len({(c[1], c[3]) for c in contexts}),
        "delays": sorted({c[2] for c in contexts}),
        "known_categories": [{"category": cat, "dataset_contexts": category_counts[cat]} for cat in category_order],
        "known_category_count": len(category_order),
        "known_dataset_contexts": len(set((key, did) for key, did, _ in known)),
        "discovery_requests": discovery_requests,
        "known_field_requests": known_field_requests,
        "known_minimum_requests": known_min,
        "scale": scale,
        "long_running": known_min >= 150 or len(contexts) >= 8,
        "exact_total_known": False,
        "warning": (
            "This is an account-wide catalog crawl. ACE first discovers datasets in every valid region, delay, "
            "and universe, then downloads fields category by category across all regions. It may take a long time "
            "for accounts with many datasets; the exact number of field requests is only known after discovery. "
            "Adaptive and Fast modes overlap independent scopes/datasets while automatically backing off on throttling."
        ),
    }


def plan_global_category(scope: dict | None = None) -> dict:
    """Create a resumable all-region/all-universe category-ordered catalog run."""
    requested = dict(scope or {})
    selected_categories = sorted({str(x).strip() for x in requested.get("categories", []) if str(x).strip()},
                                 key=str.casefold)
    discover_only = bool(requested.get("discover_only", False))
    requested.update({
        "contexts": [], "instruments": [], "regions": [], "delays": [int(x) for x in (requested.get("delays") or [])], "universes": [],
        "categories": selected_categories,
        "include_fields": not discover_only, "discover_only": discover_only, "global_category_sync": True,
        "include_uncategorized": bool(requested.get("include_uncategorized", True)),
        "refresh_mode": requested.get("refresh_mode", "missing"),
        "stale_days": int(requested.get("stale_days", 30)),
        "sync_speed": str(requested.get("sync_speed") or "adaptive").lower(),
        "request_budget": 0,
        # Selected-category global runs still ingest the complete dataset index in every
        # account-valid context.  Only field tasks are category-filtered.  This is what lets
        # Data Explorer trust/use a region that had no catalog before the category crawl.
        "_global_discovery_full_catalog": True,
    })
    # Freeze the exact account-valid context matrix for reproducibility/resume. A later session
    # refresh must not silently change which regions/universes belong to this run.
    requested["_global_contexts"] = [_ctx(*c) for c in _account_contexts(requested)]
    preview = global_category_preview(requested["refresh_mode"], requested["stale_days"], requested.get("delays") or [])
    result = plan(requested)
    result["preview"] = preview
    result["mode"] = "global-category-discovery" if discover_only else "global-category-selected" if selected_categories else "global-category-all"
    result["selected_categories"] = selected_categories
    result["discover_only"] = discover_only
    return result


def _schedule_global_category_fields(db, run, scope: dict) -> tuple[int, list[str], int]:
    """After discovery, enqueue fields in category -> region -> delay -> universe order."""
    # Use the frozen all-account matrix, not just contexts that needed a dataset refresh. Otherwise a
    # mixed run (some fresh, some missing) would incorrectly omit fresh regions from category fields.
    context_keys = [str(x) for x in (scope.get("_global_contexts") or [])]
    if not context_keys:
        context_keys = [_ctx(*c) for c in _account_contexts(scope)]
    refresh_mode = scope.get("refresh_mode", "missing")
    stale_before = time.time() - max(0, int(scope.get("stale_days", 30))) * 86400
    done_fields = _field_sync_times(db, context_keys)
    existing = set(db.execute(select(M.CatalogSyncTask.context_key, M.CatalogSyncTask.target_id).where(
        M.CatalogSyncTask.run_id == run.id, M.CatalogSyncTask.kind == "fields")).all())
    include_uncategorized = bool(scope.get("include_uncategorized", True))
    selected_categories = {str(x).strip().casefold() for x in scope.get("categories", []) if str(x).strip()}
    candidates: list[tuple[str, str, str, int, str, str, str]] = []
    all_available: list[tuple[str, str, str]] = []
    # category sort key, region, instrument, delay, universe, dataset id, context key
    for key in context_keys:
        instrument, region, delay, universe = _parse_ctx(key)
        rows = db.execute(select(M.DatasetAvailability.dataset_id, M.DatasetConcept.category).join(
            M.DatasetConcept, M.DatasetConcept.dataset_id == M.DatasetAvailability.dataset_id).where(
            M.DatasetAvailability.instrument == instrument, M.DatasetAvailability.region == region,
            M.DatasetAvailability.delay == delay, M.DatasetAvailability.universe == universe,
            M.DatasetAvailability.available == True)).all()  # noqa: E712
        for did, raw_category in rows:
            did = str(did or "").strip()
            if not did: continue
            category = str(raw_category or "").strip()
            if not category and not include_uncategorized: continue
            label = category or "Uncategorized"
            if selected_categories and label.casefold() not in selected_categories:
                continue
            all_available.append((label, key, did))
            if (key, did) in existing: continue
            last = done_fields.get((key, did))
            if refresh_mode in {"missing", "verify"} and last is not None: continue
            if refresh_mode == "stale" and last is not None and last >= stale_before: continue
            candidates.append((label, region, instrument, int(delay), universe, did, key))
    # Deduplicate and then enforce one stable global category ordering across every region/context.
    candidates = sorted(set(candidates), key=lambda x: (x[0] == "Uncategorized", x[0].casefold(),
        x[1].casefold(), x[2].casefold(), x[3], x[4].casefold(), x[5].casefold()))
    categories = sorted({x[0] for x in all_available}, key=lambda x: (x == "Uncategorized", x.casefold()))
    remote_candidates = 0
    for _, _, _, _, _, did, key in candidates:
        if not _reuse_verified_local_fields(db, run.id, key, did):
            db.add(M.CatalogSyncTask(run_id=run.id, kind="fields", context_key=key, target_id=did))
            remote_candidates += 1
    scope["_global_fields_planned"] = True
    scope["_global_categories"] = categories
    scope["_global_dataset_contexts"] = len(set((key, did) for _, key, did in all_available))
    run.scope_json = json.dumps(scope)
    run.updated_at = time.time()
    db.flush()
    return remote_candidates, categories, int(scope["_global_dataset_contexts"])


def plan(scope: dict) -> dict:
    contexts = _account_contexts(scope)
    global_mode = bool(scope.get("global_category_sync"))
    refresh_mode = str(scope.get("refresh_mode", "missing") or "missing").lower()
    stale_before = time.time() - max(0, int(scope.get("stale_days", 30))) * 86400
    with SessionLocal() as db:
        # Zero means run until every task in the selected scope is complete. Older
        # clients may still send a ceiling; it is deliberately ignored.
        run = M.CatalogSyncRun(scope_json=json.dumps(scope), request_budget=0)
        db.add(run); db.flush()
        scheduled = 0
        for c in contexts:
            key = _ctx(*c); last = _full_dataset_sync_at(db, key, current_only=True)
            dataset_fresh = last is not None and (refresh_mode != "stale" or last >= stale_before)
            if refresh_mode in {"missing", "stale"} and dataset_fresh:
                if global_mode:
                    # The global workflow intentionally waits until every region has been discovered, then
                    # enqueues fields in one category-first order across the entire account.
                    continue
                if scope.get("include_fields", True):
                    instrument, region, delay, universe = c
                    ids = set(db.scalars(select(M.DatasetAvailability.dataset_id).where(
                        M.DatasetAvailability.instrument == instrument, M.DatasetAvailability.region == region,
                        M.DatasetAvailability.delay == delay, M.DatasetAvailability.universe == universe)).all())
                    done_rows = db.execute(select(M.CatalogSyncTask.target_id, func.max(M.CatalogSyncTask.updated_at)).where(
                        M.CatalogSyncTask.kind == "fields", M.CatalogSyncTask.context_key == key,
                        M.CatalogSyncTask.status.in_(["complete", "empty"])).group_by(M.CatalogSyncTask.target_id)).all()
                    done = {target for target, updated in done_rows if refresh_mode == "missing" or updated >= stale_before}
                    for did in sorted(ids - done):
                        if not _reuse_verified_local_fields(db, run.id, key, str(did)):
                            db.add(M.CatalogSyncTask(run_id=run.id, kind="fields", context_key=key, target_id=did)); scheduled += 1
                continue
            db.add(M.CatalogSyncTask(run_id=run.id, kind="datasets", context_key=key)); scheduled += 1
        db.commit(); rid = run.id
    return {"run_id": rid, "contexts": len(contexts), "initial_requests": scheduled,
            "field_requests": "created after datasets are discovered", "budget": 0, "continuous": True}


def _field_rows(df, limit=100000):
    if df is None or getattr(df, "empty", True): return []
    cols = [c for c in ["id", "description", "type", "alphaCount", "dateCoverage", "coverage", "is_virgin", "dataset_id"] if c in df.columns]
    return engine._json_safe(df[cols].head(limit).to_dict(orient="records"))


def _sync_speed_state(scope: dict) -> tuple[str, int, int]:
    """Return (mode, effective_workers, configured_max).

    The catalog is network-bound. A very small bounded worker pool removes unnecessary serial
    waiting without turning an account-wide crawl into an unbounded request storm. Adaptive and
    fast modes automatically reduce concurrency when BRAIN starts throttling or becoming unstable.
    """
    mode = str(scope.get("sync_speed") or "adaptive").lower()
    if mode not in {"safe", "adaptive", "fast"}:
        mode = "adaptive"
    initial, ceiling = {"safe": (1, 1), "adaptive": (3, 4), "fast": (5, 6)}[mode]
    try:
        effective = int(scope.get("_effective_workers") or initial)
    except (TypeError, ValueError):
        effective = initial
    return mode, max(1, min(effective, ceiling)), ceiling


def _catalog_backoff_error(error: str) -> bool:
    text = str(error or "").casefold()
    return any(x in text for x in ("rate-limit", "rate limit", "too many requests", "temporar",
                                    "timed out", "timeout", "capacity recovers", "try again"))


def _update_sync_speed(scope: dict, errors: list[str]) -> None:
    mode, current, ceiling = _sync_speed_state(scope)
    if mode == "safe":
        scope["_effective_workers"] = 1
        return
    backoff = any(_catalog_backoff_error(x) for x in errors)
    clean = int(scope.get("_clean_parallel_batches") or 0)
    if backoff:
        scope["_effective_workers"] = max(1, current // 2)
        scope["_clean_parallel_batches"] = 0
        scope["_rate_limit_backoffs"] = int(scope.get("_rate_limit_backoffs") or 0) + 1
    else:
        clean += 1
        if clean >= 5 and current < ceiling:
            current += 1
            clean = 0
        scope["_effective_workers"] = current
        scope["_clean_parallel_batches"] = clean


_REMOTE_DEDUP_LOCK = threading.Lock()
_REMOTE_INFLIGHT: dict[tuple, Future] = {}


def _coalesced_remote(key: tuple, fetcher) -> tuple[dict, bool]:
    """Share one HTTP call among identical requests that overlap in time.

    The shared value contains only network payload, never run/task IDs, so every waiting task can
    persist the same response under its own run safely. Completed calls are not cached here; durable
    catalog tables remain the cache and Incremental planning decides whether a later call is needed.
    """
    with _REMOTE_DEDUP_LOCK:
        future = _REMOTE_INFLIGHT.get(key)
        owner = future is None
        if owner:
            future = Future()
            _REMOTE_INFLIGHT[key] = future
    assert future is not None
    if owner:
        try:
            future.set_result(fetcher())
        except BaseException as exc:  # preserve exact failure for every waiter
            future.set_exception(exc)
        finally:
            with _REMOTE_DEDUP_LOCK:
                if _REMOTE_INFLIGHT.get(key) is future:
                    _REMOTE_INFLIGHT.pop(key, None)
    return future.result(), not owner


REUSE_MARK = "reused:"   # task.error prefix: field list verified by count against another universe


def _primary_contexts(db) -> set[str]:
    """Per instrument/region/delay, the universe with the most datasets (field lists are fetched there first)."""
    rows = db.execute(select(M.DatasetAvailability.instrument, M.DatasetAvailability.region, M.DatasetAvailability.delay,
        M.DatasetAvailability.universe, func.count()).where(M.DatasetAvailability.available == True)  # noqa: E712
        .group_by(M.DatasetAvailability.instrument, M.DatasetAvailability.region, M.DatasetAvailability.delay,
                  M.DatasetAvailability.universe)).all()
    best: dict[tuple, tuple] = {}
    for instrument, region, delay, universe, n in rows:
        group = (instrument, region, int(delay))
        if group not in best or (n, universe) > best[group]:
            best[group] = (n, universe)
    return {_ctx(*group, universe) for group, (_, universe) in best.items()}


def _field_donor(db, context_key: str, dataset_id: str) -> dict | None:
    """An exactly fetched field list for the same dataset in another universe of the same region/delay."""
    instrument, region, delay, universe = _parse_ctx(context_key)
    prefix = f"{instrument}|{region}|{int(delay)}|"
    tasks = db.scalars(select(M.CatalogSyncTask).where(M.CatalogSyncTask.kind == "fields",
        M.CatalogSyncTask.target_id == str(dataset_id), M.CatalogSyncTask.status == "complete",
        M.CatalogSyncTask.context_key.like(prefix + "%"), M.CatalogSyncTask.context_key != context_key)
        .order_by(desc(M.CatalogSyncTask.records), desc(M.CatalogSyncTask.updated_at))).all()
    for task in tasks:
        if str(task.error or "").startswith(REUSE_MARK):
            continue        # only donate exact downloads, never a copy of a copy
        ids = _field_ids_for_dataset_context(db, str(task.context_key), dataset_id)
        if ids:
            return {"donor_key": str(task.context_key), "donor_count": len(ids)}
    return None


def _copy_field_availability(donor_key: str, context_key: str, dataset_id: str) -> int:
    """Mirror a verified donor field list into another universe (coverage figures are the donor's)."""
    instrument, region, delay, universe = _parse_ctx(context_key)
    d_instrument, d_region, d_delay, d_universe = _parse_ctx(donor_key)
    now = time.time()
    with SessionLocal() as db:
        donors = db.scalars(select(M.FieldAvailability).join(M.FieldConcept, M.FieldConcept.field_id == M.FieldAvailability.field_id)
            .where(M.FieldConcept.dataset_id == str(dataset_id), M.FieldAvailability.instrument == d_instrument,
                   M.FieldAvailability.region == d_region, M.FieldAvailability.delay == int(d_delay),
                   M.FieldAvailability.universe == d_universe, M.FieldAvailability.available == True)).all()  # noqa: E712
        ids = [x.field_id for x in donors]
        existing = {x.field_id: x for x in db.scalars(select(M.FieldAvailability).where(
            M.FieldAvailability.field_id.in_(ids), M.FieldAvailability.instrument == instrument,
            M.FieldAvailability.region == region, M.FieldAvailability.delay == int(delay),
            M.FieldAvailability.universe == universe)).all()} if ids else {}
        for src in donors:
            a = existing.get(src.field_id)
            if not a:
                a = M.FieldAvailability(field_id=src.field_id, instrument=instrument, region=region,
                                        delay=int(delay), universe=universe); db.add(a)
            a.coverage = src.coverage; a.date_coverage = src.date_coverage; a.alpha_count = src.alpha_count
            a.is_virgin = src.is_virgin; a.available = True; a.last_verified = now
        db.commit()
    return len(donors)


def _with_donor(db, info: dict, scope: dict) -> dict:
    """Attach a reuse donor unless this run asks for exact per-universe figures."""
    if scope.get("exact_fields"):
        return info
    donor = _field_donor(db, info["key"], str(info["target"]))
    return {**info, **donor} if donor else info


def _fetch_field_remote(info: dict) -> dict:
    """Network-only part of a catalog field task, deduplicated across concurrent catalog jobs.

    With a donor (same dataset already fetched in another universe of this region/delay) one
    count request verifies the field list; equal counts reuse it instead of paging every field
    again. Different counts fall through to a full fetch.
    """
    instrument, region, delay, universe = _parse_ctx(info["key"])
    remote_key = ("fields", instrument, region, int(delay), universe, str(info["target"]), bool(info.get("donor_key")))
    def fetch():
        requests = throttled = 0
        try:
            if info.get("donor_key"):
                probe = engine.fetch_dataset_fields(info["target"], region=region, universe=universe, delay=delay,
                                                    instrument_type=instrument, count_only=True)
                requests += probe["requests"]; throttled += probe["throttled"]
                if probe["count"] == int(info.get("donor_count") or -1):
                    return {"rows": [], "reuse_from": info["donor_key"], "count": probe["count"],
                            "requests": requests, "throttled": throttled, "error": ""}
            full = engine.fetch_dataset_fields(info["target"], region=region, universe=universe, delay=delay,
                                               instrument_type=instrument)
            return {"rows": full["rows"], "count": full["count"], "requests": requests + full["requests"],
                    "throttled": throttled + full["throttled"], "error": ""}
        except Exception as exc:  # noqa: BLE001
            return {"rows": [], "error": str(exc).splitlines()[0][:500], "requests": requests, "throttled": throttled}
    payload, coalesced = _coalesced_remote(remote_key, fetch)
    return {**info, **payload, "coalesced": coalesced}


def _store_field_result(result: dict) -> int:
    """Persist one field task result (fetched rows or a verified reuse). Returns record count."""
    instrument, region, delay, universe = _parse_ctx(result["key"])
    note = ""
    if result.get("reuse_from"):
        count = _copy_field_availability(result["reuse_from"], result["key"], str(result["target"]))
        note = f"{REUSE_MARK}{_parse_ctx(result['reuse_from'])[3]} (field count {result.get('count')} verified)"
    else:
        rows = result.get("rows") or []
        ingest_fields(instrument, region, delay, universe, str(result["target"]), rows)
        count = len(rows)
    with SessionLocal() as db:
        item = db.get(M.CatalogSyncTask, result["id"]); item.status = "complete" if count else "empty"
        item.records = count; item.error = note; item.updated_at = time.time(); db.commit()
    return count


def _throttle_note(scope: dict, results: list[dict]) -> str:
    waits = sum(int(r.get("throttled") or 0) for r in results)
    scope["_requests"] = int(scope.get("_requests") or 0) + sum(int(r.get("requests") or 0) for r in results)
    scope["_reused"] = int(scope.get("_reused") or 0) + sum(1 for r in results if r.get("reuse_from"))
    if waits:
        scope["_throttled"] = int(scope.get("_throttled") or 0) + waits
        return f" · BRAIN asked us to wait {waits} time(s); honouring Retry-After"
    return ""


def _fetch_dataset_remote(info: dict, coverage_min: float, value_min: float) -> dict:
    """Network-only discovery task, deduplicated when two jobs request the exact same scope."""
    instrument, region, delay, universe = _parse_ctx(info["key"])
    remote_key = ("datasets", instrument, region, int(delay), universe, round(float(coverage_min), 8), round(float(value_min), 8))
    def fetch():
        try:
            rows = engine.get_datasets(region=region, universe=universe, delay=delay,
                instrument_type=instrument, coverage_min=coverage_min, value_min=value_min)
            return {"rows": rows, "error": ""}
        except Exception as exc:  # noqa: BLE001
            return {"rows": [], "error": str(exc).splitlines()[0][:500]}
    payload, coalesced = _coalesced_remote(remote_key, fetch)
    return {**info, **payload, "coalesced": coalesced}

def execute(run_id: int, progress, should_cancel) -> dict:
    with SessionLocal() as db:
        run = db.get(M.CatalogSyncRun, run_id)
        if not run: raise RuntimeError("No such catalog sync plan.")
        scope = json.loads(run.scope_json or "{}"); run.status = "running"; run.updated_at = time.time()
        scope["_discovery_rev"] = DISCOVERY_REV; run.scope_json = json.dumps(scope); db.commit()
    include_fields = bool(scope.get("include_fields", True)); categories = {str(x).lower() for x in scope.get("categories", [])}
    global_mode = bool(scope.get("global_category_sync"))
    coverage_min = _num(scope.get("coverage_min")); value_min = _num(scope.get("value_min"))
    while not should_cancel():
        mode, workers, _ = _sync_speed_state(scope)
        field_batch: list[dict] = []
        dataset_batch: list[dict] = []
        with SessionLocal() as db:
            run = db.get(M.CatalogSyncRun, run_id)
            window = db.scalars(select(M.CatalogSyncTask).where(M.CatalogSyncTask.run_id == run_id,
                M.CatalogSyncTask.status.in_(["pending", "retry"])).order_by(M.CatalogSyncTask.id).limit(400)).all()
            # Discovery first; then field lists for each region/delay's largest universe, so the other
            # universes can verify and reuse them with one count request instead of full paging.
            discovery = [x for x in window if x.kind == "datasets"]
            if discovery:
                pending = discovery[:max(1, workers)]
            else:
                primary = _primary_contexts(db)
                ordered = sorted(window, key=lambda x: (str(x.context_key) not in primary, x.id))
                if global_mode and ordered:
                    # Keep the category-first order of global runs: stay inside the earliest category.
                    first_cat = str(db.scalar(select(M.DatasetConcept.category).where(
                        M.DatasetConcept.dataset_id == str(window[0].target_id or ""))) or "Uncategorized")
                    targets = [str(x.target_id or "") for x in ordered]
                    cats = {str(d): str(c or "Uncategorized") for d, c in db.execute(select(
                        M.DatasetConcept.dataset_id, M.DatasetConcept.category).where(M.DatasetConcept.dataset_id.in_(targets))).all()}
                    ordered = [x for x in ordered if cats.get(str(x.target_id or ""), "Uncategorized") == first_cat] or ordered
                pending = ordered[:max(1, workers)]
            task = pending[0] if pending else None
            if not task:
                if global_mode and include_fields:
                    scheduled, discovered_categories, dataset_contexts = _schedule_global_category_fields(db, run, scope)
                    db.commit()
                    progress(total=max(1, scheduled), done=0, phase="categories",
                        message=(f"Discovery complete · {len(discovered_categories)} categories · "
                                 f"{dataset_contexts} dataset/context field downloads queued"),
                        sync_speed=mode, workers=workers)
                    if scheduled:
                        continue
                failures = db.scalar(select(func.count()).select_from(M.CatalogSyncTask).where(
                    M.CatalogSyncTask.run_id == run_id, M.CatalogSyncTask.status == "error")) or 0
                run.status = "incomplete" if failures else "complete"; run.updated_at = time.time(); db.commit(); break

            # Global discovery scopes are independent and can be overlapped safely. Discovery still
            # completes in full before global category field tasks are created.
            if task.kind == "datasets" and workers > 1:
                candidate_tasks = [x for x in pending if x.kind == "datasets"][:workers]
                for item in candidate_tasks:
                    item.status = "running"; item.attempts += 1; item.updated_at = time.time()
                    run.requests_used += 1
                    dataset_batch.append({"id": item.id, "key": item.context_key, "target": item.target_id,
                        "attempts": item.attempts})
                used = run.requests_used
                total = db.scalar(select(func.count()).select_from(M.CatalogSyncTask).where(
                    M.CatalogSyncTask.run_id == run_id)) or used
                db.commit()
            # Field downloads dominate a full-account crawl. Claim a small contiguous batch, restricted
            # to the current global category, and overlap only the remote HTTP work. DB ingestion stays
            # serialized to avoid SQLite writer contention.
            elif task.kind == "fields" and workers > 1:
                candidate_tasks = [x for x in pending if x.kind == "fields"]
                cat_map: dict[str, str] = {}
                if global_mode and candidate_tasks:
                    targets = [str(x.target_id or "") for x in candidate_tasks]
                    cat_map = {str(did): str(cat or "Uncategorized") for did, cat in db.execute(
                        select(M.DatasetConcept.dataset_id, M.DatasetConcept.category).where(
                            M.DatasetConcept.dataset_id.in_(targets))).all()}
                    first_cat = cat_map.get(str(candidate_tasks[0].target_id or ""), "Uncategorized")
                    candidate_tasks = [x for x in candidate_tasks
                        if cat_map.get(str(x.target_id or ""), "Uncategorized") == first_cat]
                for item in candidate_tasks[:workers]:
                    item.status = "running"; item.attempts += 1; item.updated_at = time.time()
                    run.requests_used += 1
                    field_batch.append(_with_donor(db, {"id": item.id, "key": item.context_key, "target": item.target_id,
                        "attempts": item.attempts, "category": cat_map.get(str(item.target_id or ""), "")}, scope))
                used = run.requests_used
                total = db.scalar(select(func.count()).select_from(M.CatalogSyncTask).where(
                    M.CatalogSyncTask.run_id == run_id)) or used
                db.commit()
            else:
                task.status = "running"; task.attempts += 1; task.updated_at = time.time()
                run.requests_used += 1; used = run.requests_used; db.commit()
                total = db.scalar(select(func.count()).select_from(M.CatalogSyncTask).where(M.CatalogSyncTask.run_id == run_id)) or used
                tid, kind, key, target = task.id, task.kind, task.context_key, task.target_id

        if dataset_batch:
            progress(total=total, done=max(0, used - len(dataset_batch)), phase="discovery", sync_speed=mode,
                workers=len(dataset_batch), message=f"Discovering {len(dataset_batch)} catalog scopes in parallel · {mode} mode")
            results: list[dict] = []
            with ThreadPoolExecutor(max_workers=len(dataset_batch), thread_name_prefix="ace-catalog-discovery") as pool:
                futures = [pool.submit(_fetch_dataset_remote, info, coverage_min, value_min) for info in dataset_batch]
                for future in as_completed(futures):
                    results.append(future.result())
            errors: list[str] = []
            for result in sorted(results, key=lambda x: int(x["id"])):
                instrument, region, delay, universe = _parse_ctx(result["key"])
                error = str(result.get("error") or "")
                if error:
                    errors.append(error)
                    with SessionLocal() as db:
                        item = db.get(M.CatalogSyncTask, result["id"]); item.status = "retry" if int(result["attempts"]) < 3 else "error"
                        item.error = error; item.updated_at = time.time(); db.commit()
                    continue
                rows = result.get("rows") or []
                if categories and not global_mode:
                    rows = [r for r in rows if str(r.get("category_id") or r.get("category_name") or "Uncategorized").casefold() in categories]
                ingest_datasets(instrument, region, delay, universe, rows)
                with SessionLocal() as db:
                    # Regional synchronization uses the same adaptive/fast discovery concurrency as
                    # global cataloging.  After each discovered scope is persisted, enqueue its field
                    # tasks exactly as the serial path would; only remote HTTP is parallel.
                    if include_fields and not global_mode:
                        context_key = str(result["key"])
                        for dataset in rows:
                            did = str(dataset.get("id") or "")
                            if not did:
                                continue
                            if scope.get("refresh_mode") in {"missing", "verify", "stale"}:
                                last = db.scalar(select(func.max(M.CatalogSyncTask.updated_at)).where(
                                    M.CatalogSyncTask.kind == "fields", M.CatalogSyncTask.context_key == context_key,
                                    M.CatalogSyncTask.target_id == did,
                                    M.CatalogSyncTask.status.in_(["complete", "empty"])))
                                stale_before = time.time() - max(0, int(scope.get("stale_days", 30))) * 86400
                                if scope.get("refresh_mode") in {"missing", "verify"} and last is not None:
                                    continue
                                if scope.get("refresh_mode") == "stale" and last is not None and last >= stale_before:
                                    continue
                            exists = db.scalar(select(M.CatalogSyncTask.id).where(
                                M.CatalogSyncTask.run_id == run_id, M.CatalogSyncTask.kind == "fields",
                                M.CatalogSyncTask.context_key == context_key, M.CatalogSyncTask.target_id == did))
                            if not exists and not _reuse_verified_local_fields(db, run_id, context_key, did):
                                db.add(M.CatalogSyncTask(run_id=run_id, kind="fields", context_key=context_key, target_id=did))
                    item = db.get(M.CatalogSyncTask, result["id"]); item.status = "complete" if rows else "empty"
                    item.records = len(rows); item.error = ""; item.updated_at = time.time(); db.commit()
            _update_sync_speed(scope, errors)
            with SessionLocal() as db:
                run = db.get(M.CatalogSyncRun, run_id); run.scope_json = json.dumps(scope); run.updated_at = time.time(); db.commit()
            _, effective, _ = _sync_speed_state(scope)
            progress(total=max(total, used), done=used, phase="discovery", sync_speed=mode, workers=effective,
                message=("Discovery batch complete" + (f" · backing off to {effective} worker(s)" if errors and effective < workers else "")))
            continue

        if field_batch:
            category_label = field_batch[0].get("category", "") if global_mode else ""
            prefix = f"{category_label} · " if category_label else ""
            progress(total=total, done=max(0, used - len(field_batch)), phase="categories" if global_mode else "fields",
                category=category_label, sync_speed=mode, workers=len(field_batch),
                message=f"{prefix}fetching {len(field_batch)} dataset(s) in parallel · {mode} mode")
            results: list[dict] = []
            with ThreadPoolExecutor(max_workers=len(field_batch), thread_name_prefix="ace-catalog") as pool:
                futures = [pool.submit(_fetch_field_remote, info) for info in field_batch]
                for future in as_completed(futures):
                    results.append(future.result())
            errors: list[str] = []
            # Apply fetched results deterministically by task id; only HTTP is concurrent.
            for result in sorted(results, key=lambda x: int(x["id"])):
                error = str(result.get("error") or "")
                if error:
                    errors.append(error)
                    with SessionLocal() as db:
                        item = db.get(M.CatalogSyncTask, result["id"]); item.status = "retry" if int(result["attempts"]) < 3 else "error"
                        item.error = error; item.updated_at = time.time(); db.commit()
                    continue
                _store_field_result(result)
            throttle = _throttle_note(scope, results)
            # Absorbed 429s are the real speed limit: treat them like rate-limit errors for back-off.
            _update_sync_speed(scope, errors + (["rate limit"] if throttle else []))
            with SessionLocal() as db:
                run = db.get(M.CatalogSyncRun, run_id); run.scope_json = json.dumps(scope); run.updated_at = time.time(); db.commit()
            _, effective, _ = _sync_speed_state(scope)
            reused = sum(1 for r in results if r.get("reuse_from"))
            progress(total=max(total, used), done=used, phase="categories" if global_mode else "fields",
                category=category_label, sync_speed=mode, workers=effective,
                message=(f"{prefix}parallel batch complete" + (f" · {reused} reused from a larger universe" if reused else "")
                         + throttle + (f" · backing off to {effective} worker(s)" if (errors or throttle) and effective < workers else "")))
            continue

        instrument, region, delay, universe = _parse_ctx(key)
        category_label = ""
        if kind == "fields" and global_mode and target:
            with SessionLocal() as db:
                category_label = str(db.scalar(select(M.DatasetConcept.category).where(M.DatasetConcept.dataset_id == target)) or "Uncategorized")
        phase = "categories" if kind == "fields" and global_mode else "discovery" if global_mode else kind
        prefix = f"{category_label} · " if category_label else ""
        progress(total=total, done=used - 1, phase=phase, category=category_label, sync_speed=mode, workers=1,
            message=f"{prefix}{kind}: {region} D{delay} {universe}{' · ' + target if target else ''}")
        try:
            if kind == "datasets":
                remote = _fetch_dataset_remote({"id": tid, "key": key, "target": target, "attempts": 1}, coverage_min, value_min)
                if remote.get("error"): raise RuntimeError(remote["error"])
                rows = remote.get("rows") or []
                if categories and not global_mode:
                    rows = [r for r in rows if str(r.get("category_id") or r.get("category_name") or "Uncategorized").casefold() in categories]
                ingest_datasets(instrument, region, delay, universe, rows)
                if include_fields and not global_mode:
                    with SessionLocal() as db:
                        for r in rows:
                            did = str(r.get("id") or "")
                            if scope.get("refresh_mode") in {"missing", "verify", "stale"}:
                                last = db.scalar(select(func.max(M.CatalogSyncTask.updated_at)).where(
                                    M.CatalogSyncTask.kind == "fields", M.CatalogSyncTask.context_key == key,
                                    M.CatalogSyncTask.target_id == did,
                                    M.CatalogSyncTask.status.in_(["complete", "empty"])))
                                stale_before = time.time() - max(0, int(scope.get("stale_days", 30))) * 86400
                                if scope.get("refresh_mode") in {"missing", "verify"} and last is not None: continue
                                if scope.get("refresh_mode") == "stale" and last is not None and last >= stale_before: continue
                            exists = db.scalar(select(M.CatalogSyncTask.id).where(M.CatalogSyncTask.run_id == run_id,
                                M.CatalogSyncTask.kind == "fields", M.CatalogSyncTask.context_key == key,
                                M.CatalogSyncTask.target_id == did))
                            if did and not exists:
                                if not _reuse_verified_local_fields(db,run_id,key,did):
                                    db.add(M.CatalogSyncTask(run_id=run_id, kind="fields", context_key=key, target_id=did))
                        db.commit()
                count = len(rows)
            else:
                with SessionLocal() as db:
                    info = _with_donor(db, {"id": tid, "key": key, "target": target, "attempts": 1}, scope)
                remote = _fetch_field_remote(info)
                if remote.get("error"): raise RuntimeError(remote["error"])
                note = _throttle_note(scope, [remote])
                _store_field_result(remote)
                if note:
                    _update_sync_speed(scope, ["rate limit"])
                    progress(message=f"fields: {region} D{delay} {universe} · {target}{note}")
            if kind == "datasets":
                with SessionLocal() as db:
                    task = db.get(M.CatalogSyncTask, tid); task.status = "complete" if count else "empty"
                    task.records = count; task.error = ""; task.updated_at = time.time(); db.commit()
        except Exception as e:
            with SessionLocal() as db:
                task = db.get(M.CatalogSyncTask, tid); task.status = "retry" if task.attempts < 3 else "error"
                task.error = str(e).splitlines()[0][:500]; task.updated_at = time.time(); db.commit()
        progress(total=max(total, used), done=used, sync_speed=mode, workers=1)
    if should_cancel():
        with SessionLocal() as db:
            run = db.get(M.CatalogSyncRun, run_id); run.status = "paused"; run.updated_at = time.time()
            db.execute(__import__('sqlalchemy').update(M.CatalogSyncTask).where(M.CatalogSyncTask.run_id == run_id,
                M.CatalogSyncTask.status == "running").values(status="retry")); db.commit()
    return run_detail(run_id)

def _latest_field_tasks(db, context_key: str, dataset_ids: list[str]) -> dict[str, M.CatalogSyncTask]:
    rows = db.scalars(select(M.CatalogSyncTask).where(M.CatalogSyncTask.kind == "fields",
        M.CatalogSyncTask.context_key == context_key, M.CatalogSyncTask.target_id.in_(dataset_ids),
        M.CatalogSyncTask.status.in_(["complete", "empty"])).order_by(desc(M.CatalogSyncTask.updated_at))).all()
    latest: dict[str, M.CatalogSyncTask] = {}
    for task in rows:
        latest.setdefault(str(task.target_id), task)
    return latest


def ensure_context(instrument: str, region: str, delay: int, universe: str, dataset_ids: list[str] | None = None,
                   exact: bool = True) -> dict:
    """Plan the smallest run that makes one Explorer context usable now.

    * datasets not yet discovered in this exact context -> one discovery request, nothing else;
    * selected datasets without fields -> fetch just those datasets;
    * with ``exact``, selected datasets whose fields were reused from another universe are
      fetched for this universe so coverage and alpha counts are exact.
    Returns {"run_id": None} when nothing needs BRAIN.
    """
    key = _ctx(instrument, region, delay, universe)
    wanted = sorted({str(x) for x in (dataset_ids or []) if str(x).strip()})
    with SessionLocal() as db:
        # An outdated scan (older discovery revision) is refreshed with one discovery request.
        discovered = _full_dataset_sync_at(db, key, current_only=True) is not None
        tasks: list[tuple[str, str]] = []
        if not discovered:
            tasks.append(("datasets", ""))
        elif wanted:
            latest = _latest_field_tasks(db, key, wanted)
            for did in wanted:
                task = latest.get(did)
                if task is None or (exact and str(task.error or "").startswith(REUSE_MARK)):
                    tasks.append(("fields", did))
        if not tasks:
            return {"run_id": None, "key": key, "fields": 0, "discovery": False}
        scope = {"contexts": [key], "instruments": [], "regions": [], "delays": [], "universes": [], "categories": [],
                 "include_fields": False, "coverage_min": 0.0, "value_min": 0.0, "request_budget": 0,
                 "refresh_mode": "missing", "stale_days": 30, "sync_speed": "adaptive",
                 "on_demand": True, "exact_fields": bool(exact)}
        run = M.CatalogSyncRun(scope_json=json.dumps(scope), request_budget=0); db.add(run); db.flush()
        for kind, did in tasks:
            db.add(M.CatalogSyncTask(run_id=run.id, kind=kind, context_key=key, target_id=did))
        db.commit(); rid = run.id
    return {"run_id": rid, "key": key, "fields": sum(1 for k, _ in tasks if k == "fields"),
            "discovery": any(k == "datasets" for k, _ in tasks)}


def run_detail(run_id):
    with SessionLocal() as db:
        run = db.get(M.CatalogSyncRun, run_id)
        if not run: return None
        counts = dict(db.execute(select(M.CatalogSyncTask.status, func.count()).where(
            M.CatalogSyncTask.run_id == run_id).group_by(M.CatalogSyncTask.status)).all())
        errors = [{"kind": x.kind, "context": x.context_key, "target": x.target_id, "error": x.error}
                  for x in db.scalars(select(M.CatalogSyncTask).where(M.CatalogSyncTask.run_id == run_id,
                    M.CatalogSyncTask.status == "error").limit(30)).all()]
        scope = json.loads(run.scope_json or "{}")
        global_summary = None
        if scope.get("global_category_sync"):
            rows = db.execute(select(M.DatasetConcept.category, M.CatalogSyncTask.status, func.count()).join(
                M.DatasetConcept, M.DatasetConcept.dataset_id == M.CatalogSyncTask.target_id).where(
                M.CatalogSyncTask.run_id == run_id, M.CatalogSyncTask.kind == "fields").group_by(
                M.DatasetConcept.category, M.CatalogSyncTask.status)).all()
            by_category: dict[str, dict[str, int]] = {}
            for raw_category, status, number in rows:
                label = str(raw_category or "Uncategorized")
                by_category.setdefault(label, {})[str(status)] = int(number)
            order = list(scope.get("_global_categories") or [])
            for label in sorted(set(by_category) - set(order), key=lambda x: (x == "Uncategorized", x.casefold())):
                order.append(label)
            category_progress = []
            current = ""
            for label in order:
                stats = by_category.get(label, {})
                total = sum(stats.values()); complete = stats.get("complete", 0) + stats.get("empty", 0)
                remaining = total - complete - stats.get("error", 0)
                if not current and remaining > 0: current = label
                category_progress.append({"category": label, "total": total, "complete": complete,
                    "error": stats.get("error", 0), "remaining": max(0, remaining)})
            dataset_active = db.scalar(select(func.count()).select_from(M.CatalogSyncTask).where(
                M.CatalogSyncTask.run_id == run_id, M.CatalogSyncTask.kind == "datasets",
                M.CatalogSyncTask.status.in_(["pending", "retry", "running"]))) or 0
            field_active = db.scalar(select(func.count()).select_from(M.CatalogSyncTask).where(
                M.CatalogSyncTask.run_id == run_id, M.CatalogSyncTask.kind == "fields",
                M.CatalogSyncTask.status.in_(["pending", "retry", "running"]))) or 0
            phase = "discovery" if dataset_active else "categories" if field_active else run.status
            speed_mode, effective_workers, configured_max = _sync_speed_state(scope)
            global_summary = {"phase": phase, "current_category": current, "categories": category_progress,
                "category_order": order, "dataset_contexts": int(scope.get("_global_dataset_contexts") or 0),
                "selected_categories": list(scope.get("categories") or []),
                "discover_only": bool(scope.get("discover_only", False)),
                "fetch_mode": "discovery" if scope.get("discover_only") else "selected" if scope.get("categories") else "all",
                "sync_speed": speed_mode, "effective_workers": effective_workers, "configured_max_workers": configured_max,
                "rate_limit_backoffs": int(scope.get("_rate_limit_backoffs") or 0)}
        return {"id": run.id, "status": run.status, "created_at": run.created_at,
                "scope": scope, "budget": run.request_budget,
                "requests_used": run.requests_used, "tasks": counts, "errors": errors,
                "global_category": global_summary}


def list_runs(limit=30):
    with SessionLocal() as db:
        ids = db.scalars(select(M.CatalogSyncRun.id).order_by(desc(M.CatalogSyncRun.created_at)).limit(limit)).all()
    return [run_detail(x) for x in ids]


def resume(run_id: int, additional_requests: int = 0, retry_errors: bool = True):
    with SessionLocal() as db:
        run = db.get(M.CatalogSyncRun, run_id)
        if not run: return False
        run.request_budget = 0; run.status = "planned"; run.updated_at = time.time()
        if retry_errors:
            db.execute(__import__('sqlalchemy').update(M.CatalogSyncTask).where(
                M.CatalogSyncTask.run_id == run_id, M.CatalogSyncTask.status == "error").values(status="retry", error=""))
        db.commit(); return True


def health():
    with SessionLocal() as db:
        ds = db.scalar(select(func.count()).select_from(M.DatasetConcept)) or 0
        da = db.scalar(select(func.count()).select_from(M.DatasetAvailability)) or 0
        fs = db.scalar(select(func.count()).select_from(M.FieldConcept)) or 0
        fa = db.scalar(select(func.count()).select_from(M.FieldAvailability)) or 0
        regions = db.scalar(select(func.count(func.distinct(M.DatasetAvailability.region)))) or 0
        contexts = db.scalar(select(func.count()).select_from(select(M.DatasetAvailability.instrument,
            M.DatasetAvailability.region, M.DatasetAvailability.delay, M.DatasetAvailability.universe).distinct().subquery())) or 0
        cats = [{"category": c, "datasets": n} for c, n in db.execute(select(M.DatasetConcept.category, func.count())
            .where(M.DatasetConcept.category != "").group_by(M.DatasetConcept.category).order_by(desc(func.count()))).all()]
        d01 = db.scalar(select(func.count()).select_from(select(M.FieldAvailability.field_id, M.FieldAvailability.region,
            M.FieldAvailability.universe).where(M.FieldAvailability.delay.in_([0, 1])).group_by(M.FieldAvailability.field_id,
            M.FieldAvailability.region, M.FieldAvailability.universe).having(func.count(func.distinct(M.FieldAvailability.delay)) == 2).subquery())) or 0
        stale_before = time.time() - 30 * 86400
        stale_ds = db.scalar(select(func.count()).select_from(M.DatasetAvailability).where(M.DatasetAvailability.last_verified < stale_before)) or 0
        stale_fs = db.scalar(select(func.count()).select_from(M.FieldAvailability).where(M.FieldAvailability.last_verified < stale_before)) or 0
    return {"dataset_concepts": ds, "dataset_availability": da, "field_concepts": fs,
            "field_availability": fa, "regions": regions, "contexts": contexts, "d0_d1_fields": d01,
            "stale_datasets_30d": stale_ds, "stale_fields_30d": stale_fs, "categories": cats}


def context_status(instrument, region, delay, universe, dataset_ids=None) -> dict:
    """Authoritative completeness for one exact BRAIN scope.

    Availability rows are only a cache; they never prove that a complete crawl finished.
    Explorer uses this status as its gate so partial and failed downloads cannot look complete.
    """
    key = _ctx(instrument, region, delay, universe)
    wanted = {str(x) for x in (dataset_ids or []) if str(x)}
    with SessionLocal() as db:
        dataset_at = _full_dataset_sync_at(db, key)
        discovery_current = _full_dataset_sync_at(db, key, current_only=True) is not None
        available_ids = set(db.scalars(select(M.DatasetAvailability.dataset_id).where(
            M.DatasetAvailability.instrument == instrument, M.DatasetAvailability.region == region,
            M.DatasetAvailability.delay == int(delay), M.DatasetAvailability.universe == universe,
            M.DatasetAvailability.available == True)).all())  # noqa: E712
        field_done = set(db.scalars(select(M.CatalogSyncTask.target_id).where(
            M.CatalogSyncTask.kind == "fields", M.CatalogSyncTask.context_key == key,
            M.CatalogSyncTask.status.in_(["complete", "empty"]))).all())
        latest = {}; task_rows = db.scalars(select(M.CatalogSyncTask).where(
            M.CatalogSyncTask.context_key == key).order_by(desc(M.CatalogSyncTask.updated_at))).all()
        for task in task_rows: latest.setdefault((task.kind, task.target_id), task)
        errors = [{"kind": x.kind, "target": x.target_id, "error": x.error}
                  for x in latest.values() if x.status == "error"][:20]
    required = wanted or available_ids
    missing_fields = sorted(required - field_done) if dataset_at is not None else sorted(required)
    return {"key": key, "instrument": instrument, "region": region, "delay": int(delay),
            "universe": universe, "datasets_ready": dataset_at is not None, "discovery_current": discovery_current,
            "fields_ready": dataset_at is not None and not missing_fields,
            "dataset_count": len(available_ids), "field_dataset_count": len(field_done),
            "missing_field_datasets": missing_fields, "errors": errors,
            "last_complete": dataset_at or 0}


def fields_status(instrument, region, delay, universe, dataset_ids) -> dict:
    """Light readiness check for mounting specific datasets (one indexed query, not the whole context)."""
    key = _ctx(instrument, region, delay, universe)
    wanted = sorted({str(x) for x in (dataset_ids or []) if str(x)})
    with SessionLocal() as db:
        discovered = _full_dataset_sync_at(db, key) is not None
        done = set(db.scalars(select(M.CatalogSyncTask.target_id).where(
            M.CatalogSyncTask.kind == "fields", M.CatalogSyncTask.context_key == key,
            M.CatalogSyncTask.target_id.in_(wanted), M.CatalogSyncTask.status.in_(["complete", "empty"]))).all()) if wanted else set()
    missing = [d for d in wanted if d not in done]
    return {"key": key, "datasets_ready": discovered, "fields_ready": discovered and not missing,
            "missing_field_datasets": missing}


def scope_matrix() -> dict:
    """Every account-valid context, annotated with durable local completeness."""
    records = account_options()
    contexts = []
    for row in records:
        for universe in row.get("universes", []):
            contexts.append(context_status(row["instrument"], row["region"], int(row["delay"]), universe))
    by_region = {}
    for item in contexts:
        group = by_region.setdefault(item["region"], {"region": item["region"], "instrument": item["instrument"],
            "contexts": [], "ready": 0, "incomplete": 0, "failed": 0})
        group["contexts"].append(item)
        group["ready" if item["datasets_ready"] and item["fields_ready"] else "incomplete"] += 1
        if item["errors"]: group["failed"] += 1
    return {"regions": sorted(by_region.values(), key=lambda x: x["region"]), "contexts": contexts}


def local_datasets(instrument, region, delay, universe, category="", search=""):
    with SessionLocal() as db:
        q = select(M.DatasetConcept, M.DatasetAvailability).join(M.DatasetAvailability,
            M.DatasetAvailability.dataset_id == M.DatasetConcept.dataset_id).where(
            M.DatasetAvailability.instrument == instrument, M.DatasetAvailability.region == region,
            M.DatasetAvailability.delay == int(delay), M.DatasetAvailability.universe == universe)
        if category: q = q.where(M.DatasetConcept.category == category)
        if search:
            like = f"%{search}%"; q = q.where(or_(M.DatasetConcept.dataset_id.ilike(like), M.DatasetConcept.name.ilike(like), M.DatasetConcept.description.ilike(like)))
        rows = db.execute(q.order_by(desc(M.DatasetAvailability.value_score))).all()
        dataset_ids = [c.dataset_id for c, _ in rows]
        ready_ids = set()
        if dataset_ids:
            ready_ids = set(db.scalars(select(M.FieldConcept.dataset_id).join(
                M.FieldAvailability, M.FieldAvailability.field_id == M.FieldConcept.field_id).where(
                M.FieldConcept.dataset_id.in_(dataset_ids),
                M.FieldAvailability.instrument == instrument, M.FieldAvailability.region == region,
                M.FieldAvailability.delay == int(delay), M.FieldAvailability.universe == universe
            ).distinct()).all())
            latest = _latest_field_tasks(db, _ctx(instrument, region, delay, universe), dataset_ids)
            inferred = {d for d, t in latest.items() if str(t.error or "").startswith(REUSE_MARK)}
        else:
            inferred = set()
    # "inferred": the field list was verified by count against a larger universe of this
    # region/delay; coverage and alpha counts are that universe's until fetched here.
    return [{"id": c.dataset_id, "name": c.name, "description": c.description, "category_id": c.category,
        "coverage": a.coverage, "valueScore": a.value_score, "alphaCount": a.alpha_count,
        "last_verified": a.last_verified, "fields_ready": c.dataset_id in ready_ids,
        "field_status": ("inferred" if c.dataset_id in inferred else "ready") if c.dataset_id in ready_ids else "missing"}
        for c, a in rows]


def local_fields(dataset_ids, instrument, region, delay, universe, search="", data_type="ALL", field_ids=None, limit: int = 20000, offset: int = 0):
    with SessionLocal() as db:
        q = select(M.FieldConcept, M.FieldAvailability, M.DatasetConcept).join(M.FieldAvailability,
            M.FieldAvailability.field_id == M.FieldConcept.field_id).where(
            M.FieldAvailability.instrument == instrument, M.FieldAvailability.region == region,
            M.FieldAvailability.delay == int(delay), M.FieldAvailability.universe == universe).outerjoin(
            M.DatasetConcept, M.DatasetConcept.dataset_id == M.FieldConcept.dataset_id)
        if dataset_ids: q = q.where(M.FieldConcept.dataset_id.in_(dataset_ids))
        if field_ids: q = q.where(M.FieldConcept.field_id.in_(field_ids))
        if data_type != "ALL": q = q.where(M.FieldConcept.type == data_type.upper())
        if search:
            like = f"%{search}%"; q = q.where(or_(M.FieldConcept.field_id.ilike(like), M.FieldConcept.description.ilike(like)))
        lim = max(1, min(int(limit or 20000), 20000))
        off = max(0, int(offset or 0))
        rows = db.execute(q.offset(off).limit(lim)).all()
    return [{"id": c.field_id, "dataset_id": c.dataset_id, "description": c.description, "type": c.type,
        "prefix": c.prefix, "nature": c.nature, "coverage": a.coverage,
        "dateCoverage": a.date_coverage, "alphaCount": a.alpha_count,
        "is_virgin": a.is_virgin, "last_verified": a.last_verified,
        "category": (d.category if d else "")} for c, a, d in rows]


def compatible_fields(field_id, instrument, region, delay, universe, policy="semantic", limit=100):
    base_rows = local_fields([], instrument, region, delay, universe)
    base = next((x for x in base_rows if x["id"] == field_id), None)
    if not base: return []
    from app.knowledge.service import _tokens, _cosine
    out = []
    for x in base_rows:
        if x["id"] == field_id or x["type"] != base["type"]: continue
        score = _cosine(_tokens(base["description"]), _tokens(x["description"]))
        same_ds = x["dataset_id"] == base["dataset_id"]
        if policy == "same_dataset" and not same_ds: continue
        if policy == "semantic" and score < .25: continue
        out.append({**x, "compatibility": round(score, 3), "reason": "same dataset" if same_ds else "description similarity"})
    return sorted(out, key=lambda x: (-x["compatibility"], x["alphaCount"]))[:limit]


def match_hypothesis(text, instrument, region, delay, universe, limit=100):
    from app.knowledge.service import _tokens, _cosine
    target = _tokens(text)
    rows = local_fields([], instrument, region, delay, universe)
    out = [{**x, "match": round(_cosine(target, _tokens(x["description"], x["nature"])), 3)} for x in rows]
    return sorted([x for x in out if x["match"] > 0], key=lambda x: (-x["match"], x["alphaCount"]))[:limit]


def export_catalog():
    return {"format": "ace-catalog/v1", "exported_at": time.time(), "health": health(),
            "datasets": local_datasets_export(), "fields": local_fields_export()}


def import_catalog(payload: dict) -> dict:
    """Merge an ACE catalog backup into the local database without deleting newer local rows."""
    if payload.get("format") != "ace-catalog/v1":
        raise ValueError("Unsupported catalog backup format.")
    created = Counter()
    with SessionLocal() as db:
        for row in payload.get("datasets", {}).get("concepts", []):
            key = str(row.get("dataset_id") or "").strip()
            if not key: continue
            obj = db.get(M.DatasetConcept, key) or M.DatasetConcept(dataset_id=key)
            for name in ("name", "description", "category", "subcategory"):
                if row.get(name) is not None: setattr(obj, name, str(row[name]))
            db.add(obj); created["dataset_concepts"] += 1
        for row in payload.get("fields", {}).get("concepts", []):
            key = str(row.get("field_id") or "").strip()
            if not key: continue
            obj = db.get(M.FieldConcept, key) or M.FieldConcept(field_id=key, dataset_id=str(row.get("dataset_id") or ""))
            for name in ("dataset_id", "description", "type", "prefix", "nature"):
                if row.get(name) is not None: setattr(obj, name, str(row[name]))
            db.add(obj); created["field_concepts"] += 1
        db.flush()
        availability_specs = [
            (payload.get("datasets", {}).get("availability", []), M.DatasetAvailability, "dataset_id",
             ("coverage", "value_score", "alpha_count", "last_verified"), "dataset_availability"),
            (payload.get("fields", {}).get("availability", []), M.FieldAvailability, "field_id",
             ("coverage", "date_coverage", "alpha_count", "is_virgin", "last_verified"), "field_availability"),
        ]
        for rows, model, id_name, attrs, counter_name in availability_specs:
            for row in rows:
                key = str(row.get(id_name) or "").strip()
                if not key: continue
                q = select(model).where(getattr(model, id_name) == key,
                    model.instrument == str(row.get("instrument") or "EQUITY"),
                    model.region == str(row.get("region") or ""), model.delay == int(row.get("delay", 1)),
                    model.universe == str(row.get("universe") or ""))
                obj = db.scalar(q) or model(**{id_name: key, "instrument": str(row.get("instrument") or "EQUITY"),
                    "region": str(row.get("region") or ""), "delay": int(row.get("delay", 1)),
                    "universe": str(row.get("universe") or "")})
                for name in attrs:
                    if row.get(name) is not None: setattr(obj, name, row[name])
                db.add(obj); created[counter_name] += 1
        db.commit()
    return {"merged": dict(created), "health": health()}


def graph(limit: int = 500) -> dict:
    """Return a bounded local dataset→field graph for research and future knowledge algorithms."""
    limit = max(1, min(int(limit), 5000))
    with SessionLocal() as db:
        datasets = db.scalars(select(M.DatasetConcept).limit(limit)).all()
        remaining = max(0, limit - len(datasets))
        fields = db.scalars(select(M.FieldConcept).limit(remaining)).all()
    nodes = ([{"id": f"dataset:{x.dataset_id}", "kind": "dataset", "label": x.name or x.dataset_id,
               "category": x.category, "description": x.description} for x in datasets] +
             [{"id": f"field:{x.field_id}", "kind": "field", "label": x.field_id,
               "type": x.type, "nature": x.nature, "description": x.description} for x in fields])
    ds_ids = {x.dataset_id for x in datasets}
    edges = [{"source": f"dataset:{x.dataset_id}", "target": f"field:{x.field_id}", "kind": "contains"}
             for x in fields if x.dataset_id in ds_ids]
    return {"nodes": nodes, "edges": edges, "truncated": len(nodes) >= limit}


def reset_catalog() -> dict:
    """Clear only the local metadata catalog and its sync history; research and results remain."""
    with SessionLocal() as db:
        counts = {"fields": db.scalar(select(func.count()).select_from(M.FieldConcept)) or 0,
                  "datasets": db.scalar(select(func.count()).select_from(M.DatasetConcept)) or 0}
        for model in (M.CatalogSyncTask, M.CatalogSyncRun, M.FieldAvailability, M.FieldConcept,
                      M.DatasetAvailability, M.DatasetConcept):
            db.execute(delete(model))
        db.commit()
    return {"deleted": counts, "health": health()}


def local_datasets_export():
    with SessionLocal() as db:
        concepts = [{k: getattr(x, k) for k in ("dataset_id", "name", "description", "category", "subcategory")}
                    for x in db.scalars(select(M.DatasetConcept)).all()]
        availability = [{k: getattr(x, k) for k in ("dataset_id", "instrument", "region", "delay", "universe", "coverage", "value_score", "alpha_count", "last_verified")}
                        for x in db.scalars(select(M.DatasetAvailability)).all()]
    return {"concepts": concepts, "availability": availability}


def local_fields_export():
    with SessionLocal() as db:
        concepts = [{k: getattr(x, k) for k in ("field_id", "dataset_id", "description", "type", "prefix", "nature")}
                    for x in db.scalars(select(M.FieldConcept)).all()]
        availability = [{k: getattr(x, k) for k in ("field_id", "instrument", "region", "delay", "universe", "coverage", "date_coverage", "alpha_count", "is_virgin", "last_verified")}
                        for x in db.scalars(select(M.FieldAvailability)).all()]
    return {"concepts": concepts, "availability": availability}

# ── research intelligence ──────────────────────────────────────────────────────────

def _semantic_tokens(text: str) -> dict[str, float]:
    import re, math
    words=re.findall(r"[a-z0-9_]+",(text or "").lower())
    stop={"the","a","an","of","and","or","for","to","in","on","by","with","is","are","data","field","value"}
    out={}
    for w in words:
        if len(w)>1 and w not in stop: out[w]=out.get(w,0.0)+1.0
    # Character trigrams make local retrieval robust to naming/description morphology without ML deps.
    compact=" ".join(w for w in words if len(w)>2 and w not in stop)
    for token in compact.split():
        if len(token)>=5:
            for i in range(len(token)-2): out["#"+token[i:i+3]]=out.get("#"+token[i:i+3],0.0)+0.25
    norm=math.sqrt(sum(v*v for v in out.values())) or 1.0
    return {k:v/norm for k,v in out.items()}


def _semantic_cos(a: dict[str,float], b: dict[str,float]) -> float:
    if len(a)>len(b): a,b=b,a
    return sum(v*b.get(k,0.0) for k,v in a.items())


def semantic_fields(query: str, instrument="EQUITY", region="USA", delay=1, universe="TOP3000", limit=30) -> list[dict]:
    """Dependency-free local semantic retrieval over the complete catalog, availability filtered."""
    qv=_semantic_tokens(query)
    if not qv:return []
    with SessionLocal() as db:
        rows=db.execute(select(M.FieldConcept,M.FieldAvailability).join(
            M.FieldAvailability,M.FieldAvailability.field_id==M.FieldConcept.field_id).where(
                M.FieldAvailability.instrument==instrument,M.FieldAvailability.region==region,
                M.FieldAvailability.delay==int(delay),M.FieldAvailability.universe==universe,
                M.FieldAvailability.available==True)).all()  # noqa: E712
    scored=[]
    for concept,av in rows:
        score=_semantic_cos(qv,_semantic_tokens(" ".join([concept.field_id,concept.description,concept.type,concept.nature,concept.dataset_id])))
        if score<=0:continue
        scored.append({"field_id":concept.field_id,"dataset_id":concept.dataset_id,"description":concept.description,
                       "type":concept.type,"nature":concept.nature,"score":round(score,4),
                       "coverage":av.coverage,"date_coverage":av.date_coverage,"alpha_count":av.alpha_count,"is_virgin":av.is_virgin})
    scored.sort(key=lambda x:(-x["score"],-float(x.get("coverage") or 0)))
    return scored[:max(1,min(int(limit),200))]


def _expr_field_ids(expression: str, known: set[str]) -> list[str]:
    import re
    toks=set(re.findall(r"\b[A-Za-z_]\w*\b",expression or ""))
    return sorted(toks & known)


def field_outcomes(*, region: str="", delay: int|None=None, universe: str="", limit: int=200) -> dict:
    """Empirical field and co-field outcomes with Beta/shrinkage estimates.

    This is association evidence only; callers must not interpret it as causal attribution.
    """
    with SessionLocal() as db:
        known={x[0] for x in db.query(M.FieldConcept.field_id).all()}
        q=select(M.SimResult)
        if region:q=q.where(M.SimResult.region==region)
        if delay is not None:q=q.where(M.SimResult.delay==int(delay))
        if universe:q=q.where(M.SimResult.universe==universe)
        rows=db.scalars(q.order_by(M.SimResult.created_at.desc()).limit(50000)).all()
    stats={}; pairs={}
    for r in rows:
        fids=_expr_field_ids(r.expression,known)
        fit=float(r.fitness) if r.fitness is not None else None
        for f in fids:
            d=stats.setdefault(f,{"n":0,"pass":0,"fitness_sum":0.0,"fitness_n":0,"sharpe_sum":0.0,"sharpe_n":0})
            d["n"]+=1;d["pass"]+=int(bool(r.passed_gate))
            if fit is not None:d["fitness_sum"]+=fit;d["fitness_n"]+=1
            if r.sharpe is not None:d["sharpe_sum"]+=float(r.sharpe);d["sharpe_n"]+=1
        for i in range(len(fids)):
            for j in range(i+1,len(fids)):
                k=(fids[i],fids[j]);d=pairs.setdefault(k,{"n":0,"pass":0,"fitness_sum":0.0,"fitness_n":0})
                d["n"]+=1;d["pass"]+=int(bool(r.passed_gate))
                if fit is not None:d["fitness_sum"]+=fit;d["fitness_n"]+=1
    total_n=sum(d["n"] for d in stats.values());total_p=sum(d["pass"] for d in stats.values())
    prior_rate=(total_p+2)/(total_n+20) if total_n else 0.1
    prior_strength=12.0
    fields=[]
    for f,d in stats.items():
        post=(d["pass"]+prior_rate*prior_strength)/(d["n"]+prior_strength)
        fields.append({"field_id":f,"n":d["n"],"passes":d["pass"],"raw_pass_rate":d["pass"]/d["n"] if d["n"] else 0.0,
                       "shrunk_pass_rate":post,"mean_fitness":d["fitness_sum"]/d["fitness_n"] if d["fitness_n"] else None,
                       "mean_sharpe":d["sharpe_sum"]/d["sharpe_n"] if d["sharpe_n"] else None})
    fields.sort(key=lambda x:(-x["shrunk_pass_rate"],-x["n"]))
    pair_rows=[]
    for (a,b),d in pairs.items():
        post=(d["pass"]+prior_rate*prior_strength)/(d["n"]+prior_strength)
        pair_rows.append({"fields":[a,b],"n":d["n"],"passes":d["pass"],"shrunk_pass_rate":post,
                          "mean_fitness":d["fitness_sum"]/d["fitness_n"] if d["fitness_n"] else None})
    pair_rows.sort(key=lambda x:(-x["shrunk_pass_rate"],-x["n"]))
    return {"notice":"descriptive association, not causal field attribution","prior_pass_rate":prior_rate,
            "fields":fields[:max(1,min(limit,1000))],"cofields":pair_rows[:max(1,min(limit,1000))],"simulations":len(rows)}
