"""Bounded native pilot for the fixed USA D1 TOP3000 benchmark."""
from __future__ import annotations

import argparse
import hashlib
import math
import sys
import time
from datetime import date
from importlib import import_module
from itertools import zip_longest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from filelock import FileLock, Timeout
from wqb_sub.brain import BrainClient, WQBError
from wqb_sub.engine import Engine
from wqb_sub.store import Store

from . import benchmark as bench, client as notebook_client, qualification, worker
from .simulation_queue import unresolved as notebook_unresolved
from .run_service import telegram_pending

SEED = 2711
DEVELOPMENT_END = "2023-12-29"
MAX_PAYLOADS = bench.WINDOW_BUDGET + 2 * bench.ARM_SIZE
TERMINAL_SIMULATIONS = {"ERROR", "FAIL", "FAILED", "CANCELLED", "CANCELED"}
LEGACY_RUBRIC = {"sharpe": 1.25, "fitness": 1.0, "turnover_min": 0.01, "turnover_max": 0.7,
          "required_checks": ["SELF_CORRELATION", "PROD_CORRELATION"],
          "abs_pnl_correlation_max_exclusive": 0.7}
RUBRIC = {**LEGACY_RUBRIC, "version": qualification.VERSION, "sharpe": 1.58,
          "required_checks": sorted(qualification.REQUIRED)}


def account_key(account):
    # This must match the existing notebook lock.
    return hashlib.sha256(account.encode()).hexdigest()[:16]


def unique_payloads(groups):
    return list({bench.digest(payload): payload for group in zip_longest(*groups.values())
                 for payload in group if payload is not None}.values())


def unresolved(job):
    if job["status"] == "COMPLETED":
        return False
    if job["status"] in {"FAILED", "CANCELLED"}:
        status = str((job.get("simulation_response") or {}).get("status", "")).upper()
        return bool(job.get("simulation_url") and not job.get("alpha_id") and status not in TERMINAL_SIMULATIONS)
    return True


def _pause_reason(jobs):
    for job in jobs:
        if job["status"] == "AMBIGUOUS" or job["status"] in {"FAILED", "CANCELLED"} and unresolved(job):
            return "RECONCILIATION_REQUIRED"
        if job["status"] == "AUTH_REQUIRED":
            return "ACCESS_DENIED" if (job.get("error") or {}).get("status") == 403 else "AUTH_REQUIRED"
        if job["status"] == "PAUSED":
            return "API_PAUSED"
        if (job.get("error") or {}).get("status") == 429 and job["next_poll_at"] > time.time():
            return "RETRY_LATER"
    return None


class PinnedBrainClient(BrainClient):
    """Use the session verified for this campaign without reloading another account."""

    def reload_session(self, *, force=False):
        return False


class BoundedQueue:
    def __init__(self, database, brain):
        self.store = Store(database)
        self.engine = Engine(self.store, brain)

    def jobs(self):
        all_jobs = self.store.list_jobs(limit=MAX_PAYLOADS)
        if all_jobs["total"] > MAX_PAYLOADS:
            raise ValueError("Benchmark database exceeds the frozen budget.")
        return {job["fingerprint"]: job for job in all_jobs["items"]}

    def advance(self, payloads):
        for payload in payloads:
            settings = payload.get("settings", {})
            if (
                payload.get("type") != "REGULAR" or type(settings.get("delay")) is not int
                or any(settings.get(k) != v for k, v in bench.CONTEXT.items())
            ):
                raise ValueError("Payload scope must be REGULAR USA D1 TOP3000.")
        planned = {bench.digest(payload): payload for payload in payloads}
        if len(planned) > MAX_PAYLOADS:
            raise ValueError("Payloads exceed the shared simulation budget.")

        jobs = self.jobs()
        if jobs.keys() - planned.keys():
            raise ValueError("Benchmark database contains a payload outside the frozen plan.")
        state = _pause_reason(jobs.values())
        if state is None:
            free = bench.SLOTS - sum(map(unresolved, jobs.values()))
            for key, payload in planned.items():
                if free <= 0:
                    break
                if key in jobs:
                    continue
                self.store.enqueue(payload)
                free -= 1
            for _ in range(bench.SLOTS):
                tick = self.engine.tick(max_jobs=1)
                state = _pause_reason(tick["jobs"])
                if state is not None or not tick["processed"]:
                    break
            jobs = self.jobs()
        pending = sum(map(unresolved, jobs.values()))
        if state is None:
            state = "COMPLETE" if pending == 0 and len(jobs) == len(planned) else "WAITING"
        return {"state": state, "planned": len(planned), "admitted_to_queue": len(jobs),
                "accepted": sum(bool(job.get("simulation_url")) for job in jobs.values()),
                "unresolved": pending}


