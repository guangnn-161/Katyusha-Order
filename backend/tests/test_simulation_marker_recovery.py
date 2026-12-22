import json
from unittest.mock import Mock

import pytest
import requests

from app.memetic.gateway import _digest, simulation_permit
from app.simulation import receipts, service


OWNER = "offline-sim"
A, B, C = [service.ace.generate_alpha(f"rank({name})", region="HKG", universe="TOP800")
           for name in ("close", "open", "volume")]


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setattr(receipts.get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(requests.Session, "send", lambda *a, **kw: pytest.fail("Network attempted"))


def gate(root):
    return simulation_permit(root, OWNER, receipted=True)


def test_explicit_legacy_quarantine_scoped_without_moving_markers(tmp_path):
    with gate(tmp_path) as issue:
        directory = issue.directory
    directory.mkdir()
    markers = []
    for group in ([A, B], [B, A], [C, A]):
        marker = directory / (_digest(group) + ".pending")
        marker.touch()
        markers.append(marker)
    with pytest.raises(RuntimeError, match="3 nhóm"), gate(tmp_path):
        pytest.fail()
    for marker in markers:
        review = marker.with_suffix(".quarantine-approved.json")
        data = dict(outcome="unverified", scope="ordered-group-only", fingerprint=marker.stem,
                    marker_mtime_ns=marker.stat().st_mtime_ns)
        review.write_text(json.dumps(data))
    submit = Mock(return_value=[{"alpha_id": "ok"}])
    with gate(tmp_path) as issue:
        for group in ([A,B], [C,A,B], [B,A,C]):
            with pytest.raises(RuntimeError, match="Trùng nhóm"):
                issue(submit, None, group, dispatch=receipts.Dispatch(receipts.Run(OWNER, "old")))
        submit.assert_not_called()
        with pytest.raises(RuntimeError, match="tài khoản"):
            issue(submit, None, [C], dispatch=receipts.Dispatch(receipts.Run("another", "new")))
        issue(submit, None, [C], dispatch=receipts.Dispatch(receipts.Run(OWNER, "new")))
    submit.assert_called_once()
    assert all(p.is_file() and p.stat().st_size == 0 for p in markers)
    with pytest.raises(RuntimeError, match="require reconciliation"), simulation_permit(tmp_path, OWNER):
        pytest.fail()
    review.write_text(json.dumps(data | {"marker_mtime_ns": 0}))
    with pytest.raises(RuntimeError, match="1 nhóm"), gate(tmp_path):
        pytest.fail()


def test_lost_response_prevents_regrouping_but_unrelated_run_is_allowed(tmp_path, monkeypatch):
    post = Mock(side_effect=requests.Timeout())
    monkeypatch.setattr(receipts, "_post_once", post)
    dispatch = receipts.Dispatch(receipts.Run(OWNER, "old"))
    with gate(tmp_path) as issue:
        result = issue(service.ace.simulate_multi_alpha, None, [A,B], dispatch=dispatch)
        assert result[0]["error_kind"] == "reconcile_required"
        marker = issue.directory / (_digest([A,B]) + ".pending")
        assert marker.read_text() == dispatch.id
    post.assert_called_once()
    with gate(tmp_path) as issue:
        for group in ([B], [C,dict(A,regular=" RANK( close )")], [B,A]):
            with pytest.raises(RuntimeError, match="đối soát"):
                issue(service.ace.simulate_multi_alpha, None, group,
                      dispatch=receipts.Dispatch(receipts.Run(OWNER, "retry")))
        issue.preflight([C])
    post.assert_called_once()
    dispatch.child(0, "COMPLETE", alpha="a", unresolved=False)
    with gate(tmp_path) as issue:
        issue.preflight([A,C])
        with pytest.raises(RuntimeError, match="đối soát"):
            issue.preflight([B])
    dispatch.child(1, "CHILD_REJECTED", unresolved=False)
    with gate(tmp_path) as issue:
        assert not marker.exists()
    assert len(receipts.history(OWNER,"old")[0]["children"]) == 2


@pytest.mark.parametrize("fault", ["wrong_owner", "bad_id", "wrong_digest", "missing_child", "missing_db"])
def test_no_bypass_for_incomplete_ledger(tmp_path, fault):
    with gate(tmp_path) as issue:
        directory = issue.directory
    directory.mkdir()
    dispatch = receipts.Dispatch(receipts.Run("other" if fault == "wrong_owner" else OWNER, "old"))
    if fault != "missing_db":
        dispatch._reserve([A,B])
    if fault == "missing_child":
        with receipts.transaction() as db:
            db.execute("DELETE FROM children WHERE ordinal=0")
    marker = directory / (_digest([B,A] if fault == "wrong_digest" else [A,B]) + ".pending")
    marker.write_bytes(("a"*32 if fault == "bad_id" else dispatch.id).encode("ascii"))
    with pytest.raises(RuntimeError, match="require reconciliation"), gate(tmp_path):
        pytest.fail()
    assert marker.exists()


def test_hkg_four_parallel_batches_with_legacy_groups(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from threading import Barrier
    from app.memetic import identity
    with gate(tmp_path) as issue:
        directory = issue.directory
    directory.mkdir()
    for batch in ([A,B], [B,C], [C,A]):
        marker = directory / (_digest(batch) + ".pending")
        marker.touch()
        marker.with_suffix(".quarantine-approved.json").write_text(json.dumps(dict(
            outcome="unverified", scope="ordered-group-only", fingerprint=marker.stem,
            marker_mtime_ns=marker.stat().st_mtime_ns)))
    monkeypatch.setattr(receipts.get_settings(), "memetic_enabled", True)
    monkeypatch.setattr(identity, "grand_root", lambda: tmp_path)
    monkeypatch.setattr(identity, "verified_session", lambda: (SimpleNamespace(account=OWNER), object()))
    monkeypatch.setattr(service, "require_exact_scope", lambda **kw: None)
    monkeypatch.setattr(service.xrepo, "acquire_lease", lambda *a, **kw: True)
    monkeypatch.setattr(service.xrepo, "release_lease", lambda *a, **kw: None)
    monkeypatch.setattr(service, "get_policy", lambda: {"exact_cache": True})
    monkeypatch.setattr(service.xrepo, "cached_trials", lambda *a: {})
    calls = []
    barrier = Barrier(4, timeout=6)
    def fake_transport(s, url, batch):
        calls.append(batch)
        barrier.wait()
        raise requests.Timeout()
    monkeypatch.setattr(receipts, "_post_once", fake_transport)
    args = dict(expressions=[f"rank(x{i})" for i in range(10)], region="HKG", delay=1,
        universes=["TOP800"], neutralizations=["SECTOR","INDUSTRY","STATISTICAL","MARKET"],
        decay=8, truncation=.08, test_period="P0Y0M0D", pasteurization="ON", unit_handling="VERIFY",
        nan_handling="OFF", max_trade="OFF", visualization=False, concurrency=4, limit_of_multi=10,
        max_turnover=1, min_sharpe=1.58, min_fitness=3, max_corr=.7, tag="", winner_tag="",
        winner_color="", tag_winners_above=0, check_submission=False, get_pnl=False, get_stats=False,
        progress=lambda **k: None, should_cancel=lambda: False, adaptive_orchestration=False,
        cache_policy="prefer_cache")
    token = receipts.current.set(receipts.Run(OWNER, "hkg"))
    try:
        service.run_simulation(**args)
        assert [len(c) for c in calls] == [10]*4
        assert len({receipts.identity(p) for group in calls for p in group}) == 40
        assert receipts.summary(OWNER, "hkg")["unresolved"] == 40
        with pytest.raises(RuntimeError, match="đối soát"):
            service.run_simulation(**(args | {"limit_of_multi": 4}))
        assert len(calls) == 4
    finally:
        receipts.current.reset(token)
