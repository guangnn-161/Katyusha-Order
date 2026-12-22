"""Freeze and run matched BRAIN transport/window pilots, then assess evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import shutil
import sys
from collections import Counter
from dataclasses import asdict, replace
from datetime import date, datetime, timezone
from importlib import import_module
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from uuid import uuid4

from filelock import FileLock
import numpy as np

from . import benchmark as bench, client, memetic, qualification, worker
from .simulation_queue import SimulationPaused, SimulationQueue


def prepare(spec, ace):
    kind = spec["kind"]
    if kind not in {"transport", "windows"}:
        raise ValueError("Study kind must be transport or windows.")
    dataset, seed, pairs = spec["dataset"], spec["seed"], spec["pairs"]
    windows = spec["windows"]
    window_limit = 40
    if (not bench.TOKEN.fullmatch(dataset) or type(seed) is not int or not 2 <= len(pairs) <= window_limit
            or not windows or len(set(windows)) != len(windows) or len(windows) > len(pairs)
            or any(type(w) is not int or not 2 <= w <= 365 for w in windows)):
        raise ValueError("Invalid cohort, seed or window coverage.")
    if (kind == "windows" and windows == [22]) or (kind == "transport" and len(pairs) % 2):
        raise ValueError("Window study needs a non-W22 lookback; transport needs equal arm sizes.")
    if kind == "transport" and len(windows) > len(pairs) // 2:
        raise ValueError("Transport needs one matched pair per configured window.")
    size = spec.get("batch_size", 2)
    backfill = spec.get("backfill_window", 22)
    if type(size) is not int or not 2 <= size <= 10 or type(backfill) is not int or not 2 <= backfill <= 365:
        raise ValueError("Batch size must be 2–10 and backfill window 2–365.")
    identities = {(p["field"], p["operator"]) for p in pairs}
    if len(identities) != len(pairs):
        raise ValueError("Use each field/operator pair at most once.")
    for pair in pairs:
        if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", pair["field"])
                or pair["field_type"] not in {"MATRIX", "VECTOR"} or pair["operator"] not in worker.OPS[1:]):
            raise ValueError("A cohort field or operator has an unsupported signature.")
        if not qualification.finite(pair.get("coverage")) or not 0 <= pair["coverage"] <= 1:
            raise ValueError("Cohort coverage must be a fraction between 0 and 1.")
    pairs = list(pairs)
    random.Random(seed).shuffle(pairs)

    def row(pair, window):
        field = pair["field"]
        value = field if pair["field_type"] == "MATRIX" else f"vec_avg({field})"
        if not pair.get("coverage", 0) >= .95:
            value = f"ts_backfill({value}, {backfill})"
        expression = f"rank({pair['operator']}({value}, {window}))"
        payload = ace.generate_alpha(regular=expression, nan_handling="ON", neutralization=bench.NEUTRALIZATION)
        return {**pair, "window": window, "payload": payload}

    if kind == "windows":
        arms = {"w22": [row(p, 22) for p in pairs],
                "multi_window": [row(p, windows[i % len(windows)]) for i, p in enumerate(pairs)]}
    else:
        arms = {name: [row(p, windows[i % len(windows)]) for i, p in enumerate(pairs[offset::2])]
                for offset, name in enumerate(("single", "multi"))}
    return {"kind": kind, "context": bench.CONTEXT, "dataset": dataset, "seed": seed, "arms": arms,
            "batch_size": size, "backfill_window": backfill}


def _identities(study, conn):
    from .benchmark_native import account_key

    settings = conn.settings_catalog()
    if not any(row["Region"] == "USA" and row["Delay"] == 1 and "TOP3000" in row["Universe"]
               and bench.NEUTRALIZATION in row["Neutralization"] for row in settings):
        raise ValueError("BRAIN did not verify the study context.")
    datasets = conn.datasets("USA", "TOP3000", 1)
    if study["dataset"] not in {row["id"] for row in datasets}:
        raise ValueError("Dataset is unavailable for this BRAIN context.")
    fields = {r["id"]: r["type"] for r in conn.fields(study["dataset"], "USA", "TOP3000", 1)}
    operators = conn.regular_operators()
    for arm in study["arms"].values():
        for row in arm:
            payload = row["payload"]
            if fields.get(row["field"]) != row["field_type"] or set(worker.TERM_CALL.findall(
                payload["regular"]
            )) - operators or any(payload["settings"].get(k) != v for k, v in bench.CONTEXT.items()):
                raise ValueError("A frozen payload no longer matches the live catalog.")
    return account_key(conn.account)


def run(study, conn, work_dir, budget):
    from .benchmark_native import account_key, native_pending

    run_hash = bench.digest(study)
    unique = {bench.digest(row["payload"]): row["payload"] for arm in study["arms"].values() for row in arm}
    if type(budget) is not int or budget < len(unique):
        raise ValueError(f"Frozen study requires a budget of at least {len(unique)} alpha simulations.")
    root = worker.RUNS
    root.mkdir(parents=True, exist_ok=True)
    report_file = work_dir / "native_report.json"
    owner = account_key(conn.account)
    with FileLock(str(root / f"account_{owner}.lock"), timeout=0):
        if native_pending(conn.account):
            raise SimulationPaused("Benchmark 001 has unresolved simulations.")
        _identities(study, conn)
        bench.freeze(work_dir / "identity.json", {"owner": owner, "manifest": run_hash, "budget": budget})
        if report_file.exists():
            return bench.read_frozen(report_file)
        queue = SimulationQueue(root, conn, f"study-{run_hash}")
        try:
            phases = {}
            if study["kind"] == "transport":
                for name, arm in study["arms"].items():
                    size = 1 if name == "single" else study["batch_size"]
                    values = [row["payload"] for row in arm]
                    results = queue.execute(name, values, size)
                    phases[name] = (queue.stats(name), dict(zip(map(bench.digest, values), results)))
            else:
                results = queue.execute("matched-windows", list(unique.values()), study["batch_size"])
                phases["matched-windows"] = (queue.stats("matched-windows"), dict(zip(unique, results)))
            native = {fp: alpha for _, values in phases.values() for fp, alpha in values.items()}
            arms = {name: [{"fingerprint": fp, "window": row["window"], "alpha_id": native[fp].get("id"),
                            "is": {key: (native[fp].get("is") or {}).get(key)
                                   for key in ("sharpe", "fitness", "turnover")},
                            "error": native[fp].get("error")}
                           for row in arm if (fp := bench.digest(row["payload"])) in native]
                    for name, arm in study["arms"].items()}
            complete = all(all(row["alpha_id"] for row in arm) for arm in arms.values())
            report = {"manifest": run_hash, "kind": study["kind"], "evidence": "NATIVE_DISCOVERY",
                      "status": ("COMPLETE_NATIVE_OBSERVATIONS" if complete else "INSUFFICIENT_EVIDENCE"),
                      "quota_budget": budget, "unique_payloads": len(unique),
                      "transport": {name: stats for name, (stats, _) in phases.items()}, "arms": arms}
            if study["kind"] == "windows":
                paired = {}
                for metric in ("sharpe", "fitness", "turnover"):
                    changes = [right["is"][metric] - left["is"][metric]
                               for left, right in zip(arms["w22"], arms["multi_window"], strict=True)
                               if left["fingerprint"] != right["fingerprint"]
                               and all(qualification.finite(r["is"][metric]) for r in (left, right))]
                    paired[metric] = {"n": len(changes), "median_delta": median(changes) if changes else None}
                report["paired_delta_native_is"] = paired
            bench.freeze(report_file, report)
            return report
        finally:
            queue.close()


def holdout(shortlist, evidence, *, locked_at, start, end):
    """Assess a newly observed forward period against an already frozen shortlist."""
    first, last, locked = (date.fromisoformat(value) for value in (start, end, locked_at))
    if not locked < first <= last:
        raise ValueError("A verified forward period must begin after the shortlist was locked.")
    if evidence.get("shortlist_sha256") != bench.digest(shortlist) or not evidence.get("source"):
        raise ValueError("Held-out evidence is not bound to this shortlist/source.")
    if date.fromisoformat(evidence["observed_at"]) <= last:
        raise ValueError("Observe the evidence after the complete held-out period.")
    daily = evidence["daily_pnl"]
    arms = {}
    for name, payloads in shortlist["arms"].items():
        measured = []
        for p in payloads:
            points = daily.get(bench.digest(p), {})
            series = [points[day] for day in sorted(points) if first <= date.fromisoformat(day) <= last]
            if len(series) >= 250 and all(qualification.finite(value) for value in series):
                measured.append(float(memetic.sharpe(np.asarray(series))))
        arms[name] = {"planned": len(payloads), "measured": len(measured), "sharpe": measured}
    complete = len(arms) == 2 and all(v["planned"] and v["planned"] == v["measured"] for v in arms.values())
    counts = {a["planned"] for a in arms.values()}
    return {"status": "HOLDOUT_REPORTED" if complete and len(counts) == 1 else "INSUFFICIENT_EVIDENCE",
            "evidence": "USER_SUPPLIED_FORWARD_SERIES", "source": evidence["source"],
            "period": [start, end], "shortlist_sha256": bench.digest(shortlist), "arms": arms}


def memetic_protocol(kind, config, profile, datasets, snapshot):
    """Build paired arms from one frozen seed, catalog and starting snapshot."""
    if type(config.rng_seed) is not int:
        raise ValueError("A Memetic protocol needs a fixed integer seed.")
    base = replace(config, extra_control=False, mutations_enabled=False, research_only=True, search_seeds=1,
                   search_budget_per_seed=None, search_max_workers=None, candidate_limit=worker.N_SIM)
    if kind == "mutation":
        arms = {"extra_control": replace(base, extra_control=True),
                "mutation": replace(base, mutations_enabled=True)}
    elif kind == "datasets":
        arms = {"single": replace(base, mixed_datasets=False), "mixed": replace(base, mixed_datasets=True)}
    elif kind == "templates":
        arms = {"legacy": replace(base, template_set="legacy"), "numeric_v1": replace(base, template_set="numeric_v1")}
    elif kind == "smoke":
        arms = {"smoke": replace(config, research_only=True)}
    else:
        raise ValueError("Unknown Memetic study kind.")
    snapshot_key = bench.digest(snapshot)
    encoded = {}
    for name, options in arms.items():
        options.validate()
        extra = options.mutation_size + options.control_size + options.pruning_size
        base_limit = options.rounds * (options.seeds + options.candidate_limit)
        encoded[name] = {"settings": json.loads(json.dumps(asdict(options))), "snapshot_key": snapshot_key,
                         "budget": {"base": base_limit, "extra": options.rounds * extra,
                                    "total": base_limit + options.rounds * extra}}
    return {"version": 1, "kind": kind, "profile": profile, "datasets": list(datasets),
            "snapshot": snapshot, "snapshot_key": snapshot_key, "arms": encoded}


def memetic_observation(root, account, profile, records, round_ids, *, completed, run_id):
    """Read exact account/round/payload occurrences and provider acceptance from the queue."""
    from contextlib import closing
    from .result_reader import connect_readonly, read_json_lines, read_queue
    from .simulation_queue import account_path, round_simulation_progress

    path = account_path(root, account)
    native, groups, _ = read_queue(path) if path.is_file() else ([], [], [])
    ids = set(round_ids)
    by_key = {(row["run"], row["expr"], row["alpha_id"], row.get("payload_key")): row
              for row in native if row["profile"] == profile and row["run"] in ids
              and row["status"] == "simulation_saved"}
    rows = []
    for _, row in read_json_lines(records / "sims.jsonl", []):
        if row.get("run_id") not in ids:
            continue
        match = next((n for (rid, expr, aid, fp), n in by_key.items()
                      if (rid, expr, aid) == (row["run_id"], row.get("expr"), row.get("alpha_id"))
                      and (not row.get("payload_key") or row["payload_key"] == fp)), None)
        if match is None and row.get("verdict") != "error":
            continue
        native_checks = {key: [value.get("result"), value.get("value")]
                         for key, value in (match["checks"] if match else {}).items()}
        rows.append({**row, "payload_key": match.get("payload_key") if match else row.get("payload_key"),
                     "coverage": (match.get("coverage") if match else None),
                     "checks": {**native_checks, **(row.get("checks") or {})},
                     "cache": bool(match and "tái dùng" in match["ref"]),
                     "phase": row.get("phase", "research-candidates")})
    keys = {row["payload_key"] for row in rows if row.get("alpha_id") and row["payload_key"]}
    shortlist = {}
    if path.is_file() and keys:
        with closing(connect_readonly(path)) as db:
            for phase, manifest in db.execute("SELECT phase,manifest FROM phases WHERE profile=?", (profile,)):
                if phase.partition(":")[0] not in ids:
                    continue
                for payload in json.loads(manifest)[1]:
                    key = bench.digest(payload)
                    if key in keys:
                        shortlist[key] = payload
    phase_counts = {}
    for round_id in round_ids:
        _, last = round_simulation_progress(root, account, round_id)
        for phase, values in last.get("per_phase", {}).items():
            totals = phase_counts.setdefault(phase, Counter())
            totals.update({key: values.get(key, 0) for key in (
                "selected", "accepted", "reused", "completed", "verified", "reserved", "reconcile", "queued",
                "native_failed", "timed_out", "late", "pnl_timed_out", "replay_blocked",
            )})
            totals["active"] = max(totals["active"], values["active"])
    history = [row for _, row in read_json_lines(records / "rounds.jsonl", []) if row.get("run_id") in ids]
    return {"run_id": run_id, "round_ids": list(round_ids), "completed": completed,
            "phase_counts": {key: dict(value) for key, value in phase_counts.items()},
            "rows": rows, "history": history, "shortlist": list(shortlist.values()),
            "groups_needing_reconciliation": sum(
                group["status"] in ("sending", "reconcile") and not group.get("detached") for group in groups
                if group["run"] in ids and group["profile"] == profile
            )}


def memetic_report(protocol, observations, *, forward=None):
    """Distinguish actual new cost, pending checks, discovery and forward evidence."""
    from .simulation_queue import stage_name

    arms = {}
    for name, arm in protocol["arms"].items():
        record = observations.get(name)
        if record is None:
            arms[name] = {"budget": arm["budget"], "status": "NOT_RUN"}
            continue
        phases = record["phase_counts"]
        new = sum(v["accepted"] for v in phases.values())
        reused = sum(v["reused"] for v in phases.values())
        verdicts = Counter(row.get("verdict") or "unverified" for row in record["rows"])
        new_pass = sum(row.get("verdict") == "pass" and not row.get("cache") for row in record["rows"])
        metrics = {}
        for stage in ("candidates", "mutations", "extra_control", "pruning"):
            if stage == "pruning" and stage not in phases:
                continue
            rows = [row for row in record["rows"] if stage_name(row.get("phase", "")) == stage]
            samples = {key: [row[key] for row in rows if qualification.finite(row.get(key))]
                       for key in ("sharpe", "fitness", "turnover", "coverage")}
            for gate in ("SELF_CORRELATION", "PROD_CORRELATION"):
                samples[gate] = [entry[1] for row in rows
                                 if isinstance(entry := (row.get("checks") or {}).get(gate), (list, tuple))
                                 and len(entry) > 1 and qualification.finite(entry[1])]
            samples["parent_pnl_correlation"] = [
                paired["correlation"] for row in rows if (paired := row.get("paired"))
                and qualification.finite(paired.get("correlation"))
            ]
            metrics[stage] = {metric: {"n": len(values), "median": median(values) if values else None}
                              for metric, values in samples.items()}
        arms[name] = {"budget": arm["budget"], "run_id": record["run_id"],
                      "status": "OBSERVED" if record["completed"] else "INCOMPLETE",
                      "accepted_new": new, "reused": reused, "verdicts": dict(verdicts), "phase_counts": phases,
                      "native_in_sample": metrics, "passed_per_100_new": (100 * new_pass / new) if new else None}
        for key in ("native_failed", "timed_out", "late", "pnl_timed_out", "replay_blocked"):
            arms[name][key] = sum(value.get(key, 0) for value in phases.values())
    observed = [value for value in arms.values() if value["status"] == "OBSERVED"]
    bound = all(observations.get(name, {}).get("snapshot_key") == protocol["snapshot_key"] for name in arms)
    delta = observed[1]["accepted_new"] - observed[0]["accepted_new"] if len(observed) == 2 else None
    comparable = (len(arms) == len(observed) == 2 and bound and delta == 0 and observed[0]["accepted_new"] > 0)
    smoke = protocol["kind"] == "smoke" and len(observed) == 1 and observed[0]["accepted_new"] > 0
    forward_result = None
    if forward and comparable:
        shortlist = forward["shortlist"]
        if set(shortlist["arms"]) != set(arms) or any(
                {bench.digest(payload) for payload in payloads} != {
                    row.get("payload_key") for row in observations[name]["rows"] if row.get("alpha_id")
                } for name, payloads in shortlist["arms"].items()):
            raise ValueError("Forward shortlist does not match the verified arm occurrences.")
        forward_result = holdout(**forward)
    return {"protocol_key": bench.digest(protocol), "kind": protocol["kind"], "arms": arms,
            "status": "SMOKE_PASSED" if smoke else ("DISCOVERY_MEASURED" if comparable else "INSUFFICIENT_EVIDENCE"),
            "discovery_status": "DISCOVERY_MEASURED" if comparable else "INSUFFICIENT_EVIDENCE",
            "equal_actual_cost": comparable, "second_minus_first_new": delta,
            "holdout_status": forward_result["status"] if forward_result else "INSUFFICIENT_EVIDENCE",
            "forward": forward_result}


def _study_files(profile, available):
    """Select the inputs influencing discovery without copying a checkpoint or credentials."""
    from .result_reader import read_object

    files = [profile / name for name in ("state.json", "sims.jsonl", "simmed.json")]
    for dataset, _ in available:
        pool = profile / f"terms_{dataset}.json"
        files.append(pool)
        for row in read_object(pool, []).values():
            aid = row.get("alpha_id") if isinstance(row, dict) else None
            if isinstance(aid, str) and re.fullmatch(r"[A-Za-z0-9_-]+", aid):
                files.append(profile / f"pnl_{aid}.npy")
    files.extend(profile.glob("archive_*.json"))
    return sorted({path for path in files if path.is_file() and path.resolve().parent == profile.resolve()})


def _file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def freeze_memetic_comparison(conn, kind, config, directory):
    """Capture one baseline for all arms while holding the existing account lock."""
    from . import notebook_app as app
    from .run_service import account_lock

    config.validate()
    if config.rng_seed is None:
        raise ValueError("Set rng_seed before preparing a comparison.")
    owner = bench.digest(conn.account)[:16]
    path = directory / "protocol.json"
    if path.is_file():
        saved = bench.read_frozen(path)
        if saved["snapshot"]["account_key"] != owner or saved["kind"] != kind:
            raise ValueError("This folder already holds a different protocol.")
        return saved
    if not any(row["Region"] == config.region and int(row["Delay"]) == config.delay
               and config.universe in row["Universe"] and config.neutralization in row["Neutralization"]
               for row in conn.settings_catalog()):
        raise ValueError("BRAIN did not verify the comparison context.")
    available = app.dataset_choices(conn.datasets(*config.catalog_context), config)
    profile, _ = app.worker_profile(conn.account, config, available)
    source = worker.RUNS / profile
    frozen = directory / "frozen"
    frozen.mkdir(parents=True, exist_ok=True)
    with account_lock(worker.RUNS, conn.account):
        files = {}
        for item in _study_files(source, available):
            target = frozen / item.name
            shutil.copyfile(item, target)
            files[item.name] = _file_hash(target)
        catalogs = {}
        for ds, _ in available:
            rows = [r for r in conn.fields(ds, *config.catalog_context)
                    if r.get("type") in ("MATRIX", "VECTOR") and worker.FIELD_TOKEN.fullmatch(r["id"])
                    and not worker.META.search(r["id"]) and qualification.finite(r.get("coverage"))]
            cut = min(.6, max((r["coverage"] for r in rows), default=0))
            catalogs[ds] = [{"id": r["id"], "type": r["type"], "coverage": r["coverage"],
                             "alphaCount": r.get("alphaCount")} for r in rows if r["coverage"] >= cut > 0]
        book_ids, missing = [], []
        for alpha_id in dict.fromkeys(row["id"] for row in conn.active()):
            if not isinstance(alpha_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", alpha_id):
                continue
            cached = source / "book" / f"{alpha_id}.npy"
            target = frozen / f"book_{alpha_id}.npy"
            if cached.is_file() and cached.resolve().is_relative_to(source.resolve()):
                shutil.copyfile(cached, target)
            else:
                series = conn.pnl(alpha_id)
                if not series:
                    missing.append(alpha_id)
                    continue
                days, values = series
                np.save(target, np.array([days, np.asarray(values).astype(str)]))
            files[target.name] = _file_hash(target)
            book_ids.append(alpha_id)
        snapshot = {"account_key": owner, "available": [list(pair) for pair in available],
                    "files": files, "catalogs": catalogs, "operators": sorted(conn.regular_operators()),
                    "book_ids": book_ids, "missing_book_ids": missing, "concentrated_fields": sorted(worker.cw_fields()),
                    "locked_at": datetime.now(timezone.utc).isoformat()}
        protocol = memetic_protocol(kind, config, profile, [ds for ds, _ in available], snapshot)
        bench.freeze(path, protocol)
    return protocol


def _check_study_inputs(directory, snapshot):
    for name, expected in snapshot["files"].items():
        source = directory / "frozen" / name
        if Path(name).name != name or not source.is_file() or _file_hash(source) != expected:
            raise ValueError("Frozen study input has changed.")


def run_memetic_arm(conn, directory, name):
    """Run only the requested matched arm, with its own work files and the shared account queue."""
    from . import notebook_app as app
    from .benchmark_native import native_pending
    from .run_service import account_lock, phase_alpha_limits, telegram_pending
    from .simulation_queue import unresolved

    protocol = bench.read_frozen(directory / "protocol.json")
    snapshot = protocol["snapshot"]
    if snapshot["account_key"] != bench.digest(conn.account)[:16] or name not in protocol["arms"]:
        raise ValueError("Arm or authenticated account does not match the frozen protocol.")
    _check_study_inputs(directory, snapshot)
    arm = protocol["arms"][name]
    options = app.Settings.from_saved(arm["settings"])
    profile, _ = app.worker_profile(conn.account, options, snapshot["available"])
    if profile != protocol["profile"]:
        raise ValueError("Profile no longer matches its frozen input.")
    run_id = bench.digest([protocol, name])[:32]
    round_ids = [bench.digest([run_id, i])[:32] for i in range(options.rounds)]
    output = directory / "arms" / name
    with account_lock(worker.RUNS, conn.account):
        if telegram_pending(worker.RUNS, conn.account) or native_pending(conn.account):
            raise SimulationPaused("Tài khoản đang có ca khác.")
        if not (output / "identity.json").exists():
            output.mkdir(parents=True, exist_ok=True)
            for file in snapshot["files"]:
                shutil.copyfile(directory / "frozen" / file, output / file)
            bench.freeze(output / "identity.json", {"run_id": run_id, "snapshot_key": protocol["snapshot_key"]})
        elif bench.read_frozen(output / "identity.json") != {"run_id": run_id, "snapshot_key": protocol["snapshot_key"]}:
            raise ValueError("The arm workspace belongs to a different protocol.")
        progress = PilotProgress()
        operators = conn.regular_operators() & set(snapshot["operators"])
        instance = app.make_worker(conn, options, snapshot["available"], progress=progress, operator_names=operators)
        instance.name, instance.dir = f"study_{run_id}", output
        instance.logf = output / "worker.log"
        instance.state = instance._read("state.json", {"rounds": 0, "dry": 0, "datasets": {}})
        instance.niche["idx"] = instance.state.get("dataset_idx", 0) % len(instance.niche["datasets"])
        instance._fields = lambda ds: snapshot["catalogs"].get(ds, [])
        instance.excluded_fields = set(snapshot["concentrated_fields"])
        books = [instance._load_pnl(output / f"book_{alpha_id}.npy") for alpha_id in snapshot["book_ids"]]
        instance.book = lambda days: [np.array([series.get(day, 0.) for day in days]) for series in books]
        completed = instance.state.get("completed_run")
        offset = round_ids.index(completed) + 1 if completed in round_ids else 0
        if offset < len(round_ids) and unresolved(worker.RUNS, conn.account,
                                                   resuming=(instance.name, round_ids[offset]), allow_detached=True):
            raise SimulationPaused("Tài khoản còn nhóm cần đối soát hoặc thuộc vòng khác.")
        instance.batch_size = options.probe_batch_size
        instance.queue = SimulationQueue(worker.RUNS, conn, instance.name, slots=options.concurrency, reuse=True,
                                         run_rounds=round_ids, alpha_limit=arm["budget"]["total"],
                                         phase_limits=phase_alpha_limits(options.seeds, options.mutation_size,
                                                                         options.control_size,
                                                                         pruning_size=options.pruning_size,
                                                                         candidate_limit=options.candidate_limit))
        try:
            for i, round_id in enumerate(round_ids[offset:], start=offset):
                instance.rng = random.Random(options.rng_seed + i)
                memetic.SR_PICK, memetic.FIT_PICK = app.DEFAULT_SR, app.DEFAULT_FIT
                progress.start_round(i + 1)
                instance.round(round_id=round_id)
        except (SimulationPaused, client.SessionGone) as error:
            progress.pause(str(error))
        finally:
            instance.queue.close()
        observation = memetic_observation(worker.RUNS, conn.account, instance.name, output, round_ids,
                                          completed=instance.state.get("completed_run") == round_ids[-1],
                                          run_id=run_id)
        observation.update(snapshot_key=protocol["snapshot_key"], pause_reason=progress.reason)
        bench.write_json(output / "observation.json", observation)
    observations = {key: json.loads(path.read_text(encoding="utf-8")) for key in protocol["arms"]
                    if (path := directory / "arms" / key / "observation.json").exists()}
    report = memetic_report(protocol, observations)
    bench.write_json(directory / "report.json", report)
    if all(observations.get(key, {}).get("completed") for key in protocol["arms"]):
        bench.freeze(directory / "shortlist.json", {
            "protocol_key": bench.digest(protocol),
            "arms": {key: observations[key]["shortlist"] for key in protocol["arms"]},
        })
    return report


class PilotProgress:
    def __init__(self):
        self.reason = None
        self.last = {}

    def start_round(self, number):
        print(f"ROUND {number}", flush=True)

    def phase(self, message, **kwargs):
        if "lượt đánh giá" not in message:
            print(message, flush=True)

    def queue_state(self, state):
        stage = state["batch"]
        counts = {key: state[key] for key in ("total", "accepted", "verified", "completed", "reused", "active", "quota")}
        if self.last.get(stage) != counts:
            self.last[stage] = counts
            print(json.dumps({"phase": stage, **counts}), flush=True)

    def begin_batch(self, *_):
        pass

    def advance(self, *_):
        pass

    def pause(self, message):
        self.reason = message


def _pilot_datasets(conn, options):
    from contextlib import closing
    from .notebook_app import Settings, dataset_choices, worker_profile
    from .result_reader import connect_readonly

    available = dataset_choices(conn.datasets(*options.catalog_context), options)
    live = dict(available)
    saved = worker.RUNS / "telegram_runs.sqlite"
    if not saved.is_file():
        return available
    with closing(connect_readonly(saved)) as db:
        rows = db.execute("SELECT manifest FROM runs WHERE account=? ORDER BY updated DESC", (conn.account,)).fetchall()
    for (manifest,) in rows:
        item = json.loads(manifest)
        try:
            earlier = Settings(**item["settings"])
        except TypeError:
            continue
        old = [key for key, _ in item["datasets"]]
        if len(old) < 2 or not set(old) <= live.keys():
            continue
        datasets = [(key, live[key]) for key in old]
        name, _ = worker_profile(conn.account, options, datasets)
        old_name, _ = worker_profile(conn.account, earlier, item["datasets"])
        if name == old_name and len(list((worker.RUNS / name).glob("terms_*.json"))) >= 2:
            return datasets
    return available


def memetic_smoke(conn, directory):
    """Run or resume exactly one authorized USA D1 TOP3000 smoke round."""
    from . import notebook_app as app
    from .cell_app import FrozenCatalog
    from .reboot_app import PRESET, Preview
    from .simulation_queue import unresolved

    path = directory / "manifest.json"
    owner = bench.digest(conn.account)[:16]
    if path.is_file():
        manifest = bench.read_frozen(path)
        if manifest["owner"] != owner:
            raise RuntimeError("Pilot manifest belongs to a different BRAIN account.")
        options = app.Settings.from_saved(manifest["run"]["settings"])
        available = [tuple(pair) for pair in manifest["available"]]
    else:
        options = replace(PRESET, region="USA", universe="TOP3000", delay=1, neutralization="INDUSTRY",
                          rounds=1, seeds=100, probe_batch_size=10, concurrency=4, rng_seed=20261201,
                          template_set="numeric_v1", mixed_datasets=True, mutations_enabled=True,
                          research_only=True, search_seeds=1, search_budget_per_seed=None,
                          search_max_workers=None, candidate_limit=worker.N_SIM)
        if not any(row["Region"] == options.region and int(row["Delay"]) == options.delay
                   and options.universe in row["Universe"] and options.neutralization in row["Neutralization"]
                   for row in conn.settings_catalog()):
            raise RuntimeError("BRAIN did not confirm USA TOP3000 D1 INDUSTRY.")
        available = _pilot_datasets(conn, options)
        profile, _ = app.worker_profile(conn.account, options, available)
        pools = [path.name for path in (worker.RUNS / profile).glob("terms_*.json")]
        protocol = memetic_protocol("smoke", options, profile, [key for key, _ in available],
                                    {"available": [list(pair) for pair in available], "historical_pool_files": sorted(pools)})
        manifest = {"owner": owner, "protocol": protocol, "available": [list(pair) for pair in available],
                    "run": {"id": uuid4().hex, "round_ids": [uuid4().hex],
                            "settings": json.loads(json.dumps(asdict(options)))}}
        bench.freeze(path, manifest)
    profile = manifest["protocol"]["profile"]
    round_ids = manifest["run"]["round_ids"]
    print(json.dumps({"run_id": manifest["run"]["id"], "round_ids": round_ids, "profile": profile,
                      **app.preview_simulations(conn, options)}), flush=True)
    if unresolved(worker.RUNS, conn.account, resuming=(profile, round_ids[0]), allow_detached=True):
        raise SimulationPaused("Tài khoản còn nhóm cần đối soát hoặc thuộc vòng khác.")
    progress = PilotProgress()
    filters = FrozenCatalog(conn.account, Preview(conn.account, options, tuple(available), "local"))
    instance = app.run(conn, options, filters, progress=progress, frozen_run=manifest["run"])
    completed = instance.state.get("completed_run") == round_ids[-1]
    observation = memetic_observation(worker.RUNS, conn.account, profile, instance.dir, round_ids,
                                      completed=completed, run_id=manifest["run"]["id"])
    report = memetic_report(manifest["protocol"], {"smoke": observation})
    report.update(pause_reason=progress.reason, observation=observation)
    bench.write_json(directory / "report.json", report)
    print(report["status"], flush=True)
    return report


def _offline_progress(event):
    print(json.dumps(event, ensure_ascii=False), file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_cmd = commands.add_parser("prepare")
    prepare_cmd.add_argument("spec", type=Path)
    prepare_cmd.add_argument("manifest", type=Path)
    run_cmd = commands.add_parser("run")
    run_cmd.add_argument("manifest", type=Path)
    run_cmd.add_argument("--state-dir", type=Path, required=True)
    run_cmd.add_argument("--budget", type=int, required=True)
    lock_cmd = commands.add_parser("lock-holdout")
    lock_cmd.add_argument("shortlist", type=Path)
    lock_cmd.add_argument("freeze_file", type=Path)
    lock_cmd.add_argument("--start", required=True)
    lock_cmd.add_argument("--end", required=True)
    assess_cmd = commands.add_parser("assess-holdout")
    assess_cmd.add_argument("freeze_file", type=Path)
    assess_cmd.add_argument("evidence", type=Path)
    assess_cmd.add_argument("report", type=Path)
    smoke_cmd = commands.add_parser("memetic-smoke")
    smoke_cmd.add_argument("--state-dir", type=Path, required=True)
    compare_cmd = commands.add_parser("memetic-prepare")
    compare_cmd.add_argument("config", type=Path)
    compare_cmd.add_argument("--kind", choices=("templates", "datasets", "mutation"), required=True)
    compare_cmd.add_argument("--state-dir", type=Path, required=True)
    arm_cmd = commands.add_parser("memetic-arm")
    arm_cmd.add_argument("--state-dir", type=Path, required=True)
    arm_cmd.add_argument("--arm", required=True)
    report_cmd = commands.add_parser("memetic-report")
    report_cmd.add_argument("--state-dir", type=Path, required=True)
    report_cmd.add_argument("--forward-lock", type=Path)
    report_cmd.add_argument("--evidence", type=Path)
    is_prepare = commands.add_parser("is-prepare", help="Freeze an offline REGULAR IS calendar and development data.")
    is_source = is_prepare.add_mutually_exclusive_group(required=True)
    is_source.add_argument("--config", type=Path)
    is_source.add_argument("--source-study", type=Path, help="Read a frozen study for a separate seed-depth run.")
    is_prepare.add_argument("--comparison", choices=("seed_depth",))
    is_prepare.add_argument("--state-dir", type=Path, required=True)
    is_discover = commands.add_parser("is-discover", help="Discover candidates from the frozen Train snapshot.")
    is_discover.add_argument("--state-dir", type=Path, required=True)
    is_discover.add_argument("--workers", type=int, help="Maximum number of CPU workers (default: 1).")
    is_discover.add_argument("--depth", type=int, choices=(20000, 60000),
                             help="Run only this many evaluations per seed in a seed-depth study.")
    is_benchmark = commands.add_parser("is-search-benchmark", help="Measure the offline seed search on Windows.")
    is_benchmark.add_argument("--source-dir", type=Path, required=True)
    is_benchmark.add_argument("--output-dir", type=Path, required=True)
    is_benchmark.add_argument("--comparison", choices=("parallel",), required=True)
    is_benchmark.add_argument("--repeats", type=int, default=3)
    is_benchmark.add_argument("--peak-private-mib", type=int, default=3072)
    is_lock = commands.add_parser("is-lock", help="Validate and freeze a Train shortlist, or import a supplied one.")
    is_lock.add_argument("--shortlist", type=Path)
    is_lock.add_argument("--state-dir", type=Path, required=True)
    is_report = commands.add_parser("is-report", help="Read Final evidence for a verified offline IS shortlist.")
    is_report.add_argument("--final-evidence", type=Path, required=True)
    is_report.add_argument("--state-dir", type=Path, required=True)
    is_pilot = commands.add_parser("is-pilot", help="Run one frozen USA TOP3000 D1 research phase.")
    is_pilot.add_argument("--state-dir", type=Path, required=True)
    is_pilot.add_argument("--stage", choices=("plan", "probe", "align-train", "candidates"), required=True)
    is_pilot.add_argument("--config", type=Path)
    args = parser.parse_args()
    if args.command == "is-search-benchmark":
        try:
            report = bench.run_parallel_benchmark(args.source_dir, args.output_dir, repeats=args.repeats,
                                                  peak_private_mib=args.peak_private_mib, progress=_offline_progress)
        except (ValueError, OSError, RuntimeError) as error:
            is_benchmark.error(str(error))
        summary_keys = ("status", "median_serial_seconds", "median_parallel_seconds", "speedup", "reduction_pct",
                        "parity", "peak_private_bytes", "report_path", "sc_002_passed", "brain_simulations")
        print(json.dumps({key: report[key] for key in summary_keys if key in report}))
        if report["status"] in ("INCOMPLETE", "PARITY_MISMATCH"):
            raise SystemExit(1)
        return
    if args.command == "is-pilot":
        from . import is_pilot as pilot, is_validation

        try:
            if args.stage == "plan":
                if args.config is None:
                    raise ValueError("Supply --config to freeze the pilot plan.")
                plan = pilot.freeze_plan(args.state_dir, is_validation._read(args.config))
                print(json.dumps({"round_id": plan["round_id"], "bounds": plan["protocol"]["budget"],
                                  "batch_size": plan["batch_size"], "probes": len(plan["probes"])}))
            else:
                if args.config is not None:
                    raise ValueError("Use the pre-frozen pilot plan for a live phase.")
                sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
                conn = client.ensure_consultant_session(import_module("ace_lib"))
                try:
                    if args.stage == "align-train":
                        correction = pilot.align_native_train(args.state_dir, conn)
                        print(json.dumps({"native_test_start": correction["native_test_start"],
                                          "periods": correction["protocol"]["calendar"]["intervals"]}))
                        return
                    progress = PilotProgress()
                    result = pilot.advance(args.state_dir, conn, args.stage, progress=progress.queue_state,
                                           check_catalog=True)
                    print(json.dumps({k: result[k] for k in ("status", "budget", "retry_at", "reason")
                                      if k in result}, ensure_ascii=True))
                finally:
                    conn.close()
        except (ValueError, OSError, RuntimeError) as error:
            parser.error(str(error))
        return
    if args.command in ("is-prepare", "is-discover", "is-lock", "is-report"):
        from . import is_validation

        try:
            if args.command == "is-prepare":
                if bool(args.source_study) != bool(args.comparison):
                    is_prepare.error("--source-study and --comparison seed_depth must be supplied together.")
                if args.source_study is None:
                    protocol = is_validation.prepare(args.state_dir, args.config)
                else:
                    protocol = is_validation.prepare_seed_depth(args.state_dir, args.source_study)
                print(json.dumps(protocol))
            elif args.command == "is-discover":
                workers = 1 if args.workers is None else args.workers
                if workers < 1:
                    is_discover.error("--workers must be a positive integer.")
                if args.depth is None and args.workers is None:
                    bank = is_validation.discover(args.state_dir)
                else:
                    bank = is_validation.discover(args.state_dir, workers=workers, depth=args.depth,
                                                  progress=_offline_progress)
                result = {"status": bank["status"], "evaluations": bank["evaluations"]}
                if "arms" in bank:
                    result["arms"] = {name: {"objective": arm["objective"], "evaluations": arm["evaluations"],
                                             "candidates": len(arm["candidates"])} for name, arm in bank["arms"].items()}
                else:
                    result["candidates"] = len(bank["candidates"])
                if args.depth is not None:
                    result["depth"] = args.depth
                print(json.dumps(result))
            elif args.command == "is-lock":
                print(is_validation.lock_shortlist(args.state_dir, args.shortlist))
            else:
                print(is_validation.report(args.state_dir, args.final_evidence)["status"])
        except (ValueError, OSError, RuntimeError) as error:
            parser.error(str(error))
        return
    if args.command == "lock-holdout":
        locked = datetime.now(timezone.utc).date().isoformat()
        if not (date.fromisoformat(locked) < date.fromisoformat(args.start) <= date.fromisoformat(args.end)):
            raise ValueError("Choose a future held-out date range.")
        bench.freeze(args.freeze_file, {"locked_at": locked, "start": args.start, "end": args.end,
                                      "shortlist": bench.read_frozen(args.shortlist)})
        return
    if args.command == "assess-holdout":
        frozen = bench.read_frozen(args.freeze_file)
        evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        result = holdout(evidence=evidence, **frozen)
        bench.freeze(args.report, result)
        print(result["status"])
        return
    if args.command == "memetic-report":
        directory = args.state_dir
        protocol = bench.read_frozen(directory / "protocol.json")
        observations = {key: json.loads(path.read_text(encoding="utf-8")) for key in protocol["arms"]
                        if (path := directory / "arms" / key / "observation.json").is_file()}
        if bool(args.forward_lock) != bool(args.evidence):
            parser.error("--forward-lock and --evidence must be supplied together.")
        forward = None
        if args.forward_lock:
            forward = bench.read_frozen(args.forward_lock)
            forward["evidence"] = json.loads(args.evidence.read_text(encoding="utf-8"))
        summary = memetic_report(protocol, observations, forward=forward)
        bench.write_json(directory / "report.json", summary)
        print(summary["status"])
        return
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    ace = import_module("ace_lib")
    if args.command in ("memetic-smoke", "memetic-prepare", "memetic-arm"):
        from .notebook_app import Settings
        conn = client.ensure_consultant_session(ace)
        try:
            if args.command == "memetic-smoke":
                memetic_smoke(conn, args.state_dir)
            elif args.command == "memetic-prepare":
                config = Settings(**json.loads(args.config.read_text(encoding="utf-8")))
                print(bench.digest(freeze_memetic_comparison(conn, args.kind, config, args.state_dir)), flush=True)
            else:
                print(run_memetic_arm(conn, args.state_dir, args.arm)["status"], flush=True)
        finally:
            conn.close()
        return
    if args.command == "prepare":
        study = prepare(json.loads(args.spec.read_text(encoding="utf-8")), ace)
        bench.freeze(args.manifest, study)
        print(bench.digest(study))
        return
    conn = client._restore_consultant(SimpleNamespace(brain_api_url=client.API), None)
    if conn is None:
        print("AUTH_REQUIRED_OR_VAULT_UNAVAILABLE")
        return
    try:
        conn.ace = ace
        print(run(bench.read_frozen(args.manifest), conn, args.state_dir, args.budget)["status"])
    except (SimulationPaused, client.SessionGone) as error:
        print(str(error))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