def native_pending(account):
    """Check only this workflow's persisted reservations before notebook admission."""
    root = campaign_root()
    manifest = root / "probes.json"
    database = root / "queue.sqlite"
    if not manifest.is_file() or not database.is_file():
        return False
    if bench.read_frozen(manifest)["account"] != account_key(account):
        return False
    return any(unresolved(job) for job in Store(database).list_jobs(limit=MAX_PAYLOADS)["items"])


def campaign_root():
    return worker.RUNS / "benchmark_usa_d1_top3000"


def _preflight(client):
    matching = [
        row for row in client.settings_catalog()
        if row["Region"] == "USA" and int(row["Delay"]) == 1
        and "TOP3000" in row["Universe"] and bench.NEUTRALIZATION in row["Neutralization"]
    ]
    if not matching:
        raise ValueError("BRAIN did not confirm the required USA D1 TOP3000 context.")
    catalog = client.datasets("USA", "TOP3000", 1)
    if not any(row["id"] == bench.DATASET for row in catalog):
        raise ValueError("The pilot dataset is unavailable in the all-Pyramid catalog.")
    return catalog, client.regular_operators()


def payload(client, expression, *, decay=0):
    return client.ace.generate_alpha(regular=expression, region="USA", delay=1,
                                     universe="TOP3000", neutralization=bench.NEUTRALIZATION,
                                     decay=decay, nan_handling="ON")


def _new_probes(client, root, operators):
    profile = {"region": "USA", "universe": "TOP3000", "delay": 1, "window": 22,
               "windows": bench.WINDOWS, "datasets": [bench.DATASET], "require_pyramid_check": False}
    generator = worker.Worker(root.name, client, profile, seeds=bench.WINDOW_BUDGET,
                              threads=bench.SLOTS, rng_seed=SEED, operator_names=operators)
    # Use current field metadata before admitting the frozen probes.
    fields = generator._fields(bench.DATASET)
    if not fields or any(any(row.get(k) != v for k, v in bench.CONTEXT.items() if k != "instrumentType")
                         or (row.get("dataset") or {}).get("id") != bench.DATASET for row in fields):
        raise ValueError("Pilot field metadata did not verify the requested context and dataset.")
    trials = generator._new_terms(fields, {}, bench.WINDOW_BUDGET)
    if len(trials) != bench.WINDOW_BUDGET or {w for _, _, w in trials} != set(bench.WINDOWS):
        raise ValueError("Fewer than 40 probes, or incomplete window coverage.")
    return [{"payload": payload(client, expr), "expression": expr, "field": field,
             "operator": worker.TERM_CALL.findall(expr)[1], "window": win}
            for expr, field, win in trials]


def verified_alpha(job, owner):
    alpha = job.get("result") or {}
    if job["status"] != "COMPLETED" or job.get("settings_match") is not True:
        return None
    if (alpha.get("author") != owner or alpha.get("type") != "REGULAR"
            or (alpha.get("regular") or {}).get("code", "").strip() != job["expression"].strip()):
        return None
    return alpha


def _daily(brain, alpha_id, cutoff):
    raw = brain.recordset(alpha_id, "pnl")
    labels = [field["name"] for field in raw["schema"]["properties"]]
    columns = labels.index("date"), labels.index("pnl")
    pairs = [(date.fromisoformat(row[columns[0]]).isoformat(), float(row[columns[1]]))
             for row in raw["records"] if row[columns[0]] <= cutoff]
    pairs.sort()
    if len({day for day, _ in pairs}) != len(pairs) or not all(math.isfinite(val) for _, val in pairs):
        raise ValueError("Native PnL has duplicate dates or non-finite values.")
    return {day: value - previous for (_, previous), (day, value) in zip(pairs, pairs[1:])}


