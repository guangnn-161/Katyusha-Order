import json
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import intelligence, coverage
from app.experiment_core.dna import DNA_VERSION, build_alpha_dna


def sessions(tmp_path,name='final-transfer.db'):
    engine=create_engine(f'sqlite:///{tmp_path/name}',poolclass=NullPool);Base.metadata.create_all(engine)
    return sessionmaker(bind=engine,expire_on_commit=False)


def add_candidate(db,expr):
    dna,vec=build_alpha_dna(expr);fp=dna['candidate_fingerprint']
    db.add(M.Candidate(fingerprint=fp,grammar='regular-v1',canonical_expression=expr,expression=expr))
    db.add(M.CandidateFeature(candidate_fingerprint=fp,version=DNA_VERSION,payload_json=json.dumps(dna),vector_json=json.dumps(vec)))
    return fp,dna


def test_empirical_transfer_ranking_prefers_exact_measured_evidence(monkeypatch,tmp_path):
    Session=sessions(tmp_path);monkeypatch.setattr(intelligence,'SessionLocal',Session)
    monkeypatch.setattr(intelligence.catalog,'account_options',lambda:[
        {'instrument':'EQUITY','region':'USA','delay':1,'universes':['TOP3000'],'neutralizations':['INDUSTRY']},
        {'instrument':'EQUITY','region':'JPN','delay':1,'universes':['TOP1600'],'neutralizations':['SECTOR']},
    ])
    expr='rank(field_a)';fp,_=add_candidate.__wrapped__ if False else (None,None)
    with Session() as db:
        db.add(M.FieldConcept(field_id='field_a',dataset_id='ds',description='A',type='MATRIX'))
        db.add_all([
            M.FieldAvailability(field_id='field_a',instrument='EQUITY',region='USA',delay=1,universe='TOP3000',available=True),
            M.FieldAvailability(field_id='field_a',instrument='EQUITY',region='JPN',delay=1,universe='TOP1600',available=True),
        ])
        fp,_=add_candidate(db,expr)
        db.add_all([
            M.Configuration(fingerprint='usa',payload_json=json.dumps({'instrument':'EQUITY','region':'USA','delay':1,'universe':'TOP3000','neutralization':'INDUSTRY'})),
            M.Configuration(fingerprint='jpn',payload_json=json.dumps({'instrument':'EQUITY','region':'JPN','delay':1,'universe':'TOP1600','neutralization':'SECTOR'})),
            M.Trial(fingerprint='tusa',candidate_fingerprint=fp,configuration_fingerprint='usa',status='done',alpha_id='U',result_json=json.dumps({'passed_gate':True,'fitness':1.2,'sharpe':1.4})),
            M.Trial(fingerprint='tjpn',candidate_fingerprint=fp,configuration_fingerprint='jpn',status='done',alpha_id='J',result_json=json.dumps({'passed_gate':False,'fitness':.4,'sharpe':.3})),
        ]);db.commit()
    out=intelligence.empirical_transfer_ranking(expression=expr,target_regions=['USA','JPN'],target_delay=1)
    assert {x['region'] for x in out['targets']}=={'USA','JPN'}
    assert all(x['evidence_tier']=='exact_expression' for x in out['targets'])
    assert out['targets'][0]['explicit_pass_rate']>=out['targets'][1]['explicit_pass_rate']
    assert out['targets'][0]['compatibility']['ready'] is True


def test_empirical_transfer_ranking_keeps_unmeasured_valid_target_distinct(monkeypatch,tmp_path):
    Session=sessions(tmp_path,'unmeasured.db');monkeypatch.setattr(intelligence,'SessionLocal',Session)
    monkeypatch.setattr(intelligence.catalog,'account_options',lambda:[{'instrument':'EQUITY','region':'EUR','delay':1,'universes':['TOP2500'],'neutralizations':['INDUSTRY']}])
    with Session() as db:
        db.add(M.FieldConcept(field_id='field_a',dataset_id='ds',description='A',type='MATRIX'))
        db.add(M.FieldAvailability(field_id='field_a',instrument='EQUITY',region='EUR',delay=1,universe='TOP2500',available=True));db.commit()
    out=intelligence.empirical_transfer_ranking(expression='rank(field_a)',target_regions=['EUR'])
    assert out['targets'][0]['evidence_tier']=='catalog_only'
    assert out['targets'][0]['measured_trials']==0


def test_pnl_correlation_clusters_blend_measured_corr_and_dna(monkeypatch,tmp_path):
    Session=sessions(tmp_path,'cluster.db');monkeypatch.setattr(coverage,'SessionLocal',Session)
    import app.analytics.service as analytics
    monkeypatch.setattr(analytics,'correlation',lambda ids,threshold,years,progress=None:{
        'alpha_ids':['A','B','C'],'matrix':[[1,.9,-.8],[.9,1,-.7],[-.8,-.7,1]],'days':500,'missing':[]})
    with Session() as db:
        db.add_all([
            M.SimResult(alpha_id='A',expression='rank(field_a)',region='USA',delay=1,fitness=1.1,sharpe=1.2,passed_gate=True),
            M.SimResult(alpha_id='B',expression='ts_rank(field_a, 20)',region='USA',delay=1,fitness=1.0,sharpe=1.1,passed_gate=True),
            M.SimResult(alpha_id='C',expression='rank(field_b)',region='USA',delay=1,fitness=.9,sharpe=1.0,passed_gate=True),
        ]);db.commit()
    out=coverage.pnl_correlation_clusters(alpha_ids=['A','B','C'],k=2,structural_weight=0.0,correlation_mode='signed')
    assert out['cluster_count']==2
    groups=[{m['alpha_id'] for m in c['members']} for c in out['clusters']]
    assert any({'A','B'}<=g for g in groups)
    assert out['method']=='pnl-correlation-alpha-dna-kmedoids-v1'
