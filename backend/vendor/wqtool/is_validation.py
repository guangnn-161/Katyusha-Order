"""Offline REGULAR studies with an immutable IS calendar and shortlist."""

from __future__ import annotations

import json
import random
from datetime import date
from itertools import combinations
from pathlib import Path
from time import monotonic

import numpy as np
from filelock import FileLock

from . import benchmark as bench
from . import is_seed_runner as seed_runner
from . import memetic as M
from . import worker
from .is_seed_runner import run_seed_task as _run_seed_task
from .memetic import sharpe
from .qualification import finite
from .simulation_queue import IDENTIFIER, payload_matches

ARMS = ("memetic", "train_sharpe")
SEARCH_OBJECTIVES = {"memetic": "h", "train_sharpe": "sharpe"}
OBJECTIVE_COMPARISON = "search_objective"
SEED_COMPARISON = "seed_budget"
SEED_ARMS = ("multi_seed", "single_seed")
DEPTH_COMPARISON = "seed_depth"
DEPTH_BUDGETS = (20000, 60000)
INTERVALS = ("train", "validation", "final")
DEFAULT_SCORING = {"min_train_sessions": 504, "validation_sessions": 252, "final_sessions": 252}
DEFAULT_BUDGET = {"probe_max": 100, "per_arm_max": 6}
DEFAULT_SEARCH = {"budget": worker.BUDGET, "max_generations": 250, "pool_mode": "single",
                  "validation_keep": M.TEST_KEEP, "max_corr": 0.7}
NATIVE_METRICS = ("sharpe", "fitness", "turnover", "margin")
INSUFFICIENT = "INSUFFICIENT_EVIDENCE"


