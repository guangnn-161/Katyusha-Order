from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.core.jobs import jobs
from app.portfolio import service

PREFIX="/api/portfolio"
router=APIRouter()

class AlphaSetReq(BaseModel):
    alpha_ids:list[str]

class PortfolioReq(AlphaSetReq):
    threshold:float=.7
    years:int=4
    max_members:int=5
    min_robustness_evidence:float=Field(0.0,ge=0,le=1)
    min_unique_datasets:int=Field(0,ge=0,le=20)

class EvolutionReq(PortfolioReq):
    population:int=40
    generations:int=12
    seed:int=17

class MetaReq(AlphaSetReq):
    mode:str="rank_blend"

class BacktestReq(AlphaSetReq):
    weights:list[float]
    years:int=4

@router.post("/pareto")
def pareto(req:AlphaSetReq):
    return service.pareto(req.alpha_ids)

@router.post("/build")
def build(req:PortfolioReq):
    def task(progress,should_cancel):
        return service.build(req.alpha_ids,threshold=req.threshold,years=req.years,max_members=req.max_members,progress=progress,
                             min_robustness_evidence=req.min_robustness_evidence,min_unique_datasets=req.min_unique_datasets)
    return {"job_id":jobs.submit("portfolio-build",task)}

@router.post("/evolve")
def evolve(req:EvolutionReq):
    def task(progress,should_cancel):
        return service.evolve(req.alpha_ids,threshold=req.threshold,years=req.years,max_members=req.max_members,
                              population=req.population,generations=req.generations,seed=req.seed,progress=progress,
                              min_robustness_evidence=req.min_robustness_evidence,min_unique_datasets=req.min_unique_datasets)
    return {"job_id":jobs.submit("portfolio-evolution",task)}


@router.post("/backtest")
def backtest(req:BacktestReq):
    def task(progress,should_cancel):
        return service.backtest(req.alpha_ids,req.weights,years=req.years,progress=progress)
    return {"job_id":jobs.submit("portfolio-backtest",task)}

@router.post("/meta-alpha")
def meta_alpha(req:MetaReq):
    try:return service.create_meta_alpha(req.alpha_ids,req.mode)
    except (RuntimeError,ValueError) as exc:raise HTTPException(400,str(exc))

@router.get("/runs")
def runs(limit:int=50):
    return {"runs":service.list_runs(limit)}

@router.get("/jobs/{jid}")
def job(jid:str):
    j=jobs.get(jid)
    if not j:raise HTTPException(404,"no such job")
    return j
