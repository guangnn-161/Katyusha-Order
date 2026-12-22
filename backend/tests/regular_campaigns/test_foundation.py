from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from app.regular_campaigns.errors import CampaignError
from app.regular_campaigns.ledger import hold, settle
from app.regular_campaigns.repository import Repository
from app.regular_campaigns.identity import trial_key
from .fixtures import DEMO, UTC_NOW, test_identity as identity_provider


def build(sessions, identity=None):
    return Repository(sessions, identity or identity_provider(), clock=UTC_NOW, verify_schema=lambda db: None)


def test_scope_replay_and_stale_revision(sessions):
    repository = build(sessions)
    request_id = str(uuid4())
    def action(db, identity, campaign):
        assert campaign is None
        return repository.create(db, identity, "TWN", {"pool": "local"})
    result = repository.command("TWN", request_id, 0, None, "create", {"pool": "local"}, action)
    assert repository.command("TWN", request_id, 0, None, "create", {"pool": "local"}, action) == result
    with pytest.raises(CampaignError, match="Request already used"):
        repository.command("TWN", request_id, 0, None, "create", {"pool": "other"}, action)
    with pytest.raises(CampaignError, match="Campaign unavailable"):
        build(sessions, identity_provider("second-account")).get("TWN", result["id"])
    with pytest.raises(CampaignError):
        repository.get("EUR", result["id"])
    with pytest.raises(CampaignError, match="Revision changed"):
        repository.command("TWN", str(uuid4()), 0, result["id"], "edit", {}, action)


def test_last_slot_is_atomic(sessions):
    repository = build(sessions)
    cid = repository.command("TWN", str(uuid4()), 0, None, "create", {},
        lambda db, who, _: repository.create(db, who, "TWN", {}))["id"]
    def claim(value):
        with repository.write() as db:
            return hold(db, cid, "fixture-account", "SINGLE", value, "pilot", total_cap=1, step_cap=1)
    with ThreadPoolExecutor(2) as threads:
        results = list(threads.map(claim, ["k1", "k2"]))
    assert sorted(bool(value) for value in results) == [False, True]
    key = "k1" if results[0] else "k2"
    with repository.write() as db:
        settle(db, cid, key, "RECEIVED", proof="fixture child")
        settle(db, cid, key, "RECEIVED", proof="fixture child")
        assert not hold(db, cid, "fixture-account", "SINGLE", key, "rescue", total_cap=2, step_cap=1)
        with pytest.raises(CampaignError):
            settle(db, cid, key, "RELEASED", proof="contradiction")


def test_trial_identity_uses_settings_and_preserves_raw_requirement():
    s = DEMO["profile"]["settings"]
    args = ("fixture-account", "rank(close)", s)
    assert trial_key(*args) != trial_key("second-account", args[1], s)
    assert trial_key(*args) != trial_key(args[0], args[1], {**s, "decay": 5})
    assert trial_key(*args, exact=True) != trial_key(args[0], "rank( close )", s, exact=True)


def test_identity_change_inside_command_rolls_back(sessions):
    state = ["one"]
    repository = build(sessions, lambda: identity_provider(generation=state[0])())
    def swap(db, who, _):
        result = repository.create(db, who, "TWN", {})
        state[0] = "two"
        return result
    with pytest.raises(CampaignError, match="Identity changed"):
        repository.command("TWN", str(uuid4()), 0, None, "create", {}, swap)
    assert repository.list("TWN") == []