def _object(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object.")
    return value


def _list(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a JSON array.")
    return value


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is required.")
    return value


def _day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("Use ISO dates in YYYY-MM-DD form.")
    return value


def _integers(raw, defaults, label, *, minimum=1):
    raw = _object(raw, label)
    if raw.keys() - defaults.keys():
        raise ValueError(f"Unexpected {label} field.")
    values = {**defaults, **raw}
    if any(type(value) is not int or value < minimum for value in values.values()):
        raise ValueError(f"{label} must contain integers of at least {minimum}.")
    return values


def _read(path):
    def reject_constant(token):
        raise ValueError(f"Invalid JSON number: {token}.")

    def parse_float(token):
        value = float(token)
        return value if finite(value) else reject_constant(token)

    return _object(json.loads(Path(path).read_text(encoding="utf-8-sig"),
                              parse_constant=reject_constant, parse_float=parse_float),
                   Path(path).name)


def _scope(raw):
    raw = _object(raw, "scope")
    if raw.get("type") != "REGULAR" or type(raw.get("seed")) is not int:
        raise ValueError("Scope requires REGULAR and an integer seed.")
    settings = _object(raw.get("settings"), "scope.settings")
    for name in ("region", "universe", "neutralization"):
        _text(settings.get(name), f"settings.{name}")
    if settings.get("instrumentType") != "EQUITY" or settings.get("language") != "FASTEXPR":
        raise ValueError("Scope requires EQUITY and FASTEXPR settings.")
    if type(settings.get("delay")) is not int or settings["delay"] not in (0, 1):
        raise ValueError("settings.delay must be 0 or 1.")
    if type(settings.get("decay", 0)) is not int or settings.get("decay", 0) < 0:
        raise ValueError("settings.decay must be a non-negative integer.")
    datasets = [_text(item, "dataset") for item in _list(raw.get("datasets"), "datasets")]
    if not datasets or len(set(datasets)) != len(datasets):
        raise ValueError("Supply at least one dataset, without duplicates.")
    return {
        "type": "REGULAR",
        "account": _text(raw.get("account"), "scope.account"),
        "account_source": _text(raw.get("account_source"), "scope.account_source"),
        "profile": _text(raw.get("profile"), "scope.profile"),
        "datasets": datasets,
        "seed": raw["seed"],
        "settings": settings,
    }


def _payload(raw, scope):
    raw = _object(raw, "payload")
    if set(raw) != {"type", "regular", "settings"} or raw["type"] != "REGULAR":
        raise ValueError("Shortlist and evidence require a full REGULAR payload.")
    _text(raw["regular"], "payload.regular")
    settings = _object(raw["settings"], "payload.settings")
    pinned = scope["settings"]
    # Memetic may choose decay per candidate. Every other requested setting is pinned.
    expected = {**pinned}
    expected.pop("decay", None)
    actual = {**settings}
    decay = actual.pop("decay", 0)
    if ("decay" in pinned and "decay" not in settings) or type(decay) is not int or decay < 0 or (
        bench.digest(actual) != bench.digest(expected)
    ):
        raise ValueError("Payload settings do not match the locked research scope.")
    return raw


def _protocol(config):
    scope = _scope(config.get("scope"))
    raw = _object(config.get("calendar"), "calendar")
    start, end = _day(raw.get("is_start")), _day(raw.get("is_end"))
    dates = [_day(value) for value in _list(raw.get("sessions"), "calendar.sessions")]
    if not dates or dates != sorted(set(dates)) or not start <= dates[0] <= dates[-1] <= end:
        raise ValueError("IS sessions must be unique, ordered and within the declared IS bounds.")
    previous = raw.get("previous_session")
    if previous is not None and _day(previous) >= dates[0]:
        raise ValueError("The preceding reference session must be before the first study session.")
    policy = _integers(config.get("scoring_policy", {}), DEFAULT_SCORING, "scoring_policy", minimum=2)
    budget = _integers(config.get("budget", {}), DEFAULT_BUDGET, "budget", minimum=0)
    if budget["per_arm_max"] < 1:
        raise ValueError("At least one shortlist slot per arm is required.")
    budget["total_max"] = budget["probe_max"] + len(ARMS) * budget["per_arm_max"]
    if len(dates) < sum(policy.values()):
        raise ValueError(f"INSUFFICIENT_IS_EVIDENCE: {len(dates)} sessions, need {sum(policy.values())}.")
    final_start = len(dates) - policy["final_sessions"]
    validation_start = final_start - policy["validation_sessions"]
    blocks = (dates[:validation_start], dates[validation_start:final_start], dates[final_start:])
    calendar = {
        "source": _text(raw.get("source"), "calendar.source"), "is_start": start, "is_end": end,
        "sessions": dates, "previous_session": previous,
        "intervals": {key: {"start": days[0], "end": days[-1], "sessions": len(days)}
                      for key, days in zip(INTERVALS, blocks, strict=True)},
    }
    return {"version": 1, "scope": scope, "calendar": calendar, "scoring_policy": policy, "budget": budget}


def _search_policy(raw, datasets):
    raw = _object(raw, "search")
    if raw.keys() - (DEFAULT_SEARCH.keys() | {"comparison", "rng_seeds"}):
        raise ValueError("Unexpected search policy field.")
    mode = raw.get("comparison")
    if mode not in (None, OBJECTIVE_COMPARISON, SEED_COMPARISON):
        raise ValueError("Unknown search comparison.")
    if mode == SEED_COMPARISON:
        seeds = _list(raw.get("rng_seeds"), "search.rng_seeds")
        if len(seeds) != 3 or any(type(seed) is not int for seed in seeds) or len(set(seeds)) != 3:
            raise ValueError("Seed comparison needs three distinct integer RNG seeds.")
    elif "rng_seeds" in raw:
        raise ValueError("RNG seed lists require the seed-budget comparison.")
    policy = {**DEFAULT_SEARCH, **raw}
    for key in ("budget", "max_generations"):
        if type(policy[key]) is not int or policy[key] < 1:
            raise ValueError(f"search.{key} must be a positive integer.")
    if policy["pool_mode"] not in ("single", "mixed") or (policy["pool_mode"] == "mixed" and len(datasets) != 2):
        raise ValueError("Use single, or mixed with exactly two datasets in scope.")
    if not finite(policy["validation_keep"]) or not 0 < policy["validation_keep"] <= 1:
        raise ValueError("search.validation_keep must be greater than 0 and at most 1.")
    if not finite(policy["max_corr"]) or not 0 < policy["max_corr"] <= 1:
        raise ValueError("search.max_corr must be greater than 0 and at most 1.")
    return policy


def arm_names(protocol):
    policy = protocol.get("search", {})
    if policy.get("comparison") == DEPTH_COMPARISON:
        return tuple(f"depth_{depth}" for depth in policy["depth_budgets"])
    return SEED_ARMS if policy.get("comparison") == SEED_COMPARISON else ARMS


def _split(protocol):
    calendar = protocol["calendar"]
    policy = protocol["scoring_policy"]
    days = calendar["sessions"]
    tail = policy["final_sessions"]
    development = days[:-tail]
    return development[:-policy["validation_sessions"]], development[-policy["validation_sessions"]:], days[-tail:]


def _daily_pnl(series, dates, previous):
    kind = series.get("kind")
    if kind not in ("daily", "cumulative"):
        raise ValueError("PnL kind must be daily or cumulative.")
    allowed = set(dates)
    if kind == "cumulative" and previous is not None:
        allowed.add(previous)
    observed = {}
    for row in _list(series.get("rows"), "PnL rows"):
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError("Each PnL row must have a date and value.")
        day, value = _day(row[0]), row[1]
        if day not in allowed or day in observed:
            raise ValueError("PnL dates must be unique and within the input phase.")
        if value is not None and not finite(value):
            raise ValueError("PnL values must be finite numbers or null.")
        observed[day] = value
    if kind == "daily":
        return {day: observed[day] for day in dates if observed.get(day) is not None}
    result = {}
    for day in dates:
        before, after = observed.get(previous), observed.get(day)
        # Across an absent reference session the difference is not one day's PnL.
        if before is not None and after is not None:
            value = after - before
            if not finite(value):
                raise ValueError("Non-finite difference in cumulative PnL.")
            result[day] = value
        previous = day
    return result


def _period_value(raw, dates):
    if not isinstance(raw, dict) or raw.get("start") != dates[0] or raw.get("end") != dates[-1]:
        return None
    value, source = raw.get("value"), raw.get("source")
    if not finite(value) or not isinstance(source, str) or not source.strip():
        return None
    return {"start": dates[0], "end": dates[-1], "value": value, "source": source}


def _alpha_id(alpha, payload, scope):
    aid = alpha.get("id") if isinstance(alpha, dict) else None
    if not isinstance(aid, str) or not IDENTIFIER.fullmatch(aid) or not payload_matches(
        payload, alpha, scope["account"], aid
    ):
        raise ValueError("Alpha result does not match the locked owner, expression and settings.")
    return aid


def _development(protocol, series, *, calibration=None, book=None):
    train_days, validation_days, _ = _split(protocol)
    scope = protocol["scope"]
    train, validation = {}, {}
    for row in _list(series, "development"):
        row = _object(row, "development series")
        payload = _payload(row.get("payload"), scope)
        key = bench.digest(payload)
        if key in train:
            raise ValueError("Duplicate development payload.")
        source = _text(row.get("source"), "development source")
        identity = {"payload": payload, "source": source}
        if "alpha" in row:
            identity["alpha_id"] = _alpha_id(row["alpha"], payload, scope)
        daily = _daily_pnl(row, train_days + validation_days, protocol["calendar"]["previous_session"])
        turnover = _period_value(row.get("train_turnover"), train_days)
        if turnover is not None and turnover["value"] < 0:
            turnover = None
        train[key] = {**identity, "daily_pnl": {d: daily[d] for d in train_days if d in daily}, "turnover": turnover}
        if "term" in row:
            term = _object(row["term"], "term")
            train[key]["term"] = {name: term.get(name) for name in ("field", "dataset", "operator", "window")}
        validation[key] = {**identity, "daily_pnl": {d: daily[d] for d in validation_days if d in daily}}
    # Exclude Validation PnL and Final evidence from the hash used by Train.
    train_inputs = {}
    if calibration is not None:
        fitted = worker.study_calibration(_list(calibration, "calibration"), scope, train_days)
        if fitted["accepted"]:
            train_inputs["calibration"] = fitted
    if book is not None:
        dated_book = _train_book(book, protocol, train_days)
        if dated_book:
            train_inputs["book"] = dated_book
    train_hash = bench.digest({"scope": scope, "dates": train_days, "rows": train, **train_inputs})
    complete = bool(train) and all(len(row["daily_pnl"]) == len(train_days) and row["turnover"] is not None
                                  for row in train.values())
    return {
        "train": train, "validation": validation, "train_hash": train_hash, **train_inputs,
        "dev_hash": bench.digest({"train_hash": train_hash, "dates": validation_days, "rows": validation}),
        "status": "READY" if complete else "INSUFFICIENT_TRAIN_METRICS",
    }


def _train_book(rows, protocol, dates):
    """Optional book with explicit point-in-time provenance and covered Train dates."""
    result, seen_alphas = {}, set()
    for row in _list(rows, "book"):
        row = _object(row, "book series")
        if _day(row.get("as_of")) > dates[-1]:
            continue
        payload = _payload(row.get("payload"), protocol["scope"])
        aid = _alpha_id(row.get("alpha"), payload, protocol["scope"])
        key = bench.digest(payload)
        if key in result or aid in seen_alphas:
            raise ValueError("Duplicate book payload or Alpha ID.")
        source = _text(row.get("source"), "book source")
        daily = _daily_pnl(row, dates, protocol["calendar"]["previous_session"])
        if row["alpha"].get("status") == "ACTIVE" and len(daily) == len(dates):
            result[key] = {"alpha_id": aid, "as_of": row["as_of"], "source": source, "daily_pnl": daily}
            seen_alphas.add(aid)
    return result


def prepare(directory, config_path):
    return prepare_config(directory, _read(config_path))


def prepare_config(directory, config):
    if config.keys() - {"scope", "calendar", "scoring_policy", "budget", "development", "search", "calibration", "book"}:
        raise ValueError("Unexpected config field. Supply Final evidence only to is-report.")
    protocol = _protocol(config)
    if "search" in config:
        protocol["search"] = _search_policy(config["search"], protocol["scope"]["datasets"])
    development = _development(protocol, config.get("development", []), calibration=config.get("calibration"),
                               book=config.get("book"))
    protocol["development_sha256"] = bench.digest(development)

    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / ".is-study.lock", timeout=5):
        protocol_path = directory / "protocol.json"
        development_path = directory / "development.json"
        # Check any committed protocol before attempting recovery of its paired file.
        _check_frozen(protocol_path, protocol)
        _check_frozen(development_path, development)
        bench.freeze(development_path, development)
        bench.freeze(protocol_path, protocol)
    return {"protocol_sha256": bench.digest(protocol), "status": development["status"]}


def _check_frozen(path, content):
    if path.exists() and bench.digest(bench.read_frozen(path)) != bench.digest(content):
        raise ValueError(f"{path.name} is already frozen with different inputs.")


def _load_study(directory):
    protocol = bench.read_frozen(directory / "protocol.json")
    development = bench.read_frozen(directory / "development.json")
    if bench.digest(development) != protocol["development_sha256"]:
        raise ValueError("Development snapshot hash does not match the IS protocol.")
    return protocol, development


def depth_jobs(protocol, depth):
    policy = protocol.get("search", {})
    if policy.get("comparison") != DEPTH_COMPARISON:
        raise ValueError("An explicit depth requires a seed_depth study.")
    if type(depth) is not int or depth not in policy["depth_budgets"]:
        raise ValueError(f"Choose --depth from {policy['depth_budgets']}.")
    return tuple((seed, depth) for seed in policy["rng_seeds"])


def prepare_seed_depth(directory, source_directory):
    directory, source_directory = Path(directory).resolve(), Path(source_directory).resolve()
    if directory.is_relative_to(source_directory):
        raise ValueError("The depth study must be separate from the frozen source.")
    source, development = _load_study(source_directory)
    policy = _search_policy(source.get("search", {}), source["scope"]["datasets"])
    if policy.get("comparison") != SEED_COMPARISON:
        raise ValueError("Use a frozen seed-budget study as the source.")
    if source["budget"]["probe_max"] != 0 or source["budget"]["per_arm_max"] > 6:
        raise ValueError("Seed depth requires zero new probes and at most six shortlist slots per arm.")
    protocol = {
        **source,
        "source_protocol_sha256": bench.digest(source),
        "search": {**policy, "comparison": DEPTH_COMPARISON, "depth_budgets": list(DEPTH_BUDGETS)},
    }
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / ".is-study.lock", timeout=5):
        _check_frozen(directory / "protocol.json", protocol)
        _check_frozen(directory / "development.json", development)
        bench.freeze(directory / "development.json", development)
        bench.freeze(directory / "protocol.json", protocol)
    return {"protocol_sha256": bench.digest(protocol), "status": development["status"],
            "comparison": DEPTH_COMPARISON, "depths": list(DEPTH_BUDGETS), "seeds": policy["rng_seeds"]}


