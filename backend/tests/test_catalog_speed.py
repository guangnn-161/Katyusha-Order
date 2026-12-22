from types import SimpleNamespace

from app.brain import engine
from app.catalog import service
from tests.test_catalog import isolated_catalog


class _Response:
    def __init__(self, body, throttles=0):
        self._body = body
        self.content = b"x"
        history = tuple(SimpleNamespace(status=429) for _ in range(throttles))
        self.raw = SimpleNamespace(retries=SimpleNamespace(history=history))

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _Session:
    def __init__(self, total, throttle_first=0):
        self.total, self.urls, self.throttle_first = total, [], throttle_first

    def get(self, url, **kwargs):
        self.urls.append(url)
        offset = int(url.rsplit("offset=", 1)[1])
        rows = [{"id": f"f{i}", "description": f"field {i}", "type": "MATRIX", "alphaCount": i % 3,
                 "coverage": .9, "dateCoverage": .8, "dataset": {"id": "ds1"}}
                for i in range(offset, min(self.total, offset + 50))]
        throttles = self.throttle_first if len(self.urls) == 1 else 0
        return _Response({"count": self.total, "results": rows}, throttles)


def _patch_engine(monkeypatch, session):
    monkeypatch.setattr(engine, "require_session", lambda: session)
    monkeypatch.setattr(engine, "valid_combo", lambda instrument, region, delay, universe: (region, delay, universe))
    monkeypatch.setattr(engine, "brain_call", lambda what, fn, *a, **k: fn(*a, **k))


def test_field_fetch_reads_first_page_once_and_reports_throttling(monkeypatch):
    session = _Session(120, throttle_first=2)
    _patch_engine(monkeypatch, session)
    out = engine.fetch_dataset_fields("ds1")
    offsets = [u.rsplit("offset=", 1)[1] for u in session.urls]
    assert offsets == ["0", "50", "100"]                 # ace_lib needed 4: page 0 twice
    assert len(out["rows"]) == 120 and out["count"] == 120 and out["requests"] == 3 and out["throttled"] == 2
    assert out["rows"][0]["dataset_id"] == "ds1" and out["rows"][0]["is_virgin"] is True

    small = _Session(30); _patch_engine(monkeypatch, small)
    assert engine.fetch_dataset_fields("ds1")["requests"] == 1   # most datasets fit in one page

    probe = _Session(400); _patch_engine(monkeypatch, probe)
    counted = engine.fetch_dataset_fields("ds1", count_only=True)
    assert counted == {"rows": [], "count": 400, "requests": 1, "throttled": 0}


def _fake_fields(monkeypatch, sizes, calls):
    """sizes[(universe, dataset)] = field count BRAIN reports."""
    def fetch(dataset_id, region="USA", universe="TOP3000", delay=1, instrument_type="EQUITY", count_only=False):
        n = sizes[(universe, dataset_id)]
        calls.append((universe, dataset_id, "count" if count_only else "full"))
        rows = [] if count_only else [{"id": f"{dataset_id}_{i}", "description": "d", "type": "MATRIX",
                                       "coverage": .5 if universe == "TOP3000" else .7, "alphaCount": 1,
                                       "dataset_id": dataset_id} for i in range(n)]
        return {"rows": rows, "count": n, "requests": 1 if count_only else max(1, -(-n // 50)), "throttled": 0}
    monkeypatch.setattr(service.engine, "fetch_dataset_fields", fetch)


def test_smaller_universes_reuse_verified_field_lists(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "account_options", lambda refresh=False: [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP1000", "TOP3000"]}])
    datasets = {"TOP3000": [{"id": "a", "category_id": "x"}, {"id": "b", "category_id": "x"}, {"id": "c", "category_id": "x"}],
                "TOP1000": [{"id": "a", "category_id": "x"}, {"id": "b", "category_id": "x"}]}
    monkeypatch.setattr(service.engine, "get_datasets", lambda **kw: datasets[kw["universe"]])
    calls = []
    # "b" has a different field count in TOP1000, so it must be fetched in full there.
    _fake_fields(monkeypatch, {("TOP3000", "a"): 120, ("TOP3000", "b"): 10, ("TOP3000", "c"): 5,
                               ("TOP1000", "a"): 120, ("TOP1000", "b"): 9}, calls)
    run = service.plan({"contexts": [], "include_fields": True, "refresh_mode": "all", "sync_speed": "safe"})
    result = service.execute(run["run_id"], lambda **kw: None, lambda: False)
    assert result["status"] == "complete"
    full_top3000 = [c for c in calls if c[0] == "TOP3000"]
    assert all(kind == "full" for _, _, kind in full_top3000)
    assert calls.index(("TOP3000", "a", "full")) < calls.index(("TOP1000", "a", "count"))   # primary first
    assert ("TOP1000", "a", "full") not in calls                          # verified by count, reused
    assert ("TOP1000", "b", "full") in calls                              # count differs -> exact fetch
    reused = service.local_fields(["a"], "EQUITY", "USA", 1, "TOP1000")
    assert len(reused) == 120
    status = {d["id"]: d["field_status"] for d in service.local_datasets("EQUITY", "USA", 1, "TOP1000")}
    assert status == {"a": "inferred", "b": "ready"}
    assert service.context_status("EQUITY", "USA", 1, "TOP1000")["fields_ready"]

    # Explorer asks for exact figures on the reused dataset: one targeted exact fetch.
    calls.clear()
    plan = service.ensure_context("EQUITY", "USA", 1, "TOP1000", ["a", "b"], exact=True)
    assert plan["fields"] == 1 and not plan["discovery"]
    service.execute(plan["run_id"], lambda **kw: None, lambda: False)
    assert calls == [("TOP1000", "a", "full")]
    assert {d["id"]: d["field_status"] for d in service.local_datasets("EQUITY", "USA", 1, "TOP1000")}["a"] == "ready"
    assert service.local_fields(["a"], "EQUITY", "USA", 1, "TOP1000")[0]["coverage"] == .7
    assert service.ensure_context("EQUITY", "USA", 1, "TOP1000", ["a", "b"])["run_id"] is None


def test_explorer_discovers_an_unsynchronized_market_with_one_request(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    requests = []
    monkeypatch.setattr(service.engine, "get_datasets", lambda **kw: requests.append(kw) or [{"id": "n1", "category_id": "news"}])
    monkeypatch.setattr(service.engine, "fetch_dataset_fields", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no fields yet")))
    plan = service.ensure_context("EQUITY", "JPN", 1, "TOP1600")
    assert plan["discovery"] and plan["fields"] == 0
    service.execute(plan["run_id"], lambda **kw: None, lambda: False)
    assert len(requests) == 1
    status = service.context_status("EQUITY", "JPN", 1, "TOP1600")
    assert status["datasets_ready"] and status["missing_field_datasets"] == ["n1"]
    assert service.ensure_context("EQUITY", "JPN", 1, "TOP1600")["run_id"] is None
