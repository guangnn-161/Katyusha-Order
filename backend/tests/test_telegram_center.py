"""Private mailbox fixtures only. No BRAIN credentials or Telegram requests."""
from threading import Event
from unittest.mock import Mock
import pytest

from test_studio_telegram import fixture, click, OWNER, RECIPIENT
from app.memetic import studio_telegram as studio
from app.brain import engine
from app.core import jobs as registry
from app.modules import session


def send(ctl, text, update, user=RECIPIENT):
    ctl.bot.control().handle({"update_id":update, "message":{
        "from":{"id":user}, "chat":{"id":RECIPIENT,"type":"private"}, "text":text}})


def test_late_click_honors_challenge_deadline(tmp_path):
    ctl, login, resume, sent, now, _ = fixture(tmp_path)
    login.begin.return_value.update(expires_at=1540)
    ctl.offer()
    now[0]=1240
    click(ctl,sent,"Xác thực BRAIN",1)
    now[0]=1301
    click(ctl,sent,"Authenticated",2)
    assert login.complete.called and resume.called


def test_manual_feedback_and_identity(tmp_path,monkeypatch):
    monkeypatch.setattr(engine,"cached_user_profile",lambda:{"user_id":OWNER})
    ready=[False]
    ctl, login, _, sent, *_ = fixture(tmp_path, safe_to_renew=lambda _:ready[0])
    send(ctl,"/renew",1,user=20)
    assert not sent
    send(ctl,"/renew",2)
    assert sent and "đang" in sent[-1]["text"]
    ready[0]=True
    send(ctl,"/renew",3)
    assert "reply_markup" in sent[-1]
    send(ctl,"/renew",4)
    send(ctl,"/renew",4)
    assert len(sent)==3 and "thẻ" in sent[-1]["text"]
    assert not login.begin.called


def test_remind_after_expiry_but_not_cancel(tmp_path,monkeypatch):
    ctl, login, _, sent, now, epoch = fixture(tmp_path)
    ctl.bot.command("notifications",1,"enable",enabled=True)
    monkeypatch.setattr(engine,"cached_user_profile",lambda:{"user_id":OWNER})
    monkeypatch.setattr(engine,"ui_session_status",lambda:{"state":"expired"})
    monkeypatch.setattr(session,"status",lambda:None)
    ctl.notify_if_due()
    ctl.notify_if_due()
    assert len(sent)==1
    now[0]+=305
    ctl.tick()
    ctl.notify_if_due()
    assert len(sent)==2
    login.begin.return_value.update(expires_at=now[0]+300)
    click(ctl,sent,"Xác thực BRAIN",1)
    click(ctl,sent,"Hủy",2)
    n=len(sent)
    now[0]+=2000
    ctl.notify_if_due()
    assert len(sent)==n
    epoch[0]+=1
    ctl.notify_if_due()
    assert len(sent)==n+1


@pytest.mark.parametrize("kind",["super","super-adaptive","selection","super_suggest","simulate"])
def test_busy_blocks_renewal(tmp_path,monkeypatch,kind):
    from app.memetic import runtime
    mgr=registry.JobManager()
    mgr._jobs["a"]={"kind":kind,"status":"running","_super_owner":OWNER}
    mgr._cancels["a"]=Event()
    monkeypatch.setattr(mgr,"list_recent",lambda _:[])
    monkeypatch.setattr(registry,"jobs",mgr)
    monkeypatch.setattr(runtime,"regular_running",lambda:False)
    monkeypatch.setattr(studio,"grand_root",lambda:tmp_path)
    assert not studio._jobs_are_safe(OWNER)


