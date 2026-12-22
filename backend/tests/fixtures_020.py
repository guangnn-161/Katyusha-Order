"""Synthetic Regular catalog and simulated HTTP peer for feature 020. No live client."""
import hashlib
import json
import os
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from wqtool import (alpha_templates, benchmark_native, memetic, niche, notebook_app,
                    qualification, run_service, worker)
from wqtool.benchmark import digest

ACCOUNT, OTHER = "fixture-owner-a", "fixture-owner-b"
SOURCES = ("fixture_a", "fixture_b")
REFERENCE = Path(__file__).parent / "fixtures" / "020" / "reference.json"
DAYS = [(date(2018, 1, 1) + timedelta(i)).isoformat() for i in range(769)]


def settings(mode):
    if mode not in ("legacy", "neworder"):
        raise ValueError("Unknown fixture mode")
    return notebook_app.Settings(
        datasets=SOURCES, windows=(5, 10, 22, 44, 88, 176), backfill_window=22,
        seeds=100, probe_batch_size=10, concurrency=4, rounds=1, candidate_limit=20,
        template_set="legacy", mixed_datasets=mode == "neworder", combination_mode=mode,
        rng_seed=311, search_seeds=1 if mode == "legacy" else 3, search_budget_per_seed=20_000,
    )


def available():
    return [(ds, None) for ds in SOURCES]


class Clock:
    tick = 1_800_000_000

    def __call__(self):
        return self.tick

    def sleep(self, seconds):
        self.tick += seconds


def _forbidden(*args, **kwargs):
    raise AssertionError("Network and external credentials disabled during offline replay")


@contextmanager
def offline(root):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {
            "USERPROFILE": str(root), "APPDATA": str(root), "LOCALAPPDATA": str(root),
            "ACE_DATA_DIR": str(root / "data"), "ACE_SESSION_FILE": str(root / "no-session.pkl"),
        }))
        for module, attr, value in (
            (worker, "RUNS", root), (niche, "ROOT", root), (niche, "FILE", root / "niches.json"),
            (worker, "_CW_STATS", {"at": 0}), (worker, "_DS_STATS", {"at": 0}),
            (memetic, "SR_PICK", notebook_app.DEFAULT_SR), (memetic, "FIT_PICK", notebook_app.DEFAULT_FIT),
            (benchmark_native, "native_pending", lambda _: False), (run_service, "private_vault", _forbidden),
        ):
            stack.enter_context(patch.object(module, attr, value))
        for target in ("requests.sessions.Session.request", "wqtool.client.login_consultant",
                       "socket.create_connection", "socket.socket.connect", "socket.socket.connect_ex"):
            stack.enter_context(patch(target, _forbidden))
        yield Clock()


def _response(body=None, status=200, **headers):
    return SimpleNamespace(status_code=status, headers=headers, json=lambda: body, ok=status < 400)


def _daily(aid):
    seed = int(hashlib.sha256(aid.encode()).hexdigest()[:16], 16)
    rng = np.random.default_rng(seed)
    return DAYS[1:], rng.integers(-400, 1650, len(DAYS) - 1).astype(float)


class FakeBrain:
    """Immediate synthetic receipts and cumulative daily PnL. No login or submit method."""

    def __init__(self, account=ACCOUNT):
        if account not in (ACCOUNT, OTHER):
            raise ValueError("Only fixture owners are supported")
        self.account = account
        self.posts, self.receipts, self.alphas = [], {}, {}
        self.read_checks = []

    def settings_catalog(self):
        return [{"Region": "USA", "Delay": 1, "Universe": ["TOP3000"],
                 "Neutralization": ["INDUSTRY"]}]

    def datasets(self, region, universe, delay):
        if (region, universe, delay) != ("USA", "TOP3000", 1):
            return []
        return [{"id": ds, "coverage": .9} for ds in SOURCES]

    def fields(self, dataset, region, universe, delay):
        if dataset not in SOURCES or not self.datasets(region, universe, delay):
            return []
        return [{"id": f"{dataset}_{i:03d}", "type": "VECTOR" if i % 8 == 7 else "MATRIX",
                 "coverage": .9, "alphaCount": i} for i in range(128)]

    def regular_operators(self):
        return (worker.FORMULA_OPERATORS | set(alpha_templates.LEGACY_OPERATORS)
                | {x.operator for x in (*alpha_templates.TEMPLATES, *alpha_templates.DUNE_TEMPLATES)})

    def simulation_payload(self, expr, region, universe, delay, neutralization, *, decay=0):
        return {"type": "REGULAR", "regular": expr, "settings": {
            "instrumentType": "EQUITY", "region": region, "universe": universe, "delay": delay,
            "neutralization": neutralization, "decay": decay, "nanHandling": "ON",
        }}

    def post_simulations(self, payloads):
        assert 1 <= len(payloads) <= 10
        assert all(p["type"] == "REGULAR" and p["settings"]["nanHandling"] == "ON" for p in payloads)
        n = len(self.posts)
        self.posts.append(payloads)
        receipt = f"batch-{n}"
        ids = [f"sim-{n}-{i}" for i in range(len(payloads))]
        for aid, payload in zip(ids, payloads, strict=True):
            self.alphas[aid] = payload
        self.receipts[receipt] = ids
        return _response(status=201, Location=f"/simulations/{receipt}", **{"Retry-After": "1"})

    def bounded_get(self, url, deadline, clock):
        assert clock() <= deadline
        if "/alphas/" in url:
            return _response(self.alpha_result(url.rsplit("/", 1)[-1]))
        return self.simulation_status(url)

    def simulation_status(self, location):
        key = location.rsplit("/", 1)[-1]
        if key in self.receipts:
            ids = self.receipts[key]
            if len(ids) > 1:
                return _response({"status": "COMPLETE", "children": ids})
            key = ids[0]
        assert key in self.alphas
        return _response({"status": "COMPLETE", "alpha": key})

    def alpha_result(self, alpha_id):
        payload = self.alphas[alpha_id]
        return {**payload, "regular": {"code": payload["regular"]}, "id": alpha_id,
                "author": self.account, "is": {"sharpe": 2.0, "fitness": 1.3, "turnover": .11}}

    def active(self):
        return [{"id": "active-01"}]

    def recheck(self, aid):
        assert aid in (self.account[-1]+"0",self.account[-1]+"1")
        self.read_checks.append(aid)
        return _response({"is":{"checks":[{"name":key,"result":"PASS","value":.15}
                                           for key in sorted(qualification.REQUIRED)]}})

    def check(self, aid, max_wait=45):
        assert aid in self.alphas
        return [{"name": gate, "result": "PASS", "value": .15} for gate in sorted(qualification.REQUIRED)]

    def pnl(self, aid):
        assert aid in self.alphas or aid == "active-01"
        return _daily(aid)

    def pnl_status(self, aid, deadline, clock):
        assert clock() <= deadline
        cumulative = np.r_[0, self.pnl(aid)[1].cumsum()].tolist()
        return _response({"schema": {"properties": [{"name": "date"}, {"name": "pnl"}]},
                          "records": [[day, value] for day, value in zip(DAYS, cumulative, strict=True)]})


