"""Durable, account-scoped background checks for the web dashboard."""
import json
import logging
import math
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event, Lock, Thread
from time import time

from filelock import FileLock, Timeout
from requests import RequestException
from wqb_sub.vault import VaultError

from .client import RunnerAuth, SessionGone, api_url
from uuid import uuid4
from .qualification import INFORMATIONAL, REQUIRED
from .run_service import (
    brain_session_vault,
    fingerprint,
    private_vault,
    telegram_pending,
)
from .simulation_queue import IDENTIFIER, account_path, delay_header

CHECK_INTERVAL = 5
CORRELATION_ERROR_INTERVAL = 30
MAX_ATTEMPTS = 3
CORRELATIONS = ("SELF_CORRELATION", "PROD_CORRELATION")
RECHECK_ACCEPTED = frozenset({"PASS", "WARNING"})
RECHECK_WAITING = frozenset({"PENDING", "ERROR"})
RESULTS = RECHECK_ACCEPTED | RECHECK_WAITING | {"FAIL"}
LOG = logging.getLogger(__name__)


def has_correlation_value(check):
    value = check.get("value")
    return (check.get("result") not in {"ERROR", "PENDING"} and type(value) in (int, float)
            and math.isfinite(value))


def correlation_only(checks, notes=()):
    states = {name: check.get("result") for name, check in checks.items()}
    required = REQUIRED.difference(CORRELATIONS)
    if "LOW_2Y_SHARPE" not in states and "IS_LADDER_SHARPE" in states:
        required = (required - {"LOW_2Y_SHARPE"}) | {"IS_LADDER_SHARPE"}
    assessed = required | (states.keys() - INFORMATIONAL).difference(CORRELATIONS)
    if isinstance(notes, (list, tuple)):
        recorded = {str(note).split("(", 1)[0] for note in notes}
        assessed |= recorded.difference(CORRELATIONS)
    corr = {states.get(name) for name in CORRELATIONS}
    return (corr <= RECHECK_ACCEPTED | RECHECK_WAITING and bool(corr & RECHECK_WAITING)
            and all(states.get(name) in RECHECK_ACCEPTED for name in assessed))


def has_failed_gate(checks):
    return any(check.get("result") == "FAIL" for name, check in checks.items() if name not in INFORMATIONAL)


def classify(response, now):
    """Return item state, its checks, retry delay, and whether BRAIN throttled the account."""
    code = response.status_code
    retry = delay_header(response.headers.get("Retry-After"), now)
    if code in (401, 403):
        raise SessionGone("Vui lòng xác thực lại phiên BRAIN.", status=code)
    if code == 429 or code >= 500:
        return "PENDING", {}, max(retry, 60), True
    if code == 404:
        return "UNAVAILABLE", {}, 0, False
    if code not in (200, 202, 204):
        return "ERROR", {}, max(retry, 300), False
    if retry or code != 200:
        return "PENDING", {}, max(retry, 60), False
    try:
        body = response.json()
    except ValueError:
        return "PENDING", {}, 60, False
    metrics = body.get("is") if isinstance(body, dict) else None
    raw = metrics.get("checks") if isinstance(metrics, dict) else None
    checks = {}
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name, result, number = item.get("name"), item.get("result"), item.get("value")
            if not isinstance(name, str) or not name.isascii() or not name.replace("_", "").isalnum():
                continue
            if not isinstance(result, str) or result not in RESULTS:
                continue
            if name in checks:
                checks[name] = {"result": "ERROR"}
            else:
                checks[name] = {"result": result}
                if type(number) in (int, float) and math.isfinite(number):
                    checks[name]["value"] = number
    correlation_states = {checks.get(name, {}).get("result") for name in CORRELATIONS}
    if "ERROR" in correlation_states:
        return "ERROR", checks, 300, False
    if not all(has_correlation_value(checks.get(name, {})) for name in CORRELATIONS):
        return "PENDING", checks, 60, False
    return "CHECKED", checks, 0, False