def _shortlist(client, brain, rows, jobs, cutoff, rubric=RUBRIC):
    series = []
    for row in rows:
        job = jobs[bench.digest(row["payload"])]
        alpha = verified_alpha(job, client.account)
        if alpha is None:
            continue
        try:
            daily = _daily(brain, alpha["id"], cutoff)
        except WQBError as error:
            if error.status != 404:
                raise
            continue
        if len(daily) >= 754:
            series.append((row, daily))
    terms, dates = bench.aligned_terms(series)
    if len(terms) < 6:
        return None
    arms, evaluated = bench.select(terms, seed=SEED, budget=20000, rank_random=rubric == RUBRIC)
    if evaluated["memetic"] != evaluated["random"] or any(len(arm) < bench.ARM_SIZE for arm in arms.values()):
        return None
    return {"arms": {name: [payload(client, r.ens.expr(), decay=r.ens.decay) for r in arm]
                     for name, arm in arms.items()},
            "development_end": cutoff, "development_start": dates[0],
            "term_count": len(terms), "evaluations": evaluated, "rubric": rubric}


def _passes(alpha, checks, rubric=RUBRIC):
    if not checks:
        return False
    metrics = alpha.get("is") or {}
    if rubric == RUBRIC:
        combined = qualification.gate_map(metrics.get("checks"))
        if any(s in {"FAIL", "ERROR"} for name, (s, _) in combined.items() if name not in worker.IGNORE):
            return False
        combined.update(qualification.gate_map(checks))
        return qualification.assess(metrics, combined, has_pnl=True, region="USA", delay=1)[0] == "pass"
    if not all(isinstance(metrics.get(k), (int, float)) and math.isfinite(metrics[k])
               for k in ("sharpe", "fitness", "turnover")):
        return False
    check_map = {row["name"]: row["result"] for row in checks}
    return (metrics["sharpe"] >= rubric["sharpe"] and metrics["fitness"] >= rubric["fitness"]
            and rubric["turnover_min"] <= metrics["turnover"] <= rubric["turnover_max"]
            and all(check_map.get(name) == "PASS" for name in rubric["required_checks"])
            and all(value == "PASS" for name, value in check_map.items() if name not in worker.IGNORE))


def _summarize_native(client, brain, frozen, jobs, root):
    result_cache, output, awaiting = {}, {}, set()
    for arm, planned in frozen["arms"].items():
        accepted = passed = 0
        seen_pnls = []
        for row in planned:
            key = bench.digest(row)
            job = jobs[key]
            accepted += bool(job.get("simulation_url"))
            if key not in result_cache:
                alpha = verified_alpha(job, client.account)
                daily = None
                if alpha:
                    metrics = alpha.get("is") or {}
                    embedded = qualification.gate_map(metrics.get("checks"))
                    reported = client.check(alpha["id"], max_wait=45)
                    merged = {**embedded, **qualification.gate_map(reported)}
                    qualified = _passes(alpha, reported, frozen["rubric"])
                    if qualified:
                        try:
                            daily = _daily(brain, alpha["id"], frozen["development_end"])
                        except WQBError as error:
                            if error.status != 404:
                                raise
                    elif (not any(state in {"FAIL", "ERROR"} for name, (state, _) in merged.items()
                                  if name not in worker.IGNORE)
                          and (not reported or any(state == "PENDING" for name, (state, _) in merged.items()
                                                   if name not in worker.IGNORE))):
                        awaiting.add(key)
                result_cache[key] = daily
            daily = result_cache[key]
            if daily is not None and len(daily) >= 250 and all(_different(daily, other) for other in seen_pnls):
                passed += 1
                seen_pnls.append(daily)
        output[arm] = {"accepted": accepted, "distinct_pass": passed,
                       "per_100": round(100 * passed / accepted, 4) if accepted else None}
    report = {"status": "INSUFFICIENT_EVIDENCE", "evidence": "NATIVE_DISCOVERY",
              "holdout": "UNVERIFIED", "arms": output,
              "shortlist_sha256": bench.digest(frozen),
              "shared_candidates": sum(map(len, frozen["arms"].values())) - len(result_cache),
              "actual_native_accepted": sum(bool(job.get("simulation_url")) for job in jobs.values())}
    if awaiting:
        return {**report, "state": "WAITING_NATIVE_CHECKS", "awaiting": len(awaiting)}
    bench.freeze(root / "native_report.json", report)
    return report


