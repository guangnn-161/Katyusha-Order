
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.regular_campaigns.transport import GroupRead, PostReply


@pytest.mark.parametrize("cut", ["after_hold", "after_reserve", "after_post_intent", "after_post", "after_receipt",
                                 "after_child", "before_settlement", "after_settlement"])
def test_recovery_boundaries(durable_case, cut):
    case = durable_case(cut=cut)
    case.plan()
    case.approve("DISPATCH")
    case.interrupt(cut)
    case.restart()
    case.complete_first_group(cut)
    assert case.count("POST") == (0 if cut == "after_post_intent" else 1)
    assert case.count("SUBMIT") == 0


def test_process_exit_after_provider_accepted_restores_original_attempt(durable_case):
    case = durable_case()
    case.plan()
    case.approve("DISPATCH")
    program = """
import os, sys
import pytest
from regular_campaigns.offline_env import OfflineNetwork
OfflineNetwork().install(pytest.MonkeyPatch())
from regular_campaigns.us3_fixture import Case, Clock, FakeTransport, provider, Repository, Identity
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
case = Case.__new__(Case)
db_url, case.spool, case.id = sys.argv[1:]
case.clock, case.fixture, case.sources = Clock(), FakeTransport(), provider()
case.owner = case.sources.profiles["twn-d1"]["owner"]
case.generation, case.reply, case.post_reply = "g1", None, None
case.repo = Repository(sessionmaker(create_engine(db_url), expire_on_commit=False),
                       lambda: Identity(case.owner, "g1", frozenset({"TWN"})),
                       clock=case.clock, verify_schema=lambda _: None)
case.checkpoint = lambda phase: os._exit(37) if phase == "after_post" else None
case.restart(seconds=0)
case.tick()
"""
    roots = [str(Path(__file__).resolve().parents[index]) for index in (1, 2)]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([*roots, os.environ.get("PYTHONPATH", "")])}
    engine = case.repo.sessions.kw["bind"]
    child = subprocess.run([sys.executable, "-c", program, str(engine.url), str(case.spool), case.id],
                           env=env, capture_output=True, timeout=30, check=False)
    assert child.returncode == 37, child.stderr.decode(errors="replace")
    assert case.count("POST") == 1 and case.count("GET") == 0
    case.restart()
    case.complete_first_group("after_post")
    assert case.job()["status"] == "COMPLETED"
    assert case.count("POST") == case.count("GET") == 1


def test_404_and_late_proof(durable_case):
    case = durable_case(size=10)
    case.plan()
    case.approve("DISPATCH")
    case.tick()
    case.approve("TRACK_RECEIPT")
    case.reply = GroupRead(404)
    case.tick()
    assert case.children() == (0, 0, 10)
    case.approve("RECONCILE_READ")
    case.request_reconcile()
    case.reply = case.read_children(received=7, rejected=1, add_mismatch=True)
    case.tick()
    assert case.children() == (7, 1, 2)
    case.request_reconcile()
    case.reply = case.read_children(received=7, rejected=1, add_late=True)
    case.tick()
    assert case.children() == (8, 1, 1)
    case.request_reconcile()
    case.tick()
    assert case.children() == (8, 1, 1)
    assert case.count("POST") == 1
    if directory := os.getenv("CAMPAIGN029_EVIDENCE"):
        evidence = {"after_404": [0, 0, 10], "first_reads": [7, 1, 2], "late": [8, 1, 1],
                    "repeated": case.children(), "transport": {a: case.count(a) for a in ("POST", "GET", "SUBMIT")}}
        (Path(directory) / "late-children.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")


def test_saved_children_complete_when_provider_unavailable(durable_case):
    case = durable_case(cut="before_settlement")
    case.plan()
    case.approve("DISPATCH")
    case.interrupt("before_settlement")
    case.restart()
    case.reply = GroupRead(404)
    case.tick()
    assert case.job()["status"] == "COMPLETED"
    assert case.children() == (1, 0, 0)
    assert case.count("GET") == case.count("POST") == 1


def test_verified_rejection_keeps_source_charge(durable_case):
    case = durable_case(size=2, stage="rescue")
    case.plan()
    case.approve("DISPATCH")
    case.post_reply = PostReply(400, rejected=True)
    case.tick()
    assert case.children() == (0, 2, 0)
    assert case.job()["sends"] == 1
    assert case.job()["source_charged"] == 2
    assert case.count("POST") == 1


def test_source_reservation_survives_restart_without_second_charge(durable_case):
    case = durable_case(stage="rescue", cut="after_reserve")
    case.plan()
    assert case.job()["source_charged"] == 0
    case.approve("DISPATCH")
    case.interrupt("after_reserve")
    assert case.job()["source_charged"] == 1
    assert case.count("POST") == 0
    case.restart()
    case.complete_first_group("after_reserve")
    assert case.job()["source_charged"] == 1
    assert case.count("POST") == 1


def test_429_deadline_survives_restart(durable_case):
    case = durable_case()
    case.plan()
    case.approve("DISPATCH")
    case.post_reply = PostReply(429, retry_after="300")
    case.tick()
    case.restart(seconds=121)
    case.approve("RECONCILE_READ")
    case.request_reconcile()
    case.tick()
    assert case.count("GET") == 0
    assert case.job()["wait_until"]
    case.restart(seconds=180)
    case.tick()
    assert case.count("GET") == 1
    assert case.count("POST") == 1