def test_menu_commands_scope(tmp_path,monkeypatch):
    ctl,login,_,sent,*_=fixture(tmp_path)
    monkeypatch.setattr(engine,"cached_user_profile",lambda:{"user_id":OWNER})
    monkeypatch.setattr(engine,"ui_session_status",lambda:{"ok":True,"remaining":2400})
    monkeypatch.setattr(studio,"grand_root",lambda:tmp_path)
    for i,command in enumerate(["/start","/help","/jobs","/quota","/health","/status"]):
        send(ctl,command,i+1)
        assert len(sent)==i+1 and "ACE Studio" in sent[-1]["text"]
    assert "/renew" in sent[0]["text"] and "quota" in sent[3]["text"].lower()
    assert not login.begin.called
    bot=ctl.bot.control()
    bot.transport.call=Mock(return_value=True)
    ctl.sync_menu()
    ctl.sync_menu()
    bot.transport.call.assert_called_once()
    name,body=bot.transport.call.call_args.args
    assert name=="setMyCommands" and body["scope"]=={"type":"chat","chat_id":RECIPIENT}
    assert {v["command"] for v in body["commands"]}=={"status","jobs","renew","quota","health","help"}


def test_terminal_delivery_is_scoped_and_idempotent(tmp_path):
    ctl,_,_,sent,*_=fixture(tmp_path)
    ctl.bot.command("notifications",1,"off",enabled=False)
    def done(owner=OWNER):
        ctl.finished(owner,"simulate","abcdef123456","done",2,3)
    done()
    assert ctl.bot.flush() is None
    ctl.bot.command("notifications",2,"enable",enabled=True)
    done("other")
    assert ctl.bot.flush() is None
    done()
    done()
    assert ctl.bot.flush()=="ACKED"
    assert "Simulation" in sent[-1]["text"] and "2/3" in sent[-1]["text"]
    done()
    assert ctl.bot.flush() is None
    assert len(sent)==1

def test_real_job_manager_queues_partial_result_once(tmp_path,monkeypatch):
    from app.db import base
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    ctl,_,_,sent,*_=fixture(tmp_path)
    monkeypatch.setattr(studio,"_service",("fake",ctl))
    monkeypatch.setattr(studio.get_settings(),"telegram_enabled",True)
    monkeypatch.setattr(engine,"cached_user_profile",lambda:{"user_id":OWNER})
    db=create_engine(f"sqlite:///{tmp_path/'jobs.db'}")
    base.Base.metadata.create_all(db)
    monkeypatch.setattr(base,"SessionLocal",sessionmaker(bind=db))
    mgr=registry.JobManager()
    mgr._ready=True
    finished=Event()
    monkeypatch.setattr(mgr,"_prune_memory",finished.set)
    def fake(progress,stop):
        progress(done=1,total=2)
        return {"batches":[{"error":"private details"}]}
    mgr.submit("batch-queue",fake,local_only=True)
    assert finished.wait(5)
    assert ctl.bot.flush()=="ACKED"
    assert "Batch Queue" in sent[-1]["text"] and "lỗi" in sent[-1]["text"] and "private" not in str(sent)
    assert ctl.bot.flush() is None
    db.dispose()


def test_campaign_commit_not_rollback(tmp_path,monkeypatch):
    from app.regular_campaigns import models,events
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from datetime import datetime,timezone
    ctl,_,_,sent,*_=fixture(tmp_path)
    monkeypatch.setattr(studio,"_service",("fake",ctl))
    monkeypatch.setattr(studio.get_settings(),"telegram_enabled",True)
    db=create_engine("sqlite://")
    models.Base.metadata.create_all(db)
    for commit in [False,True]:
        with Session(db) as s:
            s.add(models.Campaign(id="test",region="TWN",revision=1,state="COMPLETED",owner=OWNER,draft={}))
            s.flush()
            events.record(s,"test","end",datetime.now(timezone.utc),step="campaign",status="COMPLETED")
            if commit:
                s.commit()
            else:
                s.rollback()
        assert ctl.bot.flush()==("ACKED" if commit else None)
    assert len(sent)==1 and "Orchestrator" in sent[0]["text"]
    db.dispose()


