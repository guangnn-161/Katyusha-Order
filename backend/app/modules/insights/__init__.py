"""Cross-workspace research intelligence computed from the local evidence ledger."""
from collections import defaultdict
import json
from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from app.db.base import SessionLocal
from app.db import models as M
from app.core.jobs import jobs

PREFIX="/api/insights"; router=APIRouter()

@router.get("/overview")
def overview():
    with SessionLocal() as db:
        result_count=db.scalar(select(func.count()).select_from(M.SimResult)) or 0
        expressions=db.scalar(select(func.count(func.distinct(M.SimResult.expression)))) or 0
        passed=db.scalar(select(func.count()).select_from(M.SimResult).where(M.SimResult.passed_gate.is_(True))) or 0
        base={"funnel":{"fields":db.scalar(select(func.count()).select_from(M.FieldConcept)) or 0,
          "hypotheses":db.scalar(select(func.count()).select_from(M.SavedHypothesis)) or 0,
          "expressions":expressions,"simulations":result_count,"useful":passed},
          "jobs":jobs.list_recent(80),"request_history":[{"id":x.id,"used":x.requests_used,"budget":x.request_budget,"status":x.status,"at":x.created_at} for x in db.scalars(select(M.CatalogSyncRun).order_by(desc(M.CatalogSyncRun.created_at)).limit(30)).all()]}
    from app.analytics import service as analytics_service
    from app.experiment_core import planner as experiment_planner
    intel=analytics_service.experiment_intelligence(3000)
    debt={x["kind"]:int(x["candidates_missing"]) for x in intel.get("evidence_debt",[])}
    # Allocation is descriptive: direct research attention toward measured debt rather than a hard-coded split.
    raw={"proposal":max(1,len(intel.get("strategy_yield",[]))),
         "pilot":max(1,int(intel.get("unique_candidates",0))//20),
         "robustness":max(1,sum(debt.values())),
         "transfer":max(1,debt.get("delay_transfer",0)+debt.get("region_transfer",0)),
         "review":max(1,debt.get("correlation",0)+debt.get("pnl_statistics",0))}
    total=sum(raw.values());allocation=[{"stage":k,"share":round(100*v/total,1),"basis":v} for k,v in raw.items()]
    base.update({"allocation":allocation,"experiment_intelligence":intel,"next_actions":experiment_planner.next_best_actions(12),
                 "allocation_note":"Allocation reflects current measured evidence/search debt; it is not a performance recommendation."})
    return base

@router.get("/fields")
def field_insights(region:str="",delay:int|None=None,universe:str=""):
    with SessionLocal() as db:
        rows=db.scalars(select(M.FieldConcept)).all()
        q=select(M.FieldAvailability)
        if region:
            q=q.where(M.FieldAvailability.region==region)
        if delay is not None:
            q=q.where(M.FieldAvailability.delay==delay)
        if universe:
            q=q.where(M.FieldAvailability.universe==universe)
        av=db.scalars(q).all()
    availability=defaultdict(list)
    for x in av:
        availability[x.field_id].append(x)
    buckets=defaultdict(list)
    for x in rows:
        key=" ".join(sorted(set((x.description or "").lower().split())))[:180]; buckets[key].append(x.field_id)
    duplicates=[v for k,v in buckets.items() if k and len(v)>1]
    out=[]
    for x in rows:
        aa=availability.get(x.field_id,[]); saturation=max([a.alpha_count for a in aa] or [0]); coverage=max([a.coverage for a in aa] or [0])
        compatible=["vec reduction"] if x.type.upper()=="VECTOR" else ["time series","cross sectional"]
        if x.nature in {"event","flag","sparse"}: compatible=["event gate","persistence","time since change"]
        out.append({"id":x.field_id,"saturation":saturation,"coverage":coverage,"type":x.type,"nature":x.nature,"compatible":compatible})
    return {"fields":out,"near_duplicates":duplicates,"capacity":sum(max(1,4-min(3,x["saturation"]//100)) for x in out)}

@router.get("/results")
def result_intelligence(limit:int=5000):
    sample_limit=max(100,min(int(limit or 5000),10000))
    with SessionLocal() as db:
        total=int(db.scalar(select(func.count()).select_from(M.SimResult)) or 0)
        rows=db.scalars(select(M.SimResult).order_by(desc(M.SimResult.created_at)).limit(sample_limit)).all()
    from app.experiment_core.identity import structural_family_fingerprint, structural_family_signature
    fam=defaultdict(list)
    signatures={}
    for x in rows:
        try:
            key=structural_family_fingerprint(x.expression)[:12];signatures[key]=structural_family_signature(x.expression)
        except Exception:
            key="unparsed:"+str(x.id)
        fam[key].append(x)
    families=[]
    for key,xs in fam.items():
        sharpes=[x.sharpe for x in xs if x.sharpe is not None]; fits=[x.fitness for x in xs if x.fitness is not None]
        families.append({"id":key,"signature":signatures.get(key,"unparsed"),"trials":len(xs),"best_sharpe":max(sharpes or [None]),"best_fitness":max(fits or [None]),"expression":xs[0].expression})
    warnings=[]
    if total>500: warnings.append(f"{total} simulations are stored; treat isolated winners as multiple-testing risks.")
    if total>len(rows): warnings.append(f"Family intelligence is computed from the latest {len(rows)} of {total} simulations to keep the dashboard responsive.")
    return {"families":sorted(families,key=lambda x:x["best_fitness"] or -99,reverse=True)[:100],"warnings":warnings,"trial_count":total,"sampled_trials":len(rows)}

class SnapshotReq(BaseModel): name:str="Catalog snapshot"
@router.post("/catalog/snapshot")
def snapshot(req:SnapshotReq):
    from app.catalog import service
    payload=service.export_catalog()
    with SessionLocal() as db:
        row=M.CatalogSnapshot(name=req.name,payload_json=json.dumps(payload));db.add(row);db.commit();return {"id":row.id,"name":row.name}

@router.get("/catalog/snapshots")
def snapshots():
    with SessionLocal() as db: rows=db.scalars(select(M.CatalogSnapshot).order_by(desc(M.CatalogSnapshot.created_at))).all()
    return {"snapshots":[{"id":x.id,"name":x.name,"created_at":x.created_at} for x in rows]}


# -- learning shared by every panel (see app/insights/learning.py) --

@router.get("/priors")
def priors(region:str="",delay:int|None=None):
    """Operator evidence from your own results (smoothed); used to order exploration."""
    from app.insights import learning
    return {"operators":learning.operator_priors(region,delay),"boosted":sorted(learning.boosted_operators(region,delay))}


@router.get("/learned")
def learned(days:int=7):
    """What we learned this period, with next hypotheses for Alpha Lab."""
    from app.insights import learning
    return learning.weekly_learning(max(1,min(int(days),90)))


@router.get("/report")
def report(since:float=0):
    """Everything that finished since a timestamp (the 'while you were away' report)."""
    from app.insights import learning
    return learning.since_report(since)


@router.get("/shortlist")
def shortlist(region:str="",delay:int|None=None,n:int=20):
    """Passing alphas ranked by quality and uniqueness versus the submitted portfolio, one per idea."""
    from app.insights import learning
    return learning.shortlist(region,delay,max(1,min(int(n),200)))
