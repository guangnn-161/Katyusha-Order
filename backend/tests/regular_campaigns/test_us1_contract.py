from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from .fake_transport import FakeTransport, provider
from .fixtures import UTC_NOW, test_identity as identity_provider

API = "/api/ops-center/campaigns"
FORM = dict(profile_ref="twn-d1", pool_ref="twn-sample", mode="SINGLE",
            budget=30, pilot=6, rescue=1, robustness=20)


def command(revision, **fields):
    return dict(region="TWN", request_id=str(uuid4()), expected_revision=revision, **fields)


@pytest.fixture
def campaign(sessions):
    from app.main import app
    from app.modules.ops_center.campaign_routes import get_campaign_service
    from app.regular_campaigns.repository import Repository
    from app.regular_campaigns.service import CampaignService

    src, transport = provider(), FakeTransport()
    service = CampaignService(Repository(sessions, identity_provider(), clock=UTC_NOW,
                                         verify_schema=lambda _: None), src, offline_transport=transport)
    app.dependency_overrides[get_campaign_service] = lambda: service
    try:
        with TestClient(app, base_url="http://127.0.0.1:8766", client=("127.0.0.1", 34121)) as client:
            yield client, src, transport
    finally:
        app.dependency_overrides.pop(get_campaign_service, None)


def open_preview(client, **opts):
    raw = client.post(API + "/drafts", json=command(0, **(FORM | opts)))
    assert raw.status_code == 201, raw.text
    draft = raw.json()
    base = API + "/" + draft["id"]
    raw = client.post(base + "/preview", json=command(draft["revision"]))
    assert raw.status_code == 200, raw.text
    return base, raw.json()


def test_bootstrap_and_scope(campaign):
    client, _, _ = campaign
    data = client.get(API + "/bootstrap?region=TWN")
    assert data.status_code == 200, data.text
    assert data.json()["live_available"] is False
    assert data.json()["profiles"][0]["ref"] == "twn-d1"
    assert client.get(API + "/bootstrap?region=EUR").status_code == 403
    assert client.post(API + "/drafts", json=command(0, **{**FORM, "profile_ref": "missing"})).status_code == 404
    assert client.post(API + "/drafts", json=command(0, **FORM, account_id="other")).status_code == 400


def test_preview_blocks_live_and_stale_and_empty(campaign):
    client, src, transport = campaign
    base, current = open_preview(client)
    pre = current["preview"]
    assert pre["reserved"] == 21
    payload = command(current["revision"], digest=pre["digest"], mode="LIVE")
    assert client.post(base + "/start", json=payload).status_code == 403
    assert client.post(base + "/draft", json=command(current["revision"], **{**FORM, "pilot": 5})).status_code == 200
    assert client.post(base + "/start", json={**payload, "mode":"OFFLINE"}).status_code == 409
    src.pools["twn-sample"]["expressions"] = []
    base, current = open_preview(client)
    assert current["preview"]["blocked"] == ["EMPTY_POOL"]
    assert client.post(base + "/start", json=command(current["revision"], digest=current["preview"]["digest"],
                                                     mode="OFFLINE")).status_code == 409
    assert not transport.sends