def test_memetic_failure_loop_is_bounded(tmp_path):
    from wqtool.katyusha_bridge.studio_events import repeated
    ctl,_,_,sent,now,_=fixture(tmp_path)
    def transition(kind,n):
        with ctl.bot.store.db(write=True) as db:
            db.execute("INSERT INTO kt_events(owner,binding_revision,run_id,ordinal,event_type,created) VALUES(?,1,'r',?,?,?)",
                       (OWNER,n,kind,now[0]))
            row=db.execute("SELECT * FROM kt_events ORDER BY transition_seq DESC LIMIT 1").fetchone()
            drop=repeated(db,row)
            db.execute("UPDATE kt_events SET state=? WHERE transition_seq=?",("VOID" if drop else "ACKED",row["transition_seq"]))
            return drop
    assert [transition(k,1) for k in ["error","resume","error","resume"]]==[False,False,True,True]
    assert not transition("auth",1)
    assert not transition("error",2)
    now[0]+=601
    assert not transition("error",2)

def test_other_account_not_exposed_and_no_auto_when_disabled(tmp_path,monkeypatch):
    ctl,login,_,sent,now,_=fixture(tmp_path)
    monkeypatch.setattr(engine,"cached_user_profile",lambda:{"user_id":"other"})
    monkeypatch.setattr(engine,"ui_session_status",lambda:{"state":"expired"})
    monkeypatch.setattr(session,"status",lambda:None)
    send(ctl,"/renew",1)
    assert "khác" in sent[0]["text"] and "reply_markup" not in sent[0]
    monkeypatch.setattr(engine,"cached_user_profile",lambda:{"user_id":OWNER})
    ctl.bot.command("notifications",1,"off",enabled=False)
    ctl.notify_if_due()
    assert len(sent)==1
    send(ctl,"/renew",2)
    assert "reply_markup" in sent[-1] and not login.begin.called


def test_orchestrator_count_and_active_guard(tmp_path,monkeypatch):
    import sqlite3
    from app.memetic import runtime
    ctl,_,_,sent,*_=fixture(tmp_path)
    monkeypatch.setattr(studio.get_settings(),"data_dir",tmp_path)
    monkeypatch.setattr(engine,"cached_user_profile",lambda:{"user_id":OWNER})
    monkeypatch.setattr(engine,"ui_session_status",lambda:{"ok":True,"remaining":3000})
    monkeypatch.setattr(runtime,"regular_running",lambda:False)
    monkeypatch.setattr(registry.jobs,"list_recent",lambda _:[])
    db=sqlite3.connect(studio.get_settings().db_path)
    db.executescript("CREATE TABLE regular_campaigns(owner TEXT,state TEXT);")
    db.executemany("INSERT INTO regular_campaigns VALUES(?,?)",[(OWNER,"RUNNING"),("other","RUNNING"),(OWNER,"COMPLETED")])
    db.commit()
    db.close()
    send(ctl,"/jobs",1)
    assert "Orchestrator · 1 đang chạy" in sent[0]["text"]
    assert not studio._jobs_are_safe(OWNER)

@pytest.mark.parametrize("kind",["simulate","evolution-study","super","super-adaptive","orchestrator"])
def test_all_labs_terminal_outbox(tmp_path,kind):
    ctl,_,_,sent,*_=fixture(tmp_path)
    ctl.finished(OWNER,kind,"jobid","error")
    assert ctl.bot.flush()=="ACKED"
    assert "Có lỗi" in sent[0]["text"]
    assert ctl.bot.flush() is None


def test_quota_zero_is_not_missing(tmp_path,monkeypatch):
    import sqlite3
    from app.memetic.gateway import _simulation_db
    ctl,*_=fixture(tmp_path)
    monkeypatch.setattr(studio,"grand_root",lambda:tmp_path)
    assert "Chưa có" in ctl.quota()
    db=sqlite3.connect(_simulation_db(tmp_path,OWNER))
    db.executescript("CREATE TABLE throttle(singleton INT,due REAL,remaining TEXT);INSERT INTO throttle VALUES(1,0,'0');")
    db.close()
    assert "Còn 0" in ctl.quota()
