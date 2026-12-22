"""Read the account's persisted alphas across Memetic and native Katyusha."""

from collections import defaultdict
import csv
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from itertools import chain
import json
import math
import re

from sqlalchemy import inspect, select

from app.db import models as M
from app.db.base import SessionLocal
from app.heuristics import dossier
from app.heuristics.is_protocol import can_read_final, redact_final_payload

TZ = timezone(timedelta(hours=7))
ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SOURCES = {
    "memetic_legacy", "memetic_neworder", "memetic",
    "simulation", "transfer", "autopilot", "robustness", "evolution",
    "super", "super-adaptive", "heuristics", "campaign",
}
METRICS = ("sharpe", "fitness", "turnover", "self_corr", "prod_corr")
SETTING_KEYS = {
    "instrument", "instrumentType", "region", "universe", "delay", "neutralization",
    "decay", "truncation", "pasteurization", "unitHandling", "unit_handling",
    "nanHandling", "nan_handling", "maxTrade", "max_trade", "testPeriod", "test_period",
    "visualization", "language", "selectionLimit", "selectionHandling", "selection_limit", "selection_handling",
}


def object_json(value):
    try:
        data = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def score(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def stamp(value):
    try:
        if isinstance(value, (float, int)):
            if value <= 0:
                return ""
            instant = datetime.fromtimestamp(value, TZ)
        elif isinstance(value, datetime):
            instant = value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(TZ)
        else:
            instant = datetime.fromisoformat(value)
            instant = instant.astimezone(TZ) if instant.tzinfo else instant.replace(tzinfo=TZ)
        return instant.isoformat(timespec="seconds")
    except (ValueError, TypeError, OSError, OverflowError):
        return ""


def observation(aid, source, kind, *, settings, expression="", selection="", combo="", metrics,
                at=None, status="", run_id=None, phase=None, reused=False, datasets=(),
                checks=None, reference=None, dossier_key=None):
    if aid is not None and (not isinstance(aid, str) or not ID.fullmatch(aid)):
        return None
    if aid is None and dossier_key is None:
        return None
    settings = {key: val for key, val in settings.items()
                if key in SETTING_KEYS and (isinstance(val, (str, bool)) or score(val) is not None)}
    return {
        "alpha_id": aid, "alpha_type": kind, "source": source,
        "alpha_url": "https://platform.worldquantbrain.com/alpha/" + aid if aid else None,
        "dossier_key": dossier_key,
        "expression": expression or "", "selection": selection or "", "combo": combo or "",
        "region": settings.get("region") or "", "universe": settings.get("universe") or "",
        "delay": settings.get("delay"), "neutralization": settings.get("neutralization") or "",
        "settings": settings, "date": stamp(at), "status": status,
        **{key: score(metrics.get(key)) for key in METRICS},
        "record": {"source": source, "run_id": run_id, "phase": phase, "status": status,
                   "date": stamp(at), "reused": reused, "datasets": list(datasets),
                   "reference": reference, "checks": checks or {}},
    }


def memetic_observations(rows):
    for row in rows:
        source = {"legacy": "memetic_legacy", "neworder": "memetic_neworder"}.get(row["method"], "memetic")
        metrics = dict(row["measurements"])
        for field, gate in (("self_corr", "SELF_CORRELATION"), ("prod_corr", "PROD_CORRELATION")):
            metrics[field] = row["checks"].get(gate, {}).get("value")
        yield observation(
            row["alpha_id"], source, "REGULAR", settings=row["settings"],
            expression=row["expression"], metrics=metrics, at=row["at"],
            status="submitted" if row["submitted"] else row["status"],
            run_id=row["run_id"], phase=row["phase"], reused=row["reused"],
            datasets=row["sources"], checks=row["checks"], reference=row["key"],
        )


def native_observations(db, owner, *, tables=None):
    if tables is None:
        tables = set(inspect(db.connection()).get_table_names())
    sims = select(M.SimResult).where(M.SimResult.alpha_owner == owner, M.SimResult.alpha_id != "")
    if M.SimResult.__tablename__ in tables:
        for row in db.scalars(sims.execution_options(yield_per=256)):
            settings = object_json(row.configuration_json)
            checks = object_json(row.evidence_json).get("submission_tests")
            selection, combo = settings.pop("selection", ""), settings.pop("combo", "")
            settings.update(region=row.region, universe=row.universe, delay=row.delay, neutralization=row.neutralization)
            source = row.alpha_source if row.alpha_source in SOURCES else "simulation"
            yield observation(
                row.alpha_id, source, "SUPER" if source == "super" else "REGULAR", settings=settings,
                expression=row.expression, selection=selection, combo=combo,
                metrics={key: getattr(row, key) for key in METRICS}, at=row.created_at,
                status="metric_pass" if row.passed_gate else "metric_fail", checks=checks,
                run_id=str(row.transfer_study_id) if row.transfer_study_id else None, reference=str(row.id),
            )

    if not {M.SearchTrial.__tablename__, M.SearchRun.__tablename__} <= tables:
        return
    trials = (select(M.SearchTrial, M.SearchRun.kind, M.SearchRun.created_at)
              .join(M.SearchRun, (M.SearchRun.run_id == M.SearchTrial.run_id)
                    & (M.SearchRun.owner == M.SearchTrial.owner))
              .where(M.SearchTrial.owner == owner, M.SearchRun.kind.in_(("evolution", "super-adaptive"))))
    for trial, kind, created in db.execute(trials.execution_options(yield_per=256)):
        data = object_json(trial.data_json)
        settings = data.get("settings")
        yield observation(
            data.get("alpha_id"), kind, "SUPER" if kind == "super-adaptive" else "REGULAR",
            settings=settings if isinstance(settings, dict) else {}, expression=data.get("expression", ""),
            selection=data.get("selection", ""), combo=data.get("combo", ""), metrics=data,
            at=data.get("created_at") or created, status=trial.status, run_id=str(trial.run_id),
            phase=trial.phase, reused=trial.source == "cache", reference=str(trial.ordinal),
        )


HEURISTIC_SLICES = {"TRAIN": "train", "VALIDATION": "validation", "FINAL": "final_is", "FINAL_IS": "final_is"}


def heuristic_observations(db, owner):
    candidate, evidence, study, arm = M.ResearchCandidate, M.AlphaObservation, M.ResearchStudy, M.ResearchArm
    query = (
        select(candidate, evidence, study.kind, study.is_phase, study.shortlist_locked_at, arm.shortlist_hash)
        .join(evidence, (evidence.candidate_id == candidate.id) & (evidence.account_id == candidate.account_id)
              & (evidence.study_id == candidate.study_id))
        .join(study, (study.id == candidate.study_id) & (study.account_id == candidate.account_id))
        .outerjoin(arm, (arm.id == candidate.arm_id) & (arm.account_id == candidate.account_id)
                   & (arm.study_id == candidate.study_id))
        .where(candidate.account_id == owner)
        .order_by(evidence.recorded_at, evidence.id)
    )
    candidates = {}
    for item, event, kind, phase, locked_at, shortlist_hash in db.execute(query.execution_options(yield_per=256)):
        allow_final = bool(shortlist_hash) and can_read_final(phase, locked_at, arm_shortlist_hash=shortlist_hash)
        is_slice = HEURISTIC_SLICES.get(event.is_slice.upper())
        if is_slice == "final_is" and not allow_final:
            continue
        payload = redact_final_payload(object_json(event.evidence), allow_final)
        entry = candidates.setdefault(item.id, {"item": item, "kind": kind, "alpha_id": None, "events": []})
        if event.alpha_id and ID.fullmatch(event.alpha_id):
            entry["alpha_id"] = event.alpha_id
        if event.alpha_id or is_slice or payload.get("saved_to_library") is True:
            entry["events"].append((event, payload, is_slice))

    for entry in candidates.values():
        item, kind, aid = entry["item"], entry["kind"], entry["alpha_id"]
        events = entry["events"]
        if not aid and not any(payload.get("saved_to_library") is True for _, payload, _ in events):
            continue
        settings = object_json(item.settings)
        for event, payload, phase in events:
            metrics = payload.get("metrics") or {}
            if not isinstance(metrics, dict):
                metrics = {}
            if phase in metrics:
                metrics = metrics[phase] if isinstance(metrics[phase], dict) else {}
            if phase is None:
                metrics = {}
            checks = {check["name"]: check for check in dossier.normalize_checks(
                payload.get("checks"), include_missing=False,
            )}
            metrics = dict(metrics)
            for field, gate in (("self_corr", "SELF_CORRELATION"), ("prod_corr", "PROD_CORRELATION")):
                if gate in checks:
                    metrics[field] = checks[gate].get("value")
            yield observation(
                aid, "heuristics", kind, settings=settings, expression=item.expression,
                selection=item.selection, combo=item.combo, metrics=metrics,
                at=event.observed_at or event.recorded_at, status=item.simulation_state.lower(),
                run_id=item.study_id, phase=phase, reused=event.event == "REUSED",
                checks=checks, reference=item.id, dossier_key=event.canonical_dossier_key or item.dossier_key,
            )


def combine(observations):
    grouped = defaultdict(list)
    for row in observations:
        if row:
            grouped[row["alpha_id"] or row["dossier_key"]].append(row)
    for rows in grouped.values():
        # Prefer the observation with the most saved metrics. Keep its status and metrics together.
        rows.sort(key=lambda row: (sum(row[key] is not None for key in METRICS),
                                   len(row["record"]["checks"]), row["date"], row["source"]), reverse=True)
        primary = {key: value for key, value in rows[0].items() if key != "record"}
        primary["sources"] = sorted({row["source"] for row in rows})
        primary["records"] = [row["record"] for row in rows]
        primary["check_status"] = library_check_status(primary, rows[0]["record"]["checks"])
        yield primary


def library_check_status(row, checks):
    saved = row["status"].lower()
    native = "PASS" if saved in {"pass", "submitted"} else "FAIL" if saved in {"fail", "failed"} else None
    if not checks and native is None:
        return saved if saved in {"corr_only", "warning", "pending"} else "unverified"
    recorded = dossier.normalize_checks(checks, include_missing=False)
    states = {item["status"] for item in recorded}
    result = dossier.classify_alpha_status(row["alpha_id"], recorded, native_status=native, kind=row["alpha_type"])
    if result == "fail":
        return result
    if result == "corr_only" or saved == "corr_only":
        return "corr_only"
    if "WARNING" in states or saved == "warning":
        return "warning"
    if result == "pass":
        names = {item["name"] for item in recorded}
        if native == "PASS" or (row["alpha_type"] == "REGULAR" and
                                dossier._REGULAR_NON_CORRELATION_CHECKS <= names):
            return result
    if states.intersection({"PENDING", "ERROR"}) or saved == "pending":
        return "pending"
    return "unverified"


def filtered(rows, *, source="", kind="", region="", universe="", delay=None, q="",
             date_from=None, date_to=None, status=""):
    if source == "all":
        source = ""
    if (source and source not in SOURCES) or kind not in ("", "REGULAR", "SUPER"):
        raise ValueError
    if delay not in (None, 0, 1) or (date_from and date_to and date_from > date_to):
        raise ValueError
    q = q.casefold().strip()
    for row in rows:
        if source and source not in row["sources"] or kind and row["alpha_type"] != kind:
            continue
        if status and row["check_status"] != status:
            continue
        if ((region and row["region"].casefold() != region.casefold())
                or (universe and row["universe"].casefold() != universe.casefold())
                or (delay is not None and row["delay"] != delay)):
            continue
        if q and q not in " ".join(row[key] or "" for key in ("alpha_id", "expression", "selection", "combo")).casefold():
            continue
        day = date.fromisoformat(row["date"][:10]) if row["date"] else None
        if (date_from and (day is None or day < date_from)) or (date_to and (day is None or day > date_to)):
            continue
        yield row


def library_rows(db, owner, history, **filters):
    tables = set(inspect(db.connection()).get_table_names())
    has_heuristics = {M.ResearchCandidate.__tablename__, M.ResearchStudy.__tablename__,
                      M.ResearchArm.__tablename__, M.AlphaObservation.__tablename__} <= tables
    from app.regular_campaigns.dossier import in_library as campaign_observations
    observations = chain(
        memetic_observations(history), native_observations(db, owner, tables=tables),
        heuristic_observations(db, owner) if has_heuristics else (),
        campaign_observations(db, owner) if {"regular_campaign_candidates", "regular_campaign_observations",
                                             "regular_campaign_alpha_bindings", "regular_campaign_handoffs"} <= tables else (),
    )
    rows = list(filtered(combine(observations), **filters))
    linked_ids = set()
    if M.AlphaObservation.__tablename__ in tables:
        linked_ids = set(db.scalars(select(M.AlphaObservation.alpha_id).where(
            M.AlphaObservation.account_id == owner, M.AlphaObservation.alpha_id.is_not(None),
        ).distinct()))
    watched_keys = set()
    if M.AlphaWatchlist.__tablename__ in tables:
        watched_keys = set(db.scalars(select(M.AlphaWatchlist.dossier_key).where(
            M.AlphaWatchlist.account_id == owner, M.AlphaWatchlist.is_watched.is_(True),
        )))
    for row in rows:
        aid = row["alpha_id"]
        campaign_rows = [item for item in row["records"] if item["source"] == "campaign"]
        origin = campaign_rows[0] if campaign_rows else None
        if origin:
            row["campaign_dossier"] = {"campaign_id": origin["run_id"], "candidate_id": origin["reference"],
                                       "region": row["region"]}
        # Campaign-only observations keep the scoped dossier key even after a native ID is attached.
        campaign_only = row["sources"] == ["campaign"]
        key = row["dossier_key"] if campaign_only or not aid else f"library:{aid}"
        if aid and aid in linked_ids and not campaign_only:
            try:
                key = dossier.resolve_dossier_key(db, owner, aid)
            except dossier.DossierNotFoundError:
                pass
        row.update(dossier_key=key, watched=key in watched_keys)
    rows.sort(key=lambda row: (row["date"], row["alpha_id"] or row["dossier_key"]), reverse=True)
    return rows


def library(rt, filters, *, sessions=None):
    rt.verify()
    connect = sessions or SessionLocal
    with connect() as db, db.begin():
        rows = library_rows(db, rt.scope.account, rt.alpha_history(), **filters)
    rt.verify()
    return rows


CSV_COLUMNS = (
    "alpha_id", "alpha_type", "alpha_url", "sources", "source", "date", "region", "universe",
    "delay", "neutralization", "sharpe", "fitness", "turnover", "self_corr", "prod_corr", "status",
    "expression", "selection", "combo", "settings", "records", "dossier_key", "watched", "check_status",
)


def csv_cell(value):
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if isinstance(value, str) and (value[:1] in ("\t", "\r", "\n") or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


def csv_export(rows):
    buffer = StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([csv_cell(row[key]) for key in CSV_COLUMNS])
    return "\ufeff" + buffer.getvalue()
