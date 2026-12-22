import requests
from app.simulation.evidence import fetch_evidence
from app.forge.service import _assign_contexts, _assignment_map


def test_random_decks_are_reproducible_and_cover_settings():
    pairs=[('U1','N1'),('U1','N2'),('U2','N1'),('U2','N2')]
    exprs=[str(i) for i in range(40)]
    first=_assign_contexts(exprs,pairs,seed=19)
    assert first==_assign_contexts(exprs,pairs,seed=19)
    assert first!=_assign_contexts(exprs,pairs,seed=20)
    for start in range(0,40,4):
        assert len({(x['universe'],x['neutralization']) for x in first[start:start+4]})==4
    second=_assign_contexts(exprs,pairs,prior=_assignment_map(first),seed=20)
    assert all(_assignment_map(first)[x['expr']]!=(x['universe'],x['neutralization']) for x in second)


def test_hourly_retry_is_deferred_without_another_call(monkeypatch):
    session=requests.Session()
    calls=[]
    def get(self,url,**kw):
        calls.append(url)
        r=requests.Response();r.status_code=429;r.headers['Retry-After']='3600'
        return r
    monkeypatch.setattr(requests.Session,'get',get)
    result=fetch_evidence(session,'a',{},base_url='https://example.invalid')
    assert len(calls)==1
    assert '3600s' in result['evidence_error']
    assert result['is_stats'] is None


def test_cancel_before_evidence_makes_no_request(monkeypatch):
    session=requests.Session()
    monkeypatch.setattr(requests.Session,'get',lambda *a,**k: (_ for _ in ()).throw(AssertionError('request')))
    result=fetch_evidence(session,'a',{},base_url='https://example.invalid',should_cancel=lambda:True)
    assert 'cancelled' in result['evidence_error']

def test_empty_operator_reference_does_not_probe_brain(tmp_path,monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.base import Base
    from app.operators import service
    engine=create_engine(f"sqlite:///{tmp_path/'operators.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(service,'SessionLocal',sessionmaker(engine))
    monkeypatch.setattr(service.engine,'operators_df',lambda: (_ for _ in ()).throw(AssertionError('Unexpected BRAIN request')))
    assert service.list_ops('REGULAR')
    engine.dispose()
