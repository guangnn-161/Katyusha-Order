"""Account-bound Regular operations. Only the backend can touch the borrowed session."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Event
import time


API = "https://api.worldquantbrain.com"
_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
_SETTINGS = {"instrumentType", "region", "universe", "delay", "decay", "neutralization", "truncation",
             "pasteurization", "testPeriod", "unitHandling", "nanHandling", "language", "maxTrade",
             "visualization", "tradeWhen"}
_ARGS = {
    "brain.settings": set(), "brain.active": set(), "brain.operators": set(),
    "brain.datasets": {"region", "universe", "delay"},
    "brain.fields": {"region", "universe", "delay", "dataset"},
    "brain.payload": {"region", "universe", "delay", "expr", "neutralization", "decay"},
    "brain.post_group": {"group_id", "attempt", "payloads", "payload_digest"},
    "brain.alpha": {"identifier"}, "brain.pnl": {"identifier"},
    "brain.poll": {"kind", "identifier"}, "brain.pnl_status": {"identifier", "remaining"},
    "brain.check": {"identifier", "max_wait"}, "brain.recheck": {"identifier"},
    "brain.quality_preflight": {"phase", "profile", "payloads"},
    "brain.quality_refinements": {"phase", "profile"},
}


def _digest(obj):
    # Exact Grand Order canonical_json, including Unicode and the account string.
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _simulation_db(root, account):
    return Path(root) / f"simulation_{_digest(account)[:16]}.sqlite"


def _connect(path, mode="ro"):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=1))


def check_reservation(root, account, run_id, group_id, attempt, payload_digest):
    """Consume a committed queue intent exactly once, including across gateway restarts."""
    with _connect(Path(root) / "telegram_runs.sqlite", "rw") as db, db:
        db.execute("BEGIN IMMEDIATE")
        link = db.execute(
            "SELECT r.worker_id FROM katyusha_runs k JOIN runs u ON k.run_id=u.id "
            "JOIN rounds r ON u.id=r.run_id AND r.ordinal=u.completed+1 "
            "WHERE k.run_id=? AND k.controller='katyusha' AND k.owner=? AND u.account=k.owner "
            "AND u.status='RUNNING' AND r.complete=0 AND k.config_digest=u.digest "
            "AND k.schema_version=1 AND k.origin IN ('katyusha','grand_order')",
            (run_id, account),
        ).fetchone()
        if not link:
            return False
        with _connect(_simulation_db(root, account)) as sim:
            row = sim.execute(
                "SELECT profile,phase,payloads FROM groups WHERE id=? AND posts=? "
                "AND status='sending' AND receipt IS NULL AND accepted IS NULL", (group_id, attempt)
            ).fetchone()
        if not row or row[1].partition(":")[0] != link[0]:
            return False
        payloads = json.loads(row[2])
        if _digest(payloads) != payload_digest or _digest([row[0], row[1], payloads]) != group_id:
            return False
        return db.execute(
            "INSERT OR IGNORE INTO katyusha_attempts(run_id,group_id,attempt,payload_digest) VALUES(?,?,?,?)",
            (run_id, group_id, attempt, payload_digest),
        ).rowcount == 1


class NativeSubmission:
    """Record in-flight native Katyusha batches without storing formulas or credentials."""

    def __init__(self, directory, *, owner=None, legacy=(), unresolved=()):
        self.directory = directory
        self.blocked = Event()
        self.owner = owner
        self.legacy = set(legacy)
        self.unresolved = set(unresolved)

    def preflight(self, batch):
        if self.blocked.is_set():
            raise RuntimeError("Reconcile the previous Katyusha batch before sending more.")
        if self.unresolved:
            from app.simulation.receipts import identity
            if any(identity(p) in self.unresolved for p in batch):
                raise RuntimeError("Có cấu hình đang chờ đối soát BRAIN. Chưa gửi lô này.")
        if self.legacy:
            # Legacy markers only identify ordered groups. Detect a group even across
            # new batch boundaries. Never infer that a changed group is reconciled.
            parts = [json.dumps(p, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                allow_nan=False).encode() for p in batch]
            for start in range(len(parts)):
                prefix = hashlib.sha256(b"[")
                for idx in range(start, min(start + 10, len(parts))):
                    if idx != start:
                        prefix.update(b",")
                    prefix.update(parts[idx])
                    candidate = prefix.copy()
                    candidate.update(b"]")
                    if candidate.hexdigest() in self.legacy:
                        raise RuntimeError("Trùng nhóm cũ chưa có biên nhận BRAIN. Đã chặn gửi lại.")
        singles = {p.stem for p in self.directory.glob("*.unverified-single")}
        if singles and any(_digest([payload]) in singles for payload in batch):
            raise RuntimeError("This batch contains a Katyusha simulation whose BRAIN outcome is unverified.")

    def __call__(self, submit, session, batch, **kwargs):
        self.preflight(batch)
        self.directory.mkdir(parents=True, exist_ok=True)
        marker = self.directory / (_digest(batch) + ".pending")
        dispatch = kwargs.get("dispatch")
        if self.owner is not None:
            from app.simulation.receipts import Dispatch
            if not isinstance(dispatch, Dispatch) or dispatch.run.owner != self.owner:
                raise RuntimeError("Không khớp tài khoản lưu biên nhận mô phỏng.")
            with marker.open("xb") as stream:
                stream.write(dispatch.id.encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
        else:
            marker.touch(exist_ok=False)
        verified = False
        try:
            results = submit(session, batch, **kwargs)
            verified = len(results) == len(batch) and all(
                item.get("alpha_id") or item.get("error_kind") in ("child_rejected", "brain_batch_rejected", "duplicate_blocked")
                or (kwargs.get("dispatch") is not None and not kwargs["dispatch"].sent)
                for item in results
            )
            return results
        finally:
            if verified:
                marker.unlink()
            else:
                self.blocked.set()


def _reviewed_singleton(path):
    """Only a review of this exact legacy marker can authorize local quarantine."""
    if not re.fullmatch(r"[0-9a-f]{64}", path.stem) or path.is_symlink():
        return False
    try:
        review = json.loads(path.with_suffix(".quarantine-approved.json").read_text(encoding="utf-8"))
        original = path.stat()
        return (isinstance(review, dict) and review.get("outcome") == "unverified"
                and review.get("batch_size") == 1 and review.get("fingerprint") == path.stem
                and review.get("marker_mtime_ns") == original.st_mtime_ns and original.st_size == 0
                and not path.with_suffix(".unverified-single").exists())
    except (OSError, ValueError):
        return False


def _reviewed_group(path):
    """Per-marker operator approval, never an age-based or account-wide override."""
    review = path.with_suffix(".quarantine-approved.json")
    if (not re.fullmatch(r"[0-9a-f]{64}", path.stem) or path.is_symlink()
            or review.is_symlink() or not review.is_file()):
        return False
    try:
        data = json.loads(review.read_text(encoding="utf-8"))
        original = path.stat()
        return (isinstance(data, dict) and data.get("outcome") == "unverified"
                and data.get("scope") == "ordered-group-only" and "batch_size" not in data
                and data.get("fingerprint") == path.stem and original.st_size == 0
                and data.get("marker_mtime_ns") == original.st_mtime_ns)
    except (OSError, ValueError):
        return False


@contextmanager
def simulation_permit(root, account, *, resume_markers=(), receipted=False):
    """Use the same account file lock as Grand Order, even in Katyusha's separate venv."""
    if not account:
        raise RuntimeError("A verified BRAIN account is required.")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(account.encode()).hexdigest()[:16]
    with (root / f"account_{key}.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Another tool owns this BRAIN account.") from None
        directory = root / f"katyusha_native_{key}"
        pending = [path for path in directory.glob("*.pending") if path.name not in resume_markers]
        singles = [p for p in pending if _reviewed_singleton(p)]
        remaining = [p for p in pending if p not in singles]
        tracked = {}
        legacy = set()
        if receipted and remaining:
            from app.simulation.receipts import tracked_markers
            tracked = tracked_markers(account, remaining)
            legacy = {p.stem for p in remaining if _reviewed_group(p)}
        unknown = [p for p in remaining if p not in tracked and p.stem not in legacy]
        if unknown:
            raise RuntimeError("Pending Katyusha simulations require reconciliation. "
                               f"Còn {len(unknown)} nhóm chưa rõ kết quả. Chưa gửi lô mới lên BRAIN.")
        path = root / "telegram_runs.sqlite"
        if path.exists():
            with _connect(path) as db:
                if db.execute(
                    "SELECT 1 FROM runs WHERE account=? AND status IN ('READY','RUNNING','PAUSED','WAITING_AUTH')",
                    (account,),
                ).fetchone():
                    raise RuntimeError("A Grand Order run owns this account.")
        path = _simulation_db(root, account)
        if path.exists():
            with _connect(path) as db:
                has_deadlines = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='simulation_deadlines'"
                ).fetchone()
                query = "SELECT 1 FROM groups g WHERE status IN ('sending','polling','reconcile')"
                if has_deadlines:
                    query += (" AND NOT EXISTS (SELECT 1 FROM simulation_deadlines d WHERE d.group_id=g.id "
                              "AND d.remote_state IS NOT NULL AND g.receipt IS NOT NULL)")
                if db.execute(query).fetchone():
                    raise RuntimeError("Pending Grand Order simulations require reconciliation.")
        for marker, outstanding in tracked.items():
            if not outstanding:
                marker.unlink()  # All children of this exact dispatch have been resolved.
        for path in singles:
            path.rename(path.with_suffix(".unverified-single"))
        # The lock is process-owned. No SQLite transactions are open during network I/O.
        yield NativeSubmission(directory, owner=account if receipted else None, legacy=legacy,
                               unresolved=set().union(*tracked.values()))


