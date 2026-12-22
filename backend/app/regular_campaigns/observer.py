
"""Account-scoped snapshots and resumable cursors over the saved campaign ledger."""
import json
from datetime import datetime, timezone
from hmac import compare_digest, digest as sign
from secrets import token_bytes

from sqlalchemy import func, select

from app.db.models import OpsCorrelationQueueItem, OpsDurableJob, SearchRun, SearchTrial
from app.ops_center import jobs
from . import controls, dispatch, dossier, ledger, reports
from .identity import digest
from .models import Campaign, CampaignRun, Candidate, Dispatch, Event, Observation
from .scope import checked, recheck

_CURSOR_KEY = token_bytes(32)
STEPS = (
    ("campaign", "Chiến dịch", "OPS"), ("generated", "Đề xuất", "STAGED_SIMULATION"),
    ("guard", "Quality Guards", "GUARD"), ("pilot", "Pilot", "STAGED_SIMULATION"),
    ("ladder", "Ladder", "LADDER"), ("rescue", "Rescue / Settings Tuner", "RESCUE_TUNER"),
    ("allocation", "Phân bổ theo Train", "OPS"), ("search", "Phát triển Regular", "OPS"),
    ("validation", "Validation", "LADDER"), ("shortlist", "Khóa shortlist", "OPS"),
    ("robustness", "Robustness", "RESCUE_TUNER"), ("brain_check", "BRAIN Check", "OPS"),
    ("correlation", "Recheck correlation", "OPS"), ("staging", "Xét Kho Chờ Nộp", "SUBMISSION_HUB"),
)
_ACTIVE_SIM_STATES = {"submitting", "pending", "reconcile"}


def scope_key(who, region):
    return digest([who.account, who.generation, region])


def _bookmark(basis, cursor):
    point = str(cursor)
    return point + "." + sign(_CURSOR_KEY, f"{basis}:{point}".encode(), "sha256").hex()


def _resume(token, basis):
    point, _, seal = token.partition(".")
    if point.isascii() and point.isdigit() and len(point) <= 18 and len(seal) == 64:
        cursor = int(point)
        if compare_digest(token, _bookmark(basis, cursor)):
            return cursor
    return None


def _seconds(now, timestamp):
    try:
        return max(0, round((jobs._utc(now) - jobs._utc(datetime.fromisoformat(timestamp))).total_seconds()))
    except (TypeError, ValueError):
        return None


def _select(row, filters):
    return all(row.get(key) == val for key, val in filters.items() if val is not None)


def _external(db, who, region):
    rows = []
    studies = db.scalars(select(SearchRun).filter_by(owner=who.account).where(
        SearchRun.status.not_in(("preview", "draft", "completed", "cancelled")),
    ).order_by(SearchRun.updated_at.desc()).limit(100))
    for study in studies:
        try:
            protocol = json.loads(study.protocol_json)
            if not isinstance(protocol, dict):
                continue
            settings = protocol.get("settings") or protocol.get("profile") or {}
            nested = settings.get("settings", {}) if isinstance(settings, dict) else {}
            market = nested or settings
            if not isinstance(market, dict) or market.get("region", protocol.get("region")) != region:
                continue
        except (ValueError, TypeError):
            continue
        groups = db.scalar(select(func.count(func.distinct(SearchTrial.group_id))).where(
            SearchTrial.owner == who.account, SearchTrial.run_id == study.run_id,
            SearchTrial.group_id > 0, SearchTrial.status.in_(_ACTIVE_SIM_STATES),
        ))
        rows.append(dict(id=str(study.run_id), lab=study.kind.upper(), status=study.status,
                         updated_at=datetime.fromtimestamp(study.updated_at, tz=timezone.utc).isoformat(),
                         held_groups=groups))
    return rows


def _account(db, who, region, campaign, now):
    independent = _external(db, who, region)
    campaigns = db.scalars(select(Campaign).where(
        Campaign.owner == who.account, Campaign.region.in_(who.regions),
    ).order_by(Campaign.id).limit(100))
    regional_jobs = db.scalars(select(OpsDurableJob).where(
        OpsDurableJob.account_id == who.account, OpsDurableJob.region == region,
        OpsDurableJob.status.not_in(jobs.TERMINAL),
        ~select(Dispatch.id).where(Dispatch.job_id == OpsDurableJob.id).exists(),
    ).order_by(OpsDurableJob.updated_at.desc()).limit(25))
    active_corr = db.scalars(select(OpsCorrelationQueueItem).where(
        OpsCorrelationQueueItem.account_id == who.account, OpsCorrelationQueueItem.region == region,
        OpsCorrelationQueueItem.status.in_(jobs.ACTIVE_QUEUE),
    ).order_by(OpsCorrelationQueueItem.enqueue_seq).limit(50))
    queue = jobs._account_queue(db, who.account, jobs._utc(now), len(jobs._waiting(db, who.account)))
    return {
        "campaigns": [dict(id=row.id, region=row.region, state=row.state, selected=row.id == campaign.id)
                      for row in campaigns],
        "independent": {"status": "PARTIAL", "items": independent,
                        "reason": "Chỉ gồm ca xác minh được từ sổ Evolution và job 027 đã lưu.",
                        "jobs": [jobs.project_job(row, detail=False) for row in regional_jobs]},
        "quota": {"remaining": None, "reason": "Chưa có mốc quota tài khoản đã xác minh."},
        "correlation": {**queue, "items": [dict(id=row.id, kind=row.check_kind, status=row.status,
                                               job_id=row.job_id, holds_slot=row.holds_slot) for row in active_corr]},
    }


