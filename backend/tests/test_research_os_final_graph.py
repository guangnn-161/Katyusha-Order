import json
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import graph
from app.experiment_core.identity import candidate_fingerprint


def sessions(tmp_path, name='final-graph.db'):
    engine=create_engine(f'sqlite:///{tmp_path/name}',poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine,expire_on_commit=False)


def test_candidate_graph_uses_canonical_lineage_and_trials(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(graph,'SessionLocal',Session)
    pexpr='rank(field_a)'; cexpr='ts_rank(field_a, 20)'
    pfp=candidate_fingerprint(pexpr); cfp=candidate_fingerprint(cexpr)
    with Session() as db:
        db.add_all([
            M.Candidate(fingerprint=pfp,grammar='regular-v1',canonical_expression=pexpr,expression=pexpr),
            M.Candidate(fingerprint=cfp,grammar='regular-v1',canonical_expression=cexpr,expression=cexpr),
            M.CandidateLineage(experiment_id='exp_1',parent_fingerprint=pfp,child_fingerprint=cfp,strategy='typed_gp',operation='window_mutation',event_fingerprint='edge1'),
            M.Experiment(public_id='exp_1',kind='evolution',title='Test evolution',goal='',policy='balanced'),
            M.Trial(fingerprint='trial1',candidate_fingerprint=cfp,configuration_fingerprint='cfg',status='done',alpha_id='A1',result_json=json.dumps({'fitness':1.2,'sharpe':1.5,'passed_gate':True})),
        ]);db.commit()
    out=graph.candidate_graph(cfp,depth=2)
    assert out['counts']['nodes']>=3
    assert any(x['kind']=='candidate_lineage' and x['label']=='window_mutation' for x in out['edges'])
    child=next(x for x in out['nodes'] if x['id']==f'candidate:{cfp}')
    assert child['data']['latest_trial']['alpha_id']=='A1'


def test_evolution_graph_exposes_generations_and_parent_edges(monkeypatch,tmp_path):
    Session=sessions(tmp_path,'evolution-graph.db');monkeypatch.setattr(graph,'SessionLocal',Session)
    with Session() as db:
        run=M.EvolutionRun(status='done',hypothesis='test',protocol_json='{}',result_json='{}');db.add(run);db.flush()
        db.add_all([
            M.EvolutionIndividual(run_id=run.id,generation=0,expression='rank(field_a)',parent_expression='',mutation='seed',metrics_json='{}',pareto_rank=0,survived=True),
            M.EvolutionIndividual(run_id=run.id,generation=1,expression='ts_rank(field_a, 20)',parent_expression='rank(field_a)',mutation='window',metrics_json='{}',pareto_rank=0,survived=True),
        ]);db.commit();rid=run.id
    out=graph.evolution_graph(rid)
    assert out['generations']==2
    assert any(x['kind']=='evolution_generation' for x in out['nodes'])
    assert any(x['kind']=='candidate_lineage' and x['label']=='window' for x in out['edges'])


def test_portfolio_graph_reconstructs_genome_lineage(monkeypatch,tmp_path):
    Session=sessions(tmp_path,'portfolio-graph.db');monkeypatch.setattr(graph,'SessionLocal',Session)
    with Session() as db:
        run=M.PortfolioRun(public_id='port_1',kind='evolution',status='done',source_alpha_ids_json=json.dumps(['a','b']),settings_json='{}',result_json='{}');db.add(run);db.flush()
        db.add_all([
            M.PortfolioGenome(run_id=run.id,generation=0,genome_hash='g0',parent_genome_hash='',operation='seed',members_json=json.dumps(['a','b']),weights_json=json.dumps([.5,.5]),objectives_json='{}',pareto_rank=0,survived=True),
            M.PortfolioGenome(run_id=run.id,generation=1,genome_hash='g1',parent_genome_hash='g0',operation='weight_mutation',members_json=json.dumps(['a','b']),weights_json=json.dumps([.6,.4]),objectives_json='{}',pareto_rank=0,survived=True),
        ]);db.commit()
    out=graph.portfolio_graph('port_1')
    assert any(x['kind']=='portfolio_lineage' and x['source'].endswith(':g0') and x['target'].endswith(':g1') for x in out['edges'])
    assert sum(1 for x in out['nodes'] if x['kind']=='portfolio_genome')==2


def test_hypothesis_graph_links_revision_notebook_and_candidate(monkeypatch,tmp_path):
    Session=sessions(tmp_path,'hyp-graph.db');monkeypatch.setattr(graph,'SessionLocal',Session)
    fp=candidate_fingerprint('rank(field_a)')
    with Session() as db:
        h=M.SavedHypothesis(fingerprint='h',title='Hyp',payload_json='{}',context_json='{}');db.add(h);db.flush()
        r=M.HypothesisRevision(hypothesis_id=h.id,revision=1,status='active',statement='S');db.add(r);db.flush()
        db.add(M.Candidate(fingerprint=fp,grammar='regular-v1',canonical_expression='rank(field_a)',expression='rank(field_a)'))
        db.add(M.NotebookEntry(kind='decision',title='Keep',body='continue',hypothesis_id=h.id,hypothesis_revision_id=r.id,candidate_fingerprint=fp,tags_json='[]',context_json='{}'))
        db.commit();hid=h.id
    out=graph.hypothesis_graph(hid)
    assert any(x['kind']=='hypothesis_revision' for x in out['nodes'])
    assert any(x['kind']=='notebook_candidate' for x in out['edges'])