def borrowed_client(session, ace, account):
    import requests
    from wqtool.client import WQ

    class SingleAttempt:
        def request(self, method, url, *, timeout, allow_redirects=False, **kwargs):
            # The vendor's SingleSession mounts an adapter that retries POST. Let it
            # prepare authentication only. Never mutate the vendor's adapters.
            prepared = session.prepare_request(requests.Request(method, url, **kwargs))
            options = session.merge_environment_settings(url, {}, False, None, None)
            with requests.Session() as transport:  # HTTPAdapter(max_retries=0)
                return transport.send(prepared, timeout=timeout, allow_redirects=False, **options)

    class Borrowed(WQ):
        def recheck(self, aid):
            return self.s.request("GET", f"{API}/alphas/{aid}/check", timeout=12, allow_redirects=False)

        def close(self):
            self._closed = True

    client = Borrowed(SingleAttempt(), ace)
    client.account = account
    return client


def _pick(data, keys):
    return {key: data[key] for key in keys if key in data}


def _checks(rows):
    return None if rows is None else [_pick(row, ("name", "result", "value", "limit")) for row in rows]


def _record(data):
    """Keep only poll/Regular result evidence used by the native queue and qualification."""
    if not isinstance(data, dict):
        return None
    result = _pick(data, ("id", "status", "type", "author", "children", "alpha", "alphaId",
                          "alpha_id", "code", "regular"))
    if isinstance(result.get("regular"), dict):
        result["regular"] = _pick(result["regular"], ("code",))
    if isinstance(result.get("alpha"), dict):
        result["alpha"] = _pick(result["alpha"], ("id",))
    if isinstance(data.get("settings"), dict):
        result["settings"] = _pick(data["settings"], _SETTINGS)
    if isinstance(data.get("payload"), dict):
        result["payload"] = _record(data["payload"])
    if isinstance(data.get("is"), dict):
        metrics = data["is"]
        result["is"] = _pick(metrics, ("sharpe", "fitness", "turnover", "returns", "drawdown",
                                       "margin", "longCount", "shortCount", "startDate", "endDate"))
        if "checks" in metrics:
            result["is"]["checks"] = _checks(metrics["checks"])
    return result


