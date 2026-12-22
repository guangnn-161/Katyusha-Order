from random import Random

from .us7_fixture import Fixture, direction, source


def test_legacy_and_neworder_gen1_train_and_local_limits():
    from app.regular_campaigns.adapters import memetic

    profile, pool = source()
    terms = pool["memetic_gen1"]
    candidates, cost, issues = memetic.propose(
        direction("MEMETIC_LEGACY", seed_count=2, mutation=True, drop_term=True), profile, terms, Random(3), 40)
    assert issues and "GEN1_REQUIRED" in issues
    assert 0 < cost <= 40
    assert candidates and {item["operation"] for item in candidates} >= {"COMBINE", "SMOOTH", "DROP_TERM"}
    assert all(len({parent["dataset"] for parent in item["parents"]}) == 1 for item in candidates)

    cfg = direction("MEMETIC_NEWORDER", mixed=True, seed_count=2)
    candidates, cost, _ = memetic.propose(cfg, profile, terms, Random(3), 26)
    assert 0 < cost <= 26
    assert candidates and all(len({parent["dataset"] for parent in item["parents"]}) == 2 for item in candidates)
    limited = [{**item, "pnl_points": item["pnl_points"][:-20]} for item in terms]
    proposals, cost, issues = memetic.propose(cfg, profile, limited, Random(3), 26)
    assert not proposals and cost == 0 and "INSUFFICIENT_COMMON_TRAIN" in issues
