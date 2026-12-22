from __future__ import annotations

import secrets
import hashlib
import json
import time
from fastapi import APIRouter, HTTPException
from typing import Annotated, Literal
from pydantic import BaseModel, Field, ConfigDict
from app.core.jobs import jobs
from app.evolution import service, study
from app.evolution.maps import elite_map
from app.core.config import get_settings
from app.memetic.identity import verified_session, grand_root
from app.memetic.gateway import simulation_permit
from app.db import models as M
from threading import RLock
from app import __version__
from app.brain import engine

PREFIX = "/api/evolution"
router = APIRouter()


class StudyReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decays: list[Annotated[int, Field(strict=True, ge=0, le=100)]] | None = None
    truncations: list[Annotated[float, Field(strict=True, ge=0, le=1)]] | None = None
    nan_handling: Literal["ON", "OFF"] = "OFF"
    max_new: int | None = Field(None, ge=1, le=2000)
    robustness_budget: int | None = Field(None, ge=0, le=1999)
    parent_run_id: int | None = None
    source: str = Field("", max_length=1024)
    lineage: dict[str,dict] = Field(default_factory=dict)
    expressions: list[str]
    fields: list[dict]
    categories: dict[str, str] = Field(default_factory=dict)
    scope: str = "selected"
    field_mode: str = "multiple"
    primary_field_id: str = ""
    mutation_methods: list[str] = Field(
        default_factory=lambda: list(service.MUTATION_METHODS)
    )
    lookbacks: list[int] = Field(default_factory=lambda: list(service.WINDOWS))
    preset: str = "balanced"
    candidate_count: int = Field(30, ge=4, le=400)
    hypothesis: str = ""
    instrument: str = "EQUITY"
    region: str = "USA"
    delay: int = 1
    universe: str = "TOP3000"
    universes: list[str] = Field(default_factory=list)
    neutralizations: list[str] = Field(default_factory=lambda: ["INDUSTRY"])
    decay: int = Field(4, ge=0, le=100)
    truncation: float = Field(0.08, ge=0, le=1)
    correlation_checks: bool = False
    final_walk_forward: bool = False
    random_seed: int | None = Field(None, ge=0, le=2147483647)
    speed_profile: Literal["fast", "balanced", "deep"] = "fast"
    concurrency: int = Field(3, ge=3, le=8)
    diversity_policy: str = "balanced"
    novelty_pressure: float = Field(0.35, ge=0, le=1)
    memory_policy: str = "adaptive"  # observe | adaptive | avoid_failed
    memory_min_evidence: int = Field(3, ge=1, le=100)
    memory_fail_threshold: float = Field(0.80, ge=0, le=1)
    regime_policy: str = "observe"  # off | observe | balanced | complementary
    regime_pressure: float = Field(0.30, ge=0, le=1)


def _region_market_space(req: StudyReq) -> tuple[list[str], list[str], dict]:
    """Never turn an invalid or stale choice into an expanded search."""
    requested_universes = list(
        dict.fromkeys(
            req.universes if "universes" in req.model_fields_set else [req.universe]
        )
    )
    requested_neuts = list(dict.fromkeys(req.neutralizations))
    valid_universes = list(
        engine.valid_universes(req.instrument, req.region, req.delay)
    )
    raw_valid_neuts = sorted(
        engine.valid_neutralizations(req.instrument, req.region, req.delay)
    )
    valid_neuts = service._clean_evolution_neutralizations(raw_valid_neuts)
    if (
        not requested_universes
        or not requested_neuts
        or "NONE" in requested_neuts
        or any(not v.strip() for v in requested_universes + requested_neuts)
        or (valid_universes and not set(requested_universes) <= set(valid_universes))
        or (raw_valid_neuts and not set(requested_neuts) <= set(valid_neuts))
    ):
        raise HTTPException(
            400,
            "No valid universe/neutralization for this selection. Refresh the region options.",
        )
    universes, neutralizations = requested_universes, requested_neuts
    meta = {
        "instrument": req.instrument,
        "region": req.region,
        "delay": int(req.delay),
        "available_universes": list(valid_universes),
        "available_neutralizations": list(valid_neuts),
        "requested_universes": requested_universes,
        "requested_neutralizations": requested_neuts,
        "excluded_neutralizations": ["NONE"],
        "neutralization_selection": "equal-priority balanced rotation",
        "source": "brain-region-options"
        if (valid_universes or valid_neuts)
        else "request-fallback",
    }
    return universes, neutralizations, meta