def _response(response, kind):
    if response is None:
        return None
    out = {"status": response.status_code}
    for header, field in (("Retry-After", "retry_after"), ("X-Ratelimit-Remaining", "remaining"),
                          ("X-Ratelimit-Reset", "reset")):
        value = response.headers.get(header)
        if value is not None and re.fullmatch(r"[.0-9]+|[A-Za-z]{3}, [0-9 A-Za-z:]+ GMT", str(value)):
            out[field] = str(value)
    if kind == "post_group":
        loc = response.headers.get("Location")
        if isinstance(loc, str) and re.fullmatch(r"/simulations/[A-Za-z0-9_-]+/?", loc.removeprefix(API)):
            out["receipt"] = loc
    elif response.status_code == 200 and not out.get("retry_after", "0").strip("0."):
        try:
            data = response.json()
        except ValueError:
            return out
        if kind == "pnl_status" and isinstance(data, dict):
            columns = (data.get("schema") or {}).get("properties", [])
            out["body"] = {"records": data.get("records"), "schema": {
                "properties": [_pick(col, ("name",)) for col in columns]}}
        else:
            out["body"] = _record(data)
    return out


def _regular(payload):
    if set(payload) != {"type", "settings", "regular"} or payload["type"] != "REGULAR":
        return False
    settings = payload["settings"]
    return (isinstance(payload["regular"], str) and bool(payload["regular"].strip())
            and isinstance(settings, dict) and settings.keys() <= _SETTINGS
            and settings.get("instrumentType") == "EQUITY" and settings.get("nanHandling") == "ON"
            and settings.get("language", "FASTEXPR") == "FASTEXPR")


