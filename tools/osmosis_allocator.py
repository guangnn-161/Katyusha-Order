"""Read-only Osmosis allocator. Writes a local snapshot and proposal; never PATCHes BRAIN."""
from __future__ import annotations
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend/vendor")]


def split_points(weights, total, ids):
    import numpy as np
    raw = np.asarray(weights, dtype=float)
    raw = raw.clip(0)
    raw = raw / raw.sum() * total
    pts = np.floor(raw).astype(int)
    order = sorted(range(len(pts)), key=lambda i: (-(raw[i] - pts[i]), ids[i]))
    for i in order[:total - int(pts.sum())]:
        pts[i] += 1
    return dict(zip(ids, map(int, pts)))


def annual_sharpe(x):
    import numpy as np
    sigma = float(np.std(x, ddof=1))
    return float(np.mean(x) * np.sqrt(252) / sigma) if sigma > 1e-12 else None


def make_weights(train):
    import numpy as np
    from scipy.optimize import minimize
    n = train.shape[1]
    if n < 2:
        raise ValueError("At least two complete PnL series needed")
    cov = np.atleast_2d(np.cov(train, rowvar=False))
    cov = .75 * cov + .25 * np.diag(cov.diagonal())
    means = train.mean(axis=0)
    means = .75 * means + .25 * np.median(means)
    cap = max(.20, 1/n)
    eq = np.ones(n) / n
    gross_scale = np.median(np.sqrt(np.maximum(cov.diagonal(), 0)))
    if not gross_scale > 0:
        raise ValueError("Degenerate PnL series")
    cov /= gross_scale**2
    means /= gross_scale
    def loss(w):
        return -float(w @ means) / max(float(w @ cov @ w), 1e-12)**.5
    fit = minimize(loss, eq, method="SLSQP", bounds=[(0,cap)]*n,
                   constraints=[{"type":"eq", "fun":lambda w: w.sum()-1}],
                   options={"maxiter":250,"ftol":1e-11})
    if not fit.success or abs(fit.x.sum() - 1) > 1e-6:
        raise ValueError("Weight optimization failed: " + str(fit.message))
    top = np.argsort(-fit.x, kind="stable")[:min(10,n)]
    reserve = np.zeros(n)
    reserve[top] = 1 / len(top)
    return .80 * fit.x + .20 * reserve