def _vectors(rows, dates):
    return {key: np.asarray([row["daily_pnl"][day] for day in dates], dtype=float)
            for key, row in rows.items() if all(day in row["daily_pnl"] for day in dates)}


def _book_vectors(development, dates):
    return [values for values in _vectors(development.get("book", {}), dates).values()
            if values.max() != values.min()]


def _check_bank(bank, protocol, development):
    policy = protocol.get("search", DEFAULT_SEARCH)
    if (bank["train_hash"] != development["train_hash"] or bank["search"] != policy
            or bank["seed"] != protocol["scope"]["seed"]):
        raise ValueError("Candidate bank does not match the frozen Train inputs.")
    return policy


def _search_rows(terms, book, scope, policy, calibration, objective="h", *, progress=None, retain_pnl=True,
                 record_evaluation=False):
    search = M.Search([term for _, term in terms], book, rng=random.Random(scope["seed"]),
                      budget=policy["budget"], require_mixed=policy["pool_mode"] == "mixed",
                      train_only=True, objective=objective, retain_pnl=retain_pnl)
    compare = record_evaluation or policy.get("comparison") == OBJECTIVE_COMPARISON
    positions = {term.key: (key, term.dataset) for key, term in terms}
    results = search.run(max_gens=policy["max_generations"], progress=progress)
    evaluations = {ensemble: index for index, _, ensemble in search.history} if compare else {}
    rows = []
    for row in results:
        sr = sharpe(row.pnl) if retain_pnl else row.train_sharpe
        fit = row.info["fit"]
        if not all(finite(metric) for metric in (sr, fit, row.H, row.info["turnover_est"])):
            continue
        payload = {"type": "REGULAR", "regular": row.ens.expr(),
                   "settings": {**scope["settings"], "decay": row.ens.decay}}
        record = {
            "fingerprint": bench.digest(payload), "payload": payload,
            "terms": [[positions[term][0], sign] for term, sign in row.ens.terms],
            "datasets": sorted({positions[term][1] for term, _ in row.ens.terms}),
            "train": {"h": row.H, "sharpe": sr, "fitness_proxy": fit,
                      "turnover_proxy": row.info["turnover_est"],
                      "strong": sr >= calibration["sr_pick"] and fit >= calibration["fit_pick"]},
        }
        if compare:
            record["evaluation"] = evaluations[row.ens]
        rows.append(record)
    return sorted(rows, key=lambda row: row["fingerprint"]), search.evals


