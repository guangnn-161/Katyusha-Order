"""Telegram renewal for the BRAIN session shared by all ACE Studio features."""
from threading import Event, RLock, Thread
import sqlite3
import time
from uuid import uuid4

from app.core.config import get_settings
from .auth import Coordinator, LOCK, StudioLogin
from .identity import epoch, grand_root

_lock = RLock()
_service = None

COMMANDS = {
    "status":"Tổng quan ACE và phiên BRAIN", "jobs":"Tác vụ đang chạy",
    "quota":"Quota mô phỏng đã lưu", "health":"Kiểm tra kết nối và thông báo",
    "renew":"Yêu cầu thẻ xác thực BRAIN", "help":"Hướng dẫn sử dụng",
}


def _epoch():
    from app.brain import engine

    try:
        return epoch(engine)
    except OSError:
        return None


class BoundLogin(StudioLogin):
    def __init__(self, owner):
        self.owner = owner

    def begin(self, email, password):
        from app.brain import engine
        import session_manager as sm
        from wqtool.run_service import private_vault

        try:
            current = engine.cached_user_profile().get("user_id")
            if engine.ui_session_status().get("ok"):
                current = current or engine.result_owner(engine.require_session())
                if current != self.owner:
                    return {"state": "error"}
            elif current and current != self.owner:
                return {"state": "error"}
            if sm._pending.get("location") and time.time() < sm._pending.get("expires_at", 0):
                return {"state": "error"}
            data = private_vault("config").load()
            if data["account"] != self.owner:
                return {"state": "error"}
            credentials = (data["email"], data["password"])
            if not all(isinstance(value, str) and value for value in credentials):
                return {"state": "error"}
        except Exception:
            return {"state": "error"}
        return sm.begin_login(credentials=credentials, expected_owner=self.owner)


def campaign_counts(owner):
    from contextlib import closing
    path = get_settings().db_path
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='regular_campaigns'").fetchone():
            return {}
        return dict(db.execute("SELECT state,count(*) FROM regular_campaigns WHERE owner=? "
                               "AND state IN ('RUNNING','DRAINING') GROUP BY state",(owner,)))


def _jobs_are_safe(owner):
    from app.core.jobs import jobs
    from .runtime import _reserved, regular_running

    if regular_running() or jobs.busy_for_login() or campaign_counts(owner) or any(
        j.get("status") in ("running","cancelling","queued") for j in jobs.list_recent(200)
    ):
        return False
    root = grand_root()
    if not _reserved(root, owner):
        return True
    from contextlib import closing

    file = root / "telegram_runs.sqlite"
    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        # A legacy ca, or any worker still able to issue, must finish its safe pause first.
        return db.execute(
            "SELECT 1 FROM runs r LEFT JOIN katyusha_runs k ON k.run_id=r.id "
            "WHERE r.account=? AND r.status IN ('READY','RUNNING','WAITING_AUTH','PAUSED') "
            "AND (coalesce(k.controller,'')!='katyusha' OR NOT "
            "(r.status='WAITING_AUTH' OR (r.status='PAUSED' AND r.due=0)))",
            (owner,),
        ).fetchone() is None


