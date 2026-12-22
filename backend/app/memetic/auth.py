"""One login coordinator for the web and the owner's Telegram cards.

Only the dedicated login response and the authenticated in-memory pipe can carry
a valid challenge. Regular and Telegram status endpoints never see that link.
"""

from dataclasses import dataclass, field
from threading import RLock
import time
from uuid import uuid4

LOCK = RLock()


def safe_url(value):
    from .runtime import grand_order

    grand_order()
    from wqtool.client import persona_url

    if not isinstance(value, str) or not value.startswith("https://") or any(ord(c) < 33 for c in value):
        raise ValueError
    return persona_url(value)


@dataclass
class Challenge:
    owner: str
    run_id: str
    session_epoch: int
    auth_id: str = field(default_factory=lambda: uuid4().hex)
    revision: int = 0
    scope: str = "live"
    expires_at: float = 0
    status: str = "web"
    link: str | None = field(default=None, repr=False)
    binding_revision: int | None = None


class Coordinator:
    def __init__(self, owner, run_id, epoch, login, waiting, transition, send, clock=time.time, *, studio=False):
        self.owner, self.rid, self.epoch = owner, run_id, epoch
        self.login, self.waiting, self.transition, self.send = login, waiting, transition, send
        self.clock = clock
        self.studio = studio
        self.challenge = None
        self.closed = False
        self.due = 0
        self.attempts = 0
        self.window = 0

    def clear(self):
        ch = self.challenge
        self.challenge = None
        if ch and ch.link:
            self.login.discard(ch.link)
            ch.link = None

    def expire(self):
        with LOCK:
            if self.challenge and self.challenge.expires_at <= self.clock():
                self.clear()

    def revoke(self):
        with LOCK:
            self.closed = True
            self.clear()

    def _show(self, ch, phase):
        ch.status = phase
        ch.revision += 1
        self.challenge = ch
        try:
            self.send(
                dict(
                    run_id=self.rid,
                    auth_id=ch.auth_id,
                    revision=ch.revision,
                    phase=phase,
                    expires_at=ch.expires_at,
                    binding_revision=ch.binding_revision,
                    link=ch.link if phase == "pending" else None,
                )
            )
        except Exception:
            pass  # Web remains authoritative even when the bot is unavailable.

    def _finish(self, account, remaining=0):
        if not account:
            return False
        if self.owner != account or self.closed or not self.waiting():
            self.revoke()
            return False
        self.clear()
        self.closed = True
        if remaining and isinstance(self.login, StudioLogin):
            from app.brain import engine

            engine.accept_authenticated_session(remaining, renewed=True)
        return bool(self.transition("resume"))

    def action(self, action, *, card=None, email=None, password=None):
        with LOCK:
            ch = self.challenge
            now = self.clock()
            denied = {
                "state": "error",
                "message": "Yêu cầu đã hết hạn hoặc khác phiên. Kiểm tra lại trên Katyusha.",
            }
            if self.closed or not self.waiting():
                self.revoke()
                return denied
            if card:
                if (
                    card["run_id"] != self.rid
                    or card["expires_at"] <= now
                    or card["operation"] != action
                    or (
                        action != "begin"
                        and (
                            not ch
                            or ch.auth_id != card["auth_id"]
                            or ch.revision != card["revision"]
                            or ch.session_epoch != self.epoch
                        )
                    )
                ):
                    return denied
            if ch and ch.expires_at <= now:
                self.clear()
                ch = None
            if action != "begin" and not ch:
                return denied
            if ch and card and ch.auth_id == card["auth_id"]:
                ch.binding_revision = card["binding_revision"]
            if action == "cancel":
                if self.studio:
                    self.revoke()
                    return {"state": "cancel"}
                self._show(ch, "cancel")
                return {"state": "cancel"}
            if action == "back" and ch.status == "cancel":
                self._show(ch, "pending" if ch.link else "web")
                return {"state": ch.status}
            if action == "stop":
                if ch.status != "cancel" or not card:
                    return denied
                self.revoke()
                return {"state": "stopped"} if self.transition("stop_new") else denied
            if action == "begin" and ch and ch.link:
                if not card:
                    return {"state": "biometrics", "url": ch.link}
                # After a lost response the owner can explicitly request a new card via /status.
                # Opening /status by itself never resends a link.
                if ch.status != "pending" or now < self.due:
                    return denied
                action = "resend"
            if action not in ("begin", "verify", "resend"):
                return denied
            if action == "verify" and (not ch.link or ch.status != "pending"):
                return denied
            if action == "resend" and ch.status != "pending":
                return denied
            if action in ("begin", "resend"):
                # Existing identity must be checked before opening a new login.
                who = self.login.restore()
                if who:
                    return {"state": "done"} if self._finish(who) else denied
                if now >= self.window:
                    self.window = now + 300
                    self.attempts = 0
                if now < self.due or self.attempts >= 3:
                    if card and ch:
                        self._show(ch, ch.status)
                    return {"state": "error", "message": "Đang chờ giới hạn xác thực. Hãy thử lại sau."}
                self.clear()
                ch = Challenge(
                    self.owner,
                    self.rid,
                    self.epoch,
                    expires_at=now + 300,
                    binding_revision=card.get("binding_revision") if card else None,
                )
                self.attempts += 1
                self.due = now + 30
                result = self.login.begin(email, password)
            else:
                if not self.login.current(ch.link):
                    self.clear()
                    return denied
                result = self.login.complete()
            self.due = max(self.due, now + max(0, int(result.get("retry_after", 0))))
            if not self.waiting() or self.closed:
                self.clear()
                return denied
            if result.get("state") == "done":
                if self._finish(self.login.restore(), result.get("remaining", 0)):
                    return {"state": "done", "remaining": result.get("remaining", 0)}
                self.clear()
                return denied
            if result.get("state") == "biometrics":
                try:
                    ch.link = safe_url(result.get("url"))
                    ch.expires_at = min(ch.expires_at, float(result.get("expires_at", ch.expires_at)))
                    if ch.expires_at <= self.clock():
                        raise ValueError
                except ValueError, TypeError:
                    self.login.discard(result.get("url"))
                    return denied
                self._show(ch, "pending")
                return {"state": "biometrics"} if card else {"state": "biometrics", "url": ch.link}
            if action == "verify" and result.get("state") == "pending":
                if card:
                    self._show(ch, "pending")
                return {"state": "pending", "message": "Hãy hoàn tất xác minh trên BRAIN."}
            self.clear()
            ch.link = None
            self._show(ch, "web")
            return {"state": "error", "message": "Mở đăng nhập Katyusha và kiểm tra tài khoản."}