def _protocol(req: StudyReq) -> dict:
    if not req.expressions:
        raise HTTPException(400, "Add at least one seed expression.")
    if not req.fields or any(
        not isinstance(f.get("id"), str) or not f["id"] for f in req.fields
    ):
        raise HTTPException(400, "Select fields in Data Explorer first.")
    # Evolution is intentionally self-configuring. Legacy UI fields remain accepted
    # for saved bundles, but the engine chooses the search depth, mutation grammar,
    # field cardinality and settings space from the actual research context.
    preset = (
        "quick"
        if req.candidate_count <= 20
        else "balanced"
        if req.candidate_count <= 100
        else "robust"
    )
    lookbacks = list(service.WINDOWS)
    p = req.model_dump()
    if not p["lineage"]:
        p.pop("lineage")
    p["preset"] = preset
    expanded = dict(service.PRESETS[preset])
    unis, neuts, market_space = _region_market_space(req)
    if not unis or not neuts:
        raise HTTPException(
            400,
            f"No valid universe/neutralization settings are available for {req.region} D{req.delay}.",
        )
    configs = len(unis) * len(neuts)
    speed_profile = str(req.speed_profile or "fast").lower()
    if speed_profile not in {"fast", "balanced", "deep"}:
        speed_profile = "fast"
    diversity_policy = str(req.diversity_policy or "balanced").lower()
    if diversity_policy not in {"performance", "balanced", "novelty"}:
        diversity_policy = "balanced"
    memory_policy = str(req.memory_policy or "adaptive").lower()
    if memory_policy not in {"observe", "adaptive", "avoid_failed"}:
        memory_policy = "adaptive"
    regime_policy = str(req.regime_policy or "observe").lower()
    if regime_policy not in {"off", "observe", "balanced", "complementary"}:
        regime_policy = "observe"
    base_robustness_limit = 0 if preset == "quick" else 2 if preset == "balanced" else 4
    # Fast still performs evidence-guided promotion, but caps the expensive cross-configuration
    # phase so the live loop remains responsive. Balanced preserves the previous budget; Deep
    # keeps every configured robustness slot.
    robustness_limit = (
        min(base_robustness_limit, 1 if preset == "balanced" else 2)
        if speed_profile == "fast"
        else base_robustness_limit
    )
    promoted = (
        0
        if preset == "quick"
        else (
            max(
                expanded["elite_size"],
                (req.candidate_count + (2 if preset == "balanced" else 1))
                // (3 if preset == "balanced" else 2),
            )
            if configs > 1
            else 0
        )
    )
    max_evaluations = req.candidate_count + min(req.candidate_count, promoted) * min(
        max(0, configs - 1), robustness_limit
    )
    mutations = list(service.MUTATION_METHODS)
    resolved_fields = list(req.fields)
    field_ids = {str(f.get("id")) for f in resolved_fields if f.get("id")}
    seed_widths = [
        len(set(service.gen._fields_in(expr, field_ids))) for expr in req.expressions
    ]
    max_fields = max(seed_widths, default=1)
    if max_fields > 4 or not all(seed_widths):
        raise HTTPException(
            422, "Regular requires one to four verified fields per seed."
        )
    if (
        req.instrument != "EQUITY"
        or req.region == "ALL"
        or req.delay not in (0, 1)
        or req.final_walk_forward
        or req.correlation_checks
    ):
        raise HTTPException(422, "Only Regular EQUITY evaluation is budgeted here.")
    decays = [req.decay] if req.decays is None else list(dict.fromkeys(req.decays))
    truncations = (
        [req.truncation]
        if req.truncations is None
        else list(dict.fromkeys(req.truncations))
    )
    if not decays or not truncations:
        raise HTTPException(422, "Empty TPE domain.")
    cap = req.max_new if req.max_new is not None else max_evaluations
    reserve = (
        req.robustness_budget
        if req.robustness_budget is not None
        else max(0, cap - req.candidate_count)
    )
    if reserve >= cap or (reserve and configs < 2):
        raise HTTPException(
            422,
            "Robustness requires another market setting and at least one pilot slot.",
        )
    p.update(
        max_new=cap,
        robustness_budget=reserve,
        decays=decays,
        truncations=truncations,
        decay=decays[0],
        truncation=truncations[0],
        universe=unis[0],
    )
    seed_ops = max(service._complexity(x) for x in req.expressions)
    if seed_ops > 20:
        raise HTTPException(422, "Operator limit exceeded or invalid expression")
    expanded["max_operators"] = max(expanded["max_operators"], seed_ops)
    p.update(expanded)
    p["fields"] = resolved_fields
    p["scope"] = "selected"
    p["field_mode"] = "multiple" if max_fields > 1 else "single"
    p["primary_field_id"] = ""
    p["categories"] = {
        **req.categories,
        **{f["id"]: f.get("category", "") for f in resolved_fields if f.get("id")},
    }
    atlas = service.operator_atlas_catalog()
    p.update(
        {
            "universes": unis,
            "neutralizations": neuts,
            "max_evaluations": cap,
            "robustness_config_limit": robustness_limit,
            "catalog_policy": "selected",
            "max_catalog_fields": req.candidate_count,
            "economic_review": False,
            "speed_profile": speed_profile,
            "diversity_policy": diversity_policy,
            "novelty_pressure": float(req.novelty_pressure),
            "memory_policy": memory_policy,
            "memory_min_evidence": int(req.memory_min_evidence),
            "memory_fail_threshold": float(req.memory_fail_threshold),
            "regime_policy": regime_policy,
            "regime_pressure": float(req.regime_pressure),
            "market_space": market_space,
            "concurrency": max(3, min(8, int(req.concurrency))),
            "baselines": [],
            "direction": {
                "allowed_mutations": mutations,
                "operator_atlas": atlas,
                "windows": lookbacks or service.WINDOWS,
                "max_fields_per_expression": max_fields,
                "evolve_settings": True,
                "live_search_profile": speed_profile,
                "settings_group_limit": 1
                if speed_profile == "fast"
                else (2 if speed_profile == "balanced" else 0),
                "decay_values": decays,
                "truncation_values": truncations,
            },
            "random_seed": req.random_seed
            if req.random_seed is not None
            else secrets.randbelow(2**31),
            "specification": {
                "application_version": __version__,
                "created_at": time.time(),
                "mutation_grammar": service.MUTATION_GRAMMAR_VERSION,
                "operator_reference_hash": hashlib.sha256(
                    json.dumps(atlas, sort_keys=True).encode("utf-8")
                ).hexdigest(),
                "operator_count": len(atlas),
            },
        }
    )
    return p