def seed_store(root, config, client, *, empty=False, pending=False):
    """Prepare the owner's isolated history without making calls via the proxy."""
    assert client.account in (ACCOUNT, OTHER)
    name, _ = notebook_app.worker_profile(client.account, config, available())
    profile = Path(root) / name
    profile.mkdir(parents=True, exist_ok=False)
    if empty:
        return profile
    history = {}
    for i in range(56):
        field, aid = f"fixture_b_{i:03d}", f"history-{i}"
        data = f"vec_avg({field})" if i % 8 == 7 else field
        expr = f"rank(ts_mean(ts_backfill({data}, 22), 22))"
        history[expr] = dict(field=field, alpha_id=aid, operator="ts_mean", dataset=SOURCES[1],
                             profile=name, account_key=digest(client.account)[:16], window=22,
                             sharpe=1.9, turnover=.11, pnl=True)
        days, x = _daily(aid)
        np.save(profile / f"pnl_{aid}.npy", np.array([days, x.astype(str)]))
    (profile / "terms_fixture_b.json").write_text(json.dumps(history), encoding="utf-8")
    (profile / "state.json").write_text(json.dumps({
        "rounds": 1, "dry": 0, "datasets": {}, "completed_run": "prior-round",
    }), encoding="utf-8")
    checkpoint = dict(id="other-round" if pending else "prior-round",
                      dataset=SOURCES[0], seeds=config.seeds, size=config.probe_batch_size,
                      combination_mode=config.combination_mode, mixed_datasets=config.mixed_datasets,
                      search_seeds=config.search_seeds, search_budget_per_seed=config.search_budget_per_seed,
                      search_max_workers=config.search_max_workers, candidate_limit=20, candidate_batch_size=10)
    (profile / "round_pending.json").write_text(json.dumps(checkpoint), encoding="utf-8")
    return profile


def summary(posts):
    rows = [{"expr": p["regular"], "decay": p["settings"]["decay"]} for group in posts for p in group]
    probes, picks = rows[:100], rows[100:]
    return {"probes": len(probes), "candidates": len(picks), "groups": list(map(len, posts)),
            "probe_digest": digest(probes), "shortlist": picks}


def replay(root, mode):
    with offline(root) as clock:
        config, client = settings(mode), FakeBrain()
        profile = seed_store(root, config, client)
        context = (config.region, config.universe, config.delay)
        inputs = {
            "catalog": client.settings_catalog(), "datasets": client.datasets(*context),
            "fields": [client.fields(ds, *context) for ds in SOURCES],
            "operators": sorted(client.regular_operators()), "active": client.active(),
            "thresholds": [notebook_app.DEFAULT_SR, notebook_app.DEFAULT_FIT],
            "files": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(profile.iterdir())},
            "days": DAYS, "daily": {aid: digest(_daily(aid)[1].tolist())
                                     for aid in ["active-01", *(f"sim-{n}-{i}" for n in range(12) for i in range(10))]},
        }
        state = run_service.RunStore(root, clock=clock)
        run_id = state.enqueue(client.account, asdict(config), available(), run_id="f" * 32)
        state.status(run_id, "RUNNING")
        run_service.worker_step(state, state.get(run_id), client, sleep=clock.sleep)
        assert state.get(run_id)["status"] == "COMPLETED"
        pending = json.loads((profile / "round_pending.json").read_text(encoding="utf-8"))
        assert pending["id"] == state.round_record(run_id, 1)["worker_id"]
        if config.mixed_datasets:
            assert pending["search_context"]["search_mode"] == "mixed"
        seeds = next(iter(pending["search_seed_plans"].values()))["seeds"]
        result = dict(input_digest=digest(inputs), settings=asdict(config), seeds=seeds, summary=summary(client.posts))
        return json.loads(json.dumps(result))


def telegram_fixture(root,account):
    """No vault, token validation calls or sockets in the offline peer."""
    assert account in (ACCOUNT,OTHER)
    c=dict(version=1,account=account,token="111:offline_only",user=71042,chat=71042)
    class Local:
        def __init__(self,token):
            self.sent=[]
        def call(self,op,payload):
            assert op=="sendMessage"
            self.sent.append(payload)
            return {"message_id":len(self.sent)}
    return dict(source=lambda:(root,c),transport=Local)

