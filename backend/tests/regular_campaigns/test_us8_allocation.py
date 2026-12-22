from fractions import Fraction

from app.regular_campaigns.allocation import allocate, apportion, freeze, eligible_samples


def direction(index, *, passed=0, total=0, capacity=10, reserve=False, explore=False, weight=1, signal="GREEN"):
    return dict(direction=index, passed=passed, total=total, capacity=capacity, reserve=reserve,
                explore=explore, weight=weight, signal=signal, eligible=True, reasons=[])


POLICY = {"mode": "ADAPTIVE", "exploration_pct": 20, "minimum_samples": 4, "round_cap": 10,
          "rounds": 2, "corr_cap": 0.7, "min_overlap_days": 20}


def test_sc014_reserves_two_and_exploits_six_two():
    rows = [direction(0, reserve=True, explore=True, signal="YELLOW"),
            direction(1, passed=3, total=4), direction(2, passed=1, total=4)]
    answer = allocate(POLICY, rows, 10)
    assert [(r["direction"], r["explore"], r["exploit"]) for r in answer["grants"]] == [(0, 2, 0), (1, 0, 6), (2, 0, 2)]
    assert answer["exploration_reserved"] == 2 and answer["unallocated"] == 0
    assert answer["basis"] == "TRAIN_RATE"


def test_caps_ties_rounding_and_no_exploration_spillover():
    assert apportion(7, [Fraction(3), Fraction(1), Fraction(0)], [1, 10, 20]) == [1, 6, 0]
    assert apportion(2, [Fraction(1)] * 3, [5, 5, 5]) == [1, 1, 0]
    assert apportion(5, [Fraction(1)] * 3, [1, 1, 1]) == [1, 1, 1]
    rows = [direction(0, passed=0, total=4), direction(1, passed=0, total=4)]
    answer = allocate(POLICY, rows, 3)
    assert answer["exploration_reserved"] == 1 and answer["exploration_unallocated"] == 1
    assert answer["basis"] == "FIXED_ZERO_SCORE"
    assert [r["exploit"] for r in answer["grants"]] == [1, 1]
    assert allocate(POLICY, [direction(0)], 4)["basis"] == "FIXED_INSUFFICIENT_SAMPLE"
    assert allocate(POLICY, [], 6)["unallocated"] == 6
    fixed = {**POLICY, "mode": "FIXED"}
    assert allocate(fixed, rows, 3)["exploration_reserved"] == 0
    from app.modules.ops_center.campaign_contracts import SearchDirection

    configured = SearchDirection(kind="EVOLUTION", origin="PILOT", weight=0)
    assert allocate(fixed, [direction(0, weight=configured.weight), direction(1)], 3)["grants"][0]["exploit"] == 0


def test_seal_at_exact_watermark_is_immutable(durable_case):
    case = durable_case()
    with case.repo.write() as db:
        campaign = case.repo.find(db, case.repo.identity(), "TWN", case.id)
        active = [direction(0, passed=3, total=4), direction(1, passed=1, total=4)]
        first = freeze(db, campaign, 1, 5, POLICY, active, [], 10, 0, case.clock())
        again = freeze(db, campaign, 1, 9, POLICY, list(reversed(active)), [], 30, 0, case.clock())
        assert again == first and again["watermark"] == 5
        assert first["digest"]
        evidence = [{"event": 7, "trial": "now"}, {"event": 6, "trial": "late"}, {"event": 5, "trial": "now"}]
        assert eligible_samples(evidence, 5) == [{"event": 5, "trial": "now"}]
        assert eligible_samples(evidence, 7) == [{"event": 5, "trial": "now"}, {"event": 6, "trial": "late"}]
        second = freeze(db, campaign, 2, 7, POLICY, active, evidence, 10, 0, case.clock())
        assert second["samples"] == eligible_samples(evidence, 7) and first["samples"] == []
        incomplete = {"event": 8, "trial": "corrected", "eligible": False}
        confirmed = {"event": 10, "trial": "corrected", "eligible": True}
        assert eligible_samples([confirmed, incomplete], 9) == [incomplete]
        assert eligible_samples([confirmed, incomplete], 10) == [confirmed]


def test_replay_two_rounds_and_budget_on_twn(sessions, tmp_path, clock):
    from .us8_fixture import execute_fixture
    result = execute_fixture(sessions, tmp_path, clock)
    assert len(result["rounds"]) == 2
    assert result["budget"]["received"] == 28
    assert result["budget"]["held"] == 0 and result["duplicate"] == 0
    assert result["settlements"] == [{"round": index, "received": 13, "held": 0, "released": 0}
                                      for index in (1, 2)]
    assert result["restart"] and not result["submit"]
    assert result["rounds"][0]["basis"] == "FIXED_INSUFFICIENT_SAMPLE"
    assert result["rounds"][1]["basis"] == "TRAIN_RATE"
    assert [row["exploit"] for row in result["rounds"][1]["grants"]] == [0, 7, 3]
    assert result["rounds"][0]["exploration_reserved"] == 3


def test_fixed_matches_fixture_budget_and_final_mutation_leaves_grants_unchanged(sessions, tmp_path, clock):
    from .us8_fixture import execute_fixture

    adaptive = execute_fixture(sessions, tmp_path, clock, final_score=-999)
    fixed = execute_fixture(sessions, tmp_path, clock, mode="FIXED")
    assert fixed["budget"] == adaptive["budget"]
    assert fixed["duplicate"] == adaptive["duplicate"] == 0
    assert [row["basis"] for row in fixed["rounds"]] == ["FIXED", "FIXED"]
    assert adaptive["rounds"][1]["basis"] == "TRAIN_RATE"
    assert [row["exploit"] for row in adaptive["rounds"][1]["grants"]] == [0, 7, 3]
    assert [row["exploit"] for row in fixed["rounds"][1]["grants"]] == [5, 4, 4]
    assert not any(row["exploration_reserved"] for row in fixed["rounds"])


def test_stop_after_round_preserves_seal_and_never_opens_next(sessions, tmp_path, clock):
    from .us8_fixture import execute_fixture
    result = execute_fixture(sessions, tmp_path, clock, stop=True)
    assert result["state"] == "STOPPED"
    assert len(result["rounds"]) == 1 and result["budget"]["held"] == 0
    assert result["budget"]["steps"]["search"] == 13
    assert result["duplicate"] == 0 and not result["submit"]


def test_429_never_creates_an_allocation_while_blocked(sessions, tmp_path, clock):
    from .us8_fixture import execute_fixture
    result = execute_fixture(sessions, tmp_path, clock, rate_limit=True)
    assert len(result["rounds"]) == 2 and result["backoff_preserved"]
    assert result["duplicate"] == 0