def _seed_budget_search(terms, book, scope, policy, calibration):
    seeds = policy["rng_seeds"]
    individual = policy["budget"]
    plans = ([(seed, individual) for seed in seeds], [(seeds[0], individual * len(seeds))])
    arms = {}
    for name, plan in zip(SEED_ARMS, plans, strict=True):
        distinct, runs = {}, []
        for seed, budget in plan:
            rows, evaluations = _search_rows(terms, book, {**scope, "seed": seed},
                                             {**policy, "budget": budget}, calibration)
            runs.append({"seed": seed, "budget": budget, "evaluations": evaluations, "candidate_count": len(rows)})
            for row in rows:
                distinct.setdefault(row["fingerprint"], row)
        arms[name] = {"objective": "h", "runs": runs, "evaluations": sum(run["evaluations"] for run in runs),
                      "candidates": [distinct[key] for key in sorted(distinct)]}
    return arms


def _seed_arm(directory, protocol, development, arm, jobs, workers, progress, *, evaluation_index=True):
    phases = {}
    prepare_started = monotonic()
    train_dates, _, _ = _split(protocol)
    scope, policy = protocol["scope"], protocol["search"]
    mixed = policy["pool_mode"] == "mixed"
    terms, rejected, diagnostics = worker.study_terms(development["train"], train_dates, scope["datasets"], mixed=mixed)
    book = _book_vectors(development, train_dates)
    calibration = development.get("calibration") or worker.study_calibration([], scope, train_dates)
    input_hashes = {"protocol_sha256": bench.digest(protocol),
                    "development_sha256": protocol["development_sha256"], "train_hash": development["train_hash"]}
    base = {"version": 1, "arm": arm, "objective": "h", "evaluations": 0, "runs": [], "candidates": [],
            "seed": scope["seed"], "search": policy, "train_hash": development["train_hash"],
            "input_hashes": input_hashes, "book_count": len(book), "term_count": len(terms),
            "excluded_terms": rejected, "pnl_only_diagnostics": diagnostics}
    mixed_pair = not mixed or any(a.dataset != b.dataset and a.field != b.field
                                  for (_, a), (_, b) in combinations(terms, 2))
    if len(terms) < M.K_MIN or not mixed_pair:
        status = "INSUFFICIENT_TRAIN_METRICS" if rejected.get("train_turnover") else "INSUFFICIENT_TRAIN_TERMS"
        return {**base, "status": status, "phase_seconds": {"prepare_train": monotonic() - prepare_started}}

    snapshot = seed_runner.prepare_snapshot(directory / "train_snapshot", terms, book, train_dates,
                                            scope["settings"], calibration)
    input_hashes["train_inputs_sha256"] = snapshot[1]
    tasks = [seed_runner.seed_task(directory, snapshot, input_hashes["protocol_sha256"], arm, seed, budget,
                                   policy, evaluation_index=evaluation_index) for seed, budget in jobs]
    input_hashes["kernel_sha256"] = bench.digest(tasks[0]["kernel"])
    phases["prepare_train"] = monotonic() - prepare_started
    started = monotonic()
    runs, capacity = seed_runner.run_batch(directory, tasks, workers, progress, run_seed=_run_seed_task)
    phases["search_and_checkpoints"] = monotonic() - started
    base.update(runs=runs, evaluations=sum(run["evaluations"] for run in runs), workers=capacity, phase_seconds=phases)
    if not all(run["status"] == "COMPLETE" for run in runs):
        return {**base, "status": "INCOMPLETE_EVALUATION_BUDGET"}

    started = monotonic()
    candidates = seed_runner.merge_candidates(tasks, include_source=evaluation_index)
    phases["merge"] = monotonic() - started
    return {**base, "status": "READY" if candidates else "NO_TRAIN_CANDIDATES", "candidates": candidates}


def _check_depth_bank(bank, protocol, development, depth):
    _check_bank(bank, protocol, development)
    jobs = depth_jobs(protocol, depth)
    if (bank.get("arm") != f"depth_{depth}" or bank["input_hashes"]["protocol_sha256"] != bench.digest(protocol)
            or bank["input_hashes"]["development_sha256"] != protocol["development_sha256"]
            or [(run["seed"], run["budget"]) for run in bank["runs"]] != list(jobs)
            or any(run["status"] != "COMPLETE" or run["evaluations"] != depth for run in bank["runs"])
            or bank["evaluations"] != len(jobs) * depth
            or bank["status"] not in {"READY", "NO_TRAIN_CANDIDATES"}):
        raise ValueError(f"Depth {depth} bank does not match the frozen seed plan or completed budget.")


def _discover_depth(directory, protocol, development, depth, workers, progress):
    jobs = depth_jobs(protocol, depth)
    depth_directory = directory / "depths" / str(depth)
    path = depth_directory / "candidate_bank.json"
    if path.exists():
        bank = bench.read_frozen(path)
        _check_depth_bank(bank, protocol, development, depth)
        return bank

    started = monotonic()
    with bench.ProcessTreeMemory() as memory:
        bank = _seed_arm(depth_directory, protocol, development, f"depth_{depth}", jobs, workers, progress)
        memory.sample()
    bank["execution"] = {"wall_seconds": monotonic() - started,
                         "peak_private_bytes": memory.peak_private_bytes if memory.sample_count else None,
                         "workers_peak": max(1, memory.workers_peak), "memory_sample_error": memory.error,
                         "brain_simulations": 0}
    if bank["status"] in {"READY", "NO_TRAIN_CANDIDATES"}:
        bench.freeze(path, bank)
    return bank


def benchmark_parallel_case(source_dir, run_dir, workers, *, progress=None):
    if not run_dir.is_dir():
        run_dir.mkdir(parents=True)
    if any(run_dir.iterdir()):
        raise ValueError("Use a fresh output directory for each benchmark case.")
    started = monotonic()
    protocol, development = _load_study(source_dir)
    policy = protocol["search"]
    settings = protocol["scope"]["settings"]
    if (policy.get("comparison") != SEED_COMPARISON or policy["rng_seeds"] != [42, 43, 44]
            or policy["budget"] != 20000 or protocol["scope"]["datasets"] != ["analyst45"]
            or any(settings.get(k) != v for k, v in {"region": "USA", "universe": "TOP3000",
                                                     "delay": 1, "neutralization": "INDUSTRY"}.items())):
        raise ValueError("The 010 benchmark requires the frozen analyst45 study with seeds 42, 43 and 44.")
    opened = monotonic()
    jobs = tuple((seed, policy["budget"]) for seed in policy["rng_seeds"])
    bank = _seed_arm(run_dir, protocol, development, SEED_ARMS[0], jobs, workers, progress)
    elapsed = {**bank["phase_seconds"], "open_frozen_pool": opened - started}
    runs = bank["runs"]
    result = {"evaluations": bank["evaluations"], "input_hashes": bank["input_hashes"],
              "seed_evaluations": {row["seed"]: row["evaluations"] for row in runs},
              "seed_digests": {row["seed"]: row["candidate_sha256"] for row in runs
                               if "candidate_sha256" in row},
              "candidate_count": len(bank["candidates"]), "phase_seconds": elapsed, "status": bank["status"]}
    if bank["status"] != "READY":
        result["reason"] = next((r["reason"] for r in runs if r["reason"]), bank["status"])
        return result
    started = monotonic()
    arms, union, summary = _validated_shortlist({"arms": {SEED_ARMS[0]: bank}}, protocol, development, policy,
                                               names=(SEED_ARMS[0],))
    selection = {"ordered_arms": arms, "dispatch_union": union, "validation_summary": summary}
    bench.freeze(run_dir / "benchmark-shortlist.json", selection)
    elapsed["validation_and_shortlist"] = monotonic() - started
    return {**result, "status": "COMPLETE", "selection_digest": bench.digest(selection)}


