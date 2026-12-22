"""Scenario E. Isolated Grand Order database, real controller and fake private mailbox."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
import json
from uuid import uuid4
import logging
import io

from fixtures_020 import ACCOUNT, OTHER, FakeBrain, offline, settings, available
from wqtool.run_service import RunStore, fingerprint
from wqtool.katyusha_bridge.telegram import BotService
from wqtool.telegram_control import TelegramError
from wqtool.campaign_progress import regular_view
from wqtool.simulation_queue import SimulationQueue
from wqtool.notebook_app import worker_profile
from app.memetic.auth import Coordinator

CASES = (
    "receiver",
    "events",
    "test_card",
    "two_expiries",
    "lost_reply",
    "restart",
    "cancel",
    "settings",
    "changed",
    "wrong_owner",
    "web_only",
    "expiry",
    "revocation",
    "session_changed",
)
FAKE = ("999:mock_secret", "mock_password_020", "mock_cookie_020", "mock_persona_020", "81723456")
URL = "https://api.worldquantbrain.com/authentication/" + FAKE[3]


class Mailbox:
    def __init__(self):
        self.sent = []
        self.fail = None
        self.attempts = 0

    def call(self, op, body):
        if op == "answerCallbackQuery":
            return True
        assert op == "sendMessage" and body["protect_content"] and body["chat_id"] == int(FAKE[4])
        self.attempts += 1
        if self.fail == "rate":
            raise TelegramError(retry=75)
        self.sent.append(body)
        if self.fail:
            raise TelegramError(conflict=self.fail == "conflict")
        return {"message_id": len(self.sent)}


class Login:
    owner = None
    link = None
    calls = 0
    ok = False

    def begin(self, email, password):
        assert not email and not password
        self.calls += 1
        self.link = URL + str(self.calls)
        return dict(state="biometrics", url=self.link)

    def restore(self):
        return self.owner

    def discard(self, link):
        self.link = None

    def current(self, link):
        return self.link == link

    def complete(self):
        if not self.ok:
            return {"state": "pending"}
        self.owner = ACCOUNT if self.ok is True else OTHER
        return {"state": "done", "remaining": 3000}


class Lab:
    def __init__(self, root, clock):
        self.root, self.clock = root, clock
        self.store = RunStore(root, clock=clock)
        self.client = FakeBrain()
        self.mail = Mailbox()
        self.config = dict(
            version=1,
            token=FAKE[0],
            password=FAKE[1],
            cookie=FAKE[2],
            account=ACCOUNT,
            user=int(FAKE[4]),
            chat=int(FAKE[4]),
        )
        self.update = 0
        self.resumed = 0
        self.login = Login()
        self.service = self.make()
        initial = self.service.status()
        assert initial["available"] and not initial["linked"] and not self.mail.sent
        self.command("link")
        self.bot = self.service.control()
        self.first = self.service.status()
        assert self.first["linked"] and self.first["revision"] == 1
        self.rid = self.enqueue()
        self.ack("start")

    def make(self, epoch=7):
        return BotService(
            self.store,
            ACCOUNT,
            source=lambda: (self.root, self.config),
            transport=lambda token: self.mail,
            epoch=epoch,
        )

    def command(self, kind, **kw):
        return self.service.command(kind, self.service.status()["revision"], uuid4().hex, **kw)

    def enqueue(self):
        rid = uuid4().hex
        cfg = asdict(settings("legacy"))
        cfg["rounds"] = 2
        payload = dict(settings=cfg, datasets=available())
        key = fingerprint(json.dumps(payload, sort_keys=True))
        self.store.enqueue(
            ACCOUNT,
            **payload,
            run_id=rid,
            katyusha_binding=dict(owner=ACCOUNT, config_digest=key, preview_id=uuid4().hex),
        )
        assert self.store.activate(rid, ACCOUNT)
        self.wid = self.store.round_id(rid, 1, "fixture_a")
        self.store.phase(rid, 1, "terms", dataset="fixture_a")
        return rid

    def ack(self, kind):
        assert self.service.flush() == "ACKED", kind
        with self.store.db() as db:
            last = db.execute(
                "SELECT * FROM kt_events WHERE state='ACKED' ORDER BY transition_seq DESC LIMIT 1"
            ).fetchone()
            assert last["event_type"] == kind and last["message_id"] == len(self.mail.sent), kind

    def status(self, user=None):
        self.update += 1
        self.bot.handle(
            dict(
                update_id=self.update,
                message=dict(
                    text="/status",
                    chat={"type": "private", "id": self.bot.chat},
                    **{"from": {"id": user or self.bot.user}},
                ),
            )
        )

    def tap(self, label, index=-1, *, wrong=False, group=False, mismatch=False):
        self.update += 1
        index = index if index >= 0 else len(self.mail.sent) + index
        buttons = self.mail.sent[index]["reply_markup"]["inline_keyboard"]
        data = next(k["callback_data"] for row in buttons for k in row if k["text"] == label)
        callback = {
            "id": str(self.update),
            "data": data,
            "from": {"id": 1 if wrong else self.bot.user},
            "message": {
                "message_id": index + 1 + int(mismatch),
                "chat": {"id": self.bot.chat, "type": "group" if group else "private"},
            },
        }
        self.bot.handle({"update_id": self.update, "callback_query": callback})
        self.bot.handle({"update_id": self.update, "callback_query": callback})

    def waiting(self):
        return self.store.get(self.rid)["status"] == "WAITING_AUTH"

    def transition(self, op):
        rev = self.store.binding(self.rid)["control_revision"]
        self.store.apply_control(ACCOUNT, self.rid, uuid4().hex, rev, op)
        self.resumed += int(op == "resume")
        return True

    def wait(self):
        self.login.owner = None
        self.login.ok = False
        self.store.defer(self.rid, "SESSION_REQUIRED")
        self.flow = Coordinator(
            ACCOUNT,
            self.rid,
            7,
            self.login,
            self.waiting,
            self.transition,
            lambda card: self.service.challenge(**card),
            self.clock,
        )
        self.ack("auth")

    def act(self, label, **kw):
        self.tap(label, **kw)
        card = self.service.next_action()
        assert card, label
        return self.flow.action(card["operation"], card=card)

    def run(self, name):
        service, store, mail = self.service, self.store, self.mail
        if name == "settings":
            assert self.first["masked_recipient"] == "••••56"
            self.command("notifications", enabled=False)
            assert not service.status()["notifications"]
            try:
                service.command("test", 1, "stale")
                raise AssertionError
            except ValueError:
                pass
            self.status()
            assert len(mail.sent) == 2
            return dict(on_open=0, masked=True)
        if name == "receiver":
            from filelock import Timeout

            with service.listen():
                try:
                    with self.make().listen():
                        raise AssertionError
                except Timeout:
                    pass
            self.status(user=7)
            assert len(mail.sent) == 1
            self.status()
            assert len(mail.sent) == 2 and self.rid[:12] in mail.sent[-1]["text"]
            store.status(self.rid, "COMPLETED")
            second = self.enqueue()
            store.status(second, "COMPLETED")
            self.status()
            status = mail.sent[-1]
            assert "reply_markup" not in status and "Không có ca Memetic hoạt động" in status["text"]
            assert self.rid[:12] not in status["text"] and second[:12] not in status["text"]
            return dict(pollers=1, historical_choices=0)
        if name == "events":
            conf = settings("legacy")
            profile, _ = worker_profile(ACCOUNT, conf, available())
            p = self.client.simulation_payload("rank(fake_field)", "USA", "TOP3000", 1, "INDUSTRY")
            with closing(SimulationQueue(self.root, self.client, profile)) as q, q.db:
                q.plan(self.wid + ":terms", [p], 1)
                q.db.execute(
                    "UPDATE groups SET receipt='saved',status='polling',posts=1,accepted=?",
                    (self.clock(),),
                )
            self.status()
            totals = regular_view(self.root, ACCOUNT, self.rid)["progress"]["total"]
            for key, title in zip(
                ("accepted", "reused", "pending", "passed"),
                ("Nhận mới", "Dùng lại", "Chờ", "PASS"),
                strict=True,
            ):
                assert f"{title} {totals[key]}" in mail.sent[-1]["text"]
            store.complete_round(self.rid, 1)
            self.ack("round")
            for reason, kind in [
                ("NEEDS_RECONCILIATION", "reconcile"),
                ("ACCESS_BLOCKED", "error"),
                ("SESSION_REQUIRED", "auth"),
            ]:
                store.activate(self.rid, ACCOUNT)
                store.defer(self.rid, reason)
                store.defer(self.rid, reason)
                self.ack(kind)
                self.transition("resume")
                self.ack("resume")
            store.activate(self.rid, ACCOUNT)
            store.defer(self.rid, "BUDGET_EXHAUSTED")
            self.ack("quota")
            store.status(self.rid, "COMPLETED")
            self.ack("complete")
            store.status(self.rid, "CANCELLED")
            self.ack("stop")
            assert service.flush() is None
            return dict(
                acked=len(mail.sent) - 1,
                web_counts={k: totals[k] for k in ("accepted", "pending", "reused", "passed")},
            )
        if name == "lost_reply":
            self.command("test")
            mail.fail = "rate"
            assert service.flush() == "PENDING"
            self.clock.sleep(74)
            assert service.flush() is None
            self.clock.sleep(1)
            mail.fail = "lost"
            assert service.flush() == "UNKNOWN"
            service.close()
            new = self.make()
            assert new.flush() is None and len(mail.sent) == 2
            return dict(unknown=1, reissued=0, retry_after=75)
        if name == "test_card":
            cmd = dict(operation="test", revision=1, command_id="test-once")
            assert service.command(**cmd) == service.command(**cmd)
            self.ack("test")
            self.tap("Gửi lại")
            service.flush()
            self.tap("Authenticated")
            service.flush()
            assert "thành công" in mail.sent[-1]["text"] and not self.login.calls
            self.command("test")
            self.ack("test")
            self.clock.sleep(301)
            self.tap("Hủy")
            before = len(mail.sent)
            service.flush()
            assert len(mail.sent) == before and store.get(self.rid)["status"] == "RUNNING"
            return dict(real_challenges=0)
        self.wait()
        if name == "web_only":
            mail.fail = "conflict"
            assert self.flow.action("begin")["state"] == "biometrics"
            self.login.ok = True
            assert self.flow.action("verify")["state"] == "done"
            return dict(web=True)
        assert self.act("Bắt đầu xác thực")["state"] == "biometrics"
        old = len(mail.sent) - 1
        if name == "changed":
            self.config["token"] = "999:changed"
            assert service.flush() is None
            self.tap("Authenticated", old)
            assert not service.next_action() and self.waiting()
            return dict(state=service.status()["state"])
        if name == "revocation":
            self.command("unlink")
            self.tap("Authenticated", old)
            assert not service.next_action() and not service.status()["linked"]
            assert self.config["token"] == FAKE[0] and self.waiting()
            return dict(revoked=True)
        if name == "expiry":
            self.clock.sleep(301)
            self.tap("Authenticated", old)
            assert not service.next_action()
            self.flow.expire()
            assert self.login.link is None and self.waiting()
            return dict(expired=True)
        if name in ("restart", "session_changed"):
            service.close()
            self.service = self.make(epoch=7 if name == "restart" else 8)
            self.bot = self.service.control()
            self.tap("Authenticated", old)
            assert not self.service.next_action()
            self.flow.revoke()
            assert self.flow.action("verify")["state"] == "error" and self.waiting()
            return dict(stale_rejected=True)
        if name == "wrong_owner":
            self.login.ok = "wrong"
            assert self.act("Authenticated")["state"] == "error" and self.waiting()
            return dict(wrong_owner=True)
        if name == "cancel":
            p = self.client.simulation_payload("rank(fake_field)", "USA", "TOP3000", 1, "INDUSTRY")
            with closing(SimulationQueue(self.root, self.client, "fixture")) as q, q.db:
                q.plan(self.wid + ":terms", [p], 1)
                q.db.execute("UPDATE groups SET receipt='unchanged',status='polling',posts=1")
                q.db.commit()
                assert self.act("Hủy")["state"] == "cancel" and self.waiting()
                assert self.act("Xác nhận hủy")["state"] == "stopped"
                assert store.get(self.rid)["status"] == "CANCELLED"
                assert tuple(q.db.execute("SELECT receipt,posts FROM groups").fetchone()) == (
                    "unchanged",
                    1,
                )
            return dict(confirmed=True, receipt_kept=True)
        assert name == "two_expiries"
        for invalid in ({"wrong": True}, {"group": True}, {"mismatch": True}):
            self.tap("Authenticated", old, **invalid)
            assert not service.next_action()
        self.status()
        assert "url" not in json.dumps(mail.sent[-1])
        assert self.act("Authenticated", index=old)["state"] == "pending"
        self.clock.sleep(31)
        assert self.act("Gửi lại")["state"] == "biometrics"
        self.tap("Authenticated", old)
        assert not service.next_action()
        self.login.ok = True
        self.tap("Authenticated")
        card = service.next_action()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda data: self.flow.action("verify", card=data), [card, None]))
        assert [r["state"] for r in outcomes].count("done") == 1 and self.resumed == 1
        self.ack("resume")
        assert store.activate(self.rid, ACCOUNT)
        store.apply_control(
            ACCOUNT, self.rid, "after", store.binding(self.rid)["control_revision"], "stop_after_round"
        )
        self.wait()
        self.act("Bắt đầu xác thực")
        self.login.ok = True
        assert self.act("Authenticated")["state"] == "done"
        with store.db() as db:
            assert (
                db.execute(
                    "SELECT target_ordinal FROM run_stops WHERE run_id=?", (self.rid,)
                ).fetchone()[0]
                == 1
            )
        return dict(wrong_chat=0, concurrent_winners=1, stop_preserved=True)


def scenario(root, name):
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    logger = logging.getLogger()
    logger.addHandler(handler)
    try:
        with offline(root) as clock:
            lab = Lab(root, clock)
            report = lab.run(name)
            assert not lab.client.posts
            data = json.dumps([report, lab.first, lab.service.status()]) + output.getvalue()
            for msg in lab.mail.sent:
                data += msg["text"]
                for buttons in msg.get("reply_markup", {}).get("inline_keyboard", []):
                    for button in buttons:
                        if "url" in button:
                            assert button["url"].startswith(URL) and msg["protect_content"]
            for secret in (*FAKE, "rank(fake_field)"):
                assert secret not in data
                assert secret.encode() not in lab.store.path.read_bytes()
            return dict(
                case=name, simulations=len(lab.client.posts), resumed=lab.resumed, leaks=0, **report
            )
    finally:
        logger.removeHandler(handler)