def _different(left, right):
    common = sorted(left.keys() & right.keys())
    if len(common) < 250:
        return False
    a, b = (np.array([pnl[day] for day in common]) for pnl in (left, right))
    return a.std() > 0 and b.std() > 0 and abs(np.corrcoef(a, b)[0, 1]) < RUBRIC["abs_pnl_correlation_max_exclusive"]


def advance_campaign(client, operators):
    root = campaign_root()
    root.mkdir(parents=True, exist_ok=True)
    lock = root.parent / f"account_{account_key(client.account)}.lock"
    with FileLock(str(lock), timeout=0), FileLock(str(root / "campaign.lock"), timeout=0):
        if telegram_pending(root.parent, client.account):
            return {"state": "TELEGRAM_RUN_ACTIVE"}
        if notebook_unresolved(root.parent, client.account):
            return {"state": "NOTEBOOK_SIMULATIONS_UNRESOLVED"}
        probe_file = root / "probes.json"
        if not probe_file.exists():
            bench.freeze(probe_file, {"scope": bench.CONTEXT, "pyramid": None, "dataset": bench.DATASET,
                                      "seed": SEED, "development_end": DEVELOPMENT_END,
                                      "account": account_key(client.account), "rubric": RUBRIC,
                                      "probes": _new_probes(client, root, operators)})
        prepared = bench.read_frozen(probe_file)
        if prepared["account"] != account_key(client.account) or prepared["rubric"] not in (RUBRIC, LEGACY_RUBRIC):
            raise ValueError("Campaign account or rubric differs from the frozen plan.")
        cached_report = root / "native_report.json"
        shortlist_file = root / "shortlist.json"
        shortlist = bench.read_frozen(shortlist_file) if shortlist_file.exists() else None
        if shortlist is not None and shortlist.get("probes_sha256") != bench.digest(prepared):
            raise ValueError("Shortlist belongs to a different probe manifest.")
        if cached_report.exists() and shortlist is not None:
            report = bench.read_frozen(cached_report)
            if report.get("shortlist_sha256") != bench.digest(shortlist):
                raise ValueError("Native report belongs to a different shortlist.")
            return report
        brain = PinnedBrainClient(root / "transport", session=client.s)
        queue = BoundedQueue(root / "queue.sqlite", brain)
        for job in queue.jobs().values():
            if job["status"] == "AUTH_REQUIRED" and (job.get("error") or {}).get("status") == 401:
                queue.store.resume_job(job["id"])
        probes = prepared["probes"]
        probe_payloads = [row["payload"] for row in probes]
        batch = probe_payloads + (unique_payloads(shortlist["arms"]) if shortlist else [])
        if any(set(worker.TERM_CALL.findall(row["regular"])) - operators for row in batch):
            return {"state": "OPERATOR_SCOPE_CHANGED"}
        state = queue.advance(batch)
        if state["state"] != "COMPLETE":
            return state
        if shortlist:
            return _summarize_native(client, brain, shortlist, queue.jobs(), root)
        shortlisted = _shortlist(client, brain, probes, queue.jobs(), prepared["development_end"], prepared["rubric"])
        if shortlisted is None:
            return {**state, "state": "INSUFFICIENT_MATCHED_CANDIDATES"}
        bench.freeze(shortlist_file, {**shortlisted, "probes_sha256": bench.digest(prepared)})
        return {**state, "state": "SHORTLIST_FROZEN"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--advance", action="store_true", help="Advance the frozen campaign by at most four stages.")
    args = parser.parse_args()
    session = None
    try:
        session = notebook_client._restore_consultant(SimpleNamespace(brain_api_url=notebook_client.API), None)
        if session is None:
            print("AUTH_REQUIRED_OR_VAULT_UNAVAILABLE")
            return
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        session.ace = import_module("ace_lib")
        catalog, operators = _preflight(session)
        if not args.advance:
            print({"state": "PREFLIGHT_READY", "all_pyramid_datasets": len(catalog)})
            return
        print(advance_campaign(session, operators))
    except Timeout:
        print("ACCOUNT_BUSY")
    except (WQBError, notebook_client.SessionGone) as error:
        print({"state": "UPSTREAM_BLOCKED", "http": getattr(error, "status", None)})
    finally:
        if session is not None:
            session.close()


if __name__ == "__main__":
    main()