def discover(directory, *, workers=1, depth=None, progress=None):
    directory = Path(directory).resolve()
    if type(workers) is not int or workers < 1:
        raise ValueError("Workers must be a positive integer.")
    with FileLock(directory / ".is-study.lock", timeout=5):
        protocol, development = _load_study(directory)
        if depth is not None or protocol.get("search", {}).get("comparison") == DEPTH_COMPARISON:
            return _discover_depth(directory, protocol, development, depth, workers, progress)
        path = directory / "candidate_bank.json"
        if path.exists():
            bank = bench.read_frozen(path)
            _check_bank(bank, protocol, development)
            return bank

        train_dates, _, _ = _split(protocol)
        scope = protocol["scope"]
        policy = protocol.get("search", DEFAULT_SEARCH)
        mixed = policy["pool_mode"] == "mixed"
        terms, rejected, diagnostics = worker.study_terms(development["train"], train_dates, scope["datasets"],
                                                          mixed=mixed)
        book = _book_vectors(development, train_dates)
        calibration = development.get("calibration") or worker.study_calibration([], scope, train_dates)
        compare = policy.get("comparison") == OBJECTIVE_COMPARISON
        seed_compare = policy.get("comparison") == SEED_COMPARISON
        bank = {"version": 1, "train_hash": development["train_hash"], "search": policy, "seed": scope["seed"],
                "book_count": len(book), "term_count": len(terms), "excluded_terms": rejected,
                "pnl_only_diagnostics": diagnostics, "calibration": calibration, "evaluations": 0}
        if compare:
            bank["arms"] = {arm: {"objective": key, "evaluations": 0, "candidates": []}
                            for arm, key in SEARCH_OBJECTIVES.items()}
        elif seed_compare:
            bank["arms"] = {arm: {"objective": "h", "runs": [], "evaluations": 0, "candidates": []}
                            for arm in SEED_ARMS}
        else:
            bank["candidates"] = []
        mixed_pair = not mixed or any(a.dataset != b.dataset and a.field != b.field
                                      for (_, a), (_, b) in combinations(terms, 2))
        if len(terms) < M.K_MIN or not mixed_pair:
            bank["status"] = "INSUFFICIENT_TRAIN_METRICS" if rejected.get("train_turnover") else "INSUFFICIENT_TRAIN_TERMS"
        elif compare:
            for arm in bank["arms"].values():
                arm["candidates"], arm["evaluations"] = _search_rows(
                    terms, book, scope, policy, calibration, arm["objective"])
            # Apply the same prefix if one trajectory stops early at the generation cap.
            bank["evaluations"] = min(arm["evaluations"] for arm in bank["arms"].values())
            for arm in bank["arms"].values():
                arm["candidates"] = [r for r in arm["candidates"] if r["evaluation"] <= bank["evaluations"]]
            bank["status"] = ("READY" if all(arm["candidates"] for arm in bank["arms"].values())
                              else "NO_TRAIN_CANDIDATES")
        elif seed_compare:
            if workers == 1:
                bank["arms"] = _seed_budget_search(terms, book, scope, policy, calibration)
            else:
                seeds = policy["rng_seeds"]
                jobs = tuple((seed, policy["budget"]) for seed in seeds)
                multi = _seed_arm(directory / SEED_ARMS[0], protocol, development, SEED_ARMS[0],
                                  jobs, workers, progress, evaluation_index=False)
                if multi["status"] == "INCOMPLETE_EVALUATION_BUDGET":
                    bank["arms"][SEED_ARMS[0]] = multi
                    bank.update(evaluations=multi["evaluations"], status=multi["status"])
                    return bank
                budget = policy["budget"] * len(seeds)
                rows, evaluations = _search_rows(terms, book, {**scope, "seed": seeds[0]},
                                                 {**policy, "budget": budget}, calibration)
                bank["arms"] = {SEED_ARMS[0]: multi, SEED_ARMS[1]: {
                    "objective": "h", "evaluations": evaluations, "candidates": rows,
                    "runs": [{"seed": seeds[0], "budget": budget, "evaluations": evaluations,
                              "candidate_count": len(rows)}],
                }}
            bank["evaluations"] = min(arm["evaluations"] for arm in bank["arms"].values())
            complete = all(run["evaluations"] == run["budget"] for arm in bank["arms"].values() for run in arm["runs"])
            bank["status"] = ("INCOMPLETE_EVALUATION_BUDGET" if not complete else
                              "READY" if all(arm["candidates"] for arm in bank["arms"].values()) else "NO_TRAIN_CANDIDATES")
        else:
            bank["candidates"], bank["evaluations"] = _search_rows(terms, book, scope, policy, calibration)
            bank["status"] = "READY" if bank["candidates"] else "NO_TRAIN_CANDIDATES"
        bench.freeze(path, bank)
        return bank


def _ensemble_pnl(terms, vectors):
    return sum(sign * vectors[key] for key, sign in terms) / len(terms)


def _eligible_candidates(rows, validation, dates, keep, scores):
    eligible, missing = {}, 0
    for row in rows:
        key = row["fingerprint"]
        if key not in scores:
            if any(term not in validation for term, _ in row["terms"]):
                scores[key] = None
            else:
                pnl = _ensemble_pnl(row["terms"], validation)
                scores[key] = sharpe(pnl) if pnl.min() != pnl.max() else 0.0
        score = scores[key]
        if score is None:
            missing += 1
        elif finite(score) and score >= keep * row["train"]["sharpe"]:
            eligible[key] = {**row, "validation": {"sharpe": score, "sessions": len(dates)}}
    summary = {"total": len(rows), "passed": len(eligible), "missing": missing,
               "rejected": len(rows) - len(eligible) - missing}
    return eligible, summary


