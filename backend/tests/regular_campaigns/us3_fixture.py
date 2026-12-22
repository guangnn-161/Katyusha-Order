
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from app.regular_campaigns import ledger
from app.regular_campaigns.dispatch import plan_group
from app.regular_campaigns.identity import trial_key
from app.regular_campaigns.models import CampaignRun
from app.regular_campaigns.permits import Capacity, native_account_permit
from app.regular_campaigns.repository import Repository
from app.regular_campaigns.scope import Identity
from app.regular_campaigns.service import CampaignService
from app.regular_campaigns.transport import ChildProof, GroupRead, PostReply
from app.regular_campaigns.worker import Worker
from .fake_transport import FakeTransport, provider


class SimulatedCrash(BaseException):
    pass


class Clock:
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


class Gate:
    def __init__(self, case):
        self.case = case

    @contextmanager
    def account_permit(self, account):
        assert account == self.case.owner
        with native_account_permit(Path(str(self.case.spool) + ".locks"), account):
            yield

    def capacity(self, account):
        return Capacity(self.case.clock(), 100, 4)

    def post(self, job, seal, payload, timeout):
        assert 0 < timeout <= 20
        self.case.count_io("POST", job, payload=payload)
        return self.case.post_reply or PostReply(201, "/simulations/fake-" + job)

    def read(self, job, seal, receipt, operation, timeout):
        assert 0 < timeout <= 20
        self.case.count_io("GET", job)
        case = self.case
        if case.reply is not None:
            return case.reply
        payload = case.posted_payload(job)
        if payload is None:
            return GroupRead(404)
        proofs = []
        for item in payload:
            trial, candidate = item["trial"], item["candidate"]
            if "variant" in candidate:
                variant, plan = candidate["variant"], candidate["plan"]
                evidence = case.fixture.pnl(plan, variant["variant_id"], 0.015 if variant["kind"] == "FLIP" else 0.20)
            else:
                evidence = case.fixture.eval_candidate(candidate)
                if "candidate_id" in candidate:
                    evidence["alpha_id"] = "FIXTURE-" + candidate["candidate_id"]
            proofs.append(ChildProof(trial, "child-" + trial, True, evidence))
        return GroupRead(200, job, seal, receipt or "/simulations/fake-" + job, tuple(proofs))


    def read_check(self, job, alpha_id, seal, receipt, timeout):
        assert receipt == f"/alphas/{alpha_id}/check" and 0 < timeout <= 20
        self.case.count_io("CHECK", job)
        reply = self.case.fixture.native_check({"candidate_id": alpha_id.removeprefix("FIXTURE-")}, {}, "a" * 64)
        return {**reply, "job_id": job, "manifest": seal}


