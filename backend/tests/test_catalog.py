from sqlalchemy import create_engine, select
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.catalog import service
from app.db.base import Base


def isolated_catalog(monkeypatch, tmp_path):
    db_engine = create_engine(f"sqlite:///{tmp_path / 'catalog.db'}", poolclass=NullPool)
    Base.metadata.create_all(db_engine)
    sessions = sessionmaker(bind=db_engine, expire_on_commit=False)
    monkeypatch.setattr(service, "SessionLocal", sessions)


def use_field_fetcher(monkeypatch, fetch_fields):
    """Adapt a legacy DataFrame-returning mock to the catalog's single-pass field fetcher."""
    def adapter(dataset_id, count_only=False, **kwargs):
        df, _ = fetch_fields([dataset_id], **kwargs)
        rows = [] if df is None or getattr(df, "empty", True) else df.to_dict(orient="records")
        return {"rows": [] if count_only else rows, "count": len(rows), "requests": 1, "throttled": 0}
    monkeypatch.setattr(service.engine, "fetch_dataset_fields", adapter)


def test_catalog_preserves_full_descriptions_and_context(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    long_description = "earnings revisions " * 100
    service.ingest_datasets("EQUITY", "USA", 1, "TOP3000", [{"id": "ds1", "name": "Analyst", "description": "estimates", "category_id": "analyst", "coverage": .9}])
    service.ingest_fields("EQUITY", "USA", 1, "TOP3000", "ds1", [{"id": "f1", "description": long_description, "type": "VECTOR", "alphaCount": 2}])
    fields = service.local_fields(["ds1"], "EQUITY", "USA", 1, "TOP3000")
    assert fields[0]["description"] == long_description
    assert fields[0]["type"] == "VECTOR"
    assert fields[0]["category"] == "analyst"


def test_catalog_ingestion_updates_existing_rows_without_duplicates(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    rows = [{"id": "ds1", "name": "Analyst", "category_id": "analyst", "coverage": .5}]
    service.ingest_datasets("EQUITY", "USA", 1, "TOP3000", rows)
    rows[0].update({"coverage": .95, "valueScore": 7})
    service.ingest_datasets("EQUITY", "USA", 1, "TOP3000", rows)
    saved = service.local_datasets("EQUITY", "USA", 1, "TOP3000")
    assert len(saved) == 1
    assert saved[0]["coverage"] == .95
    assert saved[0]["valueScore"] == 7


def test_catalog_backup_round_trip(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    payload = {"format": "ace-catalog/v1", "datasets": {"concepts": [{"dataset_id": "ds1", "name": "News", "category": "news"}], "availability": [{"dataset_id": "ds1", "instrument": "EQUITY", "region": "EUR", "delay": 1, "universe": "TOP2500", "coverage": .8}]}, "fields": {"concepts": [{"field_id": "news_score", "dataset_id": "ds1", "description": "sentiment", "type": "MATRIX"}], "availability": [{"field_id": "news_score", "instrument": "EQUITY", "region": "EUR", "delay": 1, "universe": "TOP2500"}]}}
    result = service.import_catalog(payload)
    assert result["health"]["dataset_concepts"] == 1
    assert service.export_catalog()["fields"]["concepts"][0]["field_id"] == "news_score"
    graph = service.graph()
    assert {e["kind"] for e in graph["edges"]} == {"contains"}


def test_catalog_reset_removes_local_metadata(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    service.ingest_datasets("EQUITY", "USA", 1, "LARGE", [{"id": "ds1", "name": "News"}])
    service.ingest_fields("EQUITY", "USA", 1, "LARGE", "ds1", [{"id": "f1", "type": "MATRIX"}])
    out = service.reset_catalog()
    assert out["health"]["dataset_concepts"] == 0
    assert out["health"]["field_concepts"] == 0


def test_global_category_sync_discovers_then_fetches_category_first(monkeypatch, tmp_path):
    import pandas as pd
    from app.db import models as M

    isolated_catalog(monkeypatch, tmp_path)
    options = [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000"]},
        {"instrument": "EQUITY", "region": "EUR", "delay": 1, "universes": ["TOP2500"]},
    ]
    monkeypatch.setattr(service, "account_options", lambda refresh=False: options)

    datasets = {
        "EUR": [
            {"id": "bds", "name": "B", "category_id": "alpha"},
            {"id": "gds", "name": "G", "category_id": "gamma"},
        ],
        "USA": [
            {"id": "ads", "name": "A", "category_id": "alpha"},
            {"id": "zds", "name": "Z", "category_id": "zeta"},
        ],
    }
    monkeypatch.setattr(service.engine, "get_datasets", lambda **kw: datasets[kw["region"]])
    field_order = []

    def fetch_fields(dataset_ids, **kwargs):
        did = dataset_ids[0]
        field_order.append(did)
        return pd.DataFrame([{"id": f"{did}_field", "dataset_id": did, "type": "MATRIX"}]), None

    use_field_fetcher(monkeypatch, fetch_fields)
    planned = service.plan_global_category({"refresh_mode": "all", "stale_days": 30, "sync_speed": "safe"})
    progress_events = []
    result = service.execute(planned["run_id"], lambda **kw: progress_events.append(kw), lambda: False)

    # The entire discovery phase runs first; fields then run in one global category order.
    assert field_order == ["bds", "ads", "gds", "zds"]
    assert result["status"] == "complete"
    assert result["global_category"]["category_order"] == ["alpha", "gamma", "zeta"]
    assert any(x.get("phase") == "categories" for x in progress_events)

    preview = service.global_category_preview("missing", 30)
    assert preview["regions"] == 2
    assert preview["contexts"] == 2
    assert preview["known_category_count"] == 3
    assert "may take a long time" in preview["warning"].lower()


def test_global_category_preview_reports_all_account_universes(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "account_options", lambda refresh=False: [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000", "TOP1000"]},
        {"instrument": "EQUITY", "region": "USA", "delay": 0, "universes": ["TOP3000"]},
        {"instrument": "EQUITY", "region": "ASI", "delay": 1, "universes": ["MINVOL1M"]},
    ])
    preview = service.global_category_preview("missing", 30)
    assert preview["regions"] == 2
    assert preview["contexts"] == 4
    assert preview["delays"] == [0, 1]
    assert preview["discovery_requests"] == 4
    assert preview["exact_total_known"] is False


def test_global_category_sync_includes_fresh_contexts_when_other_regions_need_discovery(monkeypatch, tmp_path):
    import json
    import time
    import pandas as pd
    from app.db import models as M

    isolated_catalog(monkeypatch, tmp_path)
    options = [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000"]},
        {"instrument": "EQUITY", "region": "EUR", "delay": 1, "universes": ["TOP2500"]},
    ]
    monkeypatch.setattr(service, "account_options", lambda refresh=False: options)

    # USA is already fully discovered locally, while EUR is missing.
    service.ingest_datasets("EQUITY", "USA", 1, "TOP3000", [{"id": "usa_ds", "category_id": "alpha"}])
    with service.SessionLocal() as db:
        old = M.CatalogSyncRun(scope_json=json.dumps({"_discovery_rev": service.DISCOVERY_REV}), status="complete")
        db.add(old); db.flush()
        db.add(M.CatalogSyncTask(run_id=old.id, kind="datasets", context_key="EQUITY|USA|1|TOP3000",
                                 status="complete", records=1, updated_at=time.time()))
        db.commit()

    calls = []
    def get_datasets(**kw):
        calls.append(kw["region"])
        assert kw["region"] == "EUR"  # fresh USA discovery must be skipped
        return [{"id": "eur_ds", "category_id": "beta"}]
    monkeypatch.setattr(service.engine, "get_datasets", get_datasets)

    fields = []
    def fetch_fields(dataset_ids, **kwargs):
        did = dataset_ids[0]; fields.append(did)
        return pd.DataFrame([{"id": f"{did}_field", "dataset_id": did, "type": "MATRIX"}]), None
    use_field_fetcher(monkeypatch, fetch_fields)

    planned = service.plan_global_category({"refresh_mode": "missing", "sync_speed": "safe"})
    assert planned["initial_requests"] == 1
    result = service.execute(planned["run_id"], lambda **kw: None, lambda: False)
    assert calls == ["EUR"]
    assert fields == ["usa_ds", "eur_ds"]
    assert result["global_category"]["category_order"] == ["alpha", "beta"]


def test_global_category_sync_can_fetch_only_selected_categories(monkeypatch, tmp_path):
    import pandas as pd

    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "account_options", lambda refresh=False: [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000"]},
        {"instrument": "EQUITY", "region": "EUR", "delay": 1, "universes": ["TOP2500"]},
    ])
    datasets = {
        "USA": [
            {"id": "usa_alpha", "category_id": "alpha"},
            {"id": "usa_news", "category_id": "news"},
        ],
        "EUR": [
            {"id": "eur_alpha", "category_id": "alpha"},
            {"id": "eur_news", "category_id": "news"},
        ],
    }
    monkeypatch.setattr(service.engine, "get_datasets", lambda **kw: datasets[kw["region"]])
    fetched = []

    def fetch_fields(dataset_ids, **kwargs):
        did = dataset_ids[0]
        fetched.append(did)
        return pd.DataFrame([{"id": f"{did}_field", "dataset_id": did, "type": "MATRIX"}]), None

    use_field_fetcher(monkeypatch, fetch_fields)
    planned = service.plan_global_category({"refresh_mode": "all", "categories": ["alpha"], "sync_speed": "safe"})
    assert planned["mode"] == "global-category-selected"
    assert planned["selected_categories"] == ["alpha"]
    result = service.execute(planned["run_id"], lambda **kw: None, lambda: False)

    assert fetched == ["eur_alpha", "usa_alpha"]
    # Selected-category mode downloads fields only for the chosen category, but it must
    # still bootstrap the COMPLETE dataset catalog in every previously missing context.
    # Otherwise Data Explorer would continue to report "catalog not available".
    with service.SessionLocal() as db:
        from app.db import models as M
        usa_ids=set(db.scalars(select(M.DatasetAvailability.dataset_id).where(M.DatasetAvailability.region=="USA")).all())
        eur_ids=set(db.scalars(select(M.DatasetAvailability.dataset_id).where(M.DatasetAvailability.region=="EUR")).all())
    assert usa_ids == {"usa_alpha", "usa_news"}
    assert eur_ids == {"eur_alpha", "eur_news"}
    assert service.context_status("EQUITY","USA",1,"TOP3000")["datasets_ready"] is True
    assert service.context_status("EQUITY","EUR",1,"TOP2500")["datasets_ready"] is True
    assert result["global_category"]["fetch_mode"] == "selected"
    assert result["global_category"]["selected_categories"] == ["alpha"]
    assert result["global_category"]["category_order"] == ["alpha"]


def test_global_category_discovery_only_finds_categories_without_fetching_fields(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "account_options", lambda refresh=False: [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000"]},
    ])
    monkeypatch.setattr(service.engine, "get_datasets", lambda **kw: [
        {"id": "alpha_ds", "category_id": "alpha"},
        {"id": "news_ds", "category_id": "news"},
    ])

    def should_not_fetch(*args, **kwargs):
        raise AssertionError("discovery-only mode must not download datafields")

    use_field_fetcher(monkeypatch, should_not_fetch)
    planned = service.plan_global_category({"refresh_mode": "all", "discover_only": True})
    assert planned["mode"] == "global-category-discovery"
    result = service.execute(planned["run_id"], lambda **kw: None, lambda: False)
    assert result["status"] == "complete"
    assert result["global_category"]["fetch_mode"] == "discovery"

    preview = service.global_category_preview("missing", 30)
    assert [x["category"] for x in preview["known_categories"]] == ["alpha", "news"]
    assert preview["known_field_requests"] == 2


def test_catalog_adaptive_speed_parallelizes_field_downloads_within_category(monkeypatch, tmp_path):
    import threading
    import time
    import pandas as pd

    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "account_options", lambda refresh=False: [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000"]},
    ])
    datasets = [{"id": f"ds{i}", "category_id": "alpha"} for i in range(6)]
    monkeypatch.setattr(service.engine, "get_datasets", lambda **kw: datasets)

    lock = threading.Lock()
    active = 0
    peak = 0

    def fetch_fields(dataset_ids, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.04)
            did = dataset_ids[0]
            return pd.DataFrame([{"id": f"{did}_field", "dataset_id": did, "type": "MATRIX"}]), None
        finally:
            with lock:
                active -= 1

    use_field_fetcher(monkeypatch, fetch_fields)
    planned = service.plan_global_category({"refresh_mode": "all", "sync_speed": "adaptive"})
    result = service.execute(planned["run_id"], lambda **kw: None, lambda: False)

    assert result["status"] == "complete"
    assert peak >= 2
    assert peak <= 4
    assert result["scope"]["sync_speed"] == "adaptive"


def test_single_dataset_field_fetch_has_no_artificial_two_second_sleep(monkeypatch):
    import pandas as pd
    from app.brain import engine

    key = engine._fields_key(["speed_test_ds"], "USA", "TOP3000", 1, "EQUITY", "ALL", "")
    engine._cache["fields"].pop(key, None)
    monkeypatch.setattr(engine, "valid_combo", lambda instrument, region, delay, universe: (region, delay, universe))
    monkeypatch.setattr(engine, "require_session", lambda: object())
    seen = {}

    def fake_brain_call(what, fn, *args, **kwargs):
        seen["sleep_time"] = kwargs.get("sleep_time")
        return pd.DataFrame([{"id": "field_x", "dataset_id": "speed_test_ds"}])

    monkeypatch.setattr(engine, "brain_call", fake_brain_call)
    df, _ = engine.fetch_fields(["speed_test_ds"], inter_dataset_sleep=None)
    assert not df.empty
    assert seen["sleep_time"] == 0.0
    engine._cache["fields"].pop(key, None)


def test_global_discovery_uses_bounded_parallelism(monkeypatch, tmp_path):
    import threading
    import time

    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "account_options", lambda refresh=False: [
        {"instrument": "EQUITY", "region": region, "delay": 1, "universes": ["LARGE"]}
        for region in ["USA", "EUR", "ASI", "JPN"]
    ])
    lock = threading.Lock()
    active = 0
    peak = 0

    def get_datasets(**kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.04)
            return []
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(service.engine, "get_datasets", get_datasets)
    planned = service.plan_global_category({"refresh_mode": "all", "discover_only": True, "sync_speed": "adaptive"})
    result = service.execute(planned["run_id"], lambda **kw: None, lambda: False)
    assert result["status"] == "complete"
    assert 2 <= peak <= 4


def test_adaptive_catalog_speed_backs_off_on_rate_limit():
    scope = {"sync_speed": "fast", "_effective_workers": 6}
    service._update_sync_speed(scope, ["BRAIN rate-limited the datafields request after 3 attempts"])
    assert scope["_effective_workers"] == 3
    assert scope["_rate_limit_backoffs"] == 1

    # Clean batches recover gradually instead of jumping straight back to the ceiling.
    for _ in range(5):
        service._update_sync_speed(scope, [])
    assert scope["_effective_workers"] == 4


def test_regional_discovery_uses_shared_adaptive_parallelism_and_enqueues_fields(monkeypatch, tmp_path):
    import threading
    import time
    import pandas as pd

    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "account_options", lambda refresh=False: [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000", "TOP1000", "TOP500"]},
    ])
    lock = threading.Lock(); active = 0; peak = 0

    def get_datasets(**kwargs):
        nonlocal active, peak
        with lock:
            active += 1; peak = max(peak, active)
        try:
            time.sleep(0.04)
            universe = kwargs["universe"]
            return [{"id": f"ds_{universe}", "category_id": "alpha"}]
        finally:
            with lock: active -= 1

    def fetch_fields(dataset_ids, **kwargs):
        did = dataset_ids[0]
        return pd.DataFrame([{"id": f"{did}_f", "dataset_id": did, "type": "MATRIX"}]), None

    monkeypatch.setattr(service.engine, "get_datasets", get_datasets)
    use_field_fetcher(monkeypatch, fetch_fields)
    keys = ["EQUITY|USA|1|TOP3000", "EQUITY|USA|1|TOP1000", "EQUITY|USA|1|TOP500"]
    planned = service.plan({"contexts": keys, "include_fields": True, "refresh_mode": "all", "sync_speed": "adaptive"})
    result = service.execute(planned["run_id"], lambda **kw: None, lambda: False)
    assert result["status"] == "complete"
    assert 2 <= peak <= 4
    assert result["scope"]["sync_speed"] == "adaptive"
    with service.SessionLocal() as db:
        tasks = db.query(service.M.CatalogSyncTask).filter_by(run_id=planned["run_id"], kind="fields").all()
        assert len(tasks) == 3
        assert all(t.status in {"complete", "empty"} for t in tasks)


def test_global_preview_can_filter_d1_and_d0_independently(monkeypatch, tmp_path):
    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "account_options", lambda refresh=False: [
        {"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000", "TOP1000"]},
        {"instrument": "EQUITY", "region": "USA", "delay": 0, "universes": ["TOP3000"]},
        {"instrument": "EQUITY", "region": "EUR", "delay": 1, "universes": ["TOP2500"]},
    ])
    d1 = service.global_category_preview("missing", 30, [1])
    d0 = service.global_category_preview("missing", 30, [0])
    assert d1["delays"] == [1] and d1["contexts"] == 3
    assert d0["delays"] == [0] and d0["contexts"] == 1


def test_identical_inflight_catalog_requests_are_coalesced():
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    calls = 0
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def fetch():
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.05)
        return {"rows": [1], "error": ""}

    def one():
        barrier.wait()
        return service._coalesced_remote(("test", "same-resource"), fetch)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [f.result() for f in [pool.submit(one), pool.submit(one)]]
    assert calls == 1
    assert a[0] == b[0] == {"rows": [1], "error": ""}
    assert {a[1], b[1]} == {False, True}
