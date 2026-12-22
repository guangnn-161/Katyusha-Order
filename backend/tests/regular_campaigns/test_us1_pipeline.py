import json
import os
from pathlib import Path

from .test_us1_contract import campaign, command, open_preview  # noqa: F401


def run(client):
    base, preview = open_preview(client)
    start = command(preview["revision"], digest=preview["preview"]["digest"], mode="OFFLINE")
    raw = client.post(base + "/start", json=start)
    assert raw.status_code == 202, raw.text
    response = raw.json()
    assert client.post(base + "/start", json=start).json() == response
    return response


def test_twn_crosses_guards_rescue_robustness_and_staging(campaign):
    client, _, transport = campaign
    response = run(client)
    assert response["state"] == "COMPLETED"
    result = response["result"]
    assert {row["status"] for row in result["guard"]} == {"PASS", "WARN", "REJECT", "QUARANTINED"}
    assert result["budget"]["received"] == len(transport.sends)
    assert result["budget"]["reused"] == 1
    assert result["budget"]["steps"]["rescue"] == 1
    direct, rescued = result["shortlist"]
    assert direct["staging"] == "ELIGIBLE", direct
    assert rescued["parent"] == "root-3" and rescued["native"] == "PASS"
    assert rescued["robustness"] == "INCOMPLETE" and rescued["staging"] == "BLOCKED"
    assert len(transport.sends) == len(set(transport.sends))
    if os.getenv("CAMPAIGN029_EVIDENCE"):
        out = Path(os.environ["CAMPAIGN029_EVIDENCE"])
        (out / "campaign.json").write_text(json.dumps(response, indent=2), encoding="utf-8")


def test_new_rescue_without_approval_does_not_send(campaign):
    client, _, transport = campaign
    transport.allow_rescue = False
    assert run(client)["result"]["budget"]["steps"]["rescue"] == 0
