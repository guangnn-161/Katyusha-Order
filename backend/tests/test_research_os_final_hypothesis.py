import json
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.research import studio


def sessions(tmp_path,name='final-hyp.db'):
    engine=create_engine(f'sqlite:///{tmp_path/name}',poolclass=NullPool);Base.metadata.create_all(engine)
    return sessionmaker(bind=engine,expire_on_commit=False)


def seed_hypothesis(Session):
    with Session() as db:
        h=M.SavedHypothesis(fingerprint='h',title='H',payload_json=json.dumps({'idea':'Field predicts returns','mechanism':'M'}),context_json='{}');db.add(h);db.flush()
        r=M.HypothesisRevision(hypothesis_id=h.id,revision=1,status='active',payload_json=h.payload_json,statement='Field predicts returns',source_fields_json=json.dumps(['field_a']),context_json=json.dumps({'region':'USA','delay':1}),implementation_families_json='[]',evidence_json='{}');db.add(r);db.commit();return h.id,r.id


def test_revision_decision_support_keeps_sparse_evidence_inconclusive(monkeypatch,tmp_path):
    Session=sessions(tmp_path);monkeypatch.setattr(studio,'SessionLocal',Session);hid,rid=seed_hypothesis(Session)
    with Session() as db:
        db.add(M.SimResult(expression='rank(field_a)',region='USA',delay=1,universe='TOP3000',neutralization='INDUSTRY',passed_gate=True,fitness=1.1,sharpe=1.3));db.commit()
    out=studio.revision_decision_support(rid)
    assert out['decision']=='collect_evidence'
    assert out['basis']['explicit_outcomes']==1
    assert 'descriptive' in out['policy'].lower()


def test_user_authorized_evidence_revision_copies_thesis_and_records_decision(monkeypatch,tmp_path):
    Session=sessions(tmp_path,'decision.db');monkeypatch.setattr(studio,'SessionLocal',Session);hid,rid=seed_hypothesis(Session)
    out=studio.create_evidence_guided_revision(rid,decision='refine',note='Need broader neutralization coverage')
    assert out['revision']==2
    assert out['status']=='needs_revision'
    assert out['hypothesis']['idea']=='Field predicts returns'
    notes=studio.list_notebook(hypothesis_id=hid)
    assert any(x['kind']=='decision' for x in notes)


def test_notebook_supports_reference_attachments_without_blob_storage(monkeypatch,tmp_path):
    Session=sessions(tmp_path,'notes.db');monkeypatch.setattr(studio,'SessionLocal',Session)
    row=studio.create_notebook_entry({'title':'Screenshot','body':'Observed UI state','attachments':[{'label':'capture','uri':'file-ref:abc','kind':'screenshot'}],
                                      'links':[{'label':'candidate','uri':'ace://candidate/fp','kind':'ace'}]})
    assert row['attachments'][0]['kind']=='screenshot'
    assert row['links'][0]['uri']=='ace://candidate/fp'
    assert row['context']['attachments'][0]['uri']=='file-ref:abc'