class BranchReq(BaseModel):
    generation: int = Field(0, ge=0, le=1000)
    candidate_count: int | None = Field(None, ge=4, le=400)
    speed_profile: str | None = None
    concurrency: int | None = Field(None, ge=3, le=8)
    diversity_policy: str | None = None
    novelty_pressure: float | None = Field(None, ge=0, le=1)
    memory_policy: str | None = None
    memory_min_evidence: int | None = Field(None, ge=1, le=100)
    memory_fail_threshold: float | None = Field(None, ge=0, le=1)
    regime_policy: str | None = None
    regime_pressure: float | None = Field(None, ge=0, le=1)
    hypothesis: str | None = None


class Seal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str
    digest: str


_launch = RLock()


def _owner():
    try:
        return verified_session()[0].account
    except PermissionError:
        raise HTTPException(401, "Verify the current session") from None


def _validate_live(p):
    """Recheck the actual market and catalog on each approval, start and recovery."""
    records = engine.get_options().get("records", [])
    combos = {
        (u, n)
        for row in records
        if row["instrument"] == p["instrument"]
        and row["region"] == p["region"]
        and int(row["delay"]) == p["delay"]
        for u in row["universes"]
        for n in row["neutralizations"]
    }
    if any((u, n) not in combos for u in p["universes"] for n in p["neutralizations"]):
        raise HTTPException(403, "Market permission missing")
    with study.SessionLocal() as db:
        allowed = {
            row.field_id: row
            for row in db.query(M.Field)
            .filter_by(region=p["region"], delay=p["delay"])
            .filter(M.Field.field_id.in_([f["id"] for f in p["fields"]]))
        }
        for field in p["fields"]:
            f = allowed.get(field["id"])
            if (
                not f
                or f.type != field.get("type")
                or f.dataset_id != field.get("dataset_id")
            ):
                raise HTTPException(422, "Refresh verified fields in Data Explorer")
    atlas = service.operator_atlas_catalog()
    if (
        not atlas
        or p["specification"]["operator_reference_hash"]
        != hashlib.sha256(json.dumps(atlas, sort_keys=True).encode()).hexdigest()
    ):
        raise HTTPException(409, "Refresh the Regular operator catalog")
    if p["specification"]["mutation_grammar"] != service.MUTATION_GRAMMAR_VERSION:
        raise HTTPException(409, "Study version changed")


