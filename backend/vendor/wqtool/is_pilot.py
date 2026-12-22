"""Run a frozen IS study through the existing account simulation queue."""

from __future__ import annotations

import time
from contextlib import closing

from filelock import FileLock

from . import benchmark as bench, client, is_validation as study, worker
from .benchmark_native import native_pending
from .run_service import account_lock, telegram_pending
from .simulation_queue import (
    NATIVE_FAILED, RESEARCH_CANDIDATES, SLOTS, TIMED_OUT, SimulationPaused, SimulationQueue,
    delay_header, payload_matches, unresolved,
)

BATCH_SIZE = 10


def freeze_plan(directory, config):
    if config.keys() - {"scope", "calendar", "scoring_policy", "budget", "search", "probes", "verify_train"}:
        raise ValueError("The pilot plan accepts a probe manifest and calendar with no outcome data.")
    protocol = study._protocol(config)
    scope = protocol["scope"]
    budget = protocol["budget"]
    if (budget["probe_max"] > 100 or budget["per_arm_max"] > 6
            or any(scope["settings"][k] != v for k, v in {"region": "USA", "universe": "TOP3000", "delay": 1}.items())):
        raise ValueError("The pilot permits USA TOP3000 D1, at most 100 probes and 6 candidates per arm.")
    search = study._search_policy(config.get("search", {}), scope["datasets"])
    verify_train = config.get("verify_train", False)
    if type(verify_train) is not bool:
        raise ValueError("verify_train must be a boolean.")
    probes = []
    for row in study._list(config.get("probes"), "probes"):
        row = study._object(row, "probe")
        payload = study._payload(row.get("payload"), scope)
        term = study._object(row.get("term"), "probe term")
        dataset, field, operator, window = (term.get(key) for key in ("dataset", "field", "operator", "window"))
        expression = payload["regular"]
        operators = worker.TERM_CALL.findall(expression)
        inputs = set(worker.TERM_INPUT.findall(expression))
        if (dataset not in scope["datasets"] or not isinstance(field, str) or not worker.FIELD_TOKEN.fullmatch(field)
                or operators[:1] != ["rank"] or operator not in ("id", *operators)
                or field not in inputs or inputs - worker.TERM_KEYWORDS - {field}
                or type(window) is not int or window < 0 or payload["settings"].get("decay", 0) != 0):
            raise ValueError("Probe terms require typed rank expressions, an in-scope dataset and decay 0.")
        probes.append({"payload": payload, "term": term})
    keys = {bench.digest(row["payload"]) for row in probes}
    if not probes or len(probes) != len(keys) or len(probes) > budget["probe_max"]:
        raise ValueError("Provide unique probes within the frozen probe budget.")

    plan = {"version": 1, "protocol": protocol, "search": search, "probes": probes,
            "batch_size": BATCH_SIZE, "verify_train": verify_train}
    plan["round_id"] = bench.digest(plan)[:32]
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / ".is-pilot.lock", timeout=0):
        path = directory / "pilot.plan.json"
        study._check_frozen(path, plan)
        bench.freeze(path, plan)
    return plan


def freeze_cached_plan(directory):
    """Dispatch a locked seed comparison using previously verified probe evidence."""
    with FileLock(directory / ".is-pilot.lock", timeout=0):
        frozen, development = study._load_study(directory)
        search = frozen.get("search", {})
        scope = frozen["scope"]
        budget = frozen["budget"]
        if (search.get("comparison") != study.SEED_COMPARISON or budget["probe_max"] != 0
                or budget["per_arm_max"] > 6 or any(scope["settings"].get(k) != v for k, v in
                                                  {"region": "USA", "universe": "TOP3000", "delay": 1}.items())):
            raise ValueError("Cached pilot requires USA TOP3000 D1, a locked seed comparison and zero new probes.")
        bank = bench.read_frozen(directory / "candidate_bank.json")
        study._check_bank(bank, frozen, development)
        lock = bench.read_frozen(directory / "shortlist.lock.json")
        study.verified_dispatch_union(lock, frozen)
        if bank["status"] != "READY" or lock["bank_sha256"] != bench.digest(bank) or not all(lock["ordered_arms"].values()):
            raise ValueError("Cached pilot requires a verified shortlist with candidates in both arms.")
        protocol = {k: v for k, v in frozen.items() if k not in ("development_sha256", "search")}
        plan = {"version": 1, "protocol": protocol, "search": search, "probes": [], "batch_size": BATCH_SIZE,
                "verify_train": False, "locked_inputs": bench.digest(lock)}
        plan["round_id"] = bench.digest(plan)[:32]
        bench.freeze(directory / "pilot.plan.json", plan)
        bench.freeze(directory / "pilot.probe.complete.json", {"round_id": plan["round_id"],
                     "bank_sha256": bench.digest(bank), "status": "READY"})
    return plan