def journal(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def main():
    import numpy as np
    import pandas as pd
    from app.brain import engine
    from app.account.service import _fetch_alpha_range
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out",type=Path,required=True)
    ns = ap.parse_args()
    ns.out.mkdir(parents=True, exist_ok=False)
    session = engine.require_session()
    asof = datetime.now(timezone.utc)
    found = {}
    stats = {}
    for hidden in (False, True):
        _fetch_alpha_range(session,datetime(2000,1,1,tzinfo=timezone.utc),asof,hidden,
                           found,lambda **_:None,lambda:False,stats)
    scopes = defaultdict(list)
    for aid,row in found.items():
        st = row.get("settings") or {}
        if not st.get("region") or st.get("delay") is None:
            continue
        scope = st["region"] + "/D" + str(st["delay"])
        scopes[scope].append({"id":aid,"type":row.get("type"),"status":row.get("status"),
                              "points":int(row.get("osmosisPoints") or 0)})
    snapshot = {"as_of":asof.isoformat(),"account_submitted_count":len(found),"scopes":dict(scopes)}
    journal(ns.out / "snapshot.json", snapshot)
    funded = {scope:rows for scope, rows in scopes.items() if any(x["points"]>0 for x in rows)}
    print(json.dumps({"snapshot":ns.out.name,"funded":{k:sum(a["points"] for a in v) for k,v in funded.items()}},ensure_ascii=True),flush=True)

    root = engine.ace.brain_api_url
    def read_pnl(a):
        aid=a["id"]
        for name in ("daily-pnl","pnl"):
            for _ in range(4):
                try:
                    r=session.get(root + "/alphas/" + aid + "/recordsets/" + name,timeout=18)
                    if r.status_code in (401,403): return aid,None,f"HTTP {r.status_code}"
                    wait=float(r.headers.get("Retry-After") or 0)
                    if wait or r.status_code==429:
                        time.sleep(min(max(wait,2),15)); continue
                    if not r.ok: break
                    data=r.json(); records=data.get("records")
                    if not isinstance(records,list) or not records: break
                    cols=[v["name"] for v in data["schema"]["properties"]]
                    tab=pd.DataFrame(records,columns=cols).set_index("date")
                    col=next((c for c in tab if c.lower() in ("pnl","dailypnl","daily_pnl","cumulativepnl")),None)
                    if col is None: break
                    v=pd.to_numeric(tab[col],errors="coerce")
                    v.index=pd.to_datetime(v.index,errors="coerce",utc=True)
                    v=v[~v.index.isna()].sort_index()
                    v=v[~v.index.duplicated(keep="last")].dropna()
                    if name=="pnl": v=v.diff().dropna()
                    v=v[np.isfinite(v)]
                    if len(v)>=100: return aid,v,None
                    break
                except Exception as e:
                    return aid,None,type(e).__name__
        return aid,None,"missing or short PnL"

    report={"as_of":asof.isoformat(),"method":"Long-only target, 20% cap and reserve for ten funded names; 25% move toward target; train/test split 75/25 on same dates. Historical backtest, not official Genius/COP.","scopes":{}}
    for scope,rows in funded.items():
        total=sum(a["points"] for a in rows)
        eligible=[a for a in rows if a["status"]=="ACTIVE" ]
        query=sorted(eligible,key=lambda a:(-a["points"],a["id"]))
        before={a["id"]:a["points"] for a in rows if a["points"]>0}
        missing={}
        series={}
        with ThreadPoolExecutor(max_workers=3) as pool:
            for idx,(aid,v,err) in enumerate(pool.map(read_pnl,query),1):
                if v is None: missing[aid]=err
                else: series[aid]=v
                if idx%15==0: print(scope,idx,"/",len(query),flush=True)
        result={"points_before":total,"eligible_screened":len(query),"series_loaded":len(series),"missing":missing}
        report["scopes"][scope]=result
        try:
            if not series: raise ValueError("No usable PnL")
            end=max(v.index.max() for v in series.values())
            start=end-pd.DateOffset(years=2)
            aligned=pd.concat({aid:v.loc[start:end] for aid,v in series.items()},axis=1).sort_index()
            usable=[aid for aid in aligned if aligned[aid].notna().sum()>=max(100,int(.85*len(aligned)))]
            if len(usable)<10: raise ValueError("Fewer than ten sufficiently complete series")
            dates=aligned[usable].notna().sum(axis=1)>=int(.90*len(usable))
            matrix=aligned.loc[dates,usable].dropna(how="any")
            if len(matrix)<120: raise ValueError("Fewer than 120 fully common observations")
            train,test=np.split(matrix.to_numpy(),[int(.75*len(matrix))])
            target=make_weights(train)
            complete_baseline=set(before)<=set(usable)
            if not complete_baseline: raise ValueError("Baseline has missing PnL; keep the current portfolio")
            curr=np.array([before.get(aid,0)/total for aid in usable])
            weights=.75*curr+.25*target
            points=split_points(weights,total,usable)
            candidate={aid:p for aid,p in points.items() if p>0}
            if sum(points.values()) != total or sum(p>0 for p in points.values())<10:
                raise ValueError("Proposal violates scope requirements")
            proposed=np.array([points[aid]/total for aid in usable])
            eq=np.full(len(usable),1/len(usable))
            base=annual_sharpe(test@curr) if complete_baseline else None
            after=annual_sharpe(test@proposed)
            result.update({"pnl_from":str(matrix.index[0].date()),"pnl_to":str(matrix.index[-1].date()),
               "n_train":len(train),"n_test":len(test),"test_start":str(matrix.index[len(train)].date()),
               "usable":len(usable),"before":before,"proposal":candidate,"points_after":sum(candidate.values()),
               "one_way_moved":sum(max(0,n-before.get(aid,0)) for aid,n in candidate.items()),
               "baseline_complete":complete_baseline,"baseline_test_sharpe":base,
               "equal_weight_test_sharpe":annual_sharpe(test@eq),"proposal_test_sharpe":after,
               "funded_before":len(before),"funded_after":len(candidate),"beats_baseline":base is not None and after is not None and after > base})
        except ValueError as e:
            result["blocked"]=str(e)
        journal(ns.out / "proposal.json",report)
        summary={k:v for k,v in result.items() if k not in ("before","proposal","missing")}
        print(json.dumps({"scope":scope,**summary},ensure_ascii=True),flush=True)


if __name__ == "__main__":
    main()