def _candidate_data(db, campaign):
    return {(row.arm, row.local_ref): row for row in db.scalars(select(Candidate).filter_by(campaign_id=campaign.id))}


def _rows(db, campaign, history, candidates, now):
    labs = {step: lab for step, _, lab in STEPS}
    # Events are append-only. Each row is the latest transition for a logical work item.
    result = {}
    by_id = {(row.arm, row.id): row for row in candidates.values()}
    unlocked = {arm: dossier.final_unlocked(db, campaign, arm) for arm, _ in candidates}
    for event in history:
        data = event.payload
        phase, arm = data.get("phase"), data.get("arm", "SINGLE")
        if phase == "FINAL" and data.get("candidate") and not unlocked.get(arm):
            continue
        node, ref, job = data["step"], data.get("candidate"), data.get("job")
        candidate = candidates.get((arm, ref)) or by_id.get((arm, ref))
        result[(arm, node, ref or job or "")] = dict(
            id=str(event.cursor), node=node, lab=labs.get(node, "OPS"), arm=arm, round=data.get("round", 1),
            status=data["status"], candidate_id=candidate.id if candidate else None,
            expression=candidate.expression if candidate else None, family=data.get("family"),
            job_id=job or None, reason=jobs._public(data.get("reason")) or None, updated_at=event.time,
            wait_seconds=_seconds(now, event.time) if data["status"] in {"RECONCILE_REQUIRED", "WAITING_APPROVAL",
                                                                      "WAITING_OR_INCOMPLETE", "PAUSED"} else None,
        )
    for work in dispatch.list_views(db, campaign):
        result[(work["arm"], work["stage"], work["id"])] = dict(
            id=work["id"], node=work["stage"], lab=labs.get(work["stage"], "OPS"), arm=work["arm"],
            round=1, status=work["status"], candidate_id=None, expression=None, family=None,
            job_id=work["id"], reason=work["reason"], updated_at=work["updated_at"],
            wait_seconds=_seconds(now, work["state_changed_at"]) if work["status"] not in jobs.TERMINAL else None,
        )
    for row in candidates.values():
        if row.role == "PRIMARY":
            result[(row.arm, "generated", row.id)] = dict(
                id=row.id, node="generated", lab="STAGED_SIMULATION", arm=row.arm, round=1, status="PROPOSED",
                candidate_id=row.id, expression=row.expression, family=None, job_id=None, reason=None,
                updated_at=row.created_at, wait_seconds=None,
            )
    return list(result.values())


def _funnel(db, campaign, rows, filters):
    guard = {row["candidate_id"] for row in rows if row["node"] == "guard" and row["status"] in {"PASS", "WARN"}}
    from app.heuristics.dossier import normalize_checks

    selected = {row["candidate_id"] for row in rows if row["candidate_id"]}
    thresholds = (campaign.preview or {}).get("quality_thresholds", {})
    if not thresholds and (frozen := db.get(CampaignRun, campaign.id)) is not None:
        thresholds = frozen.profile.get("thresholds", {})
    threshold = thresholds.get("fitness")
    saved, states = {}, {}
    visible = {row.id for row in db.scalars(select(Candidate).where(Candidate.id.in_(selected)))
               if dossier.final_unlocked(db, campaign, row.arm)}
    observations = db.scalars(select(Observation).where(Observation.candidate_id.in_(selected)).order_by(Observation.id))
    for observation in observations:
        recorded, cid = observation.payload, observation.candidate_id
        if recorded["event"] == "MEASURED" and observation.phase in {"TRAIN", "VALIDATION"}:
            metric = recorded.get("metrics", {}).get("fitness")
            if type(metric) in (float, int):
                saved.setdefault(cid, {})[observation.phase] = metric
        if cid in visible and recorded["event"] in {"NATIVE_CHECK", "CORRELATION_CHECK"}:
            for check in normalize_checks(recorded["checks"], include_missing=False):
                if (check["name"] in {"SELF_CORRELATION", "PROD_CORRELATION"} and check["value"] is not None
                        and check["status"] in {"PASS", "WARNING", "FAIL"}):
                    states.setdefault(cid, {})[check["name"]] = check["status"]
    measured = set(saved) if type(threshold) in (float, int) else set()
    fitness = {cid for cid in measured if saved[cid].get("VALIDATION", saved[cid].get("TRAIN", -float("inf"))) >= threshold}
    correlated = {cid for cid, checks in states.items() if all(checks.get(name) in {"PASS", "WARNING"}
                  for name in ("SELF_CORRELATION", "PROD_CORRELATION"))}
    native = {row["candidate_id"] for row in rows if row["candidate_id"] and row["node"] == "brain_check"
              and row["status"] == "PASS" and "FAIL" not in states.get(row["candidate_id"], {}).values()}
    proposed = sum(row["node"] == "generated" for row in rows)
    received = sum(row["node"] in {"pilot", "rescue", "search", "robustness"} and row["status"] == "RECEIVED" for row in rows)
    known_corr = {row["candidate_id"] for row in rows if row["node"] == "brain_check" and row["candidate_id"]}
    return [
        dict(id="proposed", count=proposed, denominator=proposed),
        dict(id="guard", count=len(guard), denominator=len({r["candidate_id"] for r in rows if r["node"] == "guard"})),
        dict(id="received", count=received if filters else ledger.totals(db, campaign.id)["received"],
             denominator=campaign.preview["budget"] if campaign.preview and not filters else None),
        dict(id="fitness", count=len(fitness) if measured else None, denominator=len(measured) or None),
        dict(id="correlation", count=len(correlated), denominator=len(known_corr)),
        dict(id="brain_pass", count=len(native), denominator=len(known_corr)),
    ]