class AlphaRecheck:
    def __init__(self, project, root, account, *, clock=time, remote=None, eligible=None):
        self.remote, self.eligible = remote,eligible
        self.project, self.root, self.account = project, root, account
        key = account_path(root, account).stem.removeprefix("simulation_")
        self.path = Path(root) / f"alpha_recheck_{key}.sqlite"
        self.worker_lock = FileLock(str(self.path.with_suffix(".lock")), timeout=0)
        self.review_lock = FileLock(str(Path(root) / f"daily_submit_{fingerprint(account)[:16]}.lock"), timeout=0)
        self.clock = clock
        self.wake = Event()
        self.shutdown = Event()
        self.thread = None
        self.control_lock = Lock()

    @contextmanager
    def db(self, *, write=False):
        location = self.path.resolve().as_uri() + ("?mode=rwc" if write else "?mode=ro")
        with closing(sqlite3.connect(location, uri=True, timeout=3)) as connection, connection:
            connection.row_factory = sqlite3.Row
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection

    def snapshot(self):
        if not self.path.is_file():
            return {"status": "IDLE", "total": 0, "counts": {}}
        with self.db() as db:
            status = db.execute("SELECT status, due, note FROM job WHERE id=1").fetchone()
            counts = {row["outcome"]: row["total"] for row in db.execute(
                "SELECT outcome, count(*) AS total FROM queue GROUP BY outcome")}
        view = dict(status) if status else {"status": "IDLE"}
        if view["status"] == "RUNNING" and not (self.thread and self.thread.is_alive()):
            view["status"] = "INTERRUPTED"
        return {**view, "counts": counts, "total": sum(counts.values()) - counts.get("SKIPPED", 0)}

    def evidence(self):
        if not self.path.is_file():
            return {}
        with self.db() as db:
            return {row["alpha_id"]: (row["outcome"], json.loads(row["checks"])) for row in db.execute(
                "SELECT alpha_id,outcome,checks FROM evidence")}

    @staticmethod
    def binding(db):
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='katyusha_plan'").fetchone():
            saved=db.execute("SELECT body FROM katyusha_plan WHERE id=1").fetchone()
            if saved:
                return json.loads(saved[0])

    def start(self, ids, *, plan=None):
        if (self.remote is None) != (plan is None):
            raise ValueError("Recheck controller mismatch")
        ids = tuple(dict.fromkeys(aid for aid in ids if isinstance(aid, str) and IDENTIFIER.fullmatch(aid)))
        if not ids:
            raise ValueError("Kho hiện chưa có Alpha ID hợp lệ của tài khoản.")
        with self.control_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Only the owner of the worker lock may replace the existing queue.
            with self.worker_lock, self.db(write=True) as db:
                db.execute("CREATE TABLE IF NOT EXISTS job (id INTEGER PRIMARY KEY, status TEXT, due REAL, note TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS queue (alpha_id TEXT PRIMARY KEY, due REAL NOT NULL DEFAULT 0, "
                           "attempts INTEGER NOT NULL DEFAULT 0, outcome TEXT NOT NULL DEFAULT 'QUEUED')")
                db.execute("CREATE INDEX IF NOT EXISTS queue_due ON queue(outcome,due)")
                db.execute("CREATE TABLE IF NOT EXISTS evidence (alpha_id TEXT PRIMARY KEY, outcome TEXT, checks TEXT)")
                old = db.execute("SELECT status,due FROM job WHERE id=1").fetchone()
                if old and old["status"] != "DONE":
                    raise ValueError("Đã có đợt recheck. Dùng Tiếp tục thay vì tạo lại hàng đợi.")
                db.execute("CREATE TABLE IF NOT EXISTS katyusha_plan(id INTEGER PRIMARY KEY, body TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS katyusha_recheck_commands("
                           "plan_id TEXT, command_id TEXT, action TEXT, PRIMARY KEY(plan_id,command_id))")
                db.execute("DELETE FROM katyusha_plan")
                if plan:
                    if self.account != plan["owner"] or list(ids)!=plan["sorted_alpha_ids"]:
                        raise ValueError("Mismatched recheck plan")
                    db.execute("INSERT INTO katyusha_plan VALUES(1,?)",(json.dumps(plan),))
                db.execute("DELETE FROM queue")
                db.executemany("INSERT INTO queue(alpha_id) VALUES (?)", ((aid,) for aid in ids))
                db.execute("INSERT OR REPLACE INTO job VALUES (1,'RUNNING',?,'')", (old["due"] if old else 0,))
            self._start_worker()

    def pause(self):
        if self.path.is_file():
            with self.db(write=True) as db:
                if self.binding(db):
                    raise ValueError("Dùng Katyusha để tạm dừng.")
                db.execute("UPDATE job SET status='PAUSED',note='' WHERE id=1 AND status='RUNNING'")
            self.wake.set()

    def resume(self, eligible_ids=None):
        with self.control_lock:
            if not self.path.is_file():
                raise ValueError("Chưa có lượt recheck để tiếp tục.")
            with self.db(write=True) as db:
                if self.binding(db):
                    raise ValueError("Dùng Katyusha để tiếp tục.")
                changed = db.execute("UPDATE job SET status='RUNNING',note='' WHERE id=1 AND status != 'DONE'").rowcount
                if not changed:
                    raise ValueError("Đợt recheck này đã xong.")
                if eligible_ids is not None:
                    self._sync_scope(db, eligible_ids)
            self._start_worker()
            self.wake.set()

    @staticmethod
    def _sync_scope(db, eligible_ids):
        eligible = set(eligible_ids)
        rows = db.execute("SELECT alpha_id,outcome FROM queue WHERE outcome IN ('QUEUED','SKIPPED')").fetchall()
        changes = []
        for row in rows:
            desired = "QUEUED" if row["alpha_id"] in eligible else "SKIPPED"
            if desired != row["outcome"]:
                changes.append((desired, row["alpha_id"]))
        return db.executemany("UPDATE queue SET outcome=? WHERE alpha_id=?", changes).rowcount

    def update_paused_scope(self, eligible_ids):
        """Refresh scope in both directions without starting the paused worker."""
        if not self.path.is_file():
            return 0
        with self.control_lock, self.db(write=True) as db:
            job = db.execute("SELECT status FROM job WHERE id=1").fetchone()
            if not job or job["status"] != "PAUSED" or self.binding(db):
                return 0
            return self._sync_scope(db, eligible_ids)

    def close(self):
        self.shutdown.set()
        self.wake.set()

    def _start_worker(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = Thread(target=self._work, name="memetic-recheck", daemon=True)
        self.thread.start()

    def _next(self):
        with self.db() as db:
            job = db.execute("SELECT status,due FROM job WHERE id=1").fetchone()
            item = db.execute("SELECT alpha_id,due,attempts FROM queue WHERE outcome='QUEUED' "
                              "ORDER BY due,rowid LIMIT 1").fetchone()
        return job, item

    def _set_delay(self, due, note):
        with self.db(write=True) as db:
            db.execute("UPDATE job SET due=?,note=? WHERE id=1 AND status='RUNNING'", (due, note))

    def _record(self, item, outcome, checks, retry):
        now = self.clock()
        attempts = item["attempts"] + 1
        correlation_error = any(checks.get(name, {}).get("result") == "ERROR" for name in CORRELATIONS)
        interval = CORRELATION_ERROR_INTERVAL if correlation_error else CHECK_INTERVAL
        note = "Self Corr hoặc Prod Corr báo lỗi. Đang giãn nhịp kiểm tra." if correlation_error else ""
        with self.db(write=True) as db:
            old = db.execute("SELECT checks FROM evidence WHERE alpha_id=?", (item["alpha_id"],)).fetchone()
            saved = json.loads(old["checks"]) if old else {}
            checks = {**saved, **checks}
            for name in CORRELATIONS:
                known = saved.get(name, {})
                observed = checks.get(name, {})
                if (has_correlation_value(known) and not has_correlation_value(observed)
                        and observed.get("result") != "FAIL"):
                    checks[name] = known
            if all(has_correlation_value(checks.get(name, {})) for name in CORRELATIONS):
                outcome, retry = "CHECKED", 0
            elif has_failed_gate(checks):
                outcome, retry = "DISQUALIFIED", 0
            queued = bool(retry and attempts < MAX_ATTEMPTS)
            db.execute("INSERT OR REPLACE INTO evidence VALUES (?,?,?)",
                       (item["alpha_id"], outcome, json.dumps(checks, allow_nan=False)))
            db.execute("UPDATE queue SET attempts=?,due=?,outcome=? WHERE alpha_id=?",
                       (attempts, now + retry, "QUEUED" if queued else outcome, item["alpha_id"]))
            db.execute("UPDATE job SET due=?,note=? WHERE id=1", (now + interval, note))

    def _wait(self, seconds):
        self.wake.wait(min(seconds, 30))
        self.wake.clear()

    def _work(self):
        auth = None
        try:
            with self.worker_lock:
                with self.db() as db:
                    binding = self.binding(db)
                    if bool(binding) != (self.remote is not None) or (binding and binding["owner"]!=self.account):
                        return
                while not self.shutdown.is_set():
                    job, item = self._next()
                    if not job or job["status"] not in {"RUNNING", "PAUSED"}:
                        return
                    if job["status"] == "PAUSED":
                        self._wait(30)
                        continue
                    if not item:
                        with self.db(write=True) as db:
                            db.execute("UPDATE job SET status='DONE',note='' WHERE id=1 AND status='RUNNING'")
                        return
                    remaining = max(job["due"], item["due"]) - self.clock()
                    if remaining > 0:
                        self._wait(remaining)
                        continue
                    if telegram_pending(self.root, self.account):
                        self._set_delay(self.clock() + 60, "Nhường tài khoản cho ca Memetic đang giữ quyền chạy.")
                        continue
                    try:
                        with self.review_lock:
                            if self.remote is not None:
                                # This branch never reads the standalone vault or authenticates.
                                baseline = self.eligible(item["alpha_id"], binding)
                                if not baseline:
                                    with self.db(write=True) as db:
                                        db.execute("UPDATE queue SET outcome='SKIPPED' WHERE alpha_id=?", (item["alpha_id"],))
                                    continue
                                if self.shutdown.is_set() or self._next()[0]["status"]!="RUNNING":
                                    continue
                                if telegram_pending(self.root,self.account):
                                    self._set_delay(self.clock()+60, "Nhường lượt cho ca đang chạy.")
                                    continue
                                response=self.remote.recheck(item["alpha_id"])
                            elif auth is None or auth.session is None:
                                if auth is None:
                                    from app.brain.engine import ace

                                    auth = RunnerAuth(ace, self.account,
                                                      brain_session_vault(self.account),
                                                      fallback_dirs=(private_vault("brain").state_dir,))
                                outcome, delay = auth.restore()
                                if outcome == "rate":
                                    self._set_delay(self.clock() + max(delay, 60), "BRAIN đang yêu cầu chờ.")
                                    continue
                                if outcome != "verified":
                                    raise SessionGone("Chưa có phiên BRAIN hợp lệ.")
                            if self.remote is None:
                                response = auth.session.get(api_url(f"/alphas/{item['alpha_id']}/check"),
                                                            timeout=12, allow_redirects=False)
                        outcome, checks, retry, global_wait = classify(response, self.clock())
                    except Timeout:
                        self._set_delay(self.clock() + 60, "Nhường lượt cho tác vụ rà soát BRAIN hiện hữu.")
                        continue
                    except RequestException:
                        self._set_delay(self.clock() + 60, "Kết nối BRAIN gián đoạn. Hàng đợi đã lưu.")
                        continue
                    if global_wait:
                        self._set_delay(self.clock() + retry, "BRAIN đang yêu cầu giảm nhịp kiểm tra.")
                        continue
                    if self.remote is not None:
                        # GET check may return only the correlation still being calculated.
                        for name in CORRELATIONS:
                            if (has_correlation_value(baseline.get(name, {}))
                                    and not has_correlation_value(checks.get(name, {}))
                                    and checks.get(name, {}).get("result") != "FAIL"):
                                checks[name] = baseline[name]
                    self._record(item, outcome, checks, retry)
        except Timeout:
            return
        except (SessionGone, VaultError):
            self._pause_after_error("WAITING_AUTH", "Mở Chạy alpha để xác thực BRAIN, rồi quay lại Tiếp tục recheck.")
        except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError) as error:
            LOG.warning("Recheck worker paused (%s)", type(error).__name__)
            self._pause_after_error("PAUSED", "Recheck bị gián đoạn. Có thể tiếp tục từ hàng đợi đã lưu.")
        finally:
            if auth is not None:
                auth.clear()

    def _pause_after_error(self, status, message):
        try:
            with self.db(write=True) as db:
                db.execute("UPDATE job SET status=?,note=? WHERE id=1 AND status='RUNNING'", (status, message))
        except sqlite3.Error:
            LOG.warning("Recheck status could not be saved")

