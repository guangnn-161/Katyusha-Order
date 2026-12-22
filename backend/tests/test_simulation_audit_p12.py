"""No live transport or user accounts. Audit 03–05, 14–16."""
from types import SimpleNamespace
import pytest
import requests
from app.modules import simulate as api, generate
from app.simulation import service, receipts
from app.generation import service as gen
from app.core.config import get_settings
import llm_providers as llm


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    def deny(*a, **k):
        pytest.fail("unexpected live request")
    monkeypatch.setattr(requests.Session, "send", deny)
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(api.engine, "cached_user_profile", lambda: {"user_id": "fixture"})
    monkeypatch.setattr(service, "get_policy", lambda: {"exact_cache": True})
    monkeypatch.setattr(service.xrepo, "cached_trials", lambda items: {
        service.trial_fingerprint(*pair): {"alpha_owner": "fixture", "alpha_id":"test"} for pair in items})


@pytest.mark.parametrize("policy, expected", [("fresh",4),("cache_only",0),("prefer_cache",2)])
def test_range_budget_is_selected_not_cache_misses(policy, expected):
    args = api.SimulationReq(expressions=["a","b","a","c","d"],region="TWN",universes=["TOP500"],
        randomize=True,random_seed=13,range_from=1,range_to=3,cache_policy=policy,follow_up_test_period="P3Y")
    quote = api.estimate(args)
    assert quote["configurations"] == 2 and quote["reusable"] == 2
    assert [c["expression"] for c in quote["queue"]] == service.select_range(
        ["a","b","c","d"], True, 13, 1, 3)[0]
    assert quote["max_new_simulations"] == expected


def test_receipt_recovery_get_only(monkeypatch):
    run = receipts.Run("fixture","saved-job")
    dispatch = receipts.Dispatch(run)
    dispatch._reserve([service.ace.generate_alpha(e) for e in ("close","open")])
    dispatch.parent("RECEIVED",remote="old")
    gets = []
    def get(url,**kw):
        child = url.split("/")[-1]
        gets.append(child)
        body = {"old":{"status":"ERROR","children":["one","two"]},
                "one":{"status":"COMPLETE","alpha":"aid"},"two":{"status":"ERROR","message":"unknown name"}}
        return SimpleNamespace(status_code=200, json=lambda:body[child])
    response = receipts.reconcile("fixture","saved-job",SimpleNamespace(get=get))
    assert gets == ["old","one","two"]
    assert response[0]["children"][0]["alpha"] == "aid"
    assert response[0]["children"][1]["detail"] == "unknown name"
    assert receipts.reconcile("other","saved-job",None) == []
    assert receipts.reconcile("fixture","saved-job",None) == response


def test_rejected_parent_without_children(monkeypatch):
    dispatch = receipts.Dispatch(receipts.Run("fixture","no-child"))
    monkeypatch.setattr(receipts,"_post_once",lambda *a:SimpleNamespace(status_code=201,headers={"Location":"/simulations/p"}))
    session = SimpleNamespace(get=lambda *a, **k:SimpleNamespace(status_code=200,headers={},json=lambda:{"status":"ERROR","message":"batch error"}))
    dispatch.submit(session,[service.ace.generate_alpha(e) for e in ("close","open")],
                    max_wait_seconds=30,should_cancel=None,progress=None)
    result = receipts.summary("fixture","no-child")
    assert result["parent_errors"] == 1 and result["unresolved"] == 2 and result["children"] == 0


def test_planned_generation_sources(monkeypatch):
    monkeypatch.setattr(gen, "_proposal_prior", lambda *a: {})
    planned = generate.plan(generate.GenReq(region="TWN", n=2))
    assert planned["allocations"]["llm"] == 0 and sum(planned["allocations"].values()) == 2
    only = generate.plan(generate.GenReq(region="TWN", n=3,ensemble=False))
    assert only["allocations"] == {"llm":3}


def test_local_provider_and_lineage():
    row = gen.proposal_origin("rank(a)", "typed_grammar","openrouter","some-model", "exp-1", [87])
    assert row["provider"] == "local" and row["model"] == "typed_grammar"
    assert row["hypothesis_ids"] == [87] and row["id"]


@pytest.mark.parametrize("reason,kind",[("no expressions","EMPTY"),("unparseable output","PARSE"),
                                        ("429","429"),("400 Provider returned error","400")])
def test_distinct_provider_errors(reason,kind):
    assert kind in llm.friendly_error(RuntimeError(reason))
