"""SuperAlpha module — its own separated capability: vocabulary, selection template
expansion, static validation, the ≥10-component preflight count, LLM suggestion, and
simulation with the success gate. Selection/count/suggest and simulate run as jobs."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from typing import Annotated, Literal
import re
import secrets
from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field
from app.core.config import get_settings
from app.db import base
from app.memetic.identity import verified_session, grand_root
from app.memetic.gateway import simulation_permit
from app.super import adaptive as store
from app.simulation.service import normalize_test_period

from app.core.jobs import jobs
from app.super import service

PREFIX = "/api/super"
router = APIRouter()


@router.get("/vocab")
def vocab():
    return service.vocab()


class ExpandReq(BaseModel):
    templates: list[str] = []
    variables: dict[str, list] = {}
    paired: list[list[str]] = []
    max_expressions: int = 500


@router.post("/expand")
def expand(req: ExpandReq):
    return service.expand(req.templates, req.variables, req.paired, req.max_expressions)


class SuperValidateReq(BaseModel):
    selections: list[str] = []
    combos: list[str] = []


@router.post("/validate")
def validate(req: SuperValidateReq):
    return service.validate(req.selections, req.combos)


class PreviewReq(BaseModel):
    selections: list[str]
    region: str = "USA"
    delay: int = 1
    instrument: str = "EQUITY"
    selection_limit: int = 1000
    selection_handling: str = "POSITIVE"
    min_count: int = service.SUPER_MIN_COMPONENTS


@router.post("/selection/preview")
def preview(req: PreviewReq):
    def task(progress, should_cancel):
        return service.selection_preview(
            req.selections,
            req.region,
            req.delay,
            req.instrument,
            req.selection_limit,
            req.selection_handling,
            req.min_count,
            progress,
            should_cancel,
        )

    return {
        "job_id": jobs.submit(
            "selection", task, checkpoint={"super_owner": _scope().account}
        )
    }


class SuggestReq(BaseModel):
    kind: str = "selection"
    region: str = "USA"
    delay: int = 1
    instrument: str = "EQUITY"
    universe: str = "TOP3000"
    n: int = 8
    own: bool = True


@router.post("/suggest")
def suggest(req: SuggestReq):
    if req.kind not in ("selection", "combo"):
        raise HTTPException(400, "kind must be 'selection' or 'combo'")

    def task(progress, should_cancel):
        return service.suggest(
            req.kind,
            req.region,
            req.delay,
            req.instrument,
            req.universe,
            req.n,
            req.own,
            progress,
        )

    return {
        "job_id": jobs.submit(
            "super_suggest", task, checkpoint={"super_owner": _scope().account}
        )
    }


class SuperSimulationReq(BaseModel):
    selections: list[str]
    combos: list[str] = ["1"]
    region: str = "USA"
    delay: int = 1
    instrument: str = "EQUITY"
    universes: list[str] = ["ILLIQUID_MINVOL1M"]
    neutralizations: list[str] = ["FAST"]
    decay: int = 10
    truncation: float = 0.08
    test_period: str = "P0Y"
    pasteurization: str = "ON"
    unit_handling: str = "VERIFY"
    nan_handling: str = "OFF"
    max_trade: str = "OFF"
    selection_limit: int = 1000
    selection_handling: str = "POSITIVE"
    concurrency: int = 3
    max_turnover: float = 0.70
    max_corr: float = 0.70
    min_sharpe: float | None = None
    min_fitness: float | None = None
    tag: str = ""
    winner_tag: str = ""
    winner_color: str = "GREEN"
    tag_winners_above: float = 1.0
    check_submission: bool = False


@router.post("/simulate")
def simulate(req: SuperSimulationReq):
    from app.simulation.service import gate_thresholds

    t = gate_thresholds(req.delay)
    ms = req.min_sharpe if req.min_sharpe is not None else t["sharpe"]
    mf = req.min_fitness if req.min_fitness is not None else t["fitness"]

    def task(progress, should_cancel):
        return service.run_simulation(
            selections=req.selections,
            combos=req.combos or ["1"],
            region=req.region,
            delay=req.delay,
            instrument=req.instrument,
            universes=req.universes,
            neutralizations=req.neutralizations,
            decay=req.decay,
            truncation=req.truncation,
            test_period=req.test_period,
            pasteurization=req.pasteurization,
            unit_handling=req.unit_handling,
            nan_handling=req.nan_handling,
            max_trade=req.max_trade,
            selection_limit=req.selection_limit,
            selection_handling=req.selection_handling,
            concurrency=req.concurrency,
            max_turnover=req.max_turnover,
            min_sharpe=ms,
            min_fitness=mf,
            max_corr=req.max_corr,
            tag=req.tag,
            winner_tag=req.winner_tag,
            winner_color=req.winner_color,
            tag_winners_above=req.tag_winners_above,
            check_submission=req.check_submission,
            progress=progress,
            should_cancel=should_cancel,
        )

    return {
        "job_id": jobs.submit(
            "super", task, checkpoint={"super_owner": _scope().account}
        )
    }


def _scope():
    try:
        return verified_session()[0]
    except PermissionError:
        raise HTTPException(401, "Verify the current session") from None


class AdaptiveSearchReq(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, str_strip_whitespace=True
    )
    selections: list[Annotated[str, Field(min_length=1, max_length=8192)]] = Field(
        min_length=1, max_length=500
    )
    combos: list[Annotated[str, Field(min_length=1, max_length=8192)]] = Field(
        default=["1"], min_length=1, max_length=500
    )
    region: str = "USA"
    delay: int = Field(1, ge=0, le=1)
    instrument: str = "EQUITY"
    universes: list[str] = Field(default=["ILLIQUID_MINVOL1M"], min_length=1)
    neutralizations: list[str] = Field(default=["FAST"], min_length=1)
    decays: list[Annotated[int, Field(ge=0, le=2147483647)]] = Field(
        default=[4, 10, 20], min_length=1, max_length=500
    )
    truncations: list[Annotated[float, Field(ge=0, le=1)]] = Field(
        default=[0.04, 0.08, 0.12], min_length=1, max_length=500
    )
    test_period: str = "P0Y"
    budget: int = Field(24, ge=1, le=500)
    selection_limit: int = Field(1000, ge=service.SUPER_MIN_COMPONENTS, le=2147483647)
    selection_handling: Literal["POSITIVE", "NON_ZERO", "NON_NAN"] = "POSITIVE"
    own_only: bool = False
    max_turnover: float = Field(0.70, ge=0, le=1)
    max_corr: float = Field(0.70, ge=0, le=1)
    check_submission: bool = False
    random_seed: int = Field(0, ge=0, le=2147483647)


class AdaptiveSeal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str
    digest: str


def _permissions(p):
    allowed = {
        (u, n)
        for rec in service.engine.get_options().get("records", [])
        if rec["instrument"] == p["instrument"]
        and rec["region"] == p["region"]
        and int(rec["delay"]) == p["delay"]
        for u in rec["universes"]
        for n in rec["neutralizations"]
    }
    if any((u, n) not in allowed for u in p["universes"] for n in p["neutralizations"]):
        raise HTTPException(403, "Market unavailable for this account")
    scopes = set(service.engine.operators_df().get("scope", []))
    if not {"SELECTION", "COMBO"}.issubset(scopes):
        raise HTTPException(403, "SuperAlpha permission required")
    for key, kind in (("selections", "SELECTION"), ("combos", "COMBO")):
        valid, rejected = service._validator(kind).partition(p[key])
        if rejected or not valid:
            raise HTTPException(422, f"Invalid {kind} expression")


@router.post("/adaptive-search/preview")
def adaptive_preview(req: AdaptiveSearchReq):
    owner = _scope().account
    p = req.model_dump()
    if not re.fullmatch(
        r"(?:\d{1,5}[YMD]?|P(?=\d)(?:\d{1,5}Y)?(?:\d{1,5}M)?(?:\d{1,5}D)?)",
        req.test_period.upper(),
    ):
        raise HTTPException(422, "Invalid test period")
    p["test_period"] = normalize_test_period(req.test_period)
    if req.own_only:
        p["selections"] = [
            s
            if s == "own" or (s.startswith("own && ") and "||" not in s)
            else f"own && ({s})"
            for s in req.selections
        ]
    raw = store.size(p)
    _permissions(p)
    store.deduplicate(p)
    return dict(
        store.preview(owner, p, raw - store.size(p)),
        enabled=get_settings().adaptive_search_enabled,
        benchmark_seed=store.build_super_benchmark_seed(p),
    )


@router.post("/adaptive-search")
def adaptive_search(req: AdaptiveSeal):
    if not get_settings().adaptive_search_enabled:
        raise HTTPException(403, "Adaptive Search disabled")
    scope = _scope()
    owner = scope.account
    try:
        with base.SessionLocal() as db:
            run, p = store.approved(db, owner, req.preview_id, req.digest)
            if run.job_id:
                return dict(job_id=run.job_id, optimizer_id=run.run_id)
        _permissions(p)
        with store.write() as db:
            run, p = store.approved(db, owner, req.preview_id, req.digest)
            if run.job_id:
                return dict(job_id=run.job_id, optimizer_id=run.run_id)
            rid = run.run_id
            jid = secrets.token_hex(6)
            run.status = "running"
            run.job_id = jid
    except ValueError as exc:
        raise HTTPException(409, "Preview invalid or expired") from exc

    def current_session():
        current, session = verified_session()
        if (
            not get_settings().adaptive_search_enabled
            or current.account != owner
            or current.session_epoch != scope.session_epoch
        ):
            raise PermissionError
        return session

    def task(progress, should_cancel):
        from contextlib import ExitStack

        with ExitStack() as stack:
            try:
                stack.enter_context(simulation_permit(grand_root(), owner))
            except (OSError, RuntimeError):
                return store.finish(owner, rid, jid, "busy")
            return service.run_adaptive_search(
                owner=owner,
                optimizer_id=rid,
                job_id=jid,
                protocol=p,
                current_session=current_session,
                progress=progress,
                should_cancel=should_cancel,
            )

    try:
        jobs.submit(
            store.KIND,
            task,
            job_id=jid,
            checkpoint=dict(super_owner=owner, optimizer_id=rid),
        )
    except Exception:
        store.finish(owner, rid, jid, "error")
        raise HTTPException(503, "Adaptive worker unavailable") from None
    return dict(job_id=jid, optimizer_id=rid)


@router.get("/adaptive-search")
def adaptive_runs():
    owner = _scope().account
    with base.SessionLocal() as db:
        from app.db.models import SearchRun

        found = (
            store.runs(db, owner)
            .filter(SearchRun.job_id != "")
            .order_by(SearchRun.run_id.desc())
        )
        return dict(
            enabled=get_settings().adaptive_search_enabled,
            runs=[
                dict(optimizer_id=r.run_id, job_id=r.job_id, status=r.status)
                for r in found
            ],
        )


@router.get("/adaptive-search/{optimizer_id}")
def history(
    optimizer_id: int,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 50,
    order: Literal["history", "rank"] = "history",
):
    owner = _scope().account
    with base.SessionLocal() as db:
        run = store.runs(db, owner).filter_by(run_id=optimizer_id).first()
        if not run or not run.job_id:
            raise HTTPException(404, "Unknown optimizer")
        result = service.adaptive_history(db, run, page, size, order)
        for item in result["history"]:
            item["dossier_key"] = store.trial_dossier_key(item)
        return result


def _job(jid, owner):
    item = jobs.get(jid, super_owner=owner)
    if item.get("kind") not in {"selection", "super_suggest", "super", store.KIND}:
        raise HTTPException(404, "Unknown SuperAlpha job")
    if item["kind"] == store.KIND:
        with base.SessionLocal() as db:
            run = store.runs(db, owner).filter_by(job_id=jid).first()
            if not run:
                raise HTTPException(404, "Unknown optimizer")
            item.update(optimizer_id=run.run_id, status=run.status)
    item.pop("trace", None)
    return item


@router.get("/jobs/{jid}")
def job(jid: str):
    return _job(jid, _scope().account)


@router.post("/jobs/{jid}/cancel")
def cancel(jid: str, optimizer_id: int | None = None):
    owner = _scope().account
    item = _job(jid, owner)
    kind = item["kind"]
    if kind == store.KIND:
        if optimizer_id != item["optimizer_id"]:
            raise HTTPException(409, "Optimizer and job must match")
        with store.write() as db:
            run = store.runs(db, owner).filter_by(job_id=jid, run_id=optimizer_id).one()
            if run.status != "running":
                return {"cancelled": False}
            run.command = "cancel"
    elif kind != "super" or optimizer_id is not None:
        raise HTTPException(409, "Wrong SuperAlpha mode")
    return {"cancelled": jobs.cancel(jid, super_owner=owner, super_kind=kind)}
