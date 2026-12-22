"""The app-wide Telegram flow works with no Regular run and one private recipient."""
from types import SimpleNamespace
from unittest.mock import Mock

from app.memetic.studio_telegram import StudioTelegram
from wqtool.katyusha_bridge.telegram import BotService
from wqtool.run_service import RunStore

OWNER = "fixture-owner-a"
LINK = "https://api.worldquantbrain.com/authentication/fixture"
RECIPIENT = 719


def fixture(tmp_path, **options):
    now = [1000.0]
    store = RunStore(tmp_path, clock=lambda: now[0])
    config = dict(version=1, account=OWNER, user=RECIPIENT, chat=RECIPIENT, token="739:offline_only")
    sent = []

    class Transport:
        def __init__(self, token):
            pass

        def call(self, method, body):
            if method == "answerCallbackQuery":
                return True
            assert method == "sendMessage"
            sent.append(body)
            return {"message_id": len(sent)}

    bot = BotService(store, OWNER, source=lambda: (tmp_path, config), transport=Transport)
    bot.command("link", 0, "bind")
    login = Mock()
    login.restore.side_effect = [None, OWNER]
    login.begin.return_value = {"state": "biometrics", "url": LINK, "expires_at": 1250}
    login.current.return_value = True
    login.complete.return_value = {"state": "done", "remaining": 3600}
    epoch = [7]
    resume = Mock(return_value=True)
    ctl = StudioTelegram(bot, login=login, clock=lambda: now[0], session_epoch=lambda: epoch[0],
                         safe_to_renew=options.get("safe_to_renew", lambda _: True), resume=resume)
    return ctl, login, resume, sent, now, epoch


def click(ctl, sent, label, update, *, message_id=None, user=RECIPIENT):
    rows = sent[-1]["reply_markup"]["inline_keyboard"]
    code = next(b["callback_data"] for row in rows for b in row if b["text"] == label)
    ctl.bot.control().handle({"update_id": update, "callback_query": {
        "id": str(update), "from": {"id": user}, "data": code,
        "message": {"message_id": message_id if message_id is not None else len(sent),
                    "chat": {"id": RECIPIENT, "type": "private"}},
    }})
    ctl.tick()


def test_telegram_renews_global_session_without_a_run(tmp_path):
    ctl, login, resume, sent, now, epoch = fixture(tmp_path)
    assert ctl.bot.store.current(OWNER) is None
    assert ctl.offer() == {"state": "sent"}
    assert ctl.offer() == {"state": "pending"}
    click(ctl, sent, "Xác thực BRAIN", 1, user=RECIPIENT + 1)
    click(ctl, sent, "Xác thực BRAIN", 2, message_id=99)
    login.begin.assert_not_called()
    click(ctl, sent, "Xác thực BRAIN", 3)
    login.begin.assert_called_once_with(None, None)
    assert sent[-1]["protect_content"]
    assert sent[-1]["reply_markup"]["inline_keyboard"][0][0]["url"] == LINK
    with ctl.bot.store.db() as db:
        assert all(LINK not in str(tuple(row)) for row in db.execute("SELECT * FROM kt_actions"))
    click(ctl, sent, "Authenticated", 4)
    login.complete.assert_called_once()
    resume.assert_called_once_with("resume")
    assert ctl.bot.store.current(OWNER) is None
    assert ctl.flow is None


def test_resend_cancel_and_stale_epoch_keep_existing_runs_untouched(tmp_path):
    ctl, login, resume, sent, now, epoch = fixture(tmp_path)
    login.restore.side_effect = None
    login.restore.return_value = None
    assert ctl.offer()["state"] == "sent"
    click(ctl, sent, "Xác thực BRAIN", 1)
    now[0] += 45
    click(ctl, sent, "Gửi lại", 2)
    assert login.begin.call_count == 2
    click(ctl, sent, "Hủy", 3)
    assert ctl.flow is None
    assert ctl.offer()["state"] == "sent"
    click(ctl, sent, "Xác thực BRAIN", 4)
    epoch[0] += 1
    click(ctl, sent, "Authenticated", 5)
    login.complete.assert_not_called()
    resume.assert_not_called()
    assert ctl.bot.store.current(OWNER) is None


def test_busy_native_job_blocks_studio_card(tmp_path):
    ctl, login, _, sent, _, _ = fixture(tmp_path, safe_to_renew=lambda _: False)
    assert ctl.offer()["state"] == "busy"
    assert sent == []
    login.begin.assert_not_called()


