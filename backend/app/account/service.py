from __future__ import annotations

import calendar
import json
import re
import time
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import quote

from sqlalchemy import desc, func, select

from app.brain import engine
from app.db import models as M
from app.db.base import SessionLocal, init_db
from app.core.config import get_settings

_CAPS_FILE = get_settings().data_dir / "account-usage-capabilities.json"


def _quarter_bounds(label: str) -> tuple[datetime, datetime]:
    if label.upper() in {"ALL", "ALL-TIME", "ALL_TIME"}:
        return datetime(2000, 1, 1, tzinfo=timezone.utc), datetime.now(timezone.utc)
    m = re.fullmatch(r"(20\d{2})-Q([1-4])", label.upper())
    if not m: raise ValueError("Quarter must look like 2026-Q3.")
    year, quarter = int(m.group(1)), int(m.group(2)); month = 1 + (quarter - 1) * 3
    return datetime(year, month, 1, tzinfo=timezone.utc), datetime(year + (month + 2) // 12, (month + 2) % 12 + 1, 1, tzinfo=timezone.utc)


def _months(start: datetime, end: datetime):
    cursor = start
    while cursor < end:
        month_end = datetime(cursor.year + (cursor.month // 12), cursor.month % 12 + 1, 1, tzinfo=timezone.utc)
        yield cursor, min(month_end, end); cursor = month_end


def _expression(row: dict) -> str:
    """Best-effort expression extraction across BRAIN alpha payload variants.

    REGULAR alphas expose ``regular.code`` today, but My Alphas inventories every
    submitted alpha the account endpoint returns.  Keeping the extractor generic lets
    newer/alternate payload shapes remain visible while rerun actions are enabled only
    when a concrete expression exists.
    """
    for key in ("regular", "combo", "super", "selection"):
        block = row.get(key)
        if isinstance(block, dict):
            value = block.get("code") or block.get("expression") or block.get("formula")
            if value: return str(value)
        elif isinstance(block, str) and block.strip():
            return block
    return str(row.get("expression") or row.get("code") or "")


def _alpha_settings(row: dict) -> dict:
    raw = row.get("settings") or {}
    def first(*names, default=None):
        for name in names:
            if raw.get(name) is not None: return raw.get(name)
        return default
    return {
        "instrument": str(first("instrumentType", "instrument", default="EQUITY") or "EQUITY"),
        "region": str(first("region", default="") or ""),
        "delay": int(first("delay", default=1) or 0),
        "universe": str(first("universe", default="") or ""),
        "neutralization": str(first("neutralization", default="INDUSTRY") or "INDUSTRY"),
        "decay": int(first("decay", default=4) or 0),
        "truncation": float(first("truncation", default=.08) or 0),
        "pasteurization": str(first("pasteurization", default="ON") or "ON"),
        "nan_handling": str(first("nanHandling", "nan_handling", default="OFF") or "OFF"),
        "unit_handling": str(first("unitHandling", "unit_handling", default="VERIFY") or "VERIFY"),
        "max_trade": str(first("maxTrade", "max_trade", default="OFF") or "OFF"),
    }


def _metric(row: dict, name: str):
    block = row.get("is") or row.get("inSample") or {}
    return block.get(name) if isinstance(block, dict) else None


def _analyse(expression: str, field_ids: set[str]) -> tuple[list[str], list[str]]:
    from app.generation.service import _fields_in, _operators_in
    operators = sorted(set(_operators_in(expression)))
    fields = set(_fields_in(expression, field_ids))
    # A footprint must also recognize fields not yet present in the local catalog.
    # Function identifiers, keywords and BRAIN group identifiers are excluded; all
    # remaining identifiers are expression inputs.
    called = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", expression))
    assigned = set(re.findall(r"\b([A-Za-z_]\w*)\s*=", expression))
    names = set(re.findall(r"\b[A-Za-z_]\w*\b", expression))
    reserved = called | assigned | set(operators) | {"true","false","nan","inf","filter","rate","dense","constant",
        "industry","sector","subindustry","market","country","exchange","currency","instrument"}
    fields.update(x for x in names if x.lower() not in reserved and not x.isupper() and not x.isdigit())
    return operators, sorted(fields)


def _wanted_status(status: str, kinds: set[str]) -> bool:
    is_unsubmitted = str(status or "").upper() in {"UNSUBMITTED", "DRAFT", ""}
    return (is_unsubmitted and "unsubmitted" in kinds) or (not is_unsubmitted and "submitted" in kinds)


def _usage_metric(body, keys: tuple[str, ...]) -> dict:
    """Normalize an authoritative account-usage response without guessing values."""
    if isinstance(body, list): rows = body
    elif isinstance(body, dict):
        rows = body.get("results") or body.get("records") or body.get("items") or []
        if isinstance(rows, dict): rows = rows.get("records") or []
    else: rows = []
    items = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict):
            key = next((row.get(k) for k in keys if row.get(k) is not None), None)
            count = row.get("count", row.get("alphaCount", row.get("usageCount")))
            if key is not None: items.append({"key": str(key), "count": int(count or 0)})
    explicit = body.get("count") if isinstance(body, dict) else None
    return {"available": bool(items) or explicit is not None, "count": int(explicit if explicit is not None else len(items)), "items": items}


def sync_quarter(quarter: str, include_submitted_regular=True,
                 progress=lambda **_: None, should_cancel=lambda: False) -> dict:
    init_db(); start, end = _quarter_bounds(quarter); session = engine.require_session()
    with SessionLocal() as db:
        job = M.AccountResearchSync(quarter=quarter.upper()); db.add(job); db.commit(); sync_id = job.id
        field_rows = db.scalars(select(M.FieldConcept)).all()
        field_ids = {x.field_id for x in field_rows}; dataset_by_field = {x.field_id: x.dataset_id for x in field_rows}
    # All-time uses a single query window when the submitted pool fits below BRAIN's
    # 1,000-offset boundary. Quarter reports retain monthly windows.
    all_time = quarter.upper() in {"ALL", "ALL-TIME", "ALL_TIME"}
    windows = [(None, None)] if all_time else list(_months(start, end))
    found: dict[str, dict] = {}; total_steps = len(windows) * 2 + 4
    try:
        # Expressions are useful only for operator/field concentration. Keep this
        # enrichment tightly scoped: submitted, visible, REGULAR alphas only. No
        # draft/unsubmitted alpha is requested or stored.
        if include_submitted_regular:
            try: unsupported = set(json.loads(_CAPS_FILE.read_text(encoding="utf-8")).get("unsupported", []))
            except Exception: unsupported = set()
            for step, (lo, hi) in enumerate(windows):
                if should_cancel(): break
                for hidden_index, hidden in enumerate((False, True)):
                    try:
                        offset = 0
                        while not should_cancel():
                            tokens = ["limit=50", f"offset={offset}", "order=-dateCreated",
                        f"hidden={'true' if hidden else 'false'}",
                        "status!=UNSUBMITTED", "type=REGULAR"]
                            if lo is not None: tokens.append("dateCreated>=" + quote(lo.isoformat(), safe=""))
                            if hi is not None: tokens.append("dateCreated<" + quote(hi.isoformat(), safe=""))
                            url = f"{engine.ace.brain_api_url}/users/self/alphas?{'&'.join(tokens)}"
                            response = session.get(url, headers={"Accept": "application/json;version=4.0"}, timeout=45)
                            response.raise_for_status(); body = response.json(); rows = body.get("results") or []
                            for row in rows:
                                aid = str(row.get("id") or "")
                                status = str(row.get("status") or row.get("stage") or "")
                                alpha_type = str(row.get("type") or ("REGULAR" if row.get("regular") else "")).upper()
                                if aid and not _wanted_status(status, {"unsubmitted"}) and alpha_type == "REGULAR": found[aid] = row
                            offset += len(rows)
                            if len(rows) < 50 or offset >= int(body.get("count") or 0): break
                        progress(total=total_steps, done=step * 2 + hidden_index + 1,
                            message=f"Account metrics · {quarter} · {len(found)} submitted regular alphas")
                    except Exception:
                        # Activity and pyramid metrics remain useful when alpha-list access is
                        # unavailable for an account; do not fail the entire account sync.
                        progress(total=total_steps, done=step * 2 + hidden_index + 1, message="Submitted REGULAR enrichment unavailable; continuing with account metrics")
        def get(path, **params):
            response=session.get(f"{engine.ace.brain_api_url}{path}",params=params or None,timeout=45)
            response.raise_for_status(); return response.json() if response.content else {}
        def activity(kind):
            body=get(f"/users/self/activities/{kind}", **{"date>":start.date().isoformat()})
            outer=body.get("records") if isinstance(body,dict) else {}; values=outer.get("records") if isinstance(outer,dict) else []
            return [[str(x[0]),int(x[1])] for x in values or [] if isinstance(x,(list,tuple)) and len(x)>1 and str(x[0])<end.date().isoformat()]
        extras={}
        for extra_index, (name,loader) in enumerate({
            "simulations":lambda:activity("simulations"), "submissions":lambda:activity("submissions"),
            "pyramid_alphas":lambda:(get("/users/self/activities/pyramid-alphas",startDate=start.date().isoformat(),endDate=end.date().isoformat()).get("pyramids") or []),
            "pyramid_multipliers":lambda:(get("/users/self/activities/pyramid-multipliers").get("pyramids") or []),
        }.items()):
            try: extras[name]=loader()
            except Exception as exc: extras[name]={"unavailable":str(exc)[:300]}
            progress(total=total_steps, done=len(windows)*2+extra_index+1, message=f"Account metrics · {name.replace('_',' ')}")
        # BRAIN installations differ in which account-usage resources they expose.
        # Manual enrichment makes at most these three small requests. A 404/403 is
        # stored as unavailable; the UI never substitutes expression-derived guesses.
        usage = {}
        if include_submitted_regular:
            probes = {
                "operators": ("/users/self/activities/operators", ("operator", "id", "name")),
                "fields": ("/users/self/activities/data-fields", ("field", "fieldId", "id", "name")),
                "datasets": ("/users/self/activities/data-sets", ("dataset", "datasetId", "id", "name")),
            }
            for name, (path, keys) in probes.items():
                if name in unsupported:
                    usage[name] = {"available": False, "count": None, "items": [], "reason": "Not exposed by this BRAIN account/API."}
                    continue
                try: usage[name] = _usage_metric(get(path), keys)
                except Exception as exc:
                    usage[name] = {"available": False, "count": None, "items": [], "reason": str(exc)[:160]}
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status in {403, 404, 405}: unsupported.add(name)
            try: _CAPS_FILE.write_text(json.dumps({"unsupported": sorted(unsupported)}), encoding="utf-8")
            except Exception: pass
        extras["authoritative_usage"] = usage
        try: extras["alpha_summary"] = get("/users/self/alphas/summary")
        except Exception as exc: extras["alpha_summary"] = {"unavailable": str(exc)[:160]}
        now = time.time()
        with SessionLocal() as db:
            for aid, raw in found.items():
                expression = _expression(raw); operators, fields = _analyse(expression, field_ids)
                settings = raw.get("settings") or {}; created = raw.get("dateCreated") or raw.get("createdAt")
                try: created_ts = datetime.fromisoformat(str(created).replace("Z", "+00:00")).timestamp()
                except Exception: created_ts = 0
                metrics = {k: _metric(raw, k) for k in ("sharpe", "fitness", "turnover", "returns", "margin", "drawdown")}
                item = db.get(M.AccountAlphaSnapshot, aid) or M.AccountAlphaSnapshot(alpha_id=aid)
                item.created_at=created_ts; item.fetched_at=now; item.status=str(raw.get("status") or raw.get("stage") or "")
                item.region=str(settings.get("region") or ""); item.delay=int(settings.get("delay") or 0)
                item.universe=str(settings.get("universe") or ""); item.expression=expression
                item.operators_json=json.dumps(operators); item.fields_json=json.dumps(fields)
                item.datasets_json=json.dumps(sorted({dataset_by_field[x] for x in fields if x in dataset_by_field}))
                item.metrics_json=json.dumps(metrics); item.payload_json=json.dumps(raw); db.add(item)
            job=db.get(M.AccountResearchSync,sync_id); job.status="cancelled" if should_cancel() else "complete"
            job.fetched=len(found); job.summary_json=json.dumps(extras); job.updated_at=now; db.commit()
        return {"sync_id": sync_id, "quarter": quarter.upper(), "fetched": len(found), "cancelled": should_cancel()}
    except Exception as exc:
        with SessionLocal() as db:
            job=db.get(M.AccountResearchSync,sync_id); job.status="error"; job.error=str(exc)[:1000]; job.updated_at=time.time(); db.commit()
        raise


def report(quarter: str) -> dict:
    start, end = _quarter_bounds(quarter)
    with SessionLocal() as db:
        rows = db.scalars(select(M.AccountAlphaSnapshot).where(
            M.AccountAlphaSnapshot.created_at >= start.timestamp(), M.AccountAlphaSnapshot.created_at < end.timestamp())
            .order_by(desc(M.AccountAlphaSnapshot.created_at))).all()
        concepts = {x.dataset_id: x.category for x in db.scalars(select(M.DatasetConcept)).all()}
        syncs = db.scalars(select(M.AccountResearchSync).where(M.AccountResearchSync.quarter == quarter.upper())
            .order_by(desc(M.AccountResearchSync.created_at)).limit(10)).all()
    rows = [x for x in rows if not _wanted_status(x.status, {"unsubmitted"})]
    operators=Counter(); fields=Counter(); datasets=Counter(); categories=Counter(); regions=Counter(); status_counts=Counter(); metrics=[]
    for row in rows:
        operators.update(json.loads(row.operators_json or "[]")); fields.update(json.loads(row.fields_json or "[]"))
        ds=json.loads(row.datasets_json or "[]"); datasets.update(ds); categories.update(concepts.get(x, "unknown") for x in ds)
        regions.update([f"{row.region} D{row.delay} · {row.universe}"]); status_counts.update([row.status or "unknown"])
        metrics.append(json.loads(row.metrics_json or "{}"))
    def top(counter): return [{"key": k, "count": v} for k,v in counter.most_common(100)]
    def avg(k):
        xs=[float(x[k]) for x in metrics if x.get(k) is not None]
        return round(sum(xs)/len(xs),4) if xs else None
    activities=json.loads(syncs[0].summary_json or "{}") if syncs else {}
    # Research blind spots compare this submitted footprint with the locally known catalog.
    # They are opportunity/concentration diagnostics only; they do not imply that unused data is better.
    with SessionLocal() as db:
        all_datasets=db.scalars(select(M.DatasetConcept)).all()
        all_fields=db.scalars(select(M.FieldConcept)).all()
        avail=db.scalars(select(M.DatasetAvailability).where(M.DatasetAvailability.available.is_(True))).all()
    catalog_categories=Counter((x.category or "unknown") for x in all_datasets)
    used_dataset_set=set(datasets); used_field_set=set(fields)
    used_category_set={concepts.get(x,"unknown") for x in used_dataset_set}
    known_markets=Counter(f"{x.region} D{x.delay} · {x.universe}" for x in avail)
    used_markets=set(regions)
    def concentration(counter):
        total=sum(counter.values())
        if not total:return {"hhi":0.0,"entropy":0.0,"effective_choices":0.0}
        import math
        ps=[v/total for v in counter.values() if v>0]
        hhi=sum(p*p for p in ps); ent=-sum(p*math.log(p) for p in ps)
        return {"hhi":round(hhi,4),"entropy":round(ent,4),"effective_choices":round(math.exp(ent),2)}
    blind_spots={
        "unused_catalog_categories":[{"category":k,"catalog_datasets":v} for k,v in catalog_categories.most_common() if k not in used_category_set][:25],
        "unused_catalog_datasets":[x.dataset_id for x in all_datasets if x.dataset_id not in used_dataset_set][:100],
        "unused_known_fields":[x.field_id for x in all_fields if x.field_id not in used_field_set][:100],
        "unused_market_contexts":[{"market":k,"available_datasets":v} for k,v in known_markets.most_common() if k not in used_markets][:30],
        "operator_concentration":concentration(operators),"field_concentration":concentration(fields),
        "dataset_concentration":concentration(datasets),"category_concentration":concentration(categories),
        "notice":"Blind spots describe underexplored catalog/account areas; they are not recommendations or evidence of alpha quality."
    }
    # Automatic metric refreshes deliberately skip optional usage probes. Preserve
    # the newest authoritative probe result so a background refresh cannot turn a
    # previously known account capability into an unexplained blank value.
    authoritative={}
    for sync in syncs:
        try: candidate=json.loads(sync.summary_json or "{}").get("authoritative_usage")
        except Exception: candidate=None
        if candidate:
            authoritative=candidate
            break
    return {"quarter":quarter.upper(),"alphas":len(rows),"statuses":top(status_counts),"operators":top(operators),
        "fields":top(fields),"datasets":top(datasets),"categories":top(categories),"markets":top(regions),
        "averages":{k:avg(k) for k in ("sharpe","fitness","turnover","returns","margin","drawdown")},
        "concentration":{"top_field_share":round(sum(v for _,v in fields.most_common(5))/max(1,sum(fields.values())),3),
            "top_dataset_share":round(sum(v for _,v in datasets.most_common(3))/max(1,sum(datasets.values())),3)},
        "recent":[{"id":x.alpha_id,"created_at":x.created_at,"status":x.status,"region":x.region,
            "delay":x.delay,"universe":x.universe,"expression":x.expression,"metrics":json.loads(x.metrics_json or "{}")} for x in rows],
        "activities":activities, "authoritative_usage":authoritative, "blind_spots":blind_spots,
        "syncs":[{"id":x.id,"status":x.status,"fetched":x.fetched,"error":x.error,"updated_at":x.updated_at} for x in syncs]}


# ── My Alphas: unified all-history submitted-alpha ledger ────────────────────────────

def _alpha_query(session, *, lo: datetime, hi: datetime, hidden: bool, offset: int = 0, limit: int = 50) -> dict:
    tokens = [f"limit={int(limit)}", f"offset={int(offset)}", "order=-dateCreated",
              f"hidden={'true' if hidden else 'false'}", "status!=UNSUBMITTED",
              "dateCreated>=" + quote(lo.isoformat(), safe=""),
              "dateCreated<" + quote(hi.isoformat(), safe="")]
    url = f"{engine.ace.brain_api_url}/users/self/alphas?{'&'.join(tokens)}"
    response = session.get(url, headers={"Accept": "application/json;version=4.0"}, timeout=45)
    response.raise_for_status()
    body = response.json() if response.content else {}
    return body if isinstance(body, dict) else {"results": []}


def _fetch_alpha_range(session, lo: datetime, hi: datetime, hidden: bool, found: dict[str, dict],
                       progress, should_cancel, stats: dict, depth: int = 0) -> None:
    """Fetch one time range without crossing BRAIN's practical ~1k offset boundary.

    Large histories are recursively bisected by creation time.  That makes "Fetch all"
    genuinely all-history even for accounts with more than 1,000 submitted alphas.
    """
    if should_cancel() or hi <= lo:
        return
    body = _alpha_query(session, lo=lo, hi=hi, hidden=hidden, offset=0)
    rows = body.get("results") or []
    count = int(body.get("count") or len(rows) or 0)
    stats["windows"] = int(stats.get("windows") or 0) + 1
    # Stay comfortably below the endpoint's offset boundary.  Split until each window
    # is independently pageable; a one-day pathological window falls back to paging.
    if count > 900 and (hi - lo).total_seconds() > 86400 and depth < 24:
        mid = lo + (hi - lo) / 2
        _fetch_alpha_range(session, lo, mid, hidden, found, progress, should_cancel, stats, depth + 1)
        _fetch_alpha_range(session, mid, hi, hidden, found, progress, should_cancel, stats, depth + 1)
        return
    offset = 0
    while not should_cancel():
        page = body if offset == 0 else _alpha_query(session, lo=lo, hi=hi, hidden=hidden, offset=offset)
        page_rows = page.get("results") or []
        for row in page_rows:
            aid = str(row.get("id") or "")
            status = str(row.get("status") or row.get("stage") or "")
            if aid and not _wanted_status(status, {"unsubmitted"}):
                found[aid] = row
        stats["pages"] = int(stats.get("pages") or 0) + 1
        progress(total=max(1, int(stats.get("estimated_windows") or 1)), done=int(stats.get("windows") or 0),
                 message=f"My Alphas · {len(found)} submitted alpha(s) discovered")
        offset += len(page_rows)
        page_count = int(page.get("count") or count or 0)
        if not page_rows or len(page_rows) < 50 or offset >= page_count:
            break
        # Last-resort safety for an extremely dense single-day range.
        if offset >= 1000:
            break


def sync_all_alphas(progress=lambda **_: None, should_cancel=lambda: False) -> dict:
    """Refresh the unified local submitted-alpha ledger across the account's full history."""
    init_db(); session = engine.require_session()
    with SessionLocal() as db:
        job = M.AccountResearchSync(quarter="ALL"); db.add(job); db.commit(); sync_id = job.id
        field_rows = db.scalars(select(M.FieldConcept)).all()
        field_ids = {x.field_id for x in field_rows}; dataset_by_field = {x.field_id: x.dataset_id for x in field_rows}
    found: dict[str, dict] = {}
    stats = {"windows": 0, "pages": 0, "estimated_windows": 2}
    try:
        start = datetime(2000, 1, 1, tzinfo=timezone.utc)
        end = datetime.now(timezone.utc)
        for hidden in (False, True):
            if should_cancel(): break
            _fetch_alpha_range(session, start, end, hidden, found, progress, should_cancel, stats)
        now = time.time()
        regions = Counter(); types = Counter()
        with SessionLocal() as db:
            for aid, raw in found.items():
                expression = _expression(raw); operators, fields = _analyse(expression, field_ids)
                settings = _alpha_settings(raw); created = raw.get("dateCreated") or raw.get("createdAt")
                try: created_ts = datetime.fromisoformat(str(created).replace("Z", "+00:00")).timestamp()
                except Exception: created_ts = 0
                metrics = {k: _metric(raw, k) for k in ("sharpe", "fitness", "turnover", "returns", "margin", "drawdown")}
                item = db.get(M.AccountAlphaSnapshot, aid) or M.AccountAlphaSnapshot(alpha_id=aid)
                item.created_at=created_ts; item.fetched_at=now; item.status=str(raw.get("status") or raw.get("stage") or "")
                item.region=settings["region"]; item.delay=settings["delay"]; item.universe=settings["universe"]; item.expression=expression
                item.operators_json=json.dumps(operators); item.fields_json=json.dumps(fields)
                item.datasets_json=json.dumps(sorted({dataset_by_field[x] for x in fields if x in dataset_by_field}))
                item.metrics_json=json.dumps(metrics); item.payload_json=json.dumps(raw); db.add(item)
                regions.update([settings["region"] or "unknown"]); types.update([str(raw.get("type") or ("REGULAR" if raw.get("regular") else "unknown")).upper()])
            job=db.get(M.AccountResearchSync,sync_id); job.status="cancelled" if should_cancel() else "complete"
            job.fetched=len(found); job.summary_json=json.dumps({"alpha_ledger": {"regions": dict(regions), "types": dict(types), **stats}})
            job.updated_at=now; db.commit()
        return {"sync_id":sync_id,"fetched":len(found),"cancelled":should_cancel(),"regions":dict(regions),"types":dict(types)}
    except Exception as exc:
        with SessionLocal() as db:
            job=db.get(M.AccountResearchSync,sync_id); job.status="error"; job.error=str(exc)[:1000]; job.updated_at=time.time(); db.commit()
        raise


def all_alphas_report() -> dict:
    """Return the full local submitted-alpha ledger.  No BRAIN request is made here."""
    with SessionLocal() as db:
        rows=db.scalars(select(M.AccountAlphaSnapshot).order_by(desc(M.AccountAlphaSnapshot.created_at))).all()
        sync=db.scalar(select(M.AccountResearchSync).where(M.AccountResearchSync.quarter=="ALL").order_by(desc(M.AccountResearchSync.updated_at)))
    rows=[x for x in rows if not _wanted_status(x.status,{"unsubmitted"})]
    regions=Counter(x.region or "unknown" for x in rows); statuses=Counter(x.status or "submitted" for x in rows)
    type_counts=Counter(); items=[]
    for x in rows:
        try: raw=json.loads(x.payload_json or "{}")
        except Exception: raw={}
        settings=_alpha_settings(raw)
        alpha_type=str(raw.get("type") or ("REGULAR" if raw.get("regular") else "unknown")).upper(); type_counts.update([alpha_type])
        items.append({"id":x.alpha_id,"created_at":x.created_at,"fetched_at":x.fetched_at,"status":x.status,
            "type":alpha_type,"hidden":bool(raw.get("hidden",False)),"region":x.region,"delay":x.delay,"universe":x.universe,
            "expression":x.expression,"rerunnable":bool(x.expression),"settings":settings,
            "metrics":json.loads(x.metrics_json or "{}"),"fields":json.loads(x.fields_json or "[]"),
            "datasets":json.loads(x.datasets_json or "[]")})
    return {"alphas":items,"count":len(items),"regions":[{"region":k,"count":v} for k,v in sorted(regions.items())],
            "statuses":[{"status":k,"count":v} for k,v in statuses.most_common()],
            "types":[{"type":k,"count":v} for k,v in type_counts.most_common()],
            "last_sync":{"status":sync.status,"fetched":sync.fetched,"updated_at":sync.updated_at,"error":sync.error} if sync else None}



_OVERVIEW_CACHE: dict[str, object] = {"at": 0.0, "value": None}


def _activity_snapshot(body) -> dict:
    """Normalize the real BRAIN activity envelope without inventing missing metrics."""
    if not isinstance(body, dict):
        return {"available": False}
    out = {"available": True, "type": body.get("type")}
    for key in ("yesterday", "current", "previous", "ytd", "total"):
        block = body.get(key)
        if isinstance(block, dict):
            out[key] = {
                "start": block.get("start"),
                "end": block.get("end"),
                "value": int(block.get("value") or 0),
            }
    records = body.get("records")
    if isinstance(records, dict):
        rows = records.get("records") or []
        out["records"] = [
            [str(row[0]), int(row[1] or 0)]
            for row in rows
            if isinstance(row, (list, tuple)) and len(row) > 1
        ]
    return out


def live_system_overview(force: bool = False) -> dict:
    """Read the small set of authoritative BRAIN account endpoints used by System Overview.

    The response intentionally excludes PII such as email, telephone, address and full name.
    It never initiates authentication; it only reuses the already-valid ACE session.
    """
    now = time.time()
    cached = _OVERVIEW_CACHE.get("value")
    if not force and cached is not None and now - float(_OVERVIEW_CACHE.get("at") or 0) < 60:
        return dict(cached)

    session = engine.require_session()

    def get(path: str, **params):
        response = session.get(f"{engine.ace.brain_api_url}{path}", params=params or None, timeout=45)
        response.raise_for_status()
        body = response.json() if response.content else {}
        return body if isinstance(body, dict) else {}

    errors: dict[str, str] = {}
    def safe(name: str, loader, default):
        try:
            return loader()
        except Exception as exc:
            errors[name] = str(exc)[:300]
            return default

    user = safe("user", lambda: get("/users/self"), {})
    alpha_summary = safe("alpha_summary", lambda: get("/users/self/alphas/summary"), {})
    simulations = safe("simulations", lambda: _activity_snapshot(get("/users/self/activities/simulations")), {"available": False})
    submissions = safe("submissions", lambda: _activity_snapshot(get("/users/self/activities/submissions")), {"available": False})
    # BRAIN defines a pyramid by region + delay + dataset category, and the current program
    # considers it formulated after at least three submitted alphas. Query the *current quarter*
    # rather than lifetime history so the dashboard matches the active-program scope count.
    overview_now = datetime.now(timezone.utc)
    quarter_month = 1 + ((overview_now.month - 1) // 3) * 3
    quarter_start = datetime(overview_now.year, quarter_month, 1, tzinfo=timezone.utc)
    pyramid_alphas = safe("pyramid_alphas", lambda: get(
        "/users/self/activities/pyramid-alphas",
        startDate=quarter_start.date().isoformat(), endDate=overview_now.date().isoformat()
    ).get("pyramids") or [], [])
    pyramid_multipliers = safe("pyramid_multipliers", lambda: get("/users/self/activities/pyramid-multipliers").get("pyramids") or [], [])

    # Local submitted ledger is authoritative for what ACE has synchronized locally.
    with SessionLocal() as db:
        local_alpha_count = int(db.scalar(select(func.count()).select_from(M.AccountAlphaSnapshot)) or 0)

    active_pyramids = [x for x in pyramid_alphas if isinstance(x, dict) and int(x.get("alphaCount") or 0) >= 3]
    pyramid_alpha_total = sum(int(x.get("alphaCount") or 0) for x in active_pyramids)
    multiplier_values = [float(x.get("multiplier")) for x in pyramid_multipliers if isinstance(x, dict) and x.get("multiplier") is not None]

    # The BRAIN daily simulation allowance is 5,000. Activity records expose today's actual usage;
    # keep this arithmetic descriptive and never infer from YTD/monthly totals.
    daily_simulation_limit = 5000
    today_key = overview_now.date().isoformat()
    today_used = 0
    for row in simulations.get("records") or []:
        if isinstance(row, (list, tuple)) and len(row) > 1 and str(row[0]) == today_key:
            try: today_used = max(0, int(row[1] or 0))
            except Exception: today_used = 0
            break

    value = {
        "available": bool(user or alpha_summary or simulations.get("available") or submissions.get("available")),
        "updated_at": now,
        "account": {
            "level": user.get("level") or user.get("geniusLevel"),
            "genius_level": user.get("geniusLevel"),
            "verified": bool(user.get("verified")) if "verified" in user else None,
            "approved": bool(user.get("approved")) if "approved" in user else None,
            "onboarding_status": (user.get("onboarding") or {}).get("status") if isinstance(user.get("onboarding"), dict) else None,
            "date_created": user.get("dateCreated"),
        },
        "alpha_summary": {
            "is": int(alpha_summary.get("is") or 0),
            "os": int(alpha_summary.get("os") or 0),
            "prod": int(alpha_summary.get("prod") or 0),
        } if isinstance(alpha_summary, dict) else {},
        "simulations": simulations,
        "simulation_allowance": {
            "date": today_key,
            "used": today_used,
            "limit": daily_simulation_limit,
            "remaining": max(0, daily_simulation_limit - today_used),
        },
        "submissions": submissions,
        "pyramids": {
            "active_scopes": len(active_pyramids),
            "alpha_total": pyramid_alpha_total,
            "period_start": quarter_start.date().isoformat(),
            "period_end": overview_now.date().isoformat(),
            "minimum_alphas": 3,
            "average_multiplier": (sum(multiplier_values) / len(multiplier_values)) if multiplier_values else None,
            "max_multiplier": max(multiplier_values) if multiplier_values else None,
        },
        "local_submitted_alphas": local_alpha_count,
        "errors": errors,
    }
    _OVERVIEW_CACHE["at"] = now
    _OVERVIEW_CACHE["value"] = value
    return dict(value)

def account_metrics_snapshot() -> dict:
    """Latest locally synchronized account/activity metrics for System Overview."""
    with SessionLocal() as db:
        alpha_count=db.scalar(select(func.count()).select_from(M.AccountAlphaSnapshot)) or 0
        rows=db.scalars(select(M.AccountResearchSync).order_by(desc(M.AccountResearchSync.updated_at)).limit(30)).all()
    latest=None
    for row in rows:
        try: payload=json.loads(row.summary_json or "{}")
        except Exception: payload={}
        if any(k in payload for k in ("simulations","submissions","alpha_summary","pyramid_alphas","authoritative_usage")):
            latest=(row,payload); break
    if not latest:
        return {"available":False,"submitted_alphas_local":int(alpha_count)}
    row,payload=latest
    return {"available":True,"quarter":row.quarter,"updated_at":row.updated_at,"submitted_alphas_local":int(alpha_count),
            "simulations":payload.get("simulations"),"submissions":payload.get("submissions"),
            "alpha_summary":payload.get("alpha_summary"),"pyramid_alphas":payload.get("pyramid_alphas"),
            "pyramid_multipliers":payload.get("pyramid_multipliers"),"authoritative_usage":payload.get("authoritative_usage") or {}}
