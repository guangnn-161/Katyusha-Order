import json, time
from app.db.base import SessionLocal, init_db
from app.db import models as M
from app.experiment_core import planner
from app.research import studio


def _reset():
    init_db()
    with SessionLocal() as db:
        for model in (M.OptimizerRun, M.FieldAvailability, M.FieldConcept): db.query(model).delete()
        db.commit()


def test_higher_order_families_use_every_field():
    _reset()
    fields=[{"id":"fa","type":"MATRIX"},{"id":"fb","type":"MATRIX"},{"id":"fc","type":"MATRIX"}]
    hyp={"horizon":"20"}
    families=studio.implementation_families(hyp,{"fields":fields})
    higher=[x for x in families if x["family"].startswith("higher_order_")]
    assert higher
    for fam in higher:
        assert {x["field_id"] for x in fam["field_slots"]}=={"fa","fb","fc"}
        assert all("{"+fid+"}" in fam["skeleton"] for fid in ("fa","fb","fc"))


def test_higher_order_gate_requires_measured_lower_order_history():
    _reset()
    assert planner.higher_order_gate(region="USA",delay=1)["enabled"] is False
    now=time.time()
    with SessionLocal() as db:
        for i in range(6):
            state={"plan":{"scope":{"region":"USA","delay":1}},"history":[{
                "action_type":"hypothesis_research","kind":"multi_field_hypothesis","fields":["a","b"],"fresh_spent":1,
                "result":{"fields":["a","b"],"simulation":{"completed_results":1,"passed":1,"results":[{"passed":True}]}}
            }]}
            db.add(M.OptimizerRun(public_id=f"ho_{i}",experiment_id="",strategy="autonomous-controller",version="x",seed=1,budget=1,spent=1,status="completed",state_json=json.dumps(state),created_at=now+i,updated_at=now+i))
        db.commit()
    gate=planner.higher_order_gate(region="USA",delay=1)
    assert gate["enabled"] is True
    assert gate["usable_actions"]>=6
