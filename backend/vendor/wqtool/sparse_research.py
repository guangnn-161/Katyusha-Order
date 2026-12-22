"""Matched REGULAR research on smaller subsets and one-leg replacements."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from contextlib import closing
from itertools import combinations
from pathlib import Path

import numpy as np
from filelock import FileLock

from . import benchmark, client, is_pilot, is_validation, memetic, qualification, worker
from .benchmark_native import native_pending
from .run_service import account_lock, brain_session_vault, private_vault, telegram_pending
from .simulation_queue import IDENTIFIER, RESEARCH_CANDIDATES, SimulationPaused, SimulationQueue, account_path, payload_matches
from .submission_gateway import BrainWait, SubmissionGateway, alpha_path


def expression(terms):
    if len(terms) == 1:
        term, sign = terms[0]
        return ("" if sign > 0 else "-") + f"subtract({term}, 0.5)"
    return memetic.Ens(terms, 0).expr()


def leave_one_out(parent_id, parent_payload, signed_terms):
    """Change just one signed term per trial and retain the verified parent settings."""
    terms = tuple(tuple(term) for term in signed_terms)
    if (not IDENTIFIER.fullmatch(parent_id) or parent_payload["type"] != "REGULAR"
            or len(terms) < 3 or len({term for term, _ in terms}) != len(terms)
            or any(sign not in (-1, 1) for _, sign in terms)
            or expression(terms) != parent_payload["regular"]):
        raise ValueError("Signed terms must reconstruct the verified REGULAR parent.")
    rows = []
    for pos, dropped in enumerate(terms):
        kept = terms[:pos] + terms[pos + 1:]
        payload = {**parent_payload, "regular": expression(kept)}
        rows.append({"payload": payload, "fingerprint": benchmark.digest(payload), "method": "prune",
                     "term_count": len(kept), "terms": [list(term) for term in kept], "dropped_term": list(dropped),
                     "parents": {"prune": [parent_id]}})
    return rows


def _unit(values):
    centered = values - values.mean()
    norm = np.linalg.norm(centered)
    return centered / norm if norm > 0 else centered


def _subsets(parents, terms, sign_by_term, external):
    for parent in parents:
        base = tuple(tuple(term) for term in parent["terms"])
        outside = external or (set(terms) - {key for key, _ in base})
        for count in (1, 2, 3):
            for selected in combinations(base, count):
                if not external and count < len(base):
                    yield "prune", parent["alpha_id"], tuple(sorted(selected))
            if count == 1 or count >= len(base):
                continue
            for keep in combinations(base, count - 1):
                used = {terms[key]["term"]["field"] for key, _ in keep}
                for key in sorted(outside):
                    if terms[key]["term"]["field"] not in used:
                        method = "cross_source" if external else "replace_one"
                        yield method, parent["alpha_id"], tuple(sorted((*keep, (key, sign_by_term[key]))))
    if external:
        parent_ids = [p["alpha_id"] for p in parents]
        for first, second in combinations(sorted(external), 2):
            a, b = terms[first]["term"], terms[second]["term"]
            if a["dataset"] != b["dataset"] and a["field"] != b["field"]:
                for parent in parent_ids:
                    yield "cross_pair", parent, ((first, sign_by_term[first]), (second, sign_by_term[second]))


def _cohort(rows, limit):
    """Alternate stable Sharpe and low similarity while maintaining cohort diversity."""
    orders = [
        sorted(rows, key=lambda r: (-r["validation_floor"], r["corr_proxy"], r["fingerprint"])),
        sorted(rows, key=lambda r: (r["corr_proxy"], -r["validation_floor"], r["fingerprint"])),
    ]
    picked = []
    for choice in range(limit):
        for row in orders[choice % 2]:
            if all(abs(float(row["unit_validation"] @ old["unit_validation"])) < .90 for old in picked):
                picked.append(row)
                break
    return [{key: value for key, value in row.items() if key != "unit_validation"} for row in picked]


def _archived_terms(profile, datasets, scope, train_dates, val_dates):
    if not worker.RUN_PROFILE.fullmatch(profile) or not datasets or any(
        not worker.FIELD_TOKEN.fullmatch(dataset) for dataset in datasets
    ):
        raise ValueError("Supply a saved profile and explicit dataset IDs.")
    root = worker.RUNS / profile
    path = account_path(worker.RUNS, scope["account"])
    requested = {**scope["settings"], "testPeriod": "P0Y0M0D", "decay": 0}
    verified = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for raw, payloads in db.execute(
            "SELECT c.result,g.payloads FROM groups g JOIN children c ON c.group_id=g.id "
            "WHERE g.profile=? AND g.status='complete' AND g.phase LIKE '%:terms' AND c.result IS NOT NULL "
            "AND (NOT EXISTS (SELECT 1 FROM simulation_deadlines d WHERE d.group_id=g.id AND d.cutoff_at IS NOT NULL)"
            " OR EXISTS (SELECT 1 FROM simulation_outcomes o WHERE o.group_id=g.id AND o.result=c.result AND o.state='VERIFIED'))",
            (profile,),
        ):
            alpha = json.loads(raw)
            aid = alpha.get("id")
            if isinstance(aid, str) and IDENTIFIER.fullmatch(aid):
                for payload in json.loads(payloads):
                    if payload["settings"] == requested and payload_matches(payload, alpha, scope["account"], aid):
                        verified[aid] = payload
                        break
    selected = {}
    for dataset in datasets:
        rows = is_validation._read(root / f"terms_{dataset}.json")
        matches = []
        for expr, row in rows.items():
            aid = row.get("alpha_id")
            payload = verified.get(aid)
            field = row.get("field")
            if payload is None or payload["regular"] != expr or row.get("dataset") != dataset or not isinstance(field, str):
                continue
            calls = worker.TERM_CALL.findall(expr)
            inputs = set(worker.TERM_INPUT.findall(expr))
            if calls[:1] != ["rank"] or field not in inputs or inputs - worker.TERM_KEYWORDS - {field}:
                continue
            path = root / f"pnl_{aid}.npy"
            if not path.is_file():
                continue
            data = np.load(path, allow_pickle=False)
            if data.ndim != 2 or len(data) != 2 or len(set(data[0])) != len(data[0]):
                continue
            values = dict(zip(*data, strict=True))
            if not all(day in values for day in (*train_dates, *val_dates)):
                continue
            x = np.array([values[day] for day in train_dates], dtype=float)
            y = np.array([values[day] for day in val_dates], dtype=float)
            sign = 1 if x.mean() >= 0 else -1
            score = min(memetic.sharpe(sign * x), memetic.sharpe(sign * y))
            if not np.isfinite(score) or score <= 0:
                continue
            key = benchmark.digest(payload)
            matches.append((score, key, x, y, {"payload": payload, "term": {"field": field, "dataset": dataset},
                                                "alpha_id": aid, "source_path": path}))
        fields = set()
        for _, key, x, y, row in sorted(matches, key=lambda item: (-item[0], item[1])):
            field = row["term"]["field"]
            if field in fields:
                continue
            fields.add(field)
            with row.pop("source_path").open("rb") as stream:
                row["pnl_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            selected[key] = (x, y, row)
            if len(fields) == 16:
                break
    if not selected:
        raise ValueError("No archived terms match account, settings and the locked Train/Validation dates.")
    return selected


def choose(source, baseline, *, limit=4, archive_profile=None, archive_datasets=()):
    protocol, dev = is_validation._load_study(source)
    lock = benchmark.read_frozen(source / "shortlist.lock.json")
    ledger = is_validation._read(source / "pilot.ledger.json")
    if ledger["lock_sha256"] != benchmark.digest(lock) or lock["protocol_sha256"] != benchmark.digest(protocol):
        raise ValueError("Parent identities do not match the original frozen shortlist.")
    ids = {row["fingerprint"]: row["alpha_id"] for row in ledger["candidates"]
           if row["alpha_id"] in baseline and row["alpha_id"]}
    train_dates, val_dates, _ = is_validation._split(protocol)
    train = is_validation._vectors(dev["train"], train_dates)
    validation = is_validation._vectors(dev["validation"], val_dates)
    terms = {key: row for key, row in dev["train"].items()
             if key in train and key in validation and row.get("term")}
    external = {}
    if archive_profile:
        if set(archive_datasets) & set(protocol["scope"]["datasets"]):
            raise ValueError("Borrow terms from datasets outside the original study scope.")
        external = _archived_terms(archive_profile, archive_datasets, protocol["scope"], train_dates, val_dates)
        for key, (x, y, row) in external.items():
            train[key], validation[key], terms[key] = x, y, row
    parents = [{**row, "alpha_id": ids[row["fingerprint"]]} for rows in lock["ordered_arms"].values() for row in rows
               if row["fingerprint"] in ids]
    if len(parents) < 2:
        raise ValueError("At least two native checked parents are required.")
    settings = parents[0]["payload"]["settings"]
    if any(p["payload"]["settings"] != settings for p in parents):
        raise ValueError("Use parents with the same simulation settings.")
    vectors = is_validation._ensemble_pnl
    refs_train = np.array([_unit(vectors(p["terms"], train)) for p in parents])
    refs_val = np.array([_unit(vectors(p["terms"], validation)) for p in parents])
    sign = {key: 1 if train[key].mean() >= 0 else -1 for key in terms}
    pending = {}
    midpoint = len(val_dates) // 2
    for method, parent, keys in _subsets(parents, terms, sign, set(external)):
        if len({terms[key]["term"]["field"] for key, _ in keys}) != len(keys):
            continue
        existing = pending.get(keys)
        if existing is None:
            x, y = vectors(keys, train), vectors(keys, validation)
            train_sr, val_sr = memetic.sharpe(x), memetic.sharpe(y)
            if train_sr < 1.58 or val_sr < max(1.58, .6 * train_sr):
                pending[keys] = False
                continue
            expr = expression(tuple(sorted((terms[k]["payload"]["regular"], s) for k, s in keys)))
            payload = {"type": "REGULAR", "regular": expr, "settings": settings}
            unit_val = _unit(y)
            corr = max(float(np.abs(refs_train @ _unit(x)).max()), float(np.abs(refs_val @ unit_val).max()))
            existing = {"payload": payload, "fingerprint": benchmark.digest(payload), "terms": [list(t) for t in keys],
                        "train_sharpe": train_sr, "validation_sharpe": val_sr,
                        "validation_floor": min(memetic.sharpe(y[:midpoint]), memetic.sharpe(y[midpoint:])),
                        "corr_proxy": corr, "unit_validation": unit_val, "parents": {}, "term_count": len(keys)}
            pending[keys] = existing
        if existing:
            existing["parents"].setdefault(method, []).append(parent)
    chosen, cohorts, seen = [], {}, set()
    variants = (("cross_source", (2, 3)), ("cross_pair", (2,))) if external else (
        ("prune", (1, 2, 3)), ("replace_one", (2, 3)))
    for method, counts in variants:
        for count in counts:
            pool = [r for r in pending.values() if r and r["term_count"] == count
                    and method in r["parents"] and r["fingerprint"] not in seen]
            rows = _cohort(pool, limit)
            cohorts[f"{method}_{count}"] = {"eligible": len(pool), "selected": len(rows)}
            for row in rows:
                seen.add(row["fingerprint"])
                chosen.append({**row, "method": method})
    plan = {"schema": 1, "train_hash": dev["train_hash"], "development_sha256": benchmark.digest(dev),
            "scope": protocol["scope"], "parent_ids": sorted(p["alpha_id"] for p in parents),
            "calendar": protocol["calendar"],
            "selection": {"train_min": 1.58, "validation_min": 1.58, "validation_retention": .6,
                          "cohort_max": limit, "proxy_reference": "parent ensembles on Train and Validation"},
            "cohorts": cohorts, "candidates": chosen}
    if external:
        plan["archive"] = {"profile": archive_profile, "datasets": list(archive_datasets),
                           "prior_selection": "retrospective", "terms": {key: row for key, (_, _, row) in external.items()}}
    return plan


def simulate(conn, plan, directory):
    scope = plan["scope"]
    if scope["account"] != conn.account:
        raise ValueError("BRAIN account differs from the frozen research plan.")
    if not plan["candidates"]:
        raise ValueError("The frozen plan has no viable sparse candidates.")
    run_key = benchmark.digest(plan)[:32]
    phase = f"{run_key}:{RESEARCH_CANDIDATES}"
    payloads = [row["payload"] for row in plan["candidates"]]
    if plan.get("archive"):
        borrowed = {key for row in plan["candidates"] for key, _ in row["terms"]} & plan["archive"]["terms"].keys()
        fields = {}
        for key in borrowed:
            term = plan["archive"]["terms"][key]["term"]
            fields.setdefault(term["dataset"], set()).add(term["field"])
        settings = scope["settings"]
        for dataset, wanted in fields.items():
            catalog = conn.fields(dataset, settings["region"], settings["universe"], settings["delay"])
            if wanted - {item["id"] for item in catalog}:
                raise ValueError(f"A borrowed field is no longer available in {dataset}.")
    with account_lock(worker.RUNS, conn.account), closing(SimulationQueue(
        worker.RUNS, conn, f"sparse_{run_key}", slots=4, reuse=True, run_rounds=(run_key,),
        alpha_limit=len(payloads), phase_limits={"candidates": len(payloads)}
    )) as queue:
        if telegram_pending(worker.RUNS, conn.account) or native_pending(conn.account):
            raise SimulationPaused("The verified account has another active run.")
        state = "COMPLETE"
        try:
            from .workflow_study import PilotProgress

            progress = PilotProgress()
            queue.execute(phase, payloads, 10, progress=lambda counts: progress.queue_state(
                {"batch": "sparse", **counts}))
        except SimulationPaused as exc:
            state = exc.reason
            print(json.dumps({"status": state, "reason": str(exc), "retry_at": exc.retry_at}), flush=True)
        except client.SessionGone as exc:
            state = "AUTH_REQUIRED"
            print(json.dumps({"status": state, "http": exc.status}), flush=True)
        ledger = {"status": state, "runs": queue.occurrences(phase), "stats": queue.stats(phase)}
        benchmark.write_json(directory / "simulation_evidence.json", ledger)
    return ledger


def inspect(conn, plan, directory, only=(), *, refresh=False):
    simulations = is_validation._read(directory / "simulation_evidence.json")
    gateway = SubmissionGateway(conn, plan["scope"]["account"])
    checks_path = directory / "native_checks.json"
    checked = is_validation._read(checks_path) if checks_path.is_file() else {}
    recent_gates = {row["fingerprint"]: "IS_LADDER_SHARPE" if row["method"].startswith("cross_") else "LOW_2Y_SHARPE"
                    for row in plan["candidates"]}
    next_delay = 15
    def has_known_failure(row):
        alpha = row.get("alpha") or {}
        metrics = alpha.get("is") or {}
        settings = alpha.get("settings") or {}
        verdict, _ = qualification.assess(
            metrics, qualification.gate_map(metrics.get("checks")), has_pnl=False,
            region=settings.get("region"), delay=settings.get("delay"))
        return verdict == "check_fail"

    for row in sorted(simulations["runs"], key=has_known_failure):
        alpha = row.get("alpha") or {}
        aid = alpha.get("id")
        if not aid or (only and aid not in only) or not payload_matches(row["payload"], alpha, conn.account, aid):
            continue
        if not refresh and aid in checked and checked[aid].get("transport") == "READ":
            continue
        try:
            response = gateway.read(alpha_path(aid) + "/check", pending_ok=True)
        except BrainWait as exc:
            print(json.dumps({"status": "AUTH_REQUIRED" if exc.auth else "WAITING_RATE",
                              "retry_after": exc.delay}), flush=True)
            next_delay = None if exc.auth else max(next_delay, exc.delay)
            break
        if response is None:
            continue
        metrics = alpha.get("is") or {}
        gates = ((response.get("is") or {}).get("checks") or [])
        mapped = qualification.gate_map(gates)
        verdict, reasons = qualification.assess(
            metrics, mapped, has_pnl=False, region=alpha["settings"]["region"], delay=alpha["settings"]["delay"],
            recent_gate=recent_gates[row["fingerprint"]])
        verified_days = 0
        if verdict == "unverified" and reasons == ["PNL"]:
            try:
                native = gateway.read(alpha_path(aid))
                if (native.get("stage") != "IS" or native.get("status") != "UNSUBMITTED" or native.get("dateSubmitted")
                        or not payload_matches(row["payload"], native, conn.account, aid)):
                    reasons = ["NATIVE_IDENTITY_OR_STAGE"]
                else:
                    pnl = is_pilot.recordset(conn, aid, "pnl")
                    calendar = plan["calendar"]
                    dates = calendar["sessions"]
                    selected_days = set(dates) | {calendar["previous_session"]}
                    series = {"kind": "cumulative", "rows": [[r["date"], r["pnl"]] for r in pnl
                              if r.get("date") in selected_days]}
                    verified_days = len(is_validation._daily_pnl(series, dates, calendar["previous_session"]))
                    verdict, reasons = qualification.assess(metrics, mapped, has_pnl=verified_days == len(dates),
                                                            region=alpha["settings"]["region"], delay=alpha["settings"]["delay"],
                                                            recent_gate=recent_gates[row["fingerprint"]])
            except (BrainWait, SimulationPaused, client.SessionGone):
                reasons = ["PNL_READ_PENDING"]
        correlation_states = [mapped.get(gate, ["PENDING"])[0] for gate in ("SELF_CORRELATION", "PROD_CORRELATION")]
        pending = "ERROR" not in correlation_states and (
            verdict in ("pending", "unverified") or not mapped or "PENDING" in correlation_states)
        checked[aid] = {"transport": "PENDING" if pending else "READ",
                        "fingerprint": row["fingerprint"], "at": time.time(),
                        "metrics": {key: metrics.get(key) for key in ("sharpe", "fitness", "turnover")},
                        "verified_pnl_days": verified_days,
                        "required_gates_verdict": verdict, "reasons": reasons,
                        "gates": gates, "additional_warnings": sorted(
                            key for key, (state, _) in mapped.items() if state == "WARNING"
                            and key not in qualification.INFORMATIONAL)}
        benchmark.write_json(checks_path, checked)
        print(json.dumps({"id": aid, **{key: checked[aid][key] for key in ("metrics", "required_gates_verdict", "reasons")},
                          "prod": mapped.get("PROD_CORRELATION"), "self": mapped.get("SELF_CORRELATION")}), flush=True)
    return checked, next_delay


def measure_correlations(conn, plan, directory, only):
    gateway = SubmissionGateway(conn, plan["scope"]["account"])
    simulations = is_validation._read(directory / "simulation_evidence.json")
    path = directory / "native_correlations.json"
    evidence = is_validation._read(path) if path.is_file() else {}
    for row in simulations["runs"]:
        alpha = row.get("alpha") or {}
        aid = alpha.get("id")
        if not aid or (only and aid not in only) or not payload_matches(row["payload"], alpha, conn.account, aid):
            continue
        found = evidence.setdefault(aid, {})
        for key in ("prod", "self"):
            if key in found:
                continue
            try:
                data = gateway.read(alpha_path(aid) + f"/correlations/{key}", pending_ok=True)
            except BrainWait as exc:
                print(json.dumps({"status": "AUTH_REQUIRED" if exc.auth else "WAITING_RATE",
                                  "retry_after": exc.delay}), flush=True)
                return evidence
            if data and qualification.finite(data.get("max")):
                found[key] = {"max": data["max"], "min": data.get("min"), "at": time.time()}
                benchmark.write_json(path, evidence)
        print(json.dumps({"id": aid, "correlations": found}), flush=True)
    return evidence


def summarize(plan, directory):
    baseline = is_validation._read(directory / "baseline.json")
    simulations = is_validation._read(directory / "simulation_evidence.json")
    checks_path = directory / "native_checks.json"
    checks = is_validation._read(checks_path) if checks_path.is_file() else {}
    corr_path = directory / "native_correlations.json"
    correlations = is_validation._read(corr_path) if corr_path.is_file() else {}
    results = {r["fingerprint"]: r for r in simulations["runs"]}
    by_payload = {r["fingerprint"]: (aid, r) for aid, r in checks.items()}
    rows = []
    for planned in plan["candidates"]:
        fingerprint = planned["fingerprint"]
        evidence = results.get(fingerprint, {})
        alpha = evidence.get("alpha") or {}
        aid, measured = by_payload.get(fingerprint, (alpha.get("id"), {}))
        simulated = alpha.get("is") or {}
        gates = {row["name"]: row for row in measured.get("gates", simulated.get("checks", []))}
        direct = correlations.get(aid, {})
        corr = gates.get("PROD_CORRELATION", {}).get("value")
        if not qualification.finite(corr):
            corr = direct.get("prod", {}).get("max")
        parents = planned["parents"][planned["method"]]
        delta = {p: baseline[p]["prod"]["max"] - corr for p in parents if qualification.finite(corr)
                 and qualification.finite(baseline[p].get("prod", {}).get("max"))}
        row = {**planned, "alpha_id": aid, "accepted_new": bool(evidence.get("accepted_new")),
               "simulation": evidence.get("disposition", "queued"),
               "metrics": measured.get("metrics", {k: simulated.get(k) for k in ("sharpe", "fitness", "turnover")}),
               "native_correlations": direct, "prod_corr": corr,
               "gates_source": "submission_check" if measured else "simulation_snapshot" if alpha else None,
               "required_gates_verdict": measured.get("required_gates_verdict", "unverified"),
               "verified_pnl_days": measured.get("verified_pnl_days", 0),
               "reasons": measured.get("reasons", []), "additional_warnings": measured.get("additional_warnings", []),
               "native": {name: gates[name] for name in ("LOW_SHARPE", "LOW_2Y_SHARPE", "IS_LADDER_SHARPE", "LOW_FITNESS",
                           "LOW_SUB_UNIVERSE_SHARPE", "SELF_CORRELATION", "PROD_CORRELATION", "REGULAR_SUBMISSION")
                          if name in gates},
               "parent_prod_corr_improvement": delta}
        rows.append(row)
    cohorts = {}
    for row in rows:
        key = f"{row['method']}_{row['term_count']}"
        totals = cohorts.setdefault(key, dict(planned=0, accepted=0, measured_corr=0, prod_pass=0, gates_pass=0))
        totals["planned"] += 1
        totals["accepted"] += row["accepted_new"]
        prod = row["native"].get("PROD_CORRELATION", {})
        totals["measured_corr"] += qualification.finite(row["prod_corr"])
        totals["prod_pass"] += row["gates_source"] == "submission_check" and prod.get("result") == "PASS"
        totals["gates_pass"] += row["required_gates_verdict"] == "pass"
    report = {"plan_sha256": benchmark.digest(plan), "baseline_sha256": benchmark.digest(baseline),
              "simulation_stats": simulations["stats"], "cohorts": cohorts, "rows": rows}
    benchmark.write_json(directory / "report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("plan", "simulate", "inspect", "correlations", "report"))
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--archive-profile")
    parser.add_argument("--archive-datasets", nargs="+", default=[])
    parser.add_argument("--alpha", nargs="+", default=[])
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--follow-seconds", type=int, default=0)
    args = parser.parse_args()
    args.dir.mkdir(parents=True, exist_ok=True)
    manifest = args.dir / "plan.json"
    with FileLock(args.dir / ".sparse.lock", timeout=0):
        if args.stage == "plan":
            if args.source is None:
                parser.error("--source is required for plan")
            plan = choose(args.source, is_validation._read(args.dir / "baseline.json"),
                          archive_profile=args.archive_profile, archive_datasets=args.archive_datasets)
            benchmark.freeze(manifest, plan)
            print(json.dumps({"cohorts": plan["cohorts"], "planned": len(plan["candidates"])}))
            return
        plan = benchmark.read_frozen(manifest)
        if args.stage == "report":
            print(json.dumps(summarize(plan, args.dir)["cohorts"]))
            return
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import ace_lib
        account = plan["scope"]["account"]
        conn = client._restore_consultant(ace_lib, account, (
            brain_session_vault(account).state_dir, private_vault("notebook_brain").state_dir,
            private_vault("brain").state_dir))
        if conn is None:
            parser.error("AUTH_REQUIRED")
        with closing(conn):
            if args.stage == "simulate":
                evidence = simulate(conn, plan, args.dir)
                print(json.dumps({"status": evidence["status"], **evidence["stats"]}), flush=True)
            elif args.stage == "correlations":
                measure_correlations(conn, plan, args.dir, args.alpha)
            else:
                deadline = time.monotonic() + args.follow_seconds
                refresh = args.refresh
                while True:
                    checked, delay = inspect(conn, plan, args.dir, args.alpha, refresh=refresh)
                    if (delay is None or time.monotonic() + delay >= deadline
                            or args.alpha and all(checked.get(aid, {}).get("transport") == "READ" for aid in args.alpha)):
                        break
                    refresh = False
                    time.sleep(delay)


if __name__ == "__main__":
    main()