class StudioLogin:
    def restore(self):
        from .identity import verified_session

        try:
            return verified_session()[0].account
        except PermissionError, OSError:
            return None

    def begin(self, email, password):
        import session_manager as sm

        return sm.begin_login(email, password)

    def current(self, link):
        import session_manager as sm

        return bool(link and sm._pending.get("location") == link)

    def discard(self, link):
        import session_manager as sm

        with sm._login_lock:
            if sm._pending.get("location") == link:
                sm._pending.update(session=None, location=None)

    def complete(self):
        import session_manager as sm

        return sm.complete_login()


def waiting(rt, rid=None):
    from .runtime import grand_order

    if not rt or not rt.enabled or rt.offline:
        return None
    row = grand_order().katyusha_snapshot(rt.root, rt.scope.account, rid, summary=True)
    if row and row["controller"] == "katyusha" and row["status"] == "WAITING_AUTH":
        return row


def coordinator(rt):
    from . import runtime

    row = waiting(rt)
    if not row:
        if rt and rt.coordinator:
            rt.coordinator.revoke()
            rt.coordinator = None
        return None
    rid = row["run_id"]
    if rt.coordinator and rt.coordinator.rid == rid and not rt.coordinator.closed:
        rt.coordinator.expire()
        return rt.coordinator
    if rt.coordinator:
        rt.coordinator.revoke()

    def current():
        return runtime._runtime is rt and waiting(rt, rid) is not None

    def transition(action):
        snap = waiting(rt, rid)
        if not snap or not current():
            return False
        # New credentials never go through the suspended simulation gateway.
        if action == "resume":
            target = runtime.current_runtime()
            if (
                target.scope.account != rt.scope.account
                or target.scope.windows_user != rt.scope.windows_user
            ):
                return False
            reply = target.call(
                "control",
                dict(
                    run_id=rid,
                    command_id=uuid4().hex,
                    expected_revision=snap["control_revision"],
                    action="resume",
                ),
            )
        else:
            reply = rt.peer.call(
                "control",
                dict(
                    run_id=rid,
                    command_id=uuid4().hex,
                    expected_revision=snap["control_revision"],
                    action="stop_new",
                ),
            )
        return "failure" not in reply

    def send(card):
        rt.telegram({"op": "card", "card": card})

    rt.coordinator = Coordinator(
        rt.scope.account, rid, rt.scope.session_epoch, StudioLogin(), current, transition, send
    )
    return rt.coordinator


def tick(rt):
    """Only request user actions for an already suspended run. Never initiate login on timeout."""
    if rt.offline or not rt.enabled or rt.monitor_stop.is_set():
        return
    from . import runtime

    with LOCK:
        if runtime._runtime is not rt or rt.monitor_stop.is_set():
            return
        try:
            unchanged = rt.current_scope() == (rt.scope.account, rt.scope.session_epoch)
        except OSError:
            unchanged = False
        if not unchanged:
            runtime.suspend_regular()
            return
        flow = coordinator(rt)
        if not flow:
            return
        if not rt.revoked.is_set():
            rt.suspend()
        from .studio_telegram import current_web_flow
        if current_web_flow():
            return  # One global biometric challenge can own the Studio session at a time.
        card = rt.telegram({"op": "next"})
        if not card.get("operation"):
            return
        if card["operation"] in ("begin", "resend"):
            from app.core.jobs import jobs

            if any(j.get("status") == "running" for j in jobs.list_recent(200)):
                return
        flow.action(card["operation"], card=card)


def web_login(action, email=None, password=None):
    from . import runtime
    from app.brain import engine

    with LOCK:
        from .studio_telegram import current_web_flow
        studio = current_web_flow()
        if studio:
            if action == "verify" or (action == "begin" and not email and not password):
                return studio.flow.action(action)
            studio.revoke()
        rt = runtime._runtime
        flow = coordinator(rt)
        if flow:
            result = flow.action(action, email=email, password=password)
        else:
            runtime.suspend_regular()
            login = StudioLogin()
            result = login.begin(email, password) if action == "begin" else login.complete()
            if result.get("state") == "biometrics":
                try:
                    safe_url(result.get("url"))
                except ValueError, TypeError:
                    login.discard(result.get("url"))
                    return {"state": "error", "message": "Địa chỉ xác minh không hợp lệ."}
        if not flow and result.get("state") == "done" and result.get("remaining"):
            engine.accept_authenticated_session(result["remaining"])
        return result