def recordset(conn, aid, name):
    """Bound retry hints; return a distinct missing recordset for a settled 404."""
    deadline = time.time() + 45
    while time.time() < deadline:
        response = conn.bounded_get(f"/alphas/{aid}/recordsets/{name}", deadline, time.time)
        if response is None:
            raise SimulationPaused("Native evidence request timed out.", reason="WAITING_EVIDENCE")
        delay = delay_header(response.headers.get("Retry-After"), time.time(), 5 if response.status_code == 429 else 0)
        if delay or response.status_code == 429:
            if time.time() + delay >= deadline:
                raise SimulationPaused("BRAIN delayed a native recordset.", reason="WAITING_RATE",
                                       retry_at=time.time() + delay)
            time.sleep(max(1, delay))
            continue
        if response.status_code == 404:
            return []
        if response.status_code != 200:
            raise SimulationPaused(f"BRAIN recordset HTTP {response.status_code}.", reason="WAITING_EVIDENCE")
        data = response.json()
        columns = [field["name"] for field in data.get("schema", {}).get("properties", [])]
        if len(columns) != len(set(columns)):
            raise ValueError("Native recordset columns must be unique.")
        return [dict(zip(columns, row, strict=True)) for row in data.get("records") or []]
    raise SimulationPaused("BRAIN delayed a native recordset.", reason="WAITING_RATE")


def exact_turnover(stats, dates):
    rows = [r for r in stats if r.get("startDate") == dates[0] and r.get("endDate") == dates[-1]
            and study.finite(r.get("turnover")) and r["turnover"] >= 0]
    if len(rows) == 1:
        return {"start": dates[0], "end": dates[-1], "value": rows[0]["turnover"],
                "source": "BRAIN yearly-stats with explicit Train bounds"}
    return None


def native_train_turnover(alpha, protocol):
    train_days, validation, _ = study._split(protocol)
    train_stats, test_stats = alpha.get("train"), alpha.get("test")
    if not isinstance(train_stats, dict) or not isinstance(test_stats, dict):
        return None
    start, next_start = train_stats.get("startDate"), test_stats.get("startDate")
    value = train_stats.get("turnover")
    if (start not in {protocol["calendar"]["is_start"], train_days[0]} or not isinstance(next_start, str)
            or not train_days[-1] < next_start <= validation[0]
            or not study.finite(value) or value < 0):
        return None
    try:
        study._day(next_start)
    except ValueError:
        return None
    if train_stats.get("endDate", train_days[-1]) != train_days[-1]:
        return None
    return {"start": train_days[0], "end": train_days[-1], "value": value,
            "source": "BRAIN alpha train.turnover with verified train.startDate and test.startDate"}


def _native_pnl(conn, aid, dates, anchor):
    allowed = set(dates)
    allowed.add(anchor)
    return [[row["date"], row.get("pnl")] for row in recordset(conn, aid, "pnl") if row.get("date") in allowed]


def _native_identity(row, scope):
    alpha = row.get("alpha")
    aid = alpha.get("id") if isinstance(alpha, dict) else None
    if isinstance(aid, str) and study.IDENTIFIER.fullmatch(aid) and payload_matches(
        row["payload"], alpha, scope["account"], aid
    ):
        return aid
    return None


def _ledger(queue, phase, protocol):
    rows = []
    for raw in queue.occurrences(phase):
        aid = _native_identity(raw, protocol["scope"])
        alpha = raw.pop("alpha", None)
        stats = (alpha.get("is") or {}) if aid else {}
        if raw["disposition"] in {"verified", "reused"} and not aid:
            raw["disposition"] = "unverified_identity"
        rows.append({**raw, "phase": phase, "profile": queue.profile, "alpha_id": aid,
                     "native_is": {key: stats[key] for key in study.NATIVE_METRICS if study.finite(stats.get(key))},
                     "train_turnover": native_train_turnover(alpha, protocol) if aid else None,
                     "native_checks": stats.get("checks") if aid else None})
    return rows


