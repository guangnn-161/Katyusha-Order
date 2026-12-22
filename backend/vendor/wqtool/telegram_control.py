"""Telegram Bot API transport with durable, owner-scoped actions."""
from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime
from math import ceil

import requests

from .client import persona_url
from .run_service import (
    CONTINUOUS,
    cycle_position,
    fingerprint,
    telegram_progress_snapshot,
)
from .simulation_queue import queue_result_labels


class TelegramError(RuntimeError):
    def __init__(self, *, retry=0, conflict=False):
        super().__init__("Telegram API request failed.")
        self.retry, self.conflict = retry, conflict


class TelegramAPI:
    def __init__(self, token):
        self.token = token
        self.session = requests.Session()
        self.session.trust_env = False

    def call(self, method, payload):
        try:
            response = self.session.post(f"https://api.telegram.org/bot{self.token}/{method}",
                                         json=payload, timeout=30, allow_redirects=False)
            body = response.json()
        except (requests.RequestException, ValueError):
            raise TelegramError() from None
        if not isinstance(body, dict):
            raise TelegramError()
        if response.status_code != 200 or body.get("ok") is not True:
            retry = (body.get("parameters") or {}).get("retry_after")
            raise TelegramError(retry=retry if type(retry) is int and retry > 0 else 0,
                                conflict=response.status_code == 409)
        return body.get("result")


LABELS = {"verify": "Authenticated", "resend": "Gửi lại", "cancel": "Hủy", "stop": "Xác nhận hủy"}
STATUS = {
    "pending": "Mở BRAIN để hoàn tất biometric, rồi bấm Authenticated trên thẻ này.",
    "expired": "Link cũ không còn dùng được. Dùng Gửi lại để xin link mới.",
    "rate": "Đang chờ BRAIN phản hồi hoặc hết thời gian giới hạn xác thực.",
    "denied": "BRAIN chưa xác nhận đúng tài khoản hoặc đã từ chối truy cập.",
    "local": "Mở phiên BRAIN API đúng tài khoản trên máy chạy để runner tự kiểm tra và tiếp tục.",
    "verified": "BRAIN đã xác nhận đúng phiên API. Ca sẽ tiếp tục khi còn quyền gửi.",
    "cancelled": "Đã hủy ca. Nhóm đã gửi hoặc cần đối soát vẫn được giữ.",
}
TEST_STATUS = {
    "pending": "Thẻ xác thực giả lập. Bấm Gửi lại để nhận thẻ mới hoặc Authenticated để xác nhận.",
    "local": "Bấm Authenticated để tiếp tục bài test.",
    "verified": "Xác thực giả lập thành công.",
    "cancelled": "Đã hủy ca test.",
    "cancel_prompt": "Xác nhận hủy ca test này?",
}


