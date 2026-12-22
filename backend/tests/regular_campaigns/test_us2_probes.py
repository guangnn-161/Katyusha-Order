from copy import deepcopy

import pytest

from app.regular_campaigns.adapters.probes import validate_terms
from .fake_transport import provider, saved_gen1


@pytest.mark.parametrize("target", ["EVOLUTION", "HEURISTICS"])
def test_gen1_targets_validate_identical_source(target):
    profile = provider().profiles["twn-d1"]
    result, issues = validate_terms([saved_gen1(profile)], profile, target)
    assert not issues
    assert result[0]["provenance"]["label"] == "CLEAN"
    assert result[0]["coverage"]["days"] == len(profile["periods"]["train"])


@pytest.mark.parametrize(("change", "reason"), [
    ({"phase": "mutation"}, "GEN1_REQUIRED"),
    ({"phase": "drop_term"}, "GEN1_REQUIRED"),
    ({"phase": "candidate", "generation": 2}, "GEN1_REQUIRED"),
    ({"account_id": "second-account"}, "SCOPE_MISMATCH"),
    ({"field_type": "VECTOR"}, "FIELD_UNVERIFIED"),
    ({"pnl_points": []}, "INSUFFICIENT_TRAIN_PNL"),
    ({"final_exposed": True}, "FINAL_EXPOSED"),
])
def test_gen1_rejects_unproven_sources(change, reason):
    profile = provider().profiles["twn-d1"]
    row = {**saved_gen1(profile), **change}
    terms, issues = validate_terms([row], profile, "HEURISTICS")
    assert not terms
    assert reason in [issue["reason"] for issue in issues]


def test_new_profile_and_no_intersection():
    profile = provider().profiles["twn-d1"]
    original = saved_gen1(profile)
    wrong = deepcopy(original)
    wrong["profile"]["settings"]["decay"] += 1
    _, issues = validate_terms([wrong], profile, "EVOLUTION")
    assert issues[0]["reason"] == "PROFILE_MISMATCH"
    other = deepcopy(original)
    other.update(term_id="other", field="volume", expression="rank(volume)")
    other["pnl_points"] = other["pnl_points"][1:]
    original["pnl_points"] = original["pnl_points"][:2]
    _, issues = validate_terms([original, other], profile, "HEURISTICS")
    assert any(issue["reason"] == "INSUFFICIENT_COMMON_TRAIN" for issue in issues)