def _validated_shortlist(bank, protocol, development, policy, *, names=None, eligible_keys=None):
    train_dates, validation_dates, _ = _split(protocol)
    train = _vectors(development["train"], train_dates)
    validation = _vectors(development["validation"], validation_dates)
    book = _book_vectors(development, train_dates)
    compare = policy.get("comparison") in {OBJECTIVE_COMPARISON, SEED_COMPARISON, DEPTH_COMPARISON}
    names = names if names is not None else arm_names(protocol)
    scores = {}
    if compare:
        pools = {arm: _eligible_candidates(bank["arms"][arm]["candidates"], validation, validation_dates,
                                           policy["validation_keep"], scores) for arm in names}
        summary = {arm: result[1] for arm, result in pools.items()}
    else:
        shared = _eligible_candidates(bank["candidates"], validation, validation_dates,
                                      policy["validation_keep"], scores)
        pools = dict.fromkeys(names, shared)
        summary = shared[1]

    ordered_arms = {}
    for arm in names:
        eligible, _ = pools[arm]
        if eligible_keys is not None:
            eligible_keys[arm] = set(eligible)
        key = "sharpe" if compare else SEARCH_OBJECTIVES[arm]
        ordered = sorted(eligible.values(), key=lambda row: (-row["train"][key], row["fingerprint"]))
        # Keep correlation screening on Train in both arms. Build PnL lazily in rank order.
        records = (M.Rec(M.Ens(tuple(tuple(term) for term in row["terms"]), row["payload"]["settings"]["decay"]),
                         row["train"]["h"], _ensemble_pnl(row["terms"], train), {"fingerprint": row["fingerprint"]})
                   for row in ordered)
        limit = protocol["budget"]["per_arm_max"]
        selected = M.pick_diverse(records, limit, book, policy["max_corr"], prefer_strong=False)
        ordered_arms[arm] = [eligible[rec.info["fingerprint"]] for rec in selected]
        if policy.get("comparison") == DEPTH_COMPARISON:
            examined = len(ordered)
            if len(selected) == limit:
                examined = next(i for i, row in enumerate(ordered, 1)
                                if row["fingerprint"] == selected[-1].info["fingerprint"])
            summary[arm].update(correlation_rejected=examined - len(selected),
                                outside_rank_limit=len(ordered) - examined, selected=len(selected))
    return ordered_arms, _dispatch_union(ordered_arms), summary


def _dispatch_union(ordered_arms):
    union = {}
    for arm, rows in ordered_arms.items():
        for rank, row in enumerate(rows, 1):
            key = row["fingerprint"]
            item = union.setdefault(key, {"fingerprint": key, "payload": row["payload"], "positions": []})
            item["positions"].append({"arm": arm, "rank": rank})
    return list(union.values())


def _lock_depth(directory, protocol, development, path):
    policy = protocol["search"]
    names = arm_names(protocol)
    paths = {depth: directory / "depths" / str(depth) / "candidate_bank.json" for depth in policy["depth_budgets"]}
    if missing := [depth for depth, candidate_path in paths.items() if not candidate_path.is_file()]:
        raise ValueError(f"Depth comparison is incomplete. Missing candidate bank for {missing}.")

    protocol_hash = bench.digest(protocol)
    arms, summary, fingerprints, bank_hashes, measurements = {}, {}, {}, {}, {}
    eligible_fingerprints = {}
    input_identities = set()
    for depth, name in zip(paths, names, strict=True):
        bank = bench.read_frozen(paths[depth])
        _check_depth_bank(bank, protocol, development, depth)
        inputs = bank["input_hashes"]
        input_identities.add((inputs["train_inputs_sha256"], inputs.get("kernel_sha256")))
        bank_hashes[name] = bench.digest(bank)
        selected, _, counts = _validated_shortlist({"arms": {name: bank}}, protocol, development, policy,
                                                   names=(name,), eligible_keys=eligible_fingerprints)
        arms[name], summary[name] = selected[name], counts[name]
        fingerprints[name] = {row["fingerprint"] for row in bank["candidates"]}
        measurements[name] = {"evaluations": bank["evaluations"], "unique_candidates": len(fingerprints[name]),
                              "train_screened_out": bank["evaluations"] - sum(run["candidate_count"] for run in bank["runs"]),
                              "duplicates_between_seeds": sum(run["candidate_count"] for run in bank["runs"])
                                                          - len(fingerprints[name]),
                              "runs": bank["runs"], "execution": bank["execution"], "phases": bank["phase_seconds"]}
        del bank

    if len(input_identities) != 1:
        raise ValueError("Depth banks used different normalized Train inputs or reference kernels.")
    dispatch = _dispatch_union(arms)
    manifest = {"version": 1, "status": "READY", "train_hash": development["train_hash"], "search": policy,
                "seed": protocol["scope"]["seed"], "depth_bank_sha256": bank_hashes}
    bank_hash = bench.digest(manifest)
    shallow, deep = names
    overlapping = len(fingerprints[shallow] & fingerprints[deep])
    shared_eligible = len(eligible_fingerprints[shallow] & eligible_fingerprints[deep])
    datasets = ", ".join(protocol["scope"]["datasets"])
    content = {"version": 1, "protocol_sha256": protocol_hash, "bank_sha256": bank_hash,
               "source": f"Frozen {datasets} depth banks and Validation", "history": "unknown", "history_source": None,
               "origin": "TRAIN_DISCOVERY", "ordered_arms": arms, "dispatch_union": dispatch,
               "validation_summary": summary,
               "comparison": {"mode": DEPTH_COMPARISON, "search_objective": "h", "shortlist_rank": "sharpe",
                              "actual_evaluations": {name: row["evaluations"] for name, row in measurements.items()},
                              "overlapping_candidates": overlapping,
                              "exclusive_candidates": {name: len(values) - overlapping
                                                       for name, values in fingerprints.items()}}}
    _check_frozen(path, content)
    bench.freeze(directory / "candidate_bank.json", manifest)
    bench.freeze(path, content)
    bench.write_json(directory / "depth_report.json", {
        **content["comparison"], "protocol_sha256": protocol_hash, "lock_sha256": bench.digest(content),
        "depth_milestones": measurements, "selection_counts": summary, "brain_simulations": 0,
        "distinct_locked_payloads": len(dispatch), "overlapping_validation_candidates": shared_eligible,
        "exclusive_validation_candidates": {name: len(values) - shared_eligible
                                            for name, values in eligible_fingerprints.items()},
    })
    return bench.digest(content)