def _progress_message(snapshot, now):
    if snapshot is None:
        return "Memetic · Chưa có ca đã lưu."
    state = {
        "READY": "Đã giao cho runner", "RUNNING": "Đang chạy",
        "WAITING_AUTH": "Chờ xác thực BRAIN", "PAUSED": "Tạm dừng",
        "COMPLETED": "Hoàn tất", "CANCELLED": "Đã hủy", "BUDGET_EXHAUSTED": "Đã hết ngân sách",
    }.get(snapshot["status"], snapshot["status"])
    reason = {
        "WAITING_RATE": "Chờ hạn mức BRAIN", "NEEDS_RECONCILIATION": "Cần đối soát nhóm",
        "WAITING_SLOTS": "Chờ BRAIN giải phóng slot",
        "WAITING_COVERAGE": "Chờ có dataset với field đạt coverage",
        "ACCOUNT_BUSY": "Tài khoản đang bận", "ACCESS_BLOCKED": "BRAIN từ chối quyền truy cập",
        "LOCAL_SEARCH_FAILED": "Tìm kiếm offline bị gián đoạn",
        "WAITING_SELECTION_CONFIRMATION": "Chờ xác nhận ID Run Selection",
    }.get(snapshot["reason"])
    if not snapshot["terminal"] and not snapshot["runner_present"]:
        state += " · Runner đã dừng, tiến độ đã lưu"
    if reason:
        state += f" · {reason}"
    done = snapshot["completed"]
    total = snapshot["rounds"]
    lines = [f"Memetic · {state}", f"Ca {snapshot['run_id'][:12]}"]
    if snapshot.get("mode") == CONTINUOUS:
        lines[-1] += f" · Chu kỳ {snapshot['cycle']} · Vòng {snapshot['cycle_ordinal']}/{total} · Xong {done} vòng"
    else:
        lines[-1] += f" · Xong {done}/{total} vòng"
        if not snapshot["terminal"]:
            lines[-1] += f" · Vòng {snapshot['ordinal']}/{total}"
    stop = snapshot.get("stop")
    if stop and stop["kind"] == "after_round":
        if stop["effective_at"] is None and not snapshot["terminal"]:
            lines.append(f"Sẽ dừng sau vòng {stop['target_ordinal']} của ca.")
        elif stop["effective_at"] is not None:
            target = stop["target_ordinal"]
            lines.append(f"Đã dừng sau vòng {target} của ca." if target else "Đã dừng trước khi mở vòng đầu tiên.")
    if snapshot["dataset"]:
        lines.append(f"Dataset: {snapshot['dataset']}")
    if snapshot["phase"]:
        lines.append(snapshot["phase"][:250])
    for key, label in (("terms", "Term"), ("candidates", "Ứng viên"), ("mutations", "Mutation"),
                       ("pruning", "Rút term")):
        counts = []
        for scope, description in (("simulations", "mô phỏng"), ("batches", "phân tích")):
            value = snapshot[scope].get(key)
            if value is not None:
                counts.append(f"{description} {value[0]}/{value[1]}")
        if counts:
            lines.append(f"{label}: " + " · ".join(counts))
    queue = snapshot["queue"]
    if queue:
        lines.append(f"Alpha tiếp nhận {queue['accepted']} · Đã xử lý {queue['completed']}"
                     f" · Đã xác minh {queue.get('verified', 0)}")
        lines.extend(queue_result_labels(queue))
    if snapshot.get("mutation_budget"):
        lines.append(f"Ngân sách mutation mỗi vòng {snapshot['mutation_budget']}")
    if snapshot.get("pruning_budget"):
        lines.append(f"Lượt rút term tối đa mỗi vòng {snapshot['pruning_budget']}")
    if mutation := queue.get("per_phase", {}).get("mutations"):
        lines.append(f"Mutation nhận mới {mutation['accepted']} · Dùng lại {mutation['reused']}"
                     f" · Giữ chỗ {mutation['reserved']}")
    if queue and not snapshot["terminal"]:
        slots = f"/{queue['slots']}" if queue.get("slots") else ""
        lines.append(f"Slot {queue['active']}{slots} · Lô chờ {queue.get('queued', 0)}"
                     f" · Cần đối soát {queue.get('reconcile', 0)}")
        if queue.get("waiting_slots") and snapshot["reason"] != "WAITING_SLOTS":
            lines.append("Chờ BRAIN giải phóng slot")
        retry = max(snapshot["retry_at"], queue.get("retry_at") or 0)
        if retry > now:
            lines.append(f"Kiểm tra lại sau {datetime.fromtimestamp(retry):%H:%M:%S}")
    lines.append(f"Đọc lúc {datetime.fromtimestamp(now):%H:%M:%S}")
    return "\n".join(lines)


