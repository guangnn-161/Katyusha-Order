from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.account import service
from app.db.base import Base


def isolated(monkeypatch, tmp_path):
    eng=create_engine(f"sqlite:///{tmp_path/'alphas.db'}",poolclass=NullPool)
    Base.metadata.create_all(eng)
    sessions=sessionmaker(bind=eng,expire_on_commit=False)
    monkeypatch.setattr(service,"SessionLocal",sessions)
    monkeypatch.setattr(service,"init_db",lambda:None)
    return sessions


def test_fetch_all_history_splits_large_brain_windows_and_persists_settings(monkeypatch,tmp_path):
    isolated(monkeypatch,tmp_path)
    monkeypatch.setattr(service.engine,"require_session",lambda:object())
    calls=[]
    alpha={
        "id":"A123","status":"SUBMITTED","type":"REGULAR","dateCreated":"2025-05-03T12:00:00Z",
        "regular":{"code":"rank(close)"},
        "settings":{"instrumentType":"EQUITY","region":"JPN","delay":1,"universe":"TOP1600",
                    "neutralization":"INDUSTRY","decay":6,"truncation":0.05},
        "is":{"sharpe":1.7,"fitness":1.2,"turnover":0.3},
    }
    def fake_query(session,*,lo,hi,hidden,offset=0,limit=50):
        calls.append((lo,hi,hidden,offset))
        # Force the broad all-history window to split instead of relying on >1000 offsets.
        if (hi-lo).days>500:
            return {"count":1205,"results":[]}
        if not hidden and lo <= datetime(2025,5,3,tzinfo=timezone.utc) < hi and offset==0:
            return {"count":1,"results":[alpha]}
        return {"count":0,"results":[]}
    monkeypatch.setattr(service,"_alpha_query",fake_query)
    out=service.sync_all_alphas(lambda **_:None,lambda:False)
    assert out["fetched"]==1
    assert len(calls)>2
    report=service.all_alphas_report()
    assert report["count"]==1
    row=report["alphas"][0]
    assert row["id"]=="A123"
    assert row["region"]=="JPN"
    assert row["settings"]["universe"]=="TOP1600"
    assert row["settings"]["neutralization"]=="INDUSTRY"
    assert row["settings"]["decay"]==6
    assert row["rerunnable"] is True


def test_all_alpha_report_is_not_quarter_scoped(monkeypatch,tmp_path):
    sessions=isolated(monkeypatch,tmp_path)
    from app.db import models as M
    import json
    with sessions() as db:
        for aid,ts,region in [("OLD",datetime(2021,1,1,tzinfo=timezone.utc).timestamp(),"USA"),("NEW",datetime(2026,1,1,tzinfo=timezone.utc).timestamp(),"EUR")]:
            raw={"id":aid,"status":"SUBMITTED","regular":{"code":f"rank({aid.lower()})"},"settings":{"region":region,"delay":1,"universe":"TOP3000","neutralization":"INDUSTRY"}}
            db.add(M.AccountAlphaSnapshot(alpha_id=aid,created_at=ts,status="SUBMITTED",region=region,delay=1,universe="TOP3000",expression=f"rank({aid.lower()})",payload_json=json.dumps(raw),metrics_json="{}"))
        db.commit()
    report=service.all_alphas_report()
    assert report["count"]==2
    assert {x["id"] for x in report["alphas"]}=={"OLD","NEW"}


def test_all_alpha_report_exposes_regular_and_super_types(monkeypatch,tmp_path):
    sessions=isolated(monkeypatch,tmp_path)
    from app.db import models as M
    import json
    with sessions() as db:
        db.add(M.AccountAlphaSnapshot(alpha_id="R1",created_at=1,status="SUBMITTED",region="USA",delay=1,universe="TOP3000",expression="rank(close)",payload_json=json.dumps({"id":"R1","status":"SUBMITTED","type":"REGULAR","regular":{"code":"rank(close)"}}),metrics_json="{}"))
        db.add(M.AccountAlphaSnapshot(alpha_id="S1",created_at=2,status="SUBMITTED",region="USA",delay=1,universe="TOP3000",expression="rank(close)",payload_json=json.dumps({"id":"S1","status":"SUBMITTED","type":"SUPER","combo":{"code":"rank(close)"}}),metrics_json="{}"))
        db.commit()
    report=service.all_alphas_report()
    assert {x["type"] for x in report["alphas"]}=={"REGULAR","SUPER"}
    assert {x["type"] for x in report["types"]}=={"REGULAR","SUPER"}


def test_live_system_overview_uses_authoritative_account_shapes_without_pii(monkeypatch,tmp_path):
    sessions=isolated(monkeypatch,tmp_path)
    from app.db import models as M
    with sessions() as db:
        db.add(M.AccountAlphaSnapshot(alpha_id="A",created_at=1,status="SUBMITTED",region="USA",delay=1,universe="TOP3000",expression="rank(close)",payload_json="{}",metrics_json="{}"))
        db.commit()

    class Response:
        def __init__(self, body): self.body=body; self.content=b"1"
        def raise_for_status(self): return None
        def json(self): return self.body
    class Session:
        def get(self,url,params=None,timeout=45):
            path=url.split("api.worldquantbrain.com",1)[-1]
            if path=="/users/self": return Response({"email":"private@example.com","fullName":"Private User","level":"MASTER","geniusLevel":"MASTER","verified":True,"approved":True,"onboarding":{"status":"CONSULTANT_APPROVED"},"dateCreated":"2024-04-02"})
            if path=="/users/self/alphas/summary": return Response({"is":100,"os":7,"prod":2})
            if path.endswith("/activities/simulations"):
                today=datetime.now(timezone.utc).date().isoformat()
                return Response({"yesterday":{"value":9},"current":{"value":80},"previous":{"value":70},"ytd":{"value":500},"total":{"value":900},"type":"DAILY","records":{"records":[[today,1234]]}})
            if path.endswith("/activities/submissions"):
                return Response({"yesterday":{"value":1},"current":{"value":6},"previous":{"value":4},"ytd":{"value":25},"total":{"value":40},"type":"DAILY","records":{"records":[["2026-09-22",1]]}})
            if path.endswith("/activities/pyramid-alphas"):
                return Response({"pyramids":[{"region":"USA","delay":1,"alphaCount":3},{"region":"EUR","delay":1,"alphaCount":0}]})
            if path.endswith("/activities/pyramid-multipliers"):
                return Response({"pyramids":[{"region":"USA","delay":1,"multiplier":1.5},{"region":"EUR","delay":1,"multiplier":2.0}]})
            raise AssertionError(path)

    monkeypatch.setattr(service.engine,"require_session",lambda:Session())
    monkeypatch.setattr(service.engine.ace,"brain_api_url","https://api.worldquantbrain.com")
    service._OVERVIEW_CACHE.update({"at":0.0,"value":None})
    out=service.live_system_overview(force=True)
    assert out["account"]["level"]=="MASTER"
    assert "email" not in out["account"] and "fullName" not in out["account"]
    assert out["alpha_summary"]=={"is":100,"os":7,"prod":2}
    assert out["simulations"]["ytd"]["value"]==500
    assert out["simulation_allowance"]=={"date":datetime.now(timezone.utc).date().isoformat(),"used":1234,"limit":5000,"remaining":3766}
    assert out["submissions"]["total"]["value"]==40
    assert out["pyramids"]["active_scopes"]==1
    assert out["pyramids"]["alpha_total"]==3
    assert out["pyramids"]["max_multiplier"]==2.0
    assert out["local_submitted_alphas"]==1