def read(repo, region, campaign_id, *, after=None, filters=None, limit=100):
    who = checked(repo.identity, region)
    filters = {key: val for key, val in (filters or {}).items() if val is not None}
    key = scope_key(who, region)
    basis = digest([key, campaign_id, filters])
    now = repo.clock()
    with repo.sessions() as db:
        db.connection().exec_driver_sql("BEGIN")
        repo.verify_schema(db)
        campaign = repo.find(db, who, region, campaign_id)
        history = list(db.scalars(select(Event).filter_by(campaign_id=campaign.id).order_by(Event.cursor)))
        watermark = history[-1].cursor if history else 0
        cursor = _resume(after, basis) if after else None
        valid = cursor == 0 or any(event.cursor == cursor for event in history)
        delta = bool(after and valid and cursor is not None and cursor <= watermark)
        mode = "DELTA" if delta else "RESET" if after else "FULL"
        updates = [item for item in history if item.cursor > cursor] if delta else history[-limit:]
        more = delta and len(updates) > limit
        updates = updates[:limit]
        bookmark = _bookmark(basis, updates[-1].cursor if more else watermark)
        candidates = _candidate_data(db, campaign)
        all_rows = _rows(db, campaign, history, candidates, now)
        base_filters = {name: value for name, value in filters.items() if name != "node"}
        matching = [row for row in all_rows if _select(row, base_filters)]
        rows = [row for row in matching if _select(row, filters)]
        last = max((row["updated_at"] for row in all_rows), default=None)
        nodes = [dict(id=step, label=label, lab=lab, count=sum(row["node"] == step for row in matching),
                      waiting=sum(row["node"] == step and row["wait_seconds"] is not None for row in matching))
                 for step, label, lab in STEPS if step != "allocation" or campaign.preview and campaign.preview.get("allocation")]
        work = dispatch.list_views(db, campaign)
        result = dict(mode=mode, bookmark=bookmark, watermark=watermark, more=more, scope_key=key,
                      campaign=repo.view(campaign), filters=filters, nodes=nodes, rows=rows,
                      durable=bool(work), jobs=work, stop_mode=campaign.stop_mode, admission_enabled=controls.admission_enabled(),
                      budget=ledger.totals(db, campaign.id),
                      account=_account(db, who, region, campaign, now),
                      source={"server_at": now.isoformat(), "updated_at": last, "age_seconds": _seconds(now, last)},
                      funnel=_funnel(db, campaign, matching, base_filters),
                      events=[dict(cursor=item.cursor, at=item.time) for item in updates])
        if campaign.draft.get("direction_plan"):
            from .search import runtime_state
            result["directions"] = runtime_state(db, campaign)
        if campaign.preview and campaign.preview.get("allocation"):
            from .allocation import settlements, snapshots

            settled = {row["round"] for row in settlements(db, campaign)}

            result["allocations"] = [
                {**{key: row[key] for key in ("round", "digest", "available", "basis", "exploration_reserved", "unallocated")},
                 "settled": row["round"] in settled}
                for row in snapshots(db, campaign)
            ]
        if campaign.draft["mode"] == "AB" and campaign.state not in {"DRAFT", "PREVIEWED"}:
            completed = reports.latest(db, campaign.id)
            result["comparison"] = completed.payload if completed else {
                **reports.build(db, campaign, now), "version": 0,
            }
    recheck(repo.identity, who, region)
    return result