def _lock_discovered(directory, protocol, development, path):
    bank = bench.read_frozen(directory / "candidate_bank.json")
    policy = _check_bank(bank, protocol, development)
    if bank["status"] != "READY":
        raise ValueError(f"{bank['status']}: need a candidate bank from Train.")
    protocol_hash, bank_hash = bench.digest(protocol), bench.digest(bank)
    if path.exists():
        locked = bench.read_frozen(path)
        if locked.get("protocol_sha256") != protocol_hash or locked.get("bank_sha256") != bank_hash:
            raise ValueError("Shortlist is already locked to a different input.")
        return bench.digest(locked)
    arms, union, summary = _validated_shortlist(bank, protocol, development, policy)
    content = {"version": 1, "protocol_sha256": protocol_hash, "bank_sha256": bank_hash,
               "source": "Frozen IS Train bank and Validation", "history": "unknown", "history_source": None,
               "origin": "TRAIN_DISCOVERY", "ordered_arms": arms, "dispatch_union": union,
               "validation_summary": summary}
    if policy.get("comparison") == OBJECTIVE_COMPARISON:
        content["comparison"] = {
            "mode": OBJECTIVE_COMPARISON, "shortlist_rank": "sharpe",
            "search_objectives": SEARCH_OBJECTIVES,
            "budget_per_arm": policy["budget"], "common_evaluations": bank["evaluations"],
            "actual_evaluations": {arm: info["evaluations"] for arm, info in bank["arms"].items()},
        }
    elif policy.get("comparison") == SEED_COMPARISON:
        content["comparison"] = {
            "mode": SEED_COMPARISON, "search_objective": "h", "shortlist_rank": "sharpe",
            "budget_per_arm": len(policy["rng_seeds"]) * policy["budget"],
            "actual_evaluations": {arm: info["evaluations"] for arm, info in bank["arms"].items()},
            "runs": {arm: info["runs"] for arm, info in bank["arms"].items()},
        }
    bench.freeze(path, content)
    return bench.digest(content)


def verified_dispatch_union(lock, protocol):
    if lock["protocol_sha256"] != bench.digest(protocol) or lock.get("origin") != "TRAIN_DISCOVERY":
        raise ValueError("The live pilot requires the shortlist discovered from its own Train snapshot.")
    union = {}
    for arm in arm_names(protocol):
        rows = lock["ordered_arms"][arm]
        if len(rows) > protocol["budget"]["per_arm_max"]:
            raise ValueError("Shortlist exceeds the frozen arm budget.")
        seen = set()
        for rank, row in enumerate(rows, 1):
            payload = _payload(row["payload"], protocol["scope"])
            key = bench.digest(payload)
            if key != row["fingerprint"] or key in seen:
                raise ValueError("Invalid shortlist fingerprint or duplicate arm entry.")
            seen.add(key)
            union.setdefault(key, {"fingerprint": key, "payload": payload, "positions": []})["positions"].append(
                {"arm": arm, "rank": rank})
    dispatch = list(union.values())
    if dispatch != lock.get("dispatch_union"):
        raise ValueError("Dispatch union does not match the locked arm positions.")
    return dispatch


def lock_shortlist(directory, shortlist_path=None):
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / ".is-study.lock", timeout=5):
        protocol, development = _load_study(directory)
        path = directory / "shortlist.lock.json"
        if protocol.get("search", {}).get("comparison") == DEPTH_COMPARISON:
            if shortlist_path is not None:
                raise ValueError("Lock the two discovered depth banks directly.")
            return _lock_depth(directory, protocol, development, path)
        if shortlist_path is None:
            return _lock_discovered(directory, protocol, development, path)
        if protocol.get("search", {}).get("comparison") in {OBJECTIVE_COMPARISON, SEED_COMPARISON}:
            raise ValueError("Lock the two discovered Train banks directly for a search comparison.")
        provided = _read(shortlist_path)
        protocol_hash = bench.digest(protocol)
        if provided.get("protocol_sha256") != protocol_hash:
            raise ValueError("Shortlist does not match the frozen protocol hash.")
        arms = _object(provided.get("arms"), "shortlist arms")
        if set(arms) != set(ARMS):
            raise ValueError(f"Shortlist must include both arms: {', '.join(ARMS)}.")
        ordered_arms = {}
        for arm in ARMS:
            rows = _list(arms[arm], arm)
            if len(rows) > protocol["budget"]["per_arm_max"]:
                raise ValueError(f"Shortlist exceeds the slot limit in {arm}.")
            ordered = []
            seen = set()
            for row in rows:
                row = _object(row, "shortlist row")
                payload = _payload(row.get("payload"), protocol["scope"])
                key = bench.digest(payload)
                if key in seen:
                    raise ValueError(f"Duplicate shortlist payload in {arm}.")
                seen.add(key)
                record = {"fingerprint": key, "payload": payload}
                for phase in ("train", "validation"):
                    if phase in row:
                        record[phase] = _object(row[phase], phase)
                if "reason" in row:
                    record["reason"] = _text(row["reason"], "shortlist reason")
                ordered.append(record)
            ordered_arms[arm] = ordered
        if not any(ordered_arms.values()):
            raise ValueError("The imported shortlist is empty.")

        history = provided.get("history", "unknown")
        if history not in ("unknown", "used", "held_by_run"):
            raise ValueError("Specify shortlist history as unknown, used or held_by_run.")
        history_source = _text(provided.get("history_source"), "history source") if history == "held_by_run" else None
        content = {"version": 1, "protocol_sha256": protocol_hash, "source": _text(provided.get("source"), "shortlist source"),
                   "history": history, "history_source": history_source, "ordered_arms": ordered_arms,
                   "origin": "OFFLINE_IMPORT"}
        _check_frozen(path, content)
        bench.freeze(path, content)
    return bench.digest(content)