def test_status_shows_ace_and_current_work_without_history(tmp_path, monkeypatch):
    from dataclasses import asdict
    from threading import Event

    from app.brain import engine
    from app.core.jobs import JobManager, jobs
    from fixtures_020 import available, settings

    ctl, login, _, sent, _, _ = fixture(tmp_path)
    monkeypatch.setattr(engine, "ui_session_status", lambda: {"ok": True, "remaining": 3900})
    monkeypatch.setattr(engine, "cached_user_profile", lambda: {"user_id": OWNER})
    registry = JobManager()
    registry._jobs = {
        "e": {"kind": "evolution-study", "status": "running", "message": "private task contents"},
        "s": {"kind": "super-adaptive", "status": "cancelling", "_super_owner": OWNER},
        "other": {"kind": "super-adaptive", "status": "running", "_super_owner": "foreign"},
        "stale": {"kind": "simulate", "status": "running"},
    }
    registry._cancels = {key: Event() for key in ("e", "s", "other")}
    monkeypatch.setattr(jobs, "active_counts", registry.active_counts)
    store = ctl.bot.store
    previous = store.enqueue(OWNER, asdict(settings("legacy")), available())
    store.status(previous, "COMPLETED")
    active = store.enqueue(OWNER, asdict(settings("legacy")), available())
    store.status(active, "WAITING_AUTH")

    def request_status(update):
        ctl.bot.control().handle({"update_id": update, "message": {
            "from": {"id": RECIPIENT}, "chat": {"id": RECIPIENT, "type": "private"}, "text": "/status",
        }})
        return sent[-1]["text"]

    text = request_status(1)
    assert "ACE Studio · Trạng thái hệ thống" in text
    assert "BRAIN · Đã xác minh · còn 1 giờ 5 phút" in text
    assert "1 đang chạy · 1 đang dừng" in text
    assert "Evolution" in text and "SuperAlpha Adaptive" in text
    assert "Memetic · Chờ xác thực BRAIN · Chu kỳ 1 · Vòng 1/1" in text
    assert previous[:12] not in text and active[:12] not in text and "private task contents" not in text
    assert "reply_markup" not in sent[-1]

    store.status(active, "COMPLETED")
    assert "Memetic · Không có ca hoạt động" in request_status(2)
    assert previous[:12] not in sent[-1]["text"] and active[:12] not in sent[-1]["text"]
    login.begin.assert_not_called()


def test_old_history_button_cannot_retrieve_a_campaign(tmp_path):
    ctl, _, _, sent, _, _ = fixture(tmp_path)
    bot = ctl.bot.control()
    ctl.bot._send(bot, "Old menu", rid="old-id", buttons={"view:old-id": "Old run"}, scope="status")
    code = sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    click(ctl, sent, "Old run", 1)
    assert len(sent) == 1
    with ctl.bot.store.db(write=True) as db:
        row = db.execute("SELECT state FROM kt_actions WHERE code=?", (code,)).fetchone()
        assert row["state"] != "PENDING"
        db.execute("UPDATE kt_actions SET state='PENDING' WHERE code=?", (code,))
    assert ctl.bot._take(False) is None
    assert len(sent) == 1


def test_wrong_biometric_owner_is_rejected_before_session_save(monkeypatch):
    import session_manager as sm

    session = Mock()
    session.post.return_value = SimpleNamespace(status_code=201)
    session.get.return_value = SimpleNamespace(status_code=200, json=lambda: {"id": "other-account"})
    save = Mock()
    monkeypatch.setattr(sm, "_save_pkl", save)
    monkeypatch.setattr(sm, "_pending", {"session": session, "location": LINK,
                                         "expires_at": float("inf"), "expected_owner": OWNER})
    assert sm.complete_login()["state"] == "error"
    save.assert_not_called()


def test_studio_telegram_available_at_signed_out_landing(monkeypatch):
    from app.brain import engine
    from app.main import app
    from app.memetic import studio_telegram
    from fastapi.testclient import TestClient

    service = Mock()
    service.bot.status.return_value = {"linked": True}
    service.offer.return_value = {"state": "sent"}
    monkeypatch.setattr(studio_telegram, "get_service", lambda: service)
    monkeypatch.setattr(engine, "ui_session_status", lambda: {"ok": False, "state": "expired", "remaining": 0})
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/api/session/telegram/status").json() == {"available": True}
        url = "/api/session/telegram/renew"
        assert client.post(url, json={}).status_code == 403
        assert client.post(url, json={}, headers={"Origin": "http://localhost", "X-Memetic-Request": "1"}).json() == {
            "state": "sent"}
        assert client.get("/api/memetic/capabilities").status_code == 401
    service.offer.assert_called_once()