class Gateway:
    """Closed operation set. No caller-provided HTTP path or arbitrary RPC method."""

    def __init__(self, client, account, session_epoch, *, authorize, controller_revision=1, current_scope=None,
                 quality_root=None, actor_id=None):
        self.client, self.account, self.session_epoch = client, account, session_epoch
        self.controller_revision, self.authorize = controller_revision, authorize
        self.current_scope = current_scope or (lambda: (client.account, session_epoch))
        self.quality_root, self.actor_id = quality_root, actor_id

    def _matches(self):
        return self.client.account == self.account and self.current_scope() == (self.account, self.session_epoch)

    def __call__(self, operation, body):
        try:
            if (not self.account or body.get("account_scope") != self.account
                    or body.get("session_epoch") != self.session_epoch
                    or body.get("controller_revision") != self.controller_revision or not self._matches()):
                return {"error": "stale_scope"}
            args = body["args"]
            fields = set(args)
            if operation == "brain.poll":
                fields.discard("remaining")
            if fields != _ARGS[operation]:
                return {"error": "invalid_request"}
            data = self._handle(operation.removeprefix("brain."), body.get("run_id"), args)
            return {"data": data} if self._matches() else {"error": "stale_scope"}
        except Exception as exc:
            # Never forward exception text, library objects or the session's raw headers.
            if type(exc).__name__ == "BrainRateLimited":
                return {"error": "rate_limited"}
            if type(exc).__name__ == "SessionGone" and getattr(exc, "status", None) in (401, 403):
                return {"error": "brain_session", "status": exc.status}
            return {"error": "unverified"}

    def _quality(self, op, run_id, args):
        from app.quality_guards import integration as quality
        from wqtool.simulation_queue import MUTATIONS, ROUND_STAGES, payload_matches

        if self.quality_root is None:
            return {}  # The explicit offline bridge has no quality guard database.
        phase, profile = args["phase"], args["profile"]
        round_id, _, stage = phase.partition(":")
        if not self.actor_id or not _TOKEN.fullmatch(profile) or stage not in ROUND_STAGES:
            raise ValueError("Invalid quality guard scope.")
        root = Path(self.quality_root).resolve()
        with _connect(root / "telegram_runs.sqlite") as db:
            linked = db.execute(
                "SELECT 1 FROM katyusha_runs k JOIN runs u ON u.id=k.run_id "
                "JOIN rounds r ON r.run_id=u.id AND r.ordinal=u.completed+1 "
                "JOIN katyusha_profiles p ON p.run_id=u.id "
                "WHERE k.run_id=? AND r.worker_id=? AND p.profile=? AND k.owner=? AND u.account=k.owner "
                "AND k.controller='katyusha' AND k.schema_version=1 AND k.config_digest=u.digest "
                "AND u.status='RUNNING' AND r.complete=0",
                (run_id, round_id, profile, self.account),
            ).fetchone()
        if not linked:
            raise PermissionError("Invalid quality guard run.")
        guards = quality.BranchGuards(
            "memetic", account=self.account,
            identity_provider=lambda: (self.account, self.actor_id) if self._matches() else None,
        )
        if op == "quality_preflight":
            payloads = args["payloads"]
            if (not isinstance(payloads, list) or not payloads or not all(_regular(p) for p in payloads)
                    or len({p["settings"]["region"] for p in payloads}) != 1):
                raise ValueError("Invalid preflight payloads.")
            return guards.preflight(payloads[0]["settings"]["region"], [
                quality.candidate(_digest(p), p["regular"], p["settings"]) for p in payloads
            ])
        if stage != MUTATIONS or not guards.identity:
            return {}
        return self._record_mutations(guards, root, profile, round_id, phase, payload_matches, quality)

    def _record_mutations(self, guards, root, profile, round_id, phase, payload_matches, quality):
        path = (root / profile / "round_pending.json").resolve()
        if not path.is_relative_to(root / profile):
            raise ValueError("Invalid mutation checkpoint path.")
        try:
            checkpoint = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if checkpoint.get("id") != round_id:
            return {}
        attempts = {row["payload_key"]: row for row in checkpoint.get("mutation_plan", {}).get("attempts", [])}
        outcomes = {}
        with _connect(_simulation_db(root, self.account)) as db:
            db.row_factory = sqlite3.Row
            query = (
                "SELECT g.id AS group_id,g.payloads,g.created,c.* FROM groups g JOIN children c ON c.group_id=g.id "
                "LEFT JOIN simulation_deadlines d ON d.group_id=g.id "
                "WHERE g.profile=? AND g.phase=? AND c.result IS NOT NULL AND c.failed=0 "
                "AND (d.cutoff_at IS NULL OR EXISTS (SELECT 1 FROM simulation_outcomes o WHERE o.group_id=g.id "
                "AND o.fingerprint=c.fingerprint AND o.native_id=c.native_id AND o.state='VERIFIED')) "
                "ORDER BY c.observed,c.native_id"
            )
            for child in db.execute(query, (profile, phase)):
                key = child["fingerprint"]
                attempt = attempts.get(key)
                if not attempt or key in outcomes or _digest(attempt["payload"]) != key:
                    continue
                if not any(_digest(p) == key for p in json.loads(child["payloads"])):
                    continue
                result = json.loads(child["result"])
                if not payload_matches(attempt["payload"], result, self.account, child["alpha_id"]):
                    continue
                parent = db.execute(
                    "SELECT c.result,g.payloads FROM children c JOIN groups g ON g.id=c.group_id "
                    "WHERE g.profile=? AND c.fingerprint=? AND c.alpha_id=? AND c.observed<=? "
                    "AND c.failed=0 AND c.result IS NOT NULL ORDER BY c.observed DESC LIMIT 1",
                    (profile, attempt["parent_payload_key"], attempt["parent_alpha_id"], child["created"]),
                ).fetchone()
                if parent is None:
                    continue
                baseline = json.loads(parent["result"])
                original = next((p for p in json.loads(parent["payloads"])
                                 if _digest(p) == attempt["parent_payload_key"]), None)
                if not original or not payload_matches(original, baseline, self.account, attempt["parent_alpha_id"]):
                    continue
                if any(baseline.get("is", {}).get(key) != value
                       for key, value in attempt.get("parent_metrics", {}).items()):
                    continue

                def evidence(alpha, payload):
                    metrics = alpha.get("is", {})
                    return {"account_id": self.account, "verified": True, "reference": alpha["id"],
                            "expression": payload["regular"], "settings": quality.simulation_settings(payload["settings"]),
                            "sharpe": metrics.get("sharpe"), "fitness": metrics.get("fitness"),
                            "context": [metrics.get("startDate"), metrics.get("endDate")]}

                outcome = guards.complete(quality.attempt_id("memetic", child["group_id"], key),
                                          evidence(baseline, original), evidence(result, attempt["payload"]),
                                          metric_version="brain-is-v1")
                if outcome:
                    outcomes[key] = outcome["disposition"]
        return outcomes

    def _handle(self, op, run_id, args):
        if op in ("quality_preflight", "quality_refinements"):
            return self._quality(op, run_id, args)
        client = self.client
        if op == "post_group":
            payloads, attempt, key = args["payloads"], args["attempt"], args["group_id"]
            if (not run_id or not re.fullmatch(r"[0-9a-f]{64}", key) or type(attempt) is not int
                    or attempt < 1 or not isinstance(payloads, list) or not 1 <= len(payloads) <= 10
                    or not all(_regular(p) for p in payloads) or _digest(payloads) != args["payload_digest"]
                    or not self.authorize(run_id, key, attempt, args["payload_digest"]) or not self._matches()):
                raise ValueError("Invalid group reservation.")
            return _response(client.post_simulations(payloads), op)
        if op == "settings":
            return [_pick(row, ("InstrumentType", "Region", "Delay", "Universe", "Neutralization"))
                    for row in client.settings_catalog()]
        if op == "operators":
            return sorted(client.regular_operators())
        if op == "active":
            return [{"id": row["id"]} for row in client.active()]
        if op in ("datasets", "fields", "payload"):
            if type(args["delay"]) is not int or args["delay"] not in (0, 1):
                raise ValueError("Invalid delay.")
            if op == "payload":
                result = client.simulation_payload(**args)
                if not _regular(result):
                    raise ValueError("Invalid Regular payload.")
                return result
            rows = client.datasets(**args) if op == "datasets" else client.fields(**args)
            return [_pick(row, ("id", "name", "type", "coverage", "alphaCount", "pyramidMultiplier"))
                    for row in rows]
        aid = args["identifier"]
        if not _TOKEN.fullmatch(aid):
            raise ValueError("Invalid identifier.")
        if op == "alpha":
            return _record(client.alpha_result(aid))
        if op == "recheck":
            return _response(client.recheck(aid), op)
        if op == "check" and 0 < args["max_wait"] <= 180:
            return _checks(client.check(aid, max_wait=args["max_wait"]))
        if op == "pnl":
            pnl = client.pnl(aid)
            return None if pnl is None else [pnl[0], list(pnl[1])]
        if op in ("poll", "pnl_status"):
            wait = args.get("remaining", 45)
            if not 0 < wait <= 45:
                raise ValueError("Invalid timeout.")
            deadline = time.monotonic() + wait
            if op == "pnl_status":
                return _response(client.pnl_status(aid, deadline, time.monotonic), op)
            if args["kind"] not in ("simulations", "alphas"):
                raise ValueError("Invalid lookup.")
            url = f"{API}/{args['kind']}/{aid}"
            if "remaining" in args:
                return _response(client.bounded_get(url, deadline, time.monotonic), op)
            if args["kind"] == "simulations":
                return _response(client.simulation_status(url), op)
        raise ValueError("Unknown operation.")
