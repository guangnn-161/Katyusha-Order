"""Project campaign and cycle totals from saved, account-scoped evidence."""
from collections import defaultdict
from dataclasses import asdict
import re

from .katyusha_bridge.readonly import qualified, katyusha_snapshot

from .notebook_app import Settings, worker_profile
from .result_reader import read_json_lines
from .run_service import cycle_position
from .simulation_queue import round_campaign_evidence

COUNTERS = ("accepted", "reused", "pending", "timed_out", "late", "reconcile", "resumed_receipts",
            "closed_rounds", "insufficient_terms")
UNDECIDED = {None, "pending", "check_none", "unverified"}


def _verdicts(path, worker_ids):
    verdicts = defaultdict(list)
    for _, row in read_json_lines(path, []):
        if row.get("run_id") in worker_ids and row.get("alpha_id"):
            verdicts[row["run_id"], row["alpha_id"]].append(row)
    return verdicts


def _candidate_status(alpha, recorded, *, strict=None):
    for row in reversed(recorded):
        if row.get("payload_key") not in (None, alpha["payload_key"]):
            continue
        if row.get("expr") != alpha["expr"]:
            continue
        if strict is not None and row.get("verdict") == "pass":
            if (row.get("decay") != alpha.get("decay") or not qualified(row, asdict(strict))):
                return "unverified"
        return row.get("verdict")
    return None


def campaign_report(root, account, snapshot, *, strict=False):
    """The same alpha ID can count once in each cycle and only once for the full campaign."""
    settings = Settings.from_saved(snapshot["manifest_settings"])
    profile, _ = worker_profile(account, settings, snapshot["manifest_datasets"])
    rounds = snapshot["round_evidence"]
    worker_ids = {row["worker_id"] for row in rounds}
    ledger = round_campaign_evidence(root, account, profile, worker_ids)
    path = root / profile / "sims.jsonl"
    verdicts = _verdicts(path, worker_ids) if worker_ids and path.resolve().is_relative_to(root.resolve()) else {}
    counters = COUNTERS + (("held", "reserved") if strict else ())
    totals = dict.fromkeys(counters, 0)
    campaigns_passed, campaigns_pending, campaigns_decided = set(), set(), set()
    cycles = {}
    for row in rounds:
        cycle, _ = cycle_position(row["ordinal"], snapshot["rounds"])
        item = cycles.setdefault(cycle, {**dict.fromkeys(counters, 0), "cycle": cycle, "alphas": {}, "receipts": set()})
        evidence = ledger[row["worker_id"]]
        for metric in counters:
            item[metric] += evidence.get(metric, 0)
        if strict:
            item["pending"] -= evidence["reserved"]
        elif not snapshot["terminal"] and not row["complete"]:
            item["pending"] += evidence["queued"]
        item["closed_rounds"] += int(row["complete"])
        item["insufficient_terms"] += row["outcome"] == "insufficient_terms"
        item["receipts"].update(evidence["receipts"])
        for alpha in evidence["alphas"]:
            alpha_id = alpha["alpha_id"]
            status = _candidate_status(alpha, verdicts.get((row["worker_id"], alpha_id), ()), strict=settings if strict else None)
            previous = item["alphas"].get(alpha_id)
            if previous is None or (previous["status"] != "pass" and status not in UNDECIDED):
                item["alphas"][alpha_id] = {**alpha, "status": status}

    for item in cycles.values():
        alphas = list(item["alphas"].values())
        passed = {a["alpha_id"] for a in alphas if a["status"] == "pass"}
        pending = {a["alpha_id"] for a in alphas if a["status"] in UNDECIDED}
        campaigns_passed.update(passed)
        campaigns_pending.update(pending)
        campaigns_decided.update(a["alpha_id"] for a in alphas if a["status"] not in UNDECIDED)
        item.update(passed=len(passed), pending_checks=len(pending), alphas=alphas, receipts=sorted(item["receipts"]))
        for metric in counters:
            totals[metric] += item[metric]

    totals.update(passed=len(campaigns_passed), pending_checks=len(campaigns_pending - campaigns_decided))
    return {"cycles": list(cycles.values()), "total": totals}

def regular_view(root, account, run_id):
    """Join only the verified owner's Regular rows, never project raw receipt URLs."""
    from .run_service import telegram_progress_snapshot
    from .simulation_queue import reserved_slots
    for _ in range(3):
        view = katyusha_snapshot(root, account, run_id)
        if view is None:
            return None
        snap = telegram_progress_snapshot(root, account, run_id)
        if not snap or snap["run_kind"] != "regular":
            return None
        report = campaign_report(root, account, snap, strict=True)
        after = katyusha_snapshot(root, account, run_id, summary=True)
        if after and all(view[k] == after[k] for k in ("completed", "state", "control_revision", "updated")):
            break
    else:
        raise RuntimeError("Run changed during snapshot")
    view.update({k: snap[k] for k in ("cycle", "ordinal", "cycle_ordinal", "phase", "dataset", "stop")})
    phase = snap["phase"] or ""
    seeds = [dict(seed=int(i), done=int(n.replace(",", "")), budget=int(b.replace(",", "")))
             for i, n, b in re.findall(r"Seed (\d+): ([\d,]+)/([\d,]+)", phase)]
    if not seeds:
        match = re.search(r"([\d,]+) lượt đánh giá \(ngân sách ([\d,]+)\)", phase)
        if match and Settings.from_saved(snap["manifest_settings"]).effective_search_seeds == 1:
            done, budget = (int(x.replace(",", "")) for x in match.groups())
            seeds = [dict(seed=1, done=done, budget=budget)]
    cycles = [{k: v for k, v in c.items() if k not in ("alphas", "receipts")} for c in report["cycles"]]
    view["progress"] = dict(total=report["total"], cycles=cycles, seeds=seeds,
                            phases=snap["simulations"], batches=snap["batches"],
                            per_phase=snap["queue"].get("per_phase", {}),
                            coverage_skips=len(snap["coverage_skips"]),
                            run_slots=report["total"]["held"], account_slots=reserved_slots(root, account, display_only=True))
    view["owner_health"] = "present" if snap["runner_present"] else "saved"
    return view
