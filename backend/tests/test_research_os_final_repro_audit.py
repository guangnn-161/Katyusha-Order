import json,time
from app.db.base import SessionLocal,init_db
from app.db import models as M
from app.experiment_core import repository,planner


def _reset():
    init_db()
    with SessionLocal() as db:
        for model in (M.AuditEvent,M.ResearchAudit,M.OptimizerRun,M.Trial,M.Configuration,M.CandidateFeature,M.Candidate): db.query(model).delete()
        db.commit()


def test_trial_reproducibility_reconstructs_exact_normalized_request():
    _reset();expr='rank(close)';cfg={'instrument':'EQUITY','region':'USA','delay':1,'universe':'TOP3000','neutralization':'SUBINDUSTRY','decay':4,'truncation':.08}
    fp=repository.record_trial(expr,cfg,{'alpha_id':'a1','fitness':1.1,'sharpe':1.4,'passed_gate':True})
    cap=repository.trial_reproducibility(fp)
    assert cap and cap['trial_fingerprint']==fp
    assert cap['configuration']==cfg
    assert cap['reproduction_request']['expected_trial_fingerprint']==fp
    assert cap['reproduction_request']['expression']==expr


def test_autonomous_audit_is_bounded_and_explains_actions():
    _reset();now=time.time();plan={'snapshot_fingerprint':'abc','scope':{'region':'USA','delay':1},'autonomy_mode':'closed_loop','fresh_budget':5,
        'priorities':{'coverage':1},'strategy_allocation':{'allocation':{'typed_grammar':1}},'higher_order_gate':{'enabled':False},
        'actions':[{'action_type':'hypothesis_research','kind':'coverage_hypothesis','field':'f1','dataset':'d1','fields':['f1'],'datasets':['d1'],'market':{'region':'USA'},'score':5,'cost':2,'basis':{'coverage_debt':1},'reason':'coverage'}]}
    state={'plan':plan,'next_index':1,'fresh_spent':2,'history':[{'index':0,'action_type':'hypothesis_research','kind':'coverage_hypothesis','fields':['f1'],'datasets':['d1'],'score':5,'basis':{'coverage_debt':1},'fresh_spent':2,'result':{'status':'available','hypothesis_id':3,'simulation':{'results':[{'passed':True}]}}}], 'status':'done','experiment_id':'exp1'}
    with SessionLocal() as db:
        db.add(M.OptimizerRun(public_id='auto_test',experiment_id='exp1',strategy='autonomous-controller',version='x',seed=1,budget=5,spent=2,status='done',state_json=json.dumps(state),created_at=now,updated_at=now));db.commit()
    repository.audit('autonomy.action.completed',experiment_id='exp1',payload={'run_id':'auto_test','index':0})
    out=planner.autonomous_audit('auto_test')
    assert out['boundedness']['fresh_spent_never_exceeds_budget'] is True
    assert out['actions'][0]['basis']['coverage_debt']==1
    assert out['actions'][0]['result_summary']['hypothesis_id']==3
    assert out['events']
