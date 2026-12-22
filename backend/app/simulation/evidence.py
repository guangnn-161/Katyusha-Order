"""Bounded evidence retrieval; never sleep through an hourly Retry-After."""
import time
from email.utils import parsedate_to_datetime
import requests
import pandas as pd


def fetch_evidence(session, alpha_id, simulate_data, *, base_url, get_pnl=False,
                   get_stats=False, check_submission=False, should_cancel=lambda: False,
                   max_seconds=90):
    result = dict(alpha_id=alpha_id, simulate_data=simulate_data, is_stats=None,
                  is_tests=None, pnl=None, stats=None, train=None, test=None)
    deadline = time.monotonic() + max_seconds
    # Reuse authenticated cookies without the shared adapter's unbounded Retry-After sleep.
    client = requests.Session()
    client.headers.update(session.headers)
    client.cookies.update(session.cookies)
    client.auth = session.auth
    client.proxies.update(session.proxies)
    client.trust_env = session.trust_env
    client.verify = session.verify
    client.cert = session.cert
    def load(path):
        attempts = 0
        while True:
            if should_cancel():
                raise InterruptedError('Evidence retrieval cancelled')
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Evidence deadline reached; retrieve remaining evidence in Results')
            response = client.get(base_url + path, timeout=(min(5,remaining),min(15,remaining)))
            retry = response.headers.get('Retry-After')
            if retry is not None or response.status_code == 429:
                try:
                    wait = max(1,float(retry))
                except (ValueError,TypeError):
                    try:
                        wait=max(1,parsedate_to_datetime(retry).timestamp()-time.time())
                    except Exception:
                        wait=60
                if wait >= deadline-time.monotonic():
                    raise TimeoutError(f'BRAIN requested a {wait:.0f}s wait; evidence deferred, no additional request sent')
                until=time.monotonic()+wait
                while time.monotonic()<until:
                    if should_cancel():
                        raise InterruptedError('Evidence retrieval cancelled')
                    time.sleep(min(.25,max(0,until-time.monotonic())))
                continue
            if response.status_code >= 500 and attempts < 2:
                attempts += 1
                continue
            response.raise_for_status()
            return response.json()
    def records(kind):
        data=load(f'/alphas/{alpha_id}/recordsets/{kind}')
        values=data.get('records') or []
        return pd.DataFrame(values,columns=[p['name'] for p in data.get('schema',{}).get('properties',[])]) if values else pd.DataFrame()
    try:
        detail=load(f'/alphas/{alpha_id}')
        metrics=detail.get('is') or {}
        result.update(is_stats=pd.DataFrame([{k:v for k,v in metrics.items() if k!='checks'}]),
                      is_tests=pd.DataFrame(metrics.get('checks') or []),train=detail.get('train'),test=detail.get('test'))
        if get_pnl:
            result['pnl']=records('pnl')
        if get_stats:
            result['stats']=records('yearly-stats')
        if check_submission:
            result['is_tests']=pd.DataFrame((load(f'/alphas/{alpha_id}/check').get('is') or {}).get('checks') or [])
            result['submission_checked']=True
    except Exception as exc:
        result['evidence_error']=str(exc)
    finally:
        client.close()
    return result