class RecheckService:
    """Seal a filtered, owner-specific list. Only an explicit confirmation may start its worker."""
    def __init__(self, root, client, *, clock=time, reader=None):
        from .result_reader import RegularResults
        self.owner,self.clock=client.account,clock
        self.reader=reader or RegularResults(root,self.owner)
        self.job=AlphaRecheck(None,root,self.owner,clock=clock,remote=client,eligible=self._eligible)
        self.previews={}

    def _eligible(self, aid, plan):
        if aid not in plan["sorted_alpha_ids"]:
            return None
        with self.reader.lock:
            if aid not in self.reader.eligible(plan["filters"]):
                return None
            return next((r["checks"] for r in self.reader.rows
                         if r["alpha_id"]==aid and r["eligible"]), None)

    def preview(self, filters):
        ids,revision=self.reader.scope(filters)
        plan=dict(owner=self.owner,filters=filters,sorted_alpha_ids=ids,evidence_revision=revision,
                  preview_id=uuid4().hex,expires_at=self.clock()+300)
        plan["digest"]=fingerprint(json.dumps(plan,sort_keys=True))
        self.previews={k:v for k,v in list(self.previews.items())[-31:] if v["expires_at"]>self.clock()}
        self.previews[plan["preview_id"]]=plan
        return {**{k:v for k,v in plan.items() if k not in ("owner","filters")},"count":len(ids)}

    def confirm(self,preview_id,digest):
        if self.job.path.is_file():
            with self.job.db() as db:
                old=self.job.binding(db)
            if old and old["owner"]==self.owner and old["preview_id"]==preview_id and old["digest"]==digest:
                return self.status(preview_id)
        plan=self.previews.get(preview_id)
        if not plan or plan["digest"]!=digest or self.clock()>=plan["expires_at"]:
            raise ValueError("Expired or changed preview")
        if self.reader.scope(plan["filters"])!=(plan["sorted_alpha_ids"],plan["evidence_revision"]):
            raise ValueError("Changed evidence")
        self.job.start(plan["sorted_alpha_ids"],plan=plan)
        self.previews.pop(preview_id,None)
        return self.status(preview_id)

    def status(self, plan_id):
        if not self.job.path.exists():
            if plan_id=="current":
                return {"status":"IDLE"}
            raise LookupError
        with self.job.db() as db:
            plan=self.job.binding(db)
            if not plan or plan["owner"]!=self.owner or plan_id not in ("current",plan["preview_id"]):
                if plan_id=="current":
                    return {"status":"IDLE"}
                raise LookupError
            rows=db.execute("SELECT alpha_id,attempts,due,outcome FROM queue").fetchall()
        state=self.job.snapshot()
        checked=sum(r["attempts"]>0 for r in rows)
        resolved=sum(r["outcome"]=="CHECKED" for r in rows)
        due=min((r["due"] for r in rows if r["outcome"]=="QUEUED"),default=0)
        return dict(**{**state,"due":max(due,state.get("due",0))},id=plan["preview_id"],
                    attempts=sum(r["attempts"] for r in rows),checked=checked,with_values=resolved,
                    missing=max(0,state["total"]-resolved),evidence_revision=plan["evidence_revision"])

    def command(self,plan_id,action,command_id):
        if action not in ("pause","resume") or not command_id or not self.job.path.exists():
            raise ValueError
        with self.job.control_lock, self.job.db(write=True) as db:
            plan=self.job.binding(db)
            if not plan or plan["owner"]!=self.owner or plan_id!=plan["preview_id"]:
                raise LookupError
            prior=db.execute("SELECT action FROM katyusha_recheck_commands WHERE plan_id=? AND command_id=?",
                             (plan_id,command_id)).fetchone()
            if prior:
                if prior[0]!=action:
                    raise ValueError("Reused command")
            else:
                db.execute("INSERT INTO katyusha_recheck_commands VALUES(?,?,?)",(plan_id,command_id,action))
                state="PAUSED" if action=="pause" else "RUNNING"
                if not db.execute("UPDATE job SET status=?,note='' WHERE id=1 AND status!='DONE'",(state,)).rowcount:
                    raise ValueError("Completed plan")
        if not prior:
            if action=="resume":
                self.job._start_worker()
            self.job.wake.set()
        return self.status(plan_id)
