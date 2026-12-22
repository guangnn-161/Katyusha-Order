import json
import time

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.brain import engine
from app.catalog import service
from app.db import models as M
from app.db.base import Base


class FakeResp:
    def __init__(self, body): self.body = body; self.status_code = 200; self.headers = {}
    def json(self): return self.body


class FakeSession:
    """BRAIN /data-sets: 'theme=false' hides themed datasets; results come in pages of 2."""
    def __init__(self, rows): self.rows = rows; self.urls = []
    def get(self, url):
        self.urls.append(url)
        rows = [r for r in self.rows if not ("theme=false" in url and r["themed"])]
        offset = int(url.split("offset=")[1].split("&")[0]) if "offset=" in url else 0
        return FakeResp({"count": len(rows), "results": rows[offset:offset + 2]})


ROWS = [{"id": "pv1", "themed": False, "category": {"id": "pv", "name": "Price Volume"}},
        {"id": "fundamental6", "themed": True, "category": {"id": "fundamental", "name": "Fundamental"}},
        {"id": "fundamental2", "themed": True, "category": {"id": "fundamental", "name": "Fundamental"}},
        {"id": "news12", "themed": False, "category": {"id": "news", "name": "News"}},
        {"id": "model77", "themed": False, "category": {"id": "model", "name": "Model"}}]


def test_discovery_includes_themed_datasets_across_pages(monkeypatch):
    fake = FakeSession(ROWS)
    monkeypatch.setattr(engine, "require_session", lambda: fake)
    monkeypatch.setattr(engine, "valid_combo", lambda i, r, d, u: (r, d, u))
    rows = engine.get_datasets(region="USA", universe="TOP3000", delay=1)
    assert sorted(r["id"] for r in rows) == sorted(r["id"] for r in ROWS)
    assert {r["category_id"] for r in rows} == {"pv", "fundamental", "news", "model"}
    assert not any("theme=" in u for u in fake.urls)          # discovery never filters by theme
    assert len(fake.urls) == 3                                  # 5 datasets in pages of 2


def test_scans_from_older_discovery_are_refreshed_once_but_stay_listed(monkeypatch, tmp_path):
    db_engine = create_engine(f"sqlite:///{tmp_path / 'c.db'}", poolclass=NullPool); Base.metadata.create_all(db_engine)
    monkeypatch.setattr(service, "SessionLocal", sessionmaker(bind=db_engine, expire_on_commit=False))
    key = "EQUITY|USA|1|TOP3000"
    service.ingest_datasets("EQUITY", "USA", 1, "TOP3000", [{"id": "pv1", "category_id": "pv"}])
    with service.SessionLocal() as db:
        old = M.CatalogSyncRun(scope_json=json.dumps({}), status="complete"); db.add(old); db.flush()
        db.add(M.CatalogSyncTask(run_id=old.id, kind="datasets", context_key=key, status="complete", updated_at=time.time()))
        db.commit()
    status = service.context_status("EQUITY", "USA", 1, "TOP3000")
    assert status["datasets_ready"] and status["discovery_current"] is False
    planned = service.ensure_context("EQUITY", "USA", 1, "TOP3000")
    assert planned["discovery"] is True

    monkeypatch.setattr(service.engine, "get_datasets", lambda **kw: [{"id": "pv1", "category_id": "pv"},
                                                                     {"id": "fundamental6", "category_id": "fundamental"}])
    service.execute(planned["run_id"], lambda **kw: None, lambda: False)
    status = service.context_status("EQUITY", "USA", 1, "TOP3000")
    assert status["discovery_current"] is True
    assert {d["category_id"] for d in service.local_datasets("EQUITY", "USA", 1, "TOP3000")} >= {"fundamental", "pv"}
    assert service.ensure_context("EQUITY", "USA", 1, "TOP3000")["run_id"] is None