def _estimate(owner, p):
    _validate_live(p)
    try:
        return study.prepare(owner, p)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/preview")
def preview(req: StudyReq):
    p = _protocol(req)
    report = service.preview(p)
    report["map"] = elite_map(
        "preview-" + secrets.token_hex(8),
        "regular_preview",
        report["generated_candidates"],
        p["fields"],
    )
    report["max_configurations"] = p["max_new"]
    report["random_seed"] = p["random_seed"]
    return report


@router.post("/runs/preview")
def estimate(req: StudyReq):
    return _estimate(_owner(), _protocol(req))


def _submit(owner, rid, job):
    def task(progress, should_cancel):
        try:
            scope, session = verified_session()
            if scope.account != owner:
                raise PermissionError
            with study.SessionLocal() as db:
                run = study.require(db, owner, rid)
                if run.job_id != job:
                    raise ValueError
                pending = {
                    service.sim.EvolutionTransport.marker(rid, t.group_id)
                    for t in study.trials(db, run)
                    if t.status == "pending" and t.receipt
                }
            with simulation_permit(
                grand_root(), owner, resume_markers=pending
            ) as issuer:
                transport = service.sim.EvolutionTransport(
                    owner, rid, issuer.directory, scope, session
                )
                transport.remaining = service.sim.regular_quota(grand_root(), owner)
                return study.drive(owner, rid, transport, progress, should_cancel)
        except Exception:
            with study.write() as db:
                run = study.require(db, owner, rid)
                if run.job_id == job and run.status == "running":
                    run.status = "interrupted"
            raise RuntimeError(
                "Evolution interrupted. Check session, permissions and saved receipts."
            ) from None

    return jobs.submit("evolution-study", task, job_id=job)


def _allow():
    if not get_settings().evolution_live_enabled:
        raise HTTPException(403, "Evolution Live is disabled")


@router.post("/runs")
def create(req: Seal):
    _allow()
    owner = _owner()
    with _launch:
        with study.SessionLocal() as db:
            row = (
                db.query(M.SearchRun)
                .filter_by(owner=owner, kind="evolution", preview_id=req.preview_id)
                .first()
            )
            if not row or row.digest != req.digest:
                raise HTTPException(409, "Missing or changed estimate")
            if row.job_id:
                return dict(run_id=row.run_id, job_id=row.job_id)
            p = json.loads(row.protocol_json)
            rid = row.run_id
        _validate_live(p)
        job = secrets.token_hex(6)
        try:
            study.confirm(owner, rid, job)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        _submit(owner, rid, job)
        return dict(run_id=rid, job_id=job)


def _load(owner, rid):
    with study.SessionLocal() as db:
        try:
            row = study.require(db, owner, rid)
        except ValueError:
            raise HTTPException(404, "Study not found") from None
        return json.loads(row.protocol_json)


