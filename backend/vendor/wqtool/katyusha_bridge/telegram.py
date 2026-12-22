"""Grand Order side of the Katyusha Telegram binding. Never export source credentials."""

from contextlib import contextmanager
import hashlib
import json
import re
import secrets
import threading
from uuid import uuid4

from filelock import FileLock, Timeout
from .. import run_service as runs
from ..client import persona_url
from ..telegram_control import TelegramAPI, TelegramControl, TelegramError
from .notifications import brief, recover
from . import studio_events

BUTTONS = {
    "begin": "Bắt đầu xác thực",
    "verify": "Authenticated",
    "resend": "Gửi lại",
    "cancel": "Hủy",
    "stop": "Xác nhận hủy",
    "back": "Quay lại",
}
LIVE = ("READY", "RUNNING", "PAUSED", "WAITING_AUTH")


def vault_source():
    # SessionVault decrypts as the current Windows user. Only bot fields leave this function.
    vault = runs.private_vault("config")
    item = vault.load()
    return vault.state_dir.parent, {k: item[k] for k in ("version", "account", "token", "user", "chat")}


def source_key(path, c):
    return hashlib.sha256(
        json.dumps(
            [str(path.resolve()), c["account"], c["user"], c["chat"], c["token"]], ensure_ascii=True
        ).encode()
    ).hexdigest()