def _counts(rows):
    counts = {key: sum(row.get("disposition") == value for row in rows) for key, value in (
        ("reused", "reused"), ("timed_out", TIMED_OUT), ("native_failed", NATIVE_FAILED),
        ("rejected", "rejected"), ("replay_blocked", "replay_blocked"),
    )}
    counts.update(planned=len(rows), accepted_new=sum(bool(row.get("accepted_new")) for row in rows),
                  accepted_groups=len({row.get("group_id") for row in rows if row.get("accepted_new")}),
                  reserved=sum(bool(row.get("reserved")) for row in rows),
                  late=sum(bool(row.get("late")) for row in rows),
                  verified_native=sum(bool(row["alpha_id"]) for row in rows))
    return counts


def _develop(directory, conn, plan, probe_rows):
    protocol = plan["protocol"]
    train, validation, _ = study._split(protocol)
    rows = []
    meta = {bench.digest(row["payload"]): row["term"] for row in plan["probes"]}
    for row in probe_rows:
        aid = row["alpha_id"]
        if aid is None:
            continue
        series = _native_pnl(conn, aid, train + validation, protocol["calendar"]["previous_session"])
        if series:
            rows.append({"payload": row["payload"], "term": meta[row["fingerprint"]],
                         "source": f"BRAIN recordsets/pnl — {aid}", "kind": "cumulative", "rows": series,
                         "train_turnover": row["train_turnover"]
                         or exact_turnover(recordset(conn, aid, "yearly-stats"), train)})
    config = {"scope": protocol["scope"], "calendar": protocol["calendar"], "development": rows,
              "scoring_policy": protocol["scoring_policy"], "search": plan["search"],
              "budget": {k: protocol["budget"][k] for k in study.DEFAULT_BUDGET}}
    study.prepare_config(directory, config)
    bank = study.discover(directory)
    if bank["status"] == "READY":
        study.lock_shortlist(directory)
    return bank


def _final(directory, conn, plan, ledger, lock):
    _, validation, dates = study._split(plan["protocol"])
    series = []
    # An attached receipt identifies the candidate that produced the evidence.
    for row in ledger["candidates"]:
        aid = row["alpha_id"]
        if aid:
            alpha = conn.alpha_result(aid)
            study._alpha_id(alpha, row["payload"], plan["protocol"]["scope"])
            series.append({"payload": row["payload"], "kind": "cumulative", "alpha": alpha,
                           "rows": _native_pnl(conn, aid, dates, validation[-1])})
    final_path = directory / "pilot.final.json"
    bench.write_json(final_path, {"scope": plan["protocol"]["scope"], "lock_sha256": bench.digest(lock),
                                  "source": "BRAIN recordsets/pnl after shortlist lock", "series": series})
    return study.report(directory, final_path, pilot=ledger)


def align_native_train(directory, conn):
    """Correct the planned Train boundary from receipt-verified provider dates."""
    with FileLock(directory / ".is-pilot.lock", timeout=0):
        plan = bench.read_frozen(directory / "pilot.plan.json")
        protocol, run_id = plan["protocol"], plan["round_id"]
        scope = protocol["scope"]
        if conn.account != scope["account"]:
            raise ValueError("BRAIN account differs from the frozen pilot.")
        alignment = directory / "pilot.calendar.alignment.json"
        if alignment.is_file():
            return bench.read_frozen(alignment)
        marker = bench.read_frozen(directory / "pilot.probe.complete.json")
        if not plan["verify_train"] or marker["status"] != "INSUFFICIENT_TRAIN_METRICS":
            raise ValueError("Alignment is available after a probe date mismatch blocks Train scoring.")
        with account_lock(worker.RUNS, conn.account), closing(SimulationQueue(
            worker.RUNS, conn, f"is_{run_id}", reuse=True,
        )) as queue:
            if queue.occurrences(f"{run_id}:{RESEARCH_CANDIDATES}") or queue.occurrences(f"{run_id}:remaining:terms"):
                raise ValueError("Train alignment requires the initial probe batch only.")
            dates_by_alpha = {}
            for row in queue.occurrences(f"{run_id}:terms"):
                aid = _native_identity(row, scope)
                alpha = row.get("alpha") or {}
                train, test = alpha.get("train") or {}, alpha.get("test") or {}
                date = test.get("startDate")
                if not aid:
                    continue
                if train.get("startDate") != protocol["calendar"]["is_start"] or not isinstance(date, str):
                    raise ValueError("An identified probe lacks native Train/Test boundary evidence.")
                dates_by_alpha[aid] = study._day(date)
        if not dates_by_alpha or len(set(dates_by_alpha.values())) != 1:
            raise ValueError("Verified probes do not establish a common BRAIN Test start date.")
        start = next(iter(dates_by_alpha.values()))
        _, previous_validation, final = study._split(protocol)
        validation_sessions = sum(start <= day < final[0] for day in protocol["calendar"]["sessions"])
        if validation_sessions < len(final) or validation_sessions == len(previous_validation):
            raise ValueError("A corrected Train boundary must change the split and preserve sufficient Validation.")
        corrected = study._protocol({
            "scope": scope, "calendar": protocol["calendar"],
            "scoring_policy": {**protocol["scoring_policy"], "validation_sessions": validation_sessions},
            "budget": {key: protocol["budget"][key] for key in study.DEFAULT_BUDGET},
        })
        proof = {"initial_plan_sha256": bench.digest(plan), "native_test_start": start,
                 "source": "Receipt-verified BRAIN alpha.train.startDate and alpha.test.startDate",
                 "alpha_ids": sorted(dates_by_alpha), "protocol": corrected}
        bench.freeze(alignment, proof)
        return proof