def _evaluate_series(entry, payload, scope, dates, previous, classification):
    final = {"classification": INSUFFICIENT, "observed_sessions": 0, "metrics": None}
    result = {"final": final, "alpha_id": None, "native_is": None, "identity_evidence": None}
    if entry is None:
        final["reason"] = "MISSING_FINAL_SERIES"
        return result, None

    alpha = entry.get("alpha")
    if "alpha" in entry:
        try:
            result["alpha_id"] = _alpha_id(alpha, payload, scope)
        except ValueError:
            final["reason"] = "RESULT_MISMATCH"
            return result, None
        native = alpha.get("is")
        if isinstance(native, dict):
            result["native_is"] = {key: native[key] for key in NATIVE_METRICS if finite(native.get(key))}
    result["identity_evidence"] = "ALPHA_RESULT" if result["alpha_id"] else "EXPORTED_PAYLOAD"
    try:
        daily = _daily_pnl(entry, dates, previous)
    except ValueError:
        final["reason"] = "INVALID_FINAL_SERIES"
        return result, None

    final["observed_sessions"] = len(daily)
    if len(daily) != len(dates):
        final["reason"] = "INCOMPLETE_FINAL_DATES"
        return result, None

    values = np.asarray(list(daily.values()), dtype=float)
    with np.errstate(over="ignore", invalid="ignore"):
        cumulative = np.r_[0., values.cumsum()]
        metrics = {"pnl": float(cumulative[-1]), "sharpe": sharpe(values),
                   "max_drawdown": float(np.max(np.maximum.accumulate(cumulative) - cumulative))}
    if not all(finite(value) for value in metrics.values()):
        final["reason"] = "INVALID_FINAL_METRICS"
        return result, None
    dated = entry.get("final_metrics")
    for name in ("fitness", "margin", "turnover"):
        metrics[name] = _period_value(dated.get(name), dates) if isinstance(dated, dict) else None
    final.update(classification=classification, metrics=metrics, reason=None)
    return result, values


def _correlations(ordered, series):
    result = []
    for left, right in combinations((row["fingerprint"] for row in ordered if row["fingerprint"] in series), 2):
        a, b = series[left], series[right]
        with np.errstate(invalid="ignore", over="ignore", divide="ignore"):
            value = float(np.corrcoef(a, b)[0, 1]) if a.std() > 0 and b.std() > 0 else None
        result.append({"left": left, "right": right, "correlation": value if finite(value) else None})
    return result


def report(directory, evidence_path, *, pilot=None):
    lock_path = directory / "shortlist.lock.json"
    if not lock_path.is_file():
        raise ValueError("Missing shortlist.lock.json. Lock the shortlist before opening Final evidence.")
    with FileLock(directory / ".is-study.lock", timeout=5):
        protocol, _ = _load_study(directory)
        lock = bench.read_frozen(lock_path)
        protocol_hash, lock_hash = bench.digest(protocol), bench.digest(lock)
        if lock["protocol_sha256"] != protocol_hash:
            raise ValueError("Shortlist lock does not match the frozen protocol hash.")

        if pilot is None and (directory / "pilot.ledger.json").is_file():
            pilot = _read(directory / "pilot.ledger.json")
        if pilot is not None and pilot["lock_sha256"] != lock_hash:
            raise ValueError("The native ledger does not match the locked shortlist.")
        evidence = _read(evidence_path)
        scope = protocol["scope"]
        if evidence.get("lock_sha256") != lock_hash:
            raise ValueError("Final evidence does not match the shortlist lock hash.")
        if bench.digest(_scope(evidence.get("scope"))) != bench.digest(scope):
            raise ValueError("Final evidence scope does not match the IS protocol.")
        source = _text(evidence.get("source"), "Final evidence source")
        history = evidence.get("history", "unknown")
        if history not in ("unknown", "used", "held_by_run"):
            raise ValueError("Specify Final history as unknown, used or held_by_run.")
        classification = ("IS_FINAL_HELD_BY_RUN" if history == lock["history"] == "held_by_run"
                          else "RETROSPECTIVE_IS")
        _, validation, dates = _split(protocol)
        allowed = {row["fingerprint"] for arm in lock["ordered_arms"].values() for row in arm}
        indexed = {}
        for entry in _list(evidence.get("series"), "Final series"):
            entry = _object(entry, "Final series entry")
            key = bench.digest(_payload(entry.get("payload"), scope))
            if key not in allowed or key in indexed:
                raise ValueError("Final series must identify a unique locked payload.")
            indexed[key] = entry

        arms, evaluated, series = {}, {}, {}
        for name in arm_names(protocol):
            ordered = lock["ordered_arms"][name]
            rows = []
            for row in ordered:
                key = row["fingerprint"]
                if key not in evaluated:
                    metrics, values = _evaluate_series(indexed.get(key), row["payload"], scope, dates,
                                                       validation[-1], classification)
                    evaluated[key] = metrics
                    if values is not None:
                        series[key] = values
                rows.append({**row, **evaluated[key]})
            arms[name] = {"planned": len(rows), "final_measured": sum(row["fingerprint"] in series for row in rows),
                          "rows": rows, "correlations": _correlations(ordered, series)}

        complete = all(arm["planned"] and arm["planned"] == arm["final_measured"] for arm in arms.values())
        summary = {"version": 1, "status": classification if complete else INSUFFICIENT,
                   "scope": scope, "intervals": protocol["calendar"]["intervals"],
                   "lock_sha256": lock_hash, "evidence_sha256": bench.digest(evidence),
                   "source": source, "shortlist_source": lock["source"], "shortlist_origin": lock["origin"],
                   "history_source": lock["history_source"], "arms": arms}
        comparison = lock.get("comparison")
        if comparison is not None:
            summary["comparison"] = comparison
            summary["validation_summary"] = lock["validation_summary"]
        if pilot is not None:
            native = {row["fingerprint"]: row for row in pilot["candidates"]}
            dispatch = verified_dispatch_union(lock, protocol)
            if (len(native) != len(pilot["candidates"]) or set(native) != {item["fingerprint"] for item in dispatch}
                    or any((native[item["fingerprint"]]["payload"], native[item["fingerprint"]]["positions"])
                           != (item["payload"], item["positions"]) for item in dispatch)):
                raise ValueError("Native ledger occurrences differ from the locked dispatch union.")
            for arm in arms.values():
                for row in arm["rows"]:
                    observation = native[row["fingerprint"]]
                    if row["fingerprint"] in indexed and row["alpha_id"] != observation["alpha_id"]:
                        raise ValueError("Final evidence identifies a different native Alpha ID.")
                    row["native_simulation"] = observation
            summary.update(budget=pilot["budget"],
                           comparison=comparison or "Ranking within a shared Train candidate bank.",
                           batches=pilot["batch_size"])
        if pilot is not None or comparison is not None:
            for arm in arms.values():
                scores = [row["final"]["metrics"]["sharpe"] for row in arm["rows"] if row["fingerprint"] in series]
                arm["median_final_sharpe"] = float(np.median(scores)) if scores else None
        bench.write_json(directory / "is_report.json", summary)
    return summary