class StudioTelegram:
    def __init__(self, bot, *, clock=time.time, session_epoch=_epoch, login=None, safe_to_renew=_jobs_are_safe,
                 resume=None):
        self.bot = bot
        self.clock, self.session_epoch = clock, session_epoch
        self.login = login or BoundLogin(bot.owner)
        self.safe_to_renew = safe_to_renew
        self.resume = resume or self._resume_memetic
        self.flow = None
        self.binding_revision = None
        self.deadline = 0
        self.next_offer = 0
        self.auto_epoch = None
        self.cancelled_epoch = None
        self.reminders = self.remind_at = self.menu_due = 0
        bot.renew_message = self.manual_renew
        bot.studio_command = self.command
        bot.status_report = self.status_report

    def sync_menu(self):
        """Register only in the linked private chat. No competing getUpdates client."""
        now = self.clock()
        if now < self.menu_due:
            return
        channel = self.bot.control()
        if not channel:
            return
        self.menu_due = now + 300
        try:
            ok = channel.transport.call("setMyCommands", {
                "scope":{"type":"chat", "chat_id":channel.chat},
                "commands":[{"command":name, "description":label} for name,label in COMMANDS.items()],
            })
            if ok is True:
                self.menu_due = float("inf")
        except Exception as exc:
            self.menu_due = now + max(300, int(getattr(exc,"retry",0) or 0))

    def command(self, command):
        from app.brain import engine
        try:
            if command in ("/help", "/start"):
                self._reply("Lệnh trong chat riêng\n" + "\n".join(f"/{name} · {label}" for name,label in COMMANDS.items()))
                return
            owner = engine.cached_user_profile().get("user_id")
            if owner and owner != self.bot.owner:
                self._reply("Tài khoản ACE hiện tại khác tài khoản đã liên kết.")
                return
            if command == "/jobs":
                self._reply("\n".join(self.status_report().splitlines()[2:]))
            elif command == "/quota":
                self._reply(self.quota())
            elif command == "/health":
                state = engine.ui_session_status()
                validity = "đã xác minh" if state.get("ok") else "chưa xác minh"
                info = self.bot.status()
                delivery = "bật" if info["notifications"] else "tắt"
                self._reply(f"Backend đang hoạt động · BRAIN {validity}\nTelegram · {info['receiver_state']}"
                            f" · Thông báo {delivery}\n{self.quota()}")
        except Exception:
            self._reply("Chưa đọc được trạng thái. Thử lại sau.")

    def quota(self):
        from .gateway import _simulation_db
        from contextlib import closing
        path = _simulation_db(grand_root(), self.bot.owner)
        if path.is_file():
            try:
                with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
                    row=db.execute("SELECT due,remaining FROM throttle WHERE singleton=1").fetchone()
                if row and float(row[0] or 0)>self.clock():
                    return f"Quota · Đang chờ giới hạn BRAIN khoảng {int(row[0]-self.clock())+1} giây."
                if row and str(row[1]).isdigit():
                    return f"Quota · Còn {int(row[1])} theo lần ghi nhận gần nhất của Memetic. Có thể đã thay đổi."
            except sqlite3.Error:
                pass
        return "Quota · Chưa có số liệu từ BRAIN trong bộ nhớ cục bộ."

    def finished(self, owner, kind, jid, status, done=0, total=0):
        if self.bot.owner != owner:
            return
        from wqtool.katyusha_bridge.studio_events import enqueue
        enqueue(self.bot.store, owner, kind, jid, status, done, total)

    def manual_renew(self):
        try:
            from app.brain import engine
            owner = engine.cached_user_profile().get("user_id")
            if owner and owner != self.bot.owner:
                self._reply("Tài khoản ACE hiện tại khác tài khoản đã liên kết.")
                return
            state = self.offer()["state"]
        except Exception:
            state = "unavailable"
        if state != "sent":
            self._reply({
                "busy":"Có tác vụ đang chạy hoặc đang dừng. Thử /renew khi đã dừng an toàn.",
                "pending":"Đã có thẻ xác thực còn hạn. Mở thẻ gần nhất để tiếp tục.",
                "waiting":"Hãy chờ 30 giây trước khi dùng /renew lại.",
            }.get(state,"Chưa mở được thẻ. Kiểm tra Telegram trong cài đặt ACE."))

    def status_report(self):
        from app.brain import engine
        from app.core.jobs import jobs

        state = engine.ui_session_status()
        owner = engine.cached_user_profile().get("user_id")
        if owner and owner != self.bot.owner:
            return "ACE Studio · Trạng thái hệ thống\nBRAIN · Đang dùng tài khoản khác"
        if state.get("ok"):
            remaining = max(0, int(state.get("remaining") or 0))
            hours, minutes = divmod(remaining // 60, 60)
            duration = f"{hours} giờ {minutes} phút" if hours else f"{minutes} phút" if minutes else "dưới 1 phút"
            session = f"Đã xác minh · còn {duration}"
            if remaining < 600:
                session += " · có thể dùng /renew"
        elif state.get("state") in ("unknown", "loading"):
            session = "Đang kiểm tra phiên"
        else:
            session = "Cần xác thực · dùng /renew"

        counts = jobs.active_counts(self.bot.owner)
        try:
            for phase, n in campaign_counts(self.bot.owner).items():
                counts[("orchestrator", "running" if phase=="RUNNING" else "cancelling")] = n
        except sqlite3.Error:
            pass
        running = sum(count for (_, status), count in counts.items() if status == "running")
        stopping = sum(count for (_, status), count in counts.items() if status == "cancelling")
        lines = ["ACE Studio · Trạng thái hệ thống", f"BRAIN · {session}",
                 f"Tác vụ nền · {running} đang chạy · {stopping} đang dừng"]
        labels = {"orchestrator":"Orchestrator", "simulate": "Simulation", "batch-queue": "Mô phỏng lô",
                  "evolution-study": "Evolution", "super-adaptive": "SuperAlpha Adaptive",
                  "super": "SuperAlpha", "super_suggest": "Đề xuất SuperAlpha", "selection": "SuperAlpha Selection",
                  "catalog-sync": "Đồng bộ catalog", "walk-forward": "Walk-forward"}
        for (kind, status), count in sorted(counts.items()):
            label = labels.get(kind, kind.replace("-", " ").replace("_", " ").capitalize())
            state_label = "đang chạy" if status == "running" else "đang dừng"
            lines.append(f"• {label} · {count} {state_label}")

        try:
            current = self.bot.current_regular()
        except (OSError, sqlite3.Error, ValueError):
            lines.append("Memetic · Chưa đọc được trạng thái")
        else:
            if current:
                states = {"READY": "Đã xếp hàng", "RUNNING": "Đang chạy",
                          "WAITING_AUTH": "Chờ xác thực BRAIN", "PAUSED": "Tạm dừng"}
                progress = (f"Memetic · {states[current['status']]} · Chu kỳ {current['cycle']}"
                            f" · Vòng {current['cycle_ordinal']}/{current['rounds']}")
                if current["dataset"]:
                    progress += f" · {current['dataset']}"
                lines.append(progress)
            else:
                lines.append("Memetic · Không có ca hoạt động")
        return "\n".join(lines)

    def revoke(self):
        with LOCK:
            if self.flow:
                self.flow.revoke()
                self.flow = None

    def _binding_valid(self):
        _, _, row = self.bot.inspect()
        return bool(row and row["state"] == "LINKED" and row["revision"] == self.binding_revision)

    def _current(self):
        return bool(self.flow and not self.flow.closed and self.flow.epoch == self.session_epoch()
                    and self._binding_valid())

    def _send(self, card):
        self.deadline = card["expires_at"]
        return self.bot.challenge(**card, scope="studio")

    def offer(self):
        with LOCK:
            now = self.clock()
            if self._current() and self.deadline > now:
                return {"state": "pending"}
            if now < self.next_offer:
                return {"state": "waiting"}
            self.revoke()
            channel = self.bot.control()
            if not channel:
                return {"state": "unavailable"}
            _, _, row = self.bot.inspect()
            if not row or not self.safe_to_renew(self.bot.owner):
                return {"state": "busy"}

            rid = uuid4().hex
            self.binding_revision = row["revision"]
            self.deadline = now + 300
            self.next_offer = now + 30
            self.flow = Coordinator(self.bot.owner, rid, self.session_epoch(), self.login, self._binding_valid,
                                    self.resume, self._send, clock=self.clock, studio=True)
            try:
                self.bot._send(channel, "ACE Studio · Phiên BRAIN · Chọn xác thực để lấy link BRAIN.",
                               rid=rid, scope="studio", buttons={"begin": "Xác thực BRAIN"}, expires=self.deadline)
                return {"state": "sent"}
            except Exception:
                self.revoke()
                return {"state": "unavailable"}

    def tick(self):
        with LOCK:
            if self.flow and (not self._current() or self.deadline <= self.clock()):
                self.revoke()
            if not self.flow:
                return
            self.flow.expire()
            card = self.bot.next_action(studio=True)
            if not card or card["run_id"] != self.flow.rid or card["binding_revision"] != self.binding_revision:
                return
            if card["operation"] in ("begin", "resend", "verify") and not self.safe_to_renew(self.bot.owner):
                self.revoke()
                self._reply("Có ca đang hoạt động. Thử lại sau khi ca dừng an toàn.")
                return
            result = self.flow.action(card["operation"], card=card)
            state = result["state"]
            if state in ("done", "cancel"):
                self.cancelled_epoch = self.flow.epoch
                self.revoke()
                self._reply("Đã cập nhật phiên BRAIN của ACE Studio." if state == "done"
                            else "Đã hủy yêu cầu xác thực.")
            elif state == "error":
                self._reply(result["message"])

    def _reply(self, text):
        try:
            bot = self.bot.control()
            if bot:
                self.bot._send(bot, "ACE Studio · " + text, scope="studio")
        except Exception:
            pass

    def _resume_memetic(self, action):
        from . import runtime
        from .auth import waiting

        if action == "resume" and get_settings().memetic_enabled:
            try:
                rt = runtime.current_runtime()
                row = waiting(rt) if rt.scope.account == self.bot.owner else None
                if row:
                    rt.call("control", {"run_id": row["run_id"], "command_id": uuid4().hex,
                                        "expected_revision": row["control_revision"], "action": "resume"})
            except Exception:
                self._reply("Phiên đã xác minh. Mở Memetic để tiếp tục ca đã lưu.")
        return action == "resume"

    def notify_if_due(self):
        from app.brain import engine

        state = engine.ui_session_status()
        remaining = int(state.get("remaining") or 0)
        epoch = self.session_epoch()
        if not epoch or not ((state.get("ok") and remaining < 600) or state.get("state") == "expired"):
            return
        owner = engine.cached_user_profile().get("user_id")
        if owner and owner != self.bot.owner:
            return
        now = self.clock()
        with LOCK:
            if epoch != self.auto_epoch:
                self.auto_epoch, self.reminders, self.remind_at = epoch, 0, 0
            if self.cancelled_epoch == epoch or now < self.remind_at or (self._current() and self.deadline>now):
                return
            self.remind_at = now + 30
            from app.modules.session import status
            status()  # Apply the same protective pause as the web timer.
            if not self.bot.status()["notifications"]:
                return
            if self.offer()["state"] == "sent":
                # Only ask permission. Never start a biometric session on a timer.
                self.remind_at = now + (300,600,1200,1800)[min(self.reminders,3)]
                self.reminders += 1


def notify_finished(owner, kind, jid, state, done=0, total=0):
    """Called after a local commit. Telegram delivery stays on the outbox worker."""
    try:
        service = _service
        if owner and service and get_settings().telegram_enabled:
            service[1].finished(owner, kind, jid, state, done, total)
    except Exception:
        # A notification must not fail an existing job or disclose provider payloads.
        import logging
        logging.getLogger(__name__).warning("Telegram outbox unavailable for job completion")


def get_service(*, owner=None, allow_link=False):
    global _service
    if not get_settings().telegram_enabled:
        return None
    from .runtime import grand_order

    grand_order()
    from wqtool.katyusha_bridge.telegram import BotService, source_key, vault_source
    from wqtool.run_service import RunStore

    with _lock:
        root = grand_root()
        if not allow_link and not (root / "telegram_runs.sqlite").is_file():
            return None
        try:
            path, data = vault_source()
            configured = data["account"]
            signature = (root, source_key(path, data))
        except Exception:
            return None
        if owner is not None and configured != owner:
            return None
        if _service and _service[0] != signature:
            _service[1].bot.close()
            _service = None
        if _service is None:
            bot = BotService(RunStore(root), configured)
            _service = (signature, StudioTelegram(bot))
        return _service[1]


def dispatch(owner, body):
    op = body["op"]
    service = get_service(owner=owner, allow_link=op in ("link", "status"))
    if service is None:
        if op == "status":
            return dict(available=False, linked=False, masked_recipient=None, notifications=False, revision=0,
                        state="UNLINKED", receiver_state="STOPPED", last_delivery_state=None,
                        reason="CONFIG_UNAVAILABLE")
        return {"failure": "bot_unavailable"}
    result = service.bot.dispatch(body)
    if op == "link" and result.get("linked"):
        service.bot.start()
    return result


def current_web_flow():
    service = get_service()
    return service if service and service._current() and service.flow.challenge else None


def stop_service():
    global _service
    with _lock:
        if _service:
            _service[1].bot.close()
            _service = None


def supervise():
    stop = Event()

    def loop():
        from .runtime import recover_saved_regular

        next_recovery = 0.0
        while not stop.is_set():
            if time.monotonic() >= next_recovery:
                next_recovery = time.monotonic() + 30
                try:
                    recover_saved_regular()
                except (OSError, RuntimeError, ValueError, sqlite3.Error):
                    pass
            try:
                service = get_service()
                if service and service.bot.bound():
                    service.bot.start()
                    service.tick()
                    service.notify_if_due()
                    service.sync_menu()
            except Exception:
                pass  # Telegram availability must not block the web workspace.
            stop.wait(2)

    thread = Thread(target=loop, name="ace-studio-telegram", daemon=True)
    thread.start()

    def close():
        stop.set()
        thread.join(timeout=1)
        stop_service()

    return close
