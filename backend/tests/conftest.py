"""Unit tests must never borrow the developer's persisted BRAIN session."""
import pytest


@pytest.fixture(autouse=True)
def no_implicit_account_session(monkeypatch):
    from app.brain import engine
    monkeypatch.setattr(engine, 'session_or_none', lambda: None)
