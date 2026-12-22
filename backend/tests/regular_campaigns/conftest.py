import pytest

from .offline_env import OfflineNetwork
from .us3_fixture import clock, durable_case  # noqa: F401


@pytest.fixture(autouse=True)
def outside_network(monkeypatch):
    guard = OfflineNetwork()
    guard.install(monkeypatch)
    yield guard
    assert guard.attempts == []


@pytest.fixture
def sessions(tmp_path):
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from app.db.base import Base
    from app.db import models  # noqa: F401
    from app.regular_campaigns import models as campaign_models  # noqa: F401

    engine = create_engine(f"sqlite:///{tmp_path / 'campaign.db'}")
    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")
    Base.metadata.create_all(engine)
    # Focused domain tests explicitly inject a no-op schema verifier.
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()