class Case:
    def __init__(self, sessions, tmp_path, clock, size=1, cut=None, auto=False, stage="pilot",
                 sources=None, fixture=None, draft_override=None):
        self.clock, self.size, self.cut, self.stage = clock, size, cut, stage
        self.generation, self.reply, self.post_reply = "g1", None, None
        self.fixture, self.sources = fixture or FakeTransport(), sources or provider()
        self.owner = self.sources.profiles["twn-d1"]["owner"]
        self.repo = Repository(sessions, lambda: Identity(self.owner, self.generation, frozenset({"TWN"}))
                               if self.generation else None, clock=clock, verify_schema=lambda _: None)
        self.spool = tmp_path / (str(uuid4()) + ".sqlite")
        with closing(sqlite3.connect(self.spool)) as db, db:
            db.execute("CREATE TABLE io (action TEXT, job TEXT, payload TEXT)")
        self.restart(seconds=0)
        draft = {"profile_ref": "twn-d1", "pool_ref": "twn-sample", "mode": "SINGLE",
                 "budget": 20, "pilot": 10, "rescue": 2, "robustness": 8}
        draft.update(draft_override or {})
        saved = self.service.draft("TWN", str(uuid4()), 0, None, draft)
        self.id = saved["id"]
        preview = self.service.preview("TWN", str(uuid4()), 1, self.id)
        self.service.start("TWN", str(uuid4()), preview["revision"], self.id,
                           seal=preview["preview"]["digest"], mode="DURABLE_OFFLINE")
        self.auto = auto
        if not auto:
            # These focused cases isolate one immutable group from the full pipeline.
            with self.repo.write() as db:
                run = db.get(CampaignRun, self.id)
                run.pool = {**run.pool, "expressions": [], "memetic_gen1": []}

    def restart(self, seconds=121):
        self.clock.now += timedelta(seconds=seconds)
        self.gate = Gate(self)
        self.service = CampaignService(self.repo, self.sources, offline_transport=self.fixture,
                                       durable_transport=self.gate)
        self.worker = Worker(self.service, self.gate, checkpoint=self.checkpoint)

    def count_io(self, action, job, *, payload=None):
        with closing(sqlite3.connect(self.spool)) as db, db:
            db.execute("INSERT INTO io VALUES (?,?,?)", (action, job, json.dumps(payload) if payload else None))

    def posted_payload(self, job):
        with closing(sqlite3.connect(self.spool)) as db:
            row = db.execute("SELECT payload FROM io WHERE action='POST' AND job=?", (job,)).fetchone()
            return json.loads(row[0]) if row and row[0] else None

    def count(self, action):
        with closing(sqlite3.connect(self.spool)) as db, db:
            return db.execute("SELECT count(*) FROM io WHERE action=?", (action,)).fetchone()[0]

    def checkpoint(self, phase):
        if phase == self.cut:
            self.cut = None
            raise SimulatedCrash(phase)

    def plan(self):
        with self.repo.write() as db:
            row = self.repo.find(db, self.repo.identity(), "TWN", self.id)
            manifest = []
            settings = self.sources.profiles["twn-d1"]["settings"]
            for i in range(self.size):
                expression = f"ts_mean(close,{i + 3})"
                trial = trial_key(self.owner, expression, settings)
                assert ledger.hold(db, row.id, self.owner, "SINGLE", trial, self.stage, total_cap=20, step_cap=10)
                manifest.append({"trial": trial, "candidate": {"expression": expression, "settings": settings}})
            plan_group(db, row, self.stage, manifest, self.clock())

    def jobs(self):
        return self.service.execution("TWN", self.id)["jobs"]

    def job(self):
        return self.jobs()[0]

    def view(self):
        return self.repo.get("TWN", self.id)

    def command(self, action, body, revision=None, key=None):
        return self.service.command_execution("TWN", key or str(uuid4()), self.view()["revision"] if revision is None else revision,
                                              self.id, action, body)

    def approve(self, operation, minutes=10, job=None):
        job = job or self.job()
        return self.command("approve", {"job_id": job["id"], "job_revision": job["revision"],
                                        "operation": operation, "manifest_digest": job["digest"], "minutes": minutes})

    def request_reconcile(self):
        job = self.job()
        return self.command("reconcile", {"job_id": job["id"], "job_revision": job["revision"]})

    def control(self, command, **opts):
        return self.command("control", {"command": command}, **opts)

    def tick(self):
        # Use the previously selected immutable ID even when auth is revoked.
        if self.generation:
            self.job_id = self.job()["id"]
        self.worker.tick("TWN", self.id, self.job_id)

    def children(self):
        states = [member["state"] for member in self.job()["members"]]
        return tuple(states.count(value) for value in ("RECEIVED", "RELEASED", "HELD"))

    def read_children(self, received, rejected, *, add_mismatch=False, add_late=False):
        job = self.job()
        keys = [member["trial"] for member in job["members"]]
        proofs = [ChildProof(key, f"child-{i}", i < received)
                  for i, key in enumerate(keys[:received + rejected])]
        if add_mismatch:
            proofs.append(ChildProof("wrong-trial", "other", True))
        if add_late:
            proofs.append(ChildProof(keys[8], "child-8", True))
        return GroupRead(200, job["id"], job["digest"], "/simulations/fake-" + job["id"], tuple(reversed(proofs)))

    def interrupt(self, cut):
        if cut == "after_hold":
            with pytest.raises(SimulatedCrash):
                self.checkpoint("after_hold")
            return
        if cut in {"after_child", "before_settlement", "after_settlement"}:
            self.tick()
            self.approve("TRACK_RECEIPT")
        with pytest.raises(SimulatedCrash):
            self.tick()

    def complete_first_group(self, cut):
        self.tick()
        if self.job()["status"] == "RECONCILE_REQUIRED":
            self.approve("RECONCILE_READ")
            self.request_reconcile()
            self.tick()
        elif self.job()["status"] in {"RECEIPT_KNOWN", "POLLING"}:
            self.approve("TRACK_RECEIPT")
            self.tick()
        if cut == "after_post_intent":
            assert self.children() == (0, 0, self.size)
        else:
            assert self.children() == (self.size, 0, 0)

    def finish_round(self):
        self.worker.advance("TWN", self.id)


@pytest.fixture
def durable_case(sessions, tmp_path, clock):
    return lambda **kwargs: Case(sessions, tmp_path, clock, **kwargs)