class BotService:
    def __init__(
        self, store, owner, *, source=vault_source, transport=TelegramAPI, epoch=0, passive=False
    ):
        self.store, self.owner, self.source, self.transport = store, owner, source, transport
        self.epoch = str(epoch)
        self.passive = passive
        self.closed = threading.Event()
        self.guard = threading.RLock()
        self.receiver = "STOPPED"
        self.bot = self.ref = None
        self.due = 0
        self.threads = []
        self.clock = store.clock
        self.sender = FileLock(
            str(store.path.parent / ("kt_delivery_" + runs.fingerprint(owner)[:16] + ".lock")), timeout=0
        )
        self.recovered = False
        self.instance = uuid4().hex
        self.status_report = None

    def _source(self):
        try:
            path, c = self.source()
            if (
                c["version"] != 1
                or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", c["token"])
                or type(c["user"]) is not int
                or c["user"] <= 0
                or type(c["chat"]) is not int
                or c["user"] != c["chat"]
                or c["account"] != self.owner
            ):
                return None, "OWNER_OR_PRIVATE_CHAT"
            return (path, c, source_key(path, c)), ""
        except Exception:
            return None, "CONFIG_UNAVAILABLE"

    def _row(self, db):
        return db.execute("SELECT * FROM kt_bot WHERE owner=?", (self.owner,)).fetchone()

    def _invalidate(self, db, state):
        db.execute(
            "UPDATE kt_bot SET state=?,notifications=0,revision=revision+1 WHERE owner=?",
            (state, self.owner),
        )
        db.execute(
            "UPDATE kt_actions SET state='VOID' WHERE owner=? AND state IN ('OPEN','PENDING','CLAIMED')",
            (self.owner,),
        )
        db.execute("UPDATE kt_events SET state='VOID' WHERE owner=? AND state='PENDING'", (self.owner,))
        self.receiver = "STOPPED"
        self.bot = self.ref = None

    def inspect(self):
        src, reason = self._source()
        with self.store.db() as db:
            row = self._row(db)
        if row and row["state"] == "LINKED" and (not src or row["source_ref"] != src[2]):
            with self.store.db(write=True) as db:
                current = self._row(db)
                if current and current["revision"] == row["revision"] and current["state"] == "LINKED":
                    self._invalidate(db, "RELINK_REQUIRED")
                row = self._row(db)
        return src, reason, row

    def status(self):
        src, reason, row = self.inspect()
        state = row["state"] if row else "UNLINKED"
        linked = state == "LINKED" and bool(src)
        rev = row["revision"] if row else 0
        with self.store.db() as db:
            sent = db.execute(
                "SELECT state FROM kt_events WHERE owner=? AND binding_revision=? "
                "ORDER BY transition_seq DESC LIMIT 1",
                (self.owner, rev),
            ).fetchone()
        return dict(
            available=bool(src),
            linked=linked,
            state=state,
            revision=rev,
            masked_recipient="••••" + str(src[1]["chat"])[-2:] if src else None,
            notifications=bool(linked and row["notifications"]),
            receiver_state=self.receiver if linked else "STOPPED",
            last_delivery_state=sent[0] if sent else None,
            reason=reason or ("SOURCE_CHANGED" if state == "RELINK_REQUIRED" else ""),
        )

    def command(self, operation, revision, command_id, enabled=None):
        if (
            operation not in ("link", "unlink", "test", "notifications")
            or type(revision) is not int
            or not isinstance(command_id, str)
            or not re.fullmatch("[a-zA-Z0-9_-]{1,100}", command_id)
            or (operation == "notifications") != (type(enabled) is bool)
        ):
            raise ValueError
        with self.guard:
            src, _, _ = self.inspect()
            now = self.clock()
            key = operation + str(enabled)
            with self.store.db(write=True) as db:
                prev = db.execute(
                    "SELECT * FROM kt_settings_commands WHERE owner=? AND command_id=?",
                    (self.owner, command_id),
                ).fetchone()
                if prev:
                    if prev["operation"] != key or prev["revision"] != revision:
                        raise ValueError
                    return json.loads(prev["result"])
                row = self._row(db)
                if revision != (row["revision"] if row else 0):
                    raise ValueError
                if operation == "link":
                    if not src or (row and row["state"] == "LINKED"):
                        raise ValueError
                    db.execute(
                        "INSERT OR REPLACE INTO kt_bot VALUES(?,?,?,'LINKED',1,?)",
                        (self.owner, src[2], revision + 1, now),
                    )
                elif operation == "unlink" and row:
                    self._invalidate(db, "UNLINKED")
                elif not src or not row or row["state"] != "LINKED" or row["source_ref"] != src[2]:
                    raise ValueError
                elif operation == "notifications":
                    db.execute(
                        "UPDATE kt_bot SET notifications=?,revision=revision+1,linked_at=? WHERE owner=?",
                        (enabled, now, self.owner),
                    )
                    db.execute(
                        "UPDATE kt_actions SET binding_revision=? WHERE owner=? AND binding_revision=?",
                        (revision + 1, self.owner, revision),
                    )
                    db.execute(
                        "UPDATE kt_events SET state='VOID' WHERE owner=? AND state='PENDING' "
                        "AND event_type!='test'",
                        (self.owner,),
                    )
                    db.execute(
                        "UPDATE kt_events SET binding_revision=? WHERE owner=? AND event_type='test' "
                        "AND state='PENDING'",
                        (revision + 1, self.owner),
                    )
                elif operation == "test":
                    test_id = uuid4().hex
                    db.execute(
                        "INSERT INTO kt_events(owner,binding_revision,run_id,ordinal,event_type,created) "
                        "VALUES(?,?,?,0,'test',?)",
                        (self.owner, revision, test_id, now),
                    )
                response = {"test_id": test_id, "expires_at": now + 300} if operation == "test" else {}
                db.execute(
                    "INSERT INTO kt_settings_commands VALUES(?,?,?,?,?)",
                    (self.owner, command_id, revision, key, json.dumps(response)),
                )
            return response

    def bound(self):
        with self.store.db() as db:
            row = self._row(db)
            return bool(row and row["state"] == "LINKED")

    def control(self):
        if not self.bound():
            return None
        src, _, row = self.inspect()
        if not src or not row or row["state"] != "LINKED" or self.closed.is_set():
            return None
        path, c, ref = src
        with self.guard:
            if self.ref != ref or not self.bot:
                bot = TelegramControl(
                    self.store,
                    self.transport(c["token"]),
                    user=c["user"],
                    chat=c["chat"],
                    account=self.owner,
                    bot_id=c["token"].split(":")[0],
                    test_account=runs.telegram_test_account(c),
                )
                bot.katyusha = self
                self.bot, self.ref = bot, ref
            return self.bot

    def authorized(self, bot):
        src, _, row = self.inspect()
        if not src or not row or row["state"] != "LINKED" or self.closed.is_set():
            return False
        _, c, ref = src
        return (
            bot.account == self.owner
            and bot.user == c["user"]
            and bot.chat == c["chat"]
            and (
                ref == self.ref and bot is self.bot
                if not self.passive
                else getattr(bot.transport, "token", None) == c["token"]
            )
        )

    @contextmanager
    def listen(self):
        if not self.bound():
            raise ValueError
        src, _, row = self.inspect()
        if not src or not row or row["state"] != "LINKED":
            raise ValueError
        path, config, _ = src
        lock, _ = runs.telegram_runner_locks(path, config)
        with lock:
            yield self.control()

    def start(self):
        with self.guard:
            if self.threads or self.passive or self.closed.is_set():
                return
            for name, fn in (("receiver", self._receive), ("events", self._deliver)):
                t = threading.Thread(target=fn, name="kt-" + name, daemon=True)
                self.threads.append(t)
                t.start()

    def close(self):
        self.closed.set()

    def _receive(self):
        while not self.closed.is_set():
            delay = 2
            try:
                with self.listen() as bot:
                    while bot and self.authorized(bot):
                        current = self.store.current(self.owner)
                        if current and not self.store.binding(current["id"]):
                            self.receiver = "EXTERNAL"
                            delay = 8
                            break  # Let the Grand Order runner receive its existing commands.
                        self.receiver = "LISTENING"
                        bot.poll(timeout=3)
            except Timeout:
                self.receiver = "EXTERNAL"
            except TelegramError as exc:
                self.receiver = "CONFLICT" if exc.conflict else "OFFLINE"
                delay = max(8, exc.retry)
            except ValueError:
                self.receiver = "STOPPED"
            except Exception:
                self.receiver = "OFFLINE"
            self.closed.wait(delay)

    def _deliver(self):
        while not self.closed.wait(1):
            try:
                self.flush()
            except Exception:
                self.closed.wait(3)

    def _send(
        self,
        bot,
        text,
        *,
        rid="",
        buttons=None,
        scope="status",
        auth_id=None,
        rev=1,
        expires=None,
        link=None,
    ):
        if not self.authorized(bot):
            raise ValueError
        uid = auth_id or uuid4().hex
        actions = {}
        rows = []
        if link:
            rows.append([{"text": "Xác minh trên BRAIN", "url": persona_url(link)}])
        for operation, label in (buttons or {}).items():
            code = "K." + secrets.token_urlsafe(21)
            actions[operation] = code
            rows.append([{"text": label, "callback_data": code}])
        payload = {
            "chat_id": bot.chat,
            "text": text,
            "protect_content": True,
            "disable_web_page_preview": True,
        }
        if rows:
            payload["reply_markup"] = {"inline_keyboard": rows}
        if actions:
            with self.store.db(write=True) as db:
                binding = self._row(db)
                if not binding or binding["state"] != "LINKED":
                    raise ValueError
                if scope in ("live", "studio"):
                    db.execute(
                        "UPDATE kt_actions SET state='VOID' WHERE owner=? AND run_id=? AND scope=? AND state='OPEN'",
                        (self.owner, rid, scope),
                    )
                db.execute(
                    "INSERT INTO tg_cards(scope,auth_id,revision,actions,attempts) VALUES(?,?,?,?,1)",
                    (bot.scope, uid, rev, json.dumps(actions)),
                )
                for operation, code in actions.items():
                    db.execute(
                        "INSERT INTO kt_actions VALUES(?,?,?,?,?,?,?,?,?,'OPEN',?,?,NULL)",
                        (
                            code,
                            self.owner,
                            binding["revision"],
                            rid,
                            scope,
                            uid,
                            rev,
                            operation,
                            expires or self.clock() + 300,
                            self.epoch + "." + self.instance,
                            bot.scope,
                        ),
                    )
        if not self.authorized(bot):
            raise ValueError
        result = bot.transport.call("sendMessage", payload)
        mid = result.get("message_id") if isinstance(result, dict) else None
        if type(mid) is not int or mid <= 0:
            raise TelegramError()
        if actions:
            with self.store.db(write=True) as db:
                db.execute(
                    "UPDATE tg_cards SET message_id=? WHERE scope=? AND auth_id=? AND revision=?",
                    (mid, bot.scope, uid, rev),
                )
                db.execute(
                    "UPDATE kt_actions SET message_id=? WHERE owner=? AND auth_id=? AND revision=?",
                    (mid, self.owner, uid, rev),
                )
        return mid

    def _waiting(self, db, rid):
        return db.execute(
            "SELECT 1 FROM runs r JOIN katyusha_runs k ON k.run_id=r.id AND k.owner=r.account "
            "WHERE r.account=? AND r.id=? AND r.status='WAITING_AUTH' AND k.controller='katyusha' "
            "AND k.schema_version=1 AND k.config_digest=r.digest",
            (self.owner, rid),
        ).fetchone()

    def consume(self, db, bot, code, message_id):
        # TelegramControl owns this transaction, including tg_cursor. No network calls here.
        act = db.execute(
            "SELECT * FROM kt_actions WHERE code=? AND owner=? AND state='OPEN'", (code, self.owner)
        ).fetchone()
        row = self._row(db)
        if (
            not act
            or not row
            or row["state"] != "LINKED"
            or act["binding_revision"] != row["revision"]
            or act["card_scope"] != bot.scope
            or type(message_id) is not int
            or act["message_id"] != message_id
            or act["expires_at"] <= self.clock()
        ):
            return False
        if act["scope"] not in ("request", "live", "studio", "test"):
            return False
        if act["scope"] in ("request", "live") and not self._waiting(db, act["run_id"]):
            return False
        if act["scope"] == "studio" and act["session_epoch"] != self.epoch + "." + self.instance:
            return False
        db.execute(
            "UPDATE kt_actions SET state='VOID' WHERE owner=? AND auth_id=? AND revision=? AND state='OPEN'",
            (self.owner, act["auth_id"], act["revision"]),
        )
        db.execute("UPDATE kt_actions SET state='PENDING' WHERE code=?", (code,))
        return True

    def current_regular(self):
        current = self.store.current(self.owner)
        if not current:
            return None
        run = runs.katyusha_snapshot(self.store.path.parent, self.owner, current["id"], summary=True)
        return run if run and run["status"] in LIVE else None

    def status_message(self, bot):
        try:
            if self.status_report:
                self._send(bot, self.status_report())
                return
            current = self.current_regular()
            if current:
                self._summary(bot, current["run_id"])
            else:
                self._send(bot, "Katyusha · Không có ca Memetic hoạt động.")
        except Exception:
            self.receiver = "OFFLINE"

    def _summary(self, bot, rid):
        text = brief(self.store, self.owner, rid, "status")
        with self.store.db() as db:
            waiting = self._waiting(db, rid)
        # A new request button is not the pending biometric card.
        buttons = {"begin": BUTTONS["begin"]} if waiting else {}
        self._send(bot, text, rid=rid, buttons=buttons, scope="request" if waiting else "status")

    def _test(self, bot, rid, op, expiry):
        options = {"cancel": ("stop", "back"), "verify": (), "stop": ()}
        names = options.get(op, ("verify", "resend", "cancel"))
        label = {
            "cancel": "Xác nhận hủy thẻ thử?",
            "verify": "Xác nhận thử thành công.",
            "stop": "Đã hủy thẻ thử.",
        }.get(op, "Thử nhận và bấm nút.")
        return self._send(
            bot,
            "Katyusha · THẺ THỬ · " + label,
            rid=rid,
            scope="test",
            expires=expiry,
            buttons={name: BUTTONS[name] for name in names},
        )

    def _take(self, live, *, studio=False):
        with self.store.db(write=True) as db:
            row = self._row(db)
            if not row or row["state"] != "LINKED":
                return
            if studio:
                scopes = ("studio",)
            elif live:
                scopes = ("live", "request")
            else:
                scopes = ("test",)
            placeholders = ",".join("?" for _ in scopes)
            act = db.execute(
                "SELECT * FROM kt_actions WHERE owner=? AND binding_revision=? AND state='PENDING' "
                f"AND scope IN ({placeholders}) AND expires_at>? ORDER BY rowid LIMIT 1",
                (self.owner, row["revision"], *scopes, self.clock()),
            ).fetchone()
            if not act:
                return
            db.execute("UPDATE kt_actions SET state='CLAIMED' WHERE code=?", (act["code"],))
            if live and (
                not self._waiting(db, act["run_id"])
                or (act["scope"] == "live" and act["session_epoch"] != self.epoch + "." + self.instance)
            ):
                return
            return dict(act)

    def next_action(self, *, studio=False):
        if self.control() is None:
            return {}
        act = self._take(not studio, studio=studio)
        if not act or (studio and act["session_epoch"] != self.epoch + "." + self.instance):
            return {}
        return {
            k: act[k]
            for k in ("operation", "run_id", "auth_id", "revision", "expires_at", "binding_revision")
        }

    def challenge(
        self, *, run_id, auth_id, revision, expires_at, phase, link=None, binding_revision=None, scope="live"
    ):
        bot = self.control()
        if not bot or expires_at <= self.clock():
            return {}
        with self.store.db() as db:
            row = self._row(db)
            if (not row or (scope == "live" and not self._waiting(db, run_id))
                    or binding_revision not in (None, row["revision"])):

                return {}
        names = ("stop", "back") if phase == "cancel" else ("verify", "resend", "cancel")
        labels = {
            "cancel": "Xác nhận hủy ca? Các biên nhận đã lưu được giữ.",
            "web": "Mở đăng nhập Katyusha trên máy trước khi tiếp tục.",
            "pending": "Hoàn tất xác minh rồi bấm Authenticated.",
        }
        if phase == "web":
            names = ("begin", "cancel")
        try:
            mid = self._send(
                bot,
                ("ACE Studio · Phiên BRAIN · " if scope == "studio" else "Katyusha · " + run_id[:12] + " · ") + labels[phase],
                rid=run_id,
                buttons={k: BUTTONS[k] for k in names},
                scope=scope,
                auth_id=auth_id,
                rev=revision,
                expires=expires_at,
                link=link if phase == "pending" else None,
            )
            return {"delivery": "ACKED", "message_id": mid}
        except TelegramError:
            return {"delivery": "UNKNOWN"}

    def flush(self):
        # The delivery lock is independent of the poll lock. Never wait on Telegram inside a SQLite transaction.
        with self.sender:
            bot = self.control()
            if not bot or self.due > self.clock():
                return
            if not self.recovered:
                with self.store.db(write=True) as db:
                    recover(db, self.owner, self.clock())
                self.recovered = True
            action = self._take(False)
            if action:
                self._test(bot, action["run_id"], action["operation"], action["expires_at"])
            now = self.clock()
            with self.store.db(write=True) as db:
                row = self._row(db)
                if not row or row["state"] != "LINKED":
                    return
                event = db.execute(
                    "SELECT * FROM kt_events WHERE owner=? AND binding_revision=? AND state='PENDING' "
                    "AND due<=? ORDER BY transition_seq LIMIT 1",
                    (self.owner, row["revision"], now),
                ).fetchone()
                if not event:
                    return
                seq = event["transition_seq"]
                kind, rid = event["event_type"], event["run_id"]
                stale = now - event["created"] >= (300 if kind == "test" else 86400) or (
                    kind == "auth" and not self._waiting(db, rid)
                )
                if stale or studio_events.repeated(db, event):
                    db.execute("UPDATE kt_events SET state='VOID' WHERE transition_seq=?", (seq,))
                    return
            if kind.startswith("ace:"):
                text = studio_events.render(kind)
            else:
                text = None if kind == "test" else brief(self.store, self.owner, rid, kind, event["ordinal"])
            with self.store.db(write=True) as db:
                if not db.execute(
                    "UPDATE kt_events SET state='SENDING',attempts=attempts+1 "
                    "WHERE transition_seq=? AND state='PENDING'",
                    (seq,),
                ).rowcount:
                    return
            mid, due, state = None, 0, "UNKNOWN"
            try:
                if kind == "test":
                    mid = self._test(bot, rid, "test", event["created"] + 300)
                else:
                    buttons = {"begin": BUTTONS["begin"]} if kind == "auth" else {}
                    mid = self._send(bot, text, rid=rid, scope="request", buttons=buttons)
                state = "ACKED"
            except TelegramError as exc:
                if exc.retry:
                    due = self.clock() + exc.retry
                    self.due = due
                    state = "PENDING" if event["attempts"] < 2 else "FAILED"
            except Exception:
                pass
            with self.store.db(write=True) as db:
                db.execute(
                    "UPDATE kt_events SET message_id=?,due=?,state=? WHERE transition_seq=? AND state='SENDING'",
                    (mid, due, state, seq),
                )
            return state

    def dispatch(self, body):
        op = body["op"]
        if op == "status":
            return self.status()
        if op == "next":
            return self.next_action()
        if op == "card":
            return self.challenge(**body["card"])
        if op == "clear":
            with self.store.db(write=True) as db:
                db.execute(
                    "UPDATE kt_actions SET state='VOID' WHERE owner=? AND scope IN ('live','request') "
                    "AND state IN ('OPEN','PENDING')",
                    (self.owner,),
                )
            return {}
        try:
            return {**self.command(op, **body["input"]), **self.status()}
        except ValueError:
            return {"failure": "changed"}
