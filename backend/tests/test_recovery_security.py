from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from alembic.script import ScriptDirectory
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.update import signing

ROOT=Path(__file__).resolve().parents[2]
BACKEND=ROOT/'backend'


def _env(data_dir: Path) -> dict[str,str]:
    env=dict(os.environ)
    env['ACE_DATA_DIR']=str(data_dir)
    env['PYTHONPATH']=str(BACKEND)+os.pathsep+env.get('PYTHONPATH','')
    return env


def test_alembic_adopts_legacy_database_and_adds_compat_columns(tmp_path):
    data=tmp_path/'data'; data.mkdir()
    db=data/'ace_studio_v2.db'
    con=sqlite3.connect(db)
    con.executescript('''
      create table sim_results (id integer primary key, expression text not null);
      insert into sim_results(id, expression) values (7, 'rank(close)');
      create table catalog_field_availability (id integer primary key, field_id text not null);
    ''')
    con.commit(); con.close()
    code='from app.db.base import init_db; init_db()'
    subprocess.run([sys.executable,'-c',code],cwd=data,env=_env(data),check=True,capture_output=True,text=True)
    con=sqlite3.connect(db)
    sim={r[1] for r in con.execute('pragma table_info(sim_results)')}
    cat={r[1] for r in con.execute('pragma table_info(catalog_field_availability)')}
    heads = con.execute('select version_num from alembic_version').fetchall()
    tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    legacy = con.execute('select id, expression, alpha_owner, alpha_source, configuration_json from sim_results').fetchall()
    con.close()
    assert {'margin','drawdown','test_period','inversion_candidate','evidence_json','metrics_json','transfer_study_id'} <= sim
    assert 'date_coverage' in cat
    assert heads == [(ScriptDirectory(str(ROOT / "migrations")).get_current_head(),)]
    assert {'brain_calls', 'memetic_previews', 'memetic_drafts', 'search_runs', 'search_trials'} <= tables
    assert legacy == [(7, 'rank(close)', '', '', '{}')]


def test_persistent_job_marks_inflight_work_interrupted_after_restart(tmp_path):
    data=tmp_path/'data'; data.mkdir()
    script=r'''
import json,time
from app.db.base import init_db,SessionLocal
from app.db import models as M
init_db()
with SessionLocal() as db:
    db.add(M.JobRun(id='recover-me',trace_id='trace',kind='test',status='running',created_at=time.time(),updated_at=time.time(),heartbeat_at=time.time()))
    db.commit()
from app.core.jobs import JobManager
m=JobManager();m._db_ready()
with SessionLocal() as db:
    r=db.query(M.JobRun).filter_by(id='recover-me').one()
    ev=db.query(M.JobEvent).filter_by(job_id='recover-me',event_type='interrupted').all()
    print(json.dumps({'status':r.status,'events':len(ev)}))
'''
    cp=subprocess.run([sys.executable,'-c',script],cwd=data,env=_env(data),check=True,capture_output=True,text=True)
    line=next(x for x in reversed(cp.stdout.splitlines()) if x.startswith('{'))
    out=json.loads(line)
    assert out=={'status':'interrupted','events':1}


def _make_signed_release(root:Path, trust:Path, *, sequence:int=10, revoked:bool=False):
    root.mkdir(parents=True,exist_ok=True)
    (root/'version.txt').write_text('9.9.9',encoding='utf-8')
    (root/'backend').mkdir(exist_ok=True);(root/'backend'/'app.py').write_text('print(1)',encoding='utf-8')
    sk=Ed25519PrivateKey.generate(); pub=sk.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)
    kid='test-'+pub.hex()[:12]
    manifest=signing.build_manifest(root)
    release={'schema':1,'version':'9.9.9','sequence':sequence,'key_id':kid,'created_at':int(time.time()),
             'manifest_sha256':__import__('hashlib').sha256(signing.canonical(manifest)).hexdigest()}
    sig=sk.sign(signing.canonical({'release':release,'manifest':manifest}))
    (root/'MANIFEST.json').write_text(json.dumps(manifest,sort_keys=True),encoding='utf-8')
    (root/'RELEASE.json').write_text(json.dumps(release,sort_keys=True),encoding='utf-8')
    (root/'MANIFEST.sig').write_text(sig.hex(),encoding='utf-8')
    store={'version':1,'keys':{kid:{'public_key':pub.hex(),'status':'active','not_before_sequence':1}},'revoked':[kid] if revoked else []}
    trust.write_text(json.dumps(store),encoding='utf-8')
    return kid


def test_signed_release_requires_independent_trust_and_detects_tampering(monkeypatch,tmp_path):
    root=tmp_path/'release';trust=tmp_path/'trust.json'
    _make_signed_release(root,trust)
    monkeypatch.setenv('ACE_RELEASE_TRUST_STORE',str(trust))
    ok,msg=signing.verify_release(root)
    assert ok, msg
    (root/'backend'/'app.py').write_text('tampered',encoding='utf-8')
    ok,msg=signing.verify_release(root)
    assert not ok and 'integrity' in msg.lower()


def test_signed_release_rejects_revoked_key_and_sequence_floor(monkeypatch,tmp_path):
    root=tmp_path/'release';trust=tmp_path/'trust.json'
    kid=_make_signed_release(root,trust,sequence=4)
    monkeypatch.setenv('ACE_RELEASE_TRUST_STORE',str(trust))
    store=json.loads(trust.read_text())
    store['keys'][kid]['not_before_sequence']=5
    trust.write_text(json.dumps(store))
    ok,msg=signing.verify_release(root)
    assert not ok and 'predates' in msg
    store['keys'][kid]['not_before_sequence']=1;store['revoked']=[kid]
    trust.write_text(json.dumps(store))
    ok,msg=signing.verify_release(root)
    assert not ok and 'revoked' in msg


def test_safe_extract_rejects_zip_path_traversal(tmp_path):
    import zipfile
    from app.update import service
    zpath=tmp_path/'evil.zip'
    with zipfile.ZipFile(zpath,'w') as z:z.writestr('../escape.txt','bad')
    with zipfile.ZipFile(zpath) as z:
        try:service._safe_extract(z,tmp_path/'out')
        except RuntimeError as exc:assert 'path traversal' in str(exc)
        else:raise AssertionError('path traversal should be rejected')


def test_private_release_token_uses_environment_then_preserved_install_file(monkeypatch, tmp_path):
    from app.update import service

    monkeypatch.delenv("ACE_UPDATE_BEARER_TOKEN", raising=False)
    monkeypatch.setattr(service, "app_dir", lambda: tmp_path)
    (tmp_path / "update_token.txt").write_text("local-release-token")
    assert service._auth_token() == "local-release-token"

    monkeypatch.setenv("ACE_UPDATE_BEARER_TOKEN", "environment-token")
    assert service._auth_token() == "environment-token"