def advance(directory, conn, stage, *, progress=None, check_catalog=False):
    if stage not in {"probe", "candidates"}:
        raise ValueError("Choose probe or candidates.")
    with FileLock(directory / ".is-pilot.lock", timeout=0):
        plan = bench.read_frozen(directory / "pilot.plan.json")
        if "locked_inputs" in plan and stage != "candidates":
            raise ValueError("The cached pilot only runs the candidates phase.")
        artifacts = directory
        alignment = directory / "pilot.calendar.alignment.json"
        if alignment.is_file():
            corrected = bench.read_frozen(alignment)
            if corrected["initial_plan_sha256"] != bench.digest(plan):
                raise ValueError("Native calendar alignment does not match this pilot.")
            plan = {**plan, "protocol": corrected["protocol"]}
            artifacts = directory / "native-aligned"
        protocol, run_id = plan["protocol"], plan["round_id"]
        scope = protocol["scope"]
        if conn.account != scope["account"]:
            raise ValueError("BRAIN account differs from the frozen pilot.")
        probe_phase, candidate_phase = f"{run_id}:terms", f"{run_id}:{RESEARCH_CANDIDATES}"
        extra_phase = f"{run_id}:remaining:terms"
        probe_marker = artifacts / "pilot.probe.complete.json"
        if stage == "probe" and probe_marker.is_file():
            saved = bench.read_frozen(probe_marker)
            if saved["round_id"] != run_id:
                raise ValueError("Probe completion marker belongs to a different pilot.")
            return {"status": "PROBE_COMPLETE" if saved["status"] == "READY" else saved["status"],
                    "budget": study._read(directory / "pilot.ledger.json")["budget"]}
        bank = lock = None
        dispatch = []
        if stage == "candidates":
            if not probe_marker.is_file():
                raise ValueError("Complete the probe phase before dispatching candidates.")
            marker = bench.read_frozen(probe_marker)
            if marker["round_id"] != run_id or marker["status"] != "READY":
                raise ValueError(f"{marker['status']}: probe phase has no eligible locked shortlist.")
            frozen, development = study._load_study(artifacts)
            bank = bench.read_frozen(artifacts / "candidate_bank.json")
            study._check_bank(bank, frozen, development)
            if ({k: v for k, v in frozen.items() if k not in ("development_sha256", "search")} != protocol
                    or frozen.get("search") != plan["search"]):
                raise ValueError("Development protocol differs from the frozen pilot.")
            lock = bench.read_frozen(artifacts / "shortlist.lock.json")
            if lock["bank_sha256"] != bench.digest(bank) or marker["bank_sha256"] != lock["bank_sha256"]:
                raise ValueError("Shortlist does not match the frozen Train bank.")
            if "locked_inputs" in plan and plan["locked_inputs"] != bench.digest(lock):
                raise ValueError("Cached pilot does not match the frozen shortlist.")
            dispatch = study.verified_dispatch_union(lock, frozen)

        worker.RUNS.mkdir(parents=True, exist_ok=True)
        with account_lock(worker.RUNS, conn.account):
            if telegram_pending(worker.RUNS, conn.account) or native_pending(conn.account):
                raise SimulationPaused("Another run is using this BRAIN account.")
            if "locked_inputs" in plan and unresolved(worker.RUNS, conn.account, resuming=(f"is_{run_id}", run_id),
                                                     allow_detached=True):
                raise SimulationPaused("Another round has unresolved BRAIN receipts.")
            budget = protocol["budget"]
            if check_catalog:
                settings = scope["settings"]
                if not any(row["Region"] == "USA" and int(row["Delay"]) == 1 and "TOP3000" in row["Universe"]
                           and settings["neutralization"] in row["Neutralization"] for row in conn.settings_catalog()):
                    raise ValueError("BRAIN did not verify the locked USA TOP3000 D1 settings.")
                if stage == "probe":
                    catalogs = {dataset: {r["id"] for r in conn.fields(dataset, "USA", "TOP3000", 1)}
                                for dataset in scope["datasets"]}
                    if any(r["term"]["field"] not in catalogs[r["term"]["dataset"]] for r in plan["probes"]):
                        raise ValueError("A frozen probe field is no longer available in its BRAIN dataset.")
            with closing(SimulationQueue(
                worker.RUNS, conn, f"is_{run_id}", slots=SLOTS, reuse=True, run_rounds=(run_id,),
                alpha_limit=budget["total_max"],
                phase_limits={"terms": budget["probe_max"], "candidates": 2 * budget["per_arm_max"]},
            )) as queue:
                probes = [r["payload"] for r in plan["probes"]]
                split = plan["verify_train"] and len(probes) > BATCH_SIZE
                phase = candidate_phase if stage == "candidates" else probe_phase
                payloads = [r["payload"] for r in dispatch] if stage == "candidates" else (
                    probes[:BATCH_SIZE] if split else probes)

                def run_phase(current, batch, payload_list):
                    output = (lambda counts: progress({"batch": batch, **counts})) if progress else None
                    queue.execute(current, payload_list, plan["batch_size"], progress=output, blocked_ops=blocked)

                paused = None
                try:
                    blocked = frozenset()
                    if check_catalog:
                        manifest = probes if stage == "probe" else payloads
                        requested = {op for p in manifest for op in worker.TERM_CALL.findall(p["regular"])}
                        blocked = requested - conn.regular_operators()
                    run_phase(phase, "probe" if stage == "probe" else "candidates", payloads)
                    if stage == "probe" and split and any(
                        row["train_turnover"] for row in _ledger(queue, probe_phase, protocol)
                    ):
                        run_phase(extra_phase, "probe_remaining", probes[BATCH_SIZE:])
                except SimulationPaused as error:
                    paused = {"status": error.reason, "retry_at": error.retry_at, "reason": str(error)}
                except client.SessionGone as error:
                    paused = {"status": "AUTH_REQUIRED", "reason": str(error)}
                probe_rows = _ledger(queue, probe_phase, protocol) + _ledger(queue, extra_phase, protocol)
                candidate_rows = _ledger(queue, candidate_phase, protocol)
                by_key = {row["fingerprint"]: row["positions"] for row in dispatch}
                for row in candidate_rows:
                    if row["fingerprint"] in by_key:
                        row["positions"] = by_key[row["fingerprint"]]
                probes, candidates = _counts(probe_rows), _counts(candidate_rows)
                candidates["shared"] = sum(len(row.get("positions", [])) == 2 for row in candidate_rows)
                arms = {arm: _counts([r for r in candidate_rows if
                                      any(p["arm"] == arm for p in r.get("positions", []))])
                        for arm in study.arm_names({"search": plan["search"]})}
                ledger = {"round_id": run_id, "batch_size": plan["batch_size"], "probes": probe_rows,
                          "candidates": candidate_rows, "lock_sha256": bench.digest(lock) if lock else None,
                          "budget": {"maximum": budget["total_max"], "probe": probes, "candidates": candidates,
                                     "arms": arms, "total_accepted_new": probes["accepted_new"] + candidates["accepted_new"],
                                     "total_reserved": probes["reserved"] + candidates["reserved"]}}
                bench.write_json(directory / "pilot.ledger.json", ledger)
                if artifacts != directory:
                    bench.write_json(artifacts / "pilot.ledger.json", ledger)
                if paused:
                    return {**paused, "budget": ledger["budget"]}
                if stage == "probe":
                    bank = _develop(artifacts, conn, plan, probe_rows)
                    bench.freeze(probe_marker, {"round_id": run_id, "bank_sha256": bench.digest(bank),
                                                "status": bank["status"]})
                    return {"status": "PROBE_COMPLETE" if bank["status"] == "READY" else bank["status"],
                            "budget": ledger["budget"], "excluded_terms": bank["excluded_terms"]}
                return _final(artifacts, conn, plan, ledger, lock)
