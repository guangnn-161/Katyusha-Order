"""Offline release checks. No live account, credentials, scheduler or external API."""

from collections import Counter
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import sqlite3
from uuid import uuid4

from fixtures_020 import ACCOUNT, OTHER, FakeBrain, available, offline, settings, telegram_fixture
from wqtool.katyusha_bridge.readonly import katyusha_snapshot, rollback_blocker
from wqtool.katyusha_bridge.telegram import BotService
from wqtool.run_service import RunStore, fingerprint
from wqtool.simulation_queue import SimulationQueue, account_path
from wqtool.telegram_control import TelegramError

MODES = ("off", "on", "lost")


def compatibility(root):
    """Build a pre-020 database with no katyusha_* tables, then upgrade it twice."""
    from wqtool.notebook_app import Settings, worker_profile
    from app.memetic.runtime import Runtime
    from app.memetic.protocol import VERSION
    from types import SimpleNamespace
    import pytest

    with offline(root) as clock:
        raw = asdict(settings("legacy"))
        raw.pop("field_scope", None)
        manifest = json.dumps(dict(settings=raw, datasets=available()), sort_keys=True)
        path = root / "telegram_runs.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE runs(id TEXT PRIMARY KEY,account TEXT NOT NULL,manifest TEXT NOT NULL,
                  digest TEXT NOT NULL,limit_alpha INTEGER NOT NULL,status TEXT NOT NULL,
                  completed INTEGER NOT NULL DEFAULT 0,detail TEXT NOT NULL DEFAULT '',due REAL DEFAULT 0,
                  created REAL NOT NULL,updated REAL NOT NULL);
                CREATE TABLE rounds(run_id TEXT,ordinal INTEGER,worker_id TEXT UNIQUE,dataset TEXT,
                  phase TEXT,progress TEXT,complete INTEGER DEFAULT 0,PRIMARY KEY(run_id,ordinal));
            """)
            db.execute(
                "INSERT INTO runs VALUES('legacy',?,?,?,?, 'COMPLETED',1,'',0,1,2)",
                (ACCOUNT, manifest, fingerprint(manifest), 120),
            )
            db.execute(
                "INSERT INTO rounds VALUES('legacy',1,'old-worker','fixture_a','candidates','{}',1)"
            )
            original = db.execute("SELECT * FROM runs").fetchone()
        before = katyusha_snapshot(root, ACCOUNT, "legacy", summary=True)
        assert (
            before
            and before["controller"] == "grand_order"
            and not katyusha_snapshot(root, OTHER, "legacy")
        )
        for _ in range(2):
            store = RunStore(root, clock=clock)
            with store.db() as db:
                assert tuple(db.execute("SELECT * FROM runs WHERE id='legacy'").fetchone()) == original
            after = katyusha_snapshot(root, ACCOUNT, "legacy", summary=True)
            assert {k: v for k, v in after.items() if k != "observed_at"} == {
                k: v for k, v in before.items() if k != "observed_at"
            }

        client = FakeBrain()
        rt = Runtime.fixture(root, client)
        old = SimpleNamespace(
            call=lambda *_: dict(
                version=VERSION - 1, continuous=True, regular=True, offline=True, isolated=True
            )
        )
        with pytest.raises(PermissionError):
            rt.check_peer(old)
        rid = store.enqueue(ACCOUNT, raw, available(), run_id="transfer")
        with pytest.raises(ValueError):
            store.apply_control(ACCOUNT, rid, "stale", 17, "handoff", True)
        assert not store.binding(rid) and not client.posts
        store.status(rid, "CANCELLED")

        scoped = dict(raw, field_scope=[["fixture_a", "fixture_a_000"]])
        key = fingerprint(json.dumps(dict(settings=scoped, datasets=available()), sort_keys=True))
        rid = store.enqueue(
            ACCOUNT,
            scoped,
            available(),
            run_id="scoped",
            katyusha_binding=dict(owner=ACCOUNT, preview_id="scope", config_digest=key),
        )
        assert store.activate(rid, ACCOUNT)
        wid = store.round_id(rid, 1, "fixture_a")
        blockers = [rollback_blocker(root)]
        name, _ = worker_profile(ACCOUNT, Settings.from_saved(scoped), available())
        payload = client.simulation_payload("rank(fixture_a_000)", "USA", "TOP3000", 1, "INDUSTRY")
        with closing(
            SimulationQueue(
                root,
                client,
                name,
                clock=clock,
                sleep=clock.sleep,
                permit=lambda: store.send_permission(rid, 1),
            )
        ) as q:
            phase = wid + ":terms"
            q.plan(phase, [payload], 1)
            q._post(q._groups(phase)[0])
            receipt = q._groups(phase)[0]["receipt"]
            assert receipt
        store.apply_control(ACCOUNT, rid, "stop", 1, "stop_new")
        rt.enabled = False
        assert not rt.capabilities()["can_run"] and rt.snapshot(rid)["status"] == "CANCELLED"
        blockers.append(rollback_blocker(root))
        assert blockers == ["active", "pending"]
        clock.sleep(5)
        store = RunStore(root, clock=clock)
        with closing(SimulationQueue(root, client, name, clock=clock, sleep=clock.sleep)) as q:
            q.read_stopped_receipts(store.due_stopped_groups(ACCOUNT, linked=True))
            group = q._groups(phase)[0]
            assert group["receipt"] == receipt and group["status"] == "complete"
        assert not rollback_blocker(root) and len(client.posts) == 1
        return dict(
            legacy_unchanged=True,
            upgrade_passes=2,
            stale_handoff_rejected=True,
            wrong_protocol_rejected=True,
            blocked=blockers,
            safe_after_reconcile=True,
            accepted=len(client.posts),
            preserved_receipts=1,
        )


def journal(rt, client, *, ambiguous=False):
    """Join backend grants to runner group IDs, exact request bodies and fake transport."""
    from app.memetic.gateway import _digest

    with closing(sqlite3.connect(account_path(rt.root, client.account))) as db:
        rows = db.execute(
            "SELECT id,posts,payloads,receipt,status,profile,phase FROM groups WHERE posts>0"
        ).fetchall()
    with closing(sqlite3.connect(rt.root / "telegram_runs.sqlite")) as db:
        grants = db.execute("SELECT group_id,attempt,payload_digest FROM katyusha_attempts").fetchall()
        assert (
            db.execute(
                "SELECT count(*) FROM katyusha_attempts a LEFT JOIN katyusha_runs k ON a.run_id=k.run_id "
                "WHERE k.owner IS NULL OR k.owner!=?",
                (client.account,),
            ).fetchone()[0]
            == 0
        )
    sent = Counter(_digest(batch) for batch in client.posts)
    assert sent == Counter(d for _, _, d in grants)
    assert len(rows) == len(grants) == len(client.posts) > 0
    assert len({g for g, _, _ in grants}) == len(grants)
    for gid, n, body, receipt, state, profile, phase in rows:
        batch = json.loads(body)
        assert n == 1 and (gid, n, _digest(batch)) in grants
        assert _digest([profile, phase, batch]) == gid
        assert all(p["type"] == "REGULAR" for p in batch)
        if ambiguous:
            assert state == "reconcile" and receipt is None
        else:
            assert state == "complete" and receipt
            key = receipt.rsplit("/", 1)[-1]
            assert [client.alphas[a] for a in client.receipts[key]] == batch
    return dict(
        grants=len(grants),
        groups=len(rows),
        fake_posts=len(client.posts),
        accepted=sum(map(len, client.posts)),
        unmatched=0,
        duplicate_groups=0,
        quarantined=int(ambiguous),
        payload_sha256=hashlib.sha256(json.dumps(sorted(sent.items())).encode()).hexdigest(),
    )


class Notifications:
    """A synchronous, private fake mailbox draining the real transactional outbox."""

    def __init__(self, rt, mode):
        assert rt.offline and mode in MODES and rt.scope.account == ACCOUNT
        self.mode = mode
        self.store = RunStore(rt.root)
        fixture = telegram_fixture(rt.root, ACCOUNT)
        self.messages = []

        class Mail:
            def call(inner, op, payload):
                assert op == "sendMessage" and payload["protect_content"] and payload["chat_id"] == 71042
                self.messages.append(payload["text"])
                if mode == "lost":
                    raise TelegramError()
                return {"message_id": len(self.messages)}

        self.bot = BotService(
            self.store, ACCOUNT, source=fixture["source"], transport=lambda _: Mail(), epoch=7
        )
        command = dict(revision=0, command_id=uuid4().hex)
        assert rt.call("telegram", dict(op="link", input=command))["linked"]
        if mode == "off":
            disabled = dict(revision=1, command_id=uuid4().hex, enabled=False)
            assert not rt.call("telegram", dict(op="notifications", input=disabled))["notifications"]
        assert self.bot.status()["notifications"] == (mode != "off")

    def drain(self):
        for _ in range(30):
            if not self.bot.flush():
                return
        raise AssertionError("Unexpected outbox growth")

    def finish(self, required):
        self.drain()
        with self.store.db() as db:
            rows = db.execute(
                "SELECT event_type,state,attempts FROM kt_events ORDER BY transition_seq"
            ).fetchall()
        kinds = [r[0] for r in rows]
        expected = "ACKED" if self.mode == "on" else "UNKNOWN"
        if self.mode == "off":
            assert not rows
        else:
            assert kinds == required, kinds
            assert all(r[1:] == (expected, 1) for r in rows)
        self.drain()
        if rows and "stop" in kinds:
            with self.store.db() as db:
                closed = db.execute(
                    "SELECT event_type,ordinal FROM kt_events ORDER BY transition_seq DESC LIMIT 2"
                ).fetchall()
            assert [tuple(r) for r in closed] == [("stop", 6), ("round", 6)]
        assert len(self.messages) == len(rows)
        assert all(
            "offline_only" not in text
            and "71042" not in text
            and "/authentication/" not in text
            and "ts_" not in text
            for text in self.messages
        )
        self.bot.close()
        return dict(
            mode=self.mode,
            events=kinds,
            acked=len(rows) if self.mode == "on" else 0,
            unknown=len(rows) if self.mode == "lost" else 0,
            reissued=0,
        )


def validate_matrix(matrix):
    assert set(matrix) == set(MODES)
    for mode, record in matrix.items():
        assert record["recovery"]["journal"]["quarantined"] == 1
        assert record["continuous"]["rounds"] == 6 and not record["continuous"]["round_seven"]
        assert record["history"]["rechecked"] == ["a0", "a1"]
        for name in ("legacy", "neworder"):
            ref = record["reference"][name]
            assert ref["matching_candidates"] == 20 and ref["budget_caps"] == [120, 130, 124, 134]
            assert ref["journal"]["accepted"] == 120 and ref["notifications"]["mode"] == mode
            assert ref["shortlist_sha256"] == matrix["off"]["reference"][name]["shortlist_sha256"]
            assert (
                ref["journal"]["payload_sha256"]
                == matrix["off"]["reference"][name]["journal"]["payload_sha256"]
            )


def gate(lab, expected, verify):
    import time
    import sys
    from pathlib import Path

    start = time.monotonic()
    report = dict(offline=True, python=sys.version.split()[0], matrix={})
    reference = Path(verify.GO) / "tests/fixtures/020/reference.json"
    report["fixture_sha256"] = hashlib.sha256(reference.read_bytes()).hexdigest()

    def progress(stage):
        print("P1", stage, round(time.monotonic() - start, 1), flush=True)

    report["compatibility"] = compatibility(lab / "legacy-storage")
    report["http_failures"] = http_failures(lab, verify)
    report["interruptions"] = verify.interruption_checks(lab)
    progress("upgrade")
    # Prove each path with a fresh account-scoped queue. Never repurpose real state.
    for mode in MODES:
        progress(mode)
        group = report["matrix"][mode] = {}
        group["recovery"] = verify.recovery(lab, mode)
        group["history"] = verify.integration(lab, mode)
        group["continuous"] = verify.continuous(lab, expected["legacy"], mode)
        progress(mode + " continuous")
        group["reference"] = verify.compare(lab, expected, mode)
        progress(mode + " reference")
        (lab / (mode + "-evidence.json")).write_text(
            json.dumps(group, allow_nan=False), encoding="utf-8"
        )
    validate_matrix(report["matrix"])
    report["telegram"] = verify.verify(lab, expected, "m5")
    assert len(report["telegram"]["m5"]) == 14
    assert all(not row["leaks"] and not row["simulations"] for row in report["telegram"]["m5"])
    from telegram_020_lab import FAKE

    export = json.dumps(report, ensure_ascii=False)
    for secret in (*FAKE, "111:offline_only", "/authentication/", "rank(fake_field)"):
        assert secret not in export
    report.update(seconds=round(time.monotonic() - start, 2), leaks=0)
    progress("verified")
    return report


def http_failures(lab, verify):
    from app.memetic.runtime import Runtime
    from fastapi.testclient import TestClient
    from wqtool.client import BrainRateLimited, SessionGone

    client = FakeBrain()
    rt = Runtime.fixture(lab / "denied", client)

    def denied(status):
        def request():
            if status == 429:
                raise BrainRateLimited("restricted_fixture")
            raise SessionGone("restricted_fixture", status=status)

        return request

    try:
        codes = []
        with TestClient(verify.application(rt), base_url="http://127.0.0.1") as web:
            for status in (401, 403, 429):
                client.settings_catalog = denied(status)
                response = web.get("/api/memetic/catalog")
                assert response.status_code == status and "restricted_fixture" not in response.text
                codes.append(status)
        assert not client.posts
        return dict(statuses=codes, requests_sent=len(client.posts))
    finally:
        rt.close()