@router.get("/jobs/{job_id}")
def job(job_id: str):
    with study.SessionLocal() as db:
        row = (
            db.query(M.SearchRun)
            .filter_by(owner=_owner(), kind="evolution", job_id=job_id)
            .first()
        )
        if not row:
            raise HTTPException(404, "Job not found")
        item = jobs.get(job_id) or {}
        return dict(
            id=job_id,
            run_id=row.run_id,
            status=row.status,
            **{k: item.get(k) for k in ("done", "total", "message", "generation")},
        )


def _interrupt(owner, rid):
    with _launch, study.write() as db:
        run = study.require(db, owner, rid)
        if run.status == "running" and not jobs.is_active(run.job_id):
            run.status = "interrupted"
            if run.command == "cancel":
                run.status = (
                    "reconcile"
                    if any(t.status == "pending" for t in study.trials(db, run))
                    else "cancelled"
                )
            for t in study.trials(db, run):
                if t.status == "sending":
                    t.status = "unknown"
                    run.status = "reconcile"


def _command(rid, job, action):
    owner = _owner()
    p = _load(owner, rid)
    with _launch:
        _interrupt(owner, rid)
        next_job = None
        if action == "resume":
            _allow()
            if jobs.is_active(job):
                raise HTTPException(409, "Job still active")
            _validate_live(p)
            next_job = secrets.token_hex(6)
        try:
            study.control(owner, rid, job, action, next_job)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if next_job:
            _submit(owner, rid, next_job)
        return dict(run_id=rid, job_id=next_job or job, action=action)


@router.post("/runs/{run_id}/pause")
def pause(run_id: int, job_id: str):
    return _command(run_id, job_id, "pause")


@router.post("/runs/{run_id}/cancel")
def cancel(run_id: int, job_id: str):
    return _command(run_id, job_id, "cancel")


@router.post("/runs/{run_id}/resume")
def resume(run_id: int, job_id: str):
    return _command(run_id, job_id, "resume")


@router.post("/runs/{run_id}/reproduce")
def reproduce(run_id: int):
    owner = _owner()
    return _estimate(
        owner, dict(_load(owner, run_id), parent_run_id=run_id, source="reproduce")
    )


@router.post("/runs/{run_id}/branch")
def branch(run_id: int, req: BranchReq):
    owner = _owner()
    p = _load(owner, run_id)
    with study.SessionLocal() as db:
        records = study.trials(db, study.require(db, owner, run_id))
        seeds = [
            study.render(t)["expression"]
            for t in records
            if t.phase == "pilot"
            and t.status == "done"
            and (not req.generation or req.generation == t.generation)
        ]
    if not seeds:
        raise HTTPException(422, "No measured generation")
    args = {k: p[k] for k in StudyReq.model_fields if k in p}
    args.update(req.model_dump(exclude={"generation"}, exclude_none=True))
    args.update(
        expressions=seeds, parent_run_id=run_id, source=f"generation-{req.generation}"
    )
    return _estimate(owner, _protocol(StudyReq(**args)))


@router.get("/runs")
def runs(limit: int = 30):
    owner = _owner()
    with study.SessionLocal() as db:
        rows = (
            db.query(M.SearchRun)
            .filter_by(owner=owner, kind="evolution")
            .filter(M.SearchRun.status != "preview")
            .order_by(M.SearchRun.run_id.desc())
            .limit(min(100, max(1, limit)))
        )
        return dict(
            owner=hashlib.sha256(owner.encode()).hexdigest()[:16],
            live_enabled=get_settings().evolution_live_enabled,
            runs=[
                dict(
                    run_id=r.run_id,
                    job_id=r.job_id,
                    status=r.status,
                    created_at=r.created_at,
                )
                for r in rows
            ],
        )


@router.get("/runs/{run_id}/replay")
@router.get("/runs/{run_id}")
def detail(run_id: int, page: int = 1, size: int = 50):
    owner = _owner()
    _load(owner, run_id)
    _interrupt(owner, run_id)
    return study.detail(owner, run_id, max(page, 1), min(200, max(1, size)))