class TelegramControl:
    def __init__(self, store, transport, *, user, chat, account, bot_id=0, test_account=None, live_actions=True):
        self.store, self.transport = store, transport
        self.katyusha = None
        self.user, self.chat = user, chat
        self.account = account if live_actions else None
        self.test_account = test_account
        # Scope cards and offsets to the configured bot, user, and private chat.
        self.scope = fingerprint(f"{bot_id}:{user}:{chat}:{account}")
        with store.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tg_cursor (
                    scope TEXT PRIMARY KEY, offset INTEGER NOT NULL, last_update REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tg_cards (
                    scope TEXT NOT NULL, auth_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    actions TEXT NOT NULL, message_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
                    due REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(scope,auth_id,revision)
                );
            """)

    def _card(self, db, auth):
        revision = auth["revision"]
        row = db.execute("SELECT * FROM tg_cards WHERE scope=? AND auth_id=? AND revision=?",
                         (self.scope, auth["id"], revision)).fetchone()
        if row is None:
            if auth["status"] == "cancel_prompt":
                names = ("stop", "resend")
            elif auth["status"] in {"verified", "cancelled"}:
                names = ()
            else:
                names = ("verify", "resend", "cancel")
            actions = {kind: secrets.token_urlsafe(18) for kind in names}
            db.execute("INSERT INTO tg_cards(scope,auth_id,revision,actions) VALUES(?,?,?,?)",
                       (self.scope, auth["id"], revision, json.dumps(actions)))
            row = db.execute("SELECT * FROM tg_cards WHERE scope=? AND auth_id=? AND revision=?",
                             (self.scope, auth["id"], revision)).fetchone()
        return row

    def _match(self, callback):
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        return (chat.get("type") == "private" and chat.get("id") == self.chat
                and (callback.get("from") or {}).get("id") == self.user)

    def _apply(self, db, data):
        rows = db.execute(
            "SELECT auth.*,runs.completed FROM auth JOIN runs ON auth.run_id=runs.id "
            "WHERE runs.account IN (?,?) AND runs.status='WAITING_AUTH' "
            "AND auth.status NOT IN ('opening','verified','cancelled')",
            (self.account, self.test_account)).fetchall()
        for row in rows:
            card = self._card(db, row)
            kind = next((kind for kind, value in json.loads(card["actions"]).items() if value == data), None)
            if kind is not None:
                break
        else:
            return False
        if kind == "cancel":
            db.execute("UPDATE auth SET status='cancel_prompt',revision=revision+1 WHERE id=?", (row["id"],))
            return True
        if kind == "stop":
            self.store.cancel(db, row["run_id"])
            return True
        if kind != "verify" and self.store.clock() < row["due"]:
            return False
        if kind == "resend" and row["status"] == "cancel_prompt":
            db.execute("UPDATE auth SET status='pending' WHERE id=?", (row["id"],))
        return bool(db.execute(
            "INSERT OR IGNORE INTO commands(id,run_id,auth_id,revision,kind) VALUES(?,?,?,?,?)",
            (data, row["run_id"], row["id"], row["revision"], kind)).rowcount)

    def handle(self, update):
        update_id = update.get("update_id")
        if type(update_id) is not int or update_id < 0:
            return
        callback = update.get("callback_query") or {}
        message = update.get("message") or {}
        accepted = False
        send_status = False
        send_renew = False
        command = None
        linked = self.katyusha and self.katyusha.authorized(self)
        if self.katyusha and not linked and not self.katyusha.passive:
            # A long poll may return after unlink, rotation or shutdown. Leave its cursor for the owner.
            return
        with self.store.db(write=True) as db:
            cursor = db.execute("SELECT * FROM tg_cursor WHERE scope=?", (self.scope,)).fetchone()
            if cursor is not None and update_id < cursor["offset"]:
                return
            if callback and self._match(callback):
                data=callback.get("data")
                if isinstance(data,str) and data.startswith("K."):
                    if linked:
                        accepted=self.katyusha.consume(db,self,data,(callback.get("message") or {}).get("message_id"))
                elif not linked or self.katyusha.passive:
                    accepted = self._apply(db, data)
            elif (isinstance(message.get("text"), str) and message["text"] in {"/status", "/start", "/renew", "/help", "/jobs", "/health", "/quota"}
                  and self._match({"from": message.get("from"), "message": message})):
                send_status = message["text"] == "/status" and self.account is not None
                send_renew = message["text"] == "/renew" and linked
                # A status query must never re-arm a login card. /start remains the legacy recovery action.
                if linked and getattr(self.katyusha, "studio_command", None) and not (send_renew or send_status):
                    command = message["text"]
                elif message["text"]=="/start":
                    db.execute("UPDATE tg_cards SET message_id=NULL,attempts=0,due=0 WHERE scope=? "
                               "AND (auth_id,revision) IN (SELECT auth.id,auth.revision FROM auth JOIN runs "
                               "ON runs.id=auth.run_id WHERE runs.account IN (?,?) AND runs.status='WAITING_AUTH')",
                               (self.scope, self.account, self.test_account))
            db.execute("INSERT INTO tg_cursor VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE "
                       "SET offset=excluded.offset,last_update=excluded.last_update",
                       (self.scope, update_id + 1, self.store.clock()))
        if command:
            self.katyusha.studio_command(command)
        if send_renew:
            renew = getattr(self.katyusha, "renew_message", None)
            if renew is not None:
                renew()
        if send_status:
            if linked:
                self.katyusha.status_message(self)
            else:
                self._send_progress()
        if isinstance(callback.get("id"), str):
            try:
                self.transport.call("answerCallbackQuery", {
                    "callback_query_id": callback["id"],
                    "text": "Đã nhận yêu cầu." if accepted else "Thao tác chưa khả dụng. Xem yêu cầu hiện tại.",
                })
            except TelegramError:
                pass

    def _send_progress(self):
        try:
            snapshot = telegram_progress_snapshot(self.store.path.parent, self.account)
            if self.katyusha and snapshot:
                binding=self.store.binding(snapshot["run_id"])
                if binding and binding["controller"]=="katyusha":
                    snapshot=None  # A disconnected legacy poller cannot disclose Katyusha runs.
            text = _progress_message(snapshot, self.store.clock())
        except sqlite3.OperationalError:
            text = "Memetic · Đang ghi checkpoint. Gửi /status để đọc lại sau vài giây."
        try:
            self.transport.call("sendMessage", {"chat_id": self.chat, "text": text, "protect_content": True})
        except TelegramError:
            pass

    def poll(self, *, timeout=10):
        with self.store.db(write=True) as db:
            current = db.execute("SELECT * FROM tg_cursor WHERE scope=?", (self.scope,)).fetchone()
            if current is not None and self.store.clock() - current["last_update"] >= 6 * 86400:
                db.execute("DELETE FROM tg_cursor WHERE scope=?", (self.scope,))
                current = None
        params = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if current is not None:
            params["offset"] = current["offset"]
        for update in self.transport.call("getUpdates", params) or []:
            self.handle(update)

    def deliver(self, link):
        self._deliver(self.account, link)

    def deliver_test(self):
        if self.test_account is not None:
            self._deliver(self.test_account, None, test=True)

    def _deliver(self, account, link, *, test=False):
        with self.store.db(write=True) as db:
            auth = db.execute(
                "SELECT auth.*,runs.completed,runs.manifest FROM auth JOIN runs ON auth.run_id=runs.id "
                "WHERE runs.account=? AND auth.status!='opening' ORDER BY auth.rowid DESC LIMIT 1",
                (account,)).fetchone()
            if auth is None:
                return
            if auth["status"] == "verified" and not db.execute(
                "SELECT 1 FROM tg_cards WHERE scope=? AND auth_id=?", (self.scope, auth["id"])
            ).fetchone():
                return
            card = self._card(db, auth)
            if card["message_id"] or card["attempts"] >= 5 or card["due"] > self.store.clock():
                return
            # Reserve the attempt before sending. An ambiguous delivery reuses the same action IDs.
            key = (self.scope, auth["id"], auth["revision"])
            progress = db.execute("SELECT progress FROM rounds WHERE run_id=? ORDER BY ordinal DESC LIMIT 1",
                                  (auth["run_id"],)).fetchone()
            previous = db.execute(
                "SELECT message_id FROM tg_cards WHERE scope=? AND auth_id=? AND revision<? "
                "AND message_id IS NOT NULL ORDER BY revision DESC LIMIT 1", key,
            ).fetchone()
            db.execute("UPDATE tg_cards SET attempts=attempts+1,due=? WHERE scope=? AND auth_id=? AND revision=?",
                       (self.store.clock() + 5, *key))
        manifest = json.loads(auth["manifest"])
        rounds = manifest["settings"].get("rounds", manifest["settings"].get("planned_cycles", 1))
        ordinal = auth["completed"] + 1
        if manifest.get("mode") == CONTINUOUS:
            cycle, in_cycle = cycle_position(ordinal, rounds)
            position = f"Chu kỳ {cycle} · Vòng {in_cycle}/{rounds}"
        else:
            position = f"Vòng {min(rounds, ordinal)}/{rounds}"
        detail = ("Xác nhận dừng cấp nhóm mới cho ca này?"
                  if auth["status"] == "cancel_prompt" else STATUS.get(auth["status"], "Đang chờ xác thực."))
        if test:
            detail = TEST_STATUS.get(auth["status"], TEST_STATUS["pending"])
        if progress and progress["progress"]:
            stats = json.loads(progress["progress"])
            if "active" in stats:
                detail += f"\nNhóm giữ chỗ {stats['active']} · Alpha đã nhận {stats['accepted']}"
        buttons = []
        url = self._link(link, auth["link_digest"])
        if auth["link_digest"] and not url and auth["status"] == "pending":
            detail = "Runner không còn giữ link cũ. Dùng Gửi lại để xin link mới."
        if auth["due"] > self.store.clock() and auth["status"] not in {"verified", "cancelled", "cancel_prompt"}:
            delay = ceil(auth["due"] - self.store.clock())
            detail += f"\nChờ khoảng {delay} giây kể từ lúc nhận tin."
        if url and auth["status"] not in {"cancel_prompt", "expired", "verified", "cancelled"}:
            buttons.append([{"text": "Mở BRAIN", "url": url}])
        actions = json.loads(card["actions"])
        if actions:
            buttons.append([{"text": LABELS[kind], "callback_data": token} for kind, token in actions.items()])
        prefix = "[TEST] " if test else ""
        payload = {
            "chat_id": self.chat, "text": f"{prefix}Ca {auth['run_id'][:12]} · {position}\n{detail}",
            "protect_content": True, "link_preview_options": {"is_disabled": True},
        }
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        try:
            result = self.transport.call("sendMessage", payload)
        except TelegramError as error:
            with self.store.db(write=True) as db:
                db.execute("UPDATE tg_cards SET due=? WHERE scope=? AND auth_id=? AND revision=?",
                           (self.store.clock() + max(error.retry, 5), *key))
            return
        if isinstance(result, dict) and type(result.get("message_id")) is int:
            with self.store.db(write=True) as db:
                db.execute("UPDATE tg_cards SET message_id=? WHERE scope=? AND auth_id=? AND revision=?",
                           (result["message_id"], *key))
            if previous:
                try:
                    self.transport.call("editMessageReplyMarkup", {
                        "chat_id": self.chat, "message_id": previous["message_id"],
                        "reply_markup": {"inline_keyboard": []},
                    })
                except TelegramError:
                    pass

    @staticmethod
    def _link(link, expected_digest):
        if not link or fingerprint(link) != expected_digest:
            return None
        try:
            return persona_url(link)
        except ValueError:
            return None
