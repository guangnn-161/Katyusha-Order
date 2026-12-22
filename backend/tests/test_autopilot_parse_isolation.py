import random
import validator as V
from app.forge import service
from app.generation import service as generation


def test_atlas_smart_quote_default_is_valid_literal():
    literal = generation._atlas_default_literal({"name": "nan", "default": "“NaN”"}, random.Random(1))
    assert literal == '"NaN"'
    V.parse(f"replace(x, nan={literal})")


def test_malformed_parent_does_not_abort_proposals(monkeypatch):
    bad = 'replace(x, nan=“NaN”)'
    monkeypatch.setattr(service.checkpoints, "priors", lambda *args: {})
    monkeypatch.setattr(generation, "_operator_atlas_proposals", lambda *a, **k: [bad, "rank(x)"])
    for name in ("_grammar_proposals", "_enumeration_proposals", "_template_proposals", "_historical_neighbor_proposals"):
        monkeypatch.setattr(generation, name, lambda *a, **k: ["ts_mean(x, 5)"])
    proposals, _, _ = service._proposal_pool([{"id": "x", "type": "MATRIX"}], "single", 12, 731, 6)
    assert bad in proposals  # Retained for explicit validation/rejection reporting.
    assert "rank(x)" in proposals
    checked = generation.validate_expressions(proposals, [{"id": "x", "type": "MATRIX"}], 6, multi_field=False)
    assert any(r["expr"] == bad and not r["ok"] for r in checked["results"])
