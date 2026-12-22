"""Paired Memetic benchmark and read-only historical replay."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import random
import re
import sys
from datetime import date
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from time import perf_counter

import numpy as np
from wqb_sub.store import canonical_json

from . import memetic

CONTEXT = {"instrumentType": "EQUITY", "region": "USA", "delay": 1, "universe": "TOP3000"}
DATASET = "ai_equity_alpha"
WINDOWS = (5, 10, 22, 44, 66, 88, 110, 132, 154, 176, 220, 264)
NEUTRALIZATION = "INDUSTRY"
ARM_SIZE = 12
WINDOW_BUDGET = 40
SLOTS = 4
PROXY_TURNOVER = 0.15
TOKEN = re.compile(r"^[A-Za-z0-9_-]+$")


def digest(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def freeze(path, content):
    path = Path(path)
    if path.exists():
        if read_frozen(path) != content:
            raise ValueError("Frozen benchmark content would change.")
    else:
        write_json(path, {"sha256": digest(content), "content": content})


def read_frozen(path):
    envelope = json.loads(Path(path).read_text(encoding="utf-8"))
    content = envelope.get("content")
    if content is None or envelope.get("sha256") != digest(content):
        raise ValueError("Frozen benchmark hash does not match content.")
    return content


PARALLEL_SEEDS = (42, 43, 44)
PARALLEL_SEED_BUDGET = 20_000
BLAS_THREAD_VARIABLES = ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS")


class ProcessTreeMemory:
    """Sample the sum of Windows private bytes across the current process tree."""

    def __init__(self, interval_seconds=0.1):
        self.interval_seconds = interval_seconds
        self.peak_private_bytes = None
        self.workers_peak = 0
        self.child_processes_peak = 0
        self.sample_count = 0
        self.error = None
        self._stop = Event()
        self._lock = Lock()
        self._thread = None
        self._root = None

        if os.name != "nt":
            self.error = "Windows private bytes unavailable on this platform"
            return
        try:
            import psutil
        except ImportError:
            self.error = "Windows process sampler unavailable: psutil is not installed"
            return
        self._psutil = psutil
        self._root = psutil.Process()
        self._python_name = Path(sys.executable).name.casefold()

    def sample(self):
        with self._lock:
            if self.error is not None:
                return
            try:
                total = self._root.memory_info().private
                python_children = {}
                child_count = 0
                for child in self._root.children(recursive=True):
                    try:
                        private = child.memory_info().private
                        is_python = child.name().casefold() == self._python_name
                        parent = child.ppid() if is_python else None
                    except self._psutil.NoSuchProcess:
                        # A child can exit between enumeration and reading its counters.
                        continue
                    total += private
                    child_count += 1
                    if is_python:
                        python_children[child.pid] = parent
            except (AttributeError, OSError, self._psutil.Error) as exc:
                self.error = f"Windows process sampler failed: {exc}"
                return

            self.sample_count += 1
            self.peak_private_bytes = max(self.peak_private_bytes or 0, total)
            # uv/venv launchers can add intermediate PIDs for one worker.
            # Exclude console helpers from worker counts but retain all private bytes.
            workers = len(python_children.keys() - python_children.values())
            self.workers_peak = max(self.workers_peak, workers)
            self.child_processes_peak = max(self.child_processes_peak, child_count)

    def _poll(self):
        while not self._stop.wait(self.interval_seconds):
            self.sample()

    def __enter__(self):
        self.sample()
        if self.error is None:
            self._thread = Thread(target=self._poll, name="memetic-private-bytes", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self.sample()


def _parallel_measurement(run_case, source, run_dir, pair, execution, limit, progress):
    workers = 1 if execution == "serial" else len(PARALLEL_SEEDS)
    if progress is not None:
        progress({"phase": "benchmark", "status": "RUNNING", "pair": pair, "execution": execution})
    result, reasons = {}, []
    with ProcessTreeMemory() as memory:
        def measure_progress(*args, **kwargs):
            memory.sample()
            if progress is not None:
                progress(*args, **kwargs)

        started = perf_counter()
        try:
            result = run_case(source, run_dir, workers, progress=measure_progress)
        except (OSError, ValueError, RuntimeError) as exc:
            reasons.append(f"{type(exc).__name__}: {exc}")
        wall = perf_counter() - started

    evaluations = result.get("evaluations", 0)
    expected_evaluations = len(PARALLEL_SEEDS) * PARALLEL_SEED_BUDGET
    expected_per_seed = {str(seed): PARALLEL_SEED_BUDGET for seed in PARALLEL_SEEDS}
    seed_digests = {str(k): value for k, value in result.get("seed_digests", {}).items()}
    seed_evaluations = {str(k): value for k, value in result.get("seed_evaluations", {}).items()}
    if (result.get("status", "COMPLETE") not in {"COMPLETE", "READY"}
            or evaluations != expected_evaluations or seed_evaluations != expected_per_seed):
        reasons.append("Did not complete exactly 20,000 evaluations for each of seeds 42, 43, and 44.")
    if (set(seed_digests) != set(expected_per_seed) or not all(seed_digests.values())
            or not result.get("selection_digest") or not result.get("input_hashes")):
        reasons.append("Missing seed digests, shortlist digest, or frozen input hashes.")
    if memory.error is not None or memory.peak_private_bytes is None:
        reasons.append(memory.error or "No private bytes samples.")
    elif memory.peak_private_bytes > limit:
        reasons.append("Peak private bytes exceeded the configured limit.")
    expected_children = 0 if workers == 1 else workers
    if memory.workers_peak != expected_children:
        reasons.append(f"Sampled {memory.workers_peak} worker branches, expected {expected_children}.")

    return {
        **result,
        "case_status": result.get("status"),
        "pair": pair,
        "execution": execution,
        "kernel": "reference",
        "status": "COMPLETE" if not reasons else "INVALID",
        "reason": "; ".join(reasons) or None,
        "run_dir": str(run_dir),
        "evaluations": evaluations,
        "seed_digests": seed_digests,
        "seed_evaluations": seed_evaluations,
        "wall_seconds": wall,
        "evaluations_per_second": evaluations / wall if wall else None,
        "peak_private_bytes": memory.peak_private_bytes,
        "memory_samples": memory.sample_count,
        "workers_peak": memory.workers_peak if workers != 1 else 1,
        "child_processes_peak": memory.child_processes_peak,
        "brain_simulations": 0,
    }


def _finish_parallel_report(report):
    runs = report["runs"]
    grouped = {mode: [run for run in runs if run["execution"] == mode]
               for mode in ("serial", "parallel")}
    first = runs[0]
    parity_fields = ("input_hashes", "seed_digests", "selection_digest")
    measured = all(all(run.get(field) for field in parity_fields) for run in runs)
    parity = measured and all(all(run[field] == first[field] for field in parity_fields)
                              for run in runs[1:])
    medians = {mode: median(run["wall_seconds"] for run in cases) for mode, cases in grouped.items()}
    speedup = medians["serial"] / medians["parallel"]
    reduction_pct = (1 - medians["parallel"] / medians["serial"]) * 100
    complete = all(run["status"] == "COMPLETE" for run in runs)
    setup_valid = not report["setup_issues"] and report["limits"]["repeats"] >= 3
    meets_speed = medians["parallel"] <= 0.67 * medians["serial"]
    accepted = complete and setup_valid and parity and meets_speed

    if measured and not parity:
        status = "PARITY_MISMATCH"
    elif not complete or not setup_valid or not measured:
        status = "INCOMPLETE"
    else:
        status = "PASS" if accepted else "TARGET_NOT_MET"

    report.update({
        "status": status,
        "input_hashes": first.get("input_hashes"),
        "median_serial_seconds": medians["serial"],
        "median_parallel_seconds": medians["parallel"],
        "speedup": speedup,
        "reduction_pct": reduction_pct,
        "parity": parity,
        "sc_002_passed": accepted,
        "peak_private_bytes": {
            mode: max((run["peak_private_bytes"] for run in cases if run["peak_private_bytes"] is not None),
                      default=None)
            for mode, cases in grouped.items()
        },
    })


def run_parallel_benchmark(source_dir: Path, output_dir: Path, *, repeats: int = 3,
                           peak_private_mib: int = 3072, progress=None) -> dict:
    """Compare serial and three-process seed search on fresh, offline run directories."""
    from .is_validation import benchmark_parallel_case

    if repeats <= 0 or peak_private_mib <= 0:
        raise ValueError("Benchmark repeats and memory limit must be positive.")
    source, output = Path(source_dir).resolve(), Path(output_dir).resolve()
    if output.is_relative_to(source):
        raise ValueError("Benchmark output must be separate from the frozen source study.")
    output.mkdir(parents=True, exist_ok=False)
    report_path = output / "benchmark.json"
    limit = peak_private_mib * 1024**2
    blas = {name: os.environ.get(name) for name in BLAS_THREAD_VARIABLES}
    setup_issues = [f"{name} was not set to 1 before importing NumPy."
                    for name, threads in blas.items() if threads != "1"]
    if repeats < 3:
        setup_issues.append("At least three predeclared comparison pairs are required for SC-002.")
    report = {
        "status": "RUNNING",
        "comparison": "parallel",
        "source_dir": str(source),
        "report_path": str(report_path),
        "brain_simulations": 0,
        "seeds": list(PARALLEL_SEEDS),
        "budget_per_seed": PARALLEL_SEED_BUDGET,
        "machine": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "numpy": np.__version__,
            "logical_cpus": os.cpu_count(),
            "usable_cpus": os.process_cpu_count(),
            "blas_thread_env": blas,
            "python_hash_seed": os.environ.get("PYTHONHASHSEED"),
        },
        "limits": {
            "repeats": repeats,
            "parallel_workers": len(PARALLEL_SEEDS),
            "peak_private_mib": peak_private_mib,
            "peak_private_bytes": limit,
            "memory_sample_interval_seconds": 0.1,
            "memory_scope": "Windows private bytes for the coordinator and all descendants",
            "worker_count": "leaf Python processes, excluding the coordinator and launcher shims",
            "max_parallel_to_serial_ratio": 0.67,
        },
        "setup_issues": setup_issues,
        "runs": [],
    }
    write_json(report_path, report)
    for pair in range(1, repeats + 1):
        order = ("serial", "parallel") if pair % 2 else ("parallel", "serial")
        for execution in order:
            run_dir = output / f"pair-{pair:02d}-{execution}"
            run = _parallel_measurement(benchmark_parallel_case, source, run_dir, pair, execution,
                                        limit, progress)
            report["runs"].append(run)
            write_json(report_path, report)
            if progress is not None:
                progress({"phase": "benchmark", "pair": pair, "execution": execution,
                          "status": run["status"], "wall_seconds": run["wall_seconds"],
                          "evaluations": run["evaluations"], "reason": run["reason"]})
    _finish_parallel_report(report)
    write_json(report_path, report)
    return report


def development_daily(values, cutoff):
    date.fromisoformat(cutoff)
    if values.ndim != 2 or values.shape[0] != 2:
        raise ValueError("Expected date and daily PnL rows.")
    dates = [date.fromisoformat(str(day)).isoformat() for day in values[0]]
    if dates != sorted(set(dates)):
        raise ValueError("PnL dates must be unique and in order.")
    # The legacy transport stores the first cumulative record as a daily change.
    pairs = {day: float(raw) for day, raw in zip(dates[1:], values[1, 1:]) if day <= cutoff}
    if not all(math.isfinite(value) for value in pairs.values()):
        raise ValueError("Development PnL must be finite.")
    return pairs


def aligned_terms(series):
    if not series:
        return [], []
    dates = sorted(set.intersection(*(set(pnl) for _, pnl in series)))
    if len(dates) < memetic.TEST_DAYS + 250:
        return [], dates
    terms = []
    for spec, pnl in series:
        values = np.asarray([pnl[day] for day in dates])
        if values.std() > 0 and np.isfinite(values).all():
            terms.append(memetic.Term(spec["expression"], spec["field"], spec["operator"],
                                      spec["window"], values,
                                      memetic.sharpe(values[:-memetic.TEST_DAYS]), PROXY_TURNOVER))
    return terms, dates


def select(terms, *, seed, budget=2000, slots=ARM_SIZE, book=(), rank_random=False):
    if len(terms) < 6 or budget < slots or not 1 <= slots <= ARM_SIZE:
        raise ValueError("The benchmark needs six eligible terms and a valid equal search budget.")
    model = memetic.Search(terms, book, rng=random.Random(seed), budget=budget)
    ranked = model.run()
    chosen = memetic.pick_diverse(ranked, slots, book)

    control = memetic.Search(terms, book, rng=random.Random(seed + 1), budget=model.evals)
    rng = control.rng
    records = []
    for _ in range(max(1, model.evals * 10)):
        if control.evals == model.evals:
            break
        size = rng.randint(memetic.K_MIN, min(memetic.K_MAX, len(control.keys)))
        keys = rng.sample(control.keys, size)
        ens = memetic.Ens(tuple(sorted((key, rng.choice((-1, 1))) for key in keys)), rng.choice(memetic.DECAYS))
        if ens not in control.cache:
            record = control.H(ens)
            if math.isfinite(record.H):
                records.append(record)
    if rank_random:
        records.sort(key=lambda record: record.H, reverse=True)
    random_picks = memetic.pick_diverse(records, slots, book, prefer_strong=rank_random)
    return {"memetic": chosen, "random": random_picks}, {"memetic": model.evals, "random": control.evals}


def _historical_inputs(profile, cutoff):
    fields = json.loads((profile / f"fields_{DATASET}.json").read_text(encoding="utf-8"))
    if not fields or any(
        any(row.get(k) != CONTEXT[k] for k in ("region", "universe", "delay"))
        or (row.get("dataset") or {}).get("id") != DATASET for row in fields
    ):
        raise ValueError("Historical field metadata does not match benchmark scope.")
    field_ids = {row["id"] for row in fields}
    rows = json.loads((profile / f"terms_{DATASET}.json").read_text(encoding="utf-8"))
    series, saved = [], {}
    for expr, row in rows.items():
        if not row.get("pnl") or row.get("field") not in field_ids:
            continue
        alpha_id = row.get("alpha_id") or ""
        if not TOKEN.fullmatch(alpha_id):
            raise ValueError("Invalid historical alpha identifier.")
        path = profile / f"pnl_{alpha_id}.npy"
        values = np.load(path, allow_pickle=False)
        operator = re.search(r"rank\((ts_\w+)\(", expr)
        windows = set(map(int, re.findall(r", (\d+)\)", expr)))
        if windows != {22}:
            raise ValueError("Historical replay expects the recorded W22 population.")
        term = {"expression": expr, "field": row["field"], "window": 22,
                "operator": operator[1] if operator else "id"}
        series.append((term, development_daily(values, cutoff)))
        saved[expr] = values
    return series, saved, len(rows)


def _pack(arms):
    return {name: [{"expression": r.ens.expr(), "terms": [list(term) for term in r.ens.terms],
                    "decay": r.ens.decay, "H": float(r.H),
                    "development_sharpe": r.info["sr_train"]}
                   for r in records] for name, records in arms.items()}


def _retrospective(picks, saved, cutoff):
    later = {}
    for expr, values in saved.items():
        later[expr] = {day: float(value) for day, value in zip(values[0], values[1]) if day > cutoff}
    result = {}
    for arm, candidates in picks.items():
        scores = []
        for candidate in candidates:
            terms = candidate["terms"]
            dates = sorted(set.intersection(*(set(later[expr]) for expr, _ in terms)))
            if len(dates) < 250:
                continue
            pnl = np.mean([[sign * later[expr][day] for day in dates] for expr, sign in terms], axis=0)
            if np.isfinite(pnl).all():
                scores.append(memetic.sharpe(pnl))
        result[arm] = {"selected": len(candidates), "scored": len(scores),
                       "median_later_sharpe": median(scores) if scores else None,
                       "positive_later_sharpe": sum(score > 0 for score in scores),
                       "later_sharpe": scores}
    return result


def historical(profile, output, *, seeds=(2711, 2712, 2713), budget=2000, cutoff="2021-12-31"):
    series, saved, attempts = _historical_inputs(profile, cutoff)
    terms, dates = aligned_terms(series)
    pairs = []
    for seed in seeds:
        selections, evaluations = select(terms, seed=seed, budget=budget)
        pairs.append({"seed": seed, "evaluations": evaluations, "picks": _pack(selections)})
    frozen = {"context": CONTEXT, "pyramid": None, "dataset": DATASET, "cutoff": cutoff,
              "source_profile": profile.name, "development_days": len(dates), "pairs": pairs,
              "pool_sha256": digest(sorted([(term.key, term.pnl.tolist()) for term in terms]))}
    freeze(output / "historical_shortlist.json", frozen)
    pairs = read_frozen(output / "historical_shortlist.json")["pairs"]
    report = {"status": "INSUFFICIENT_EVIDENCE", "evidence": "RETROSPECTIVE_PROXY",
              "holdout": "PREVIOUSLY_VIEWED", "native_submissions_this_run": 0,
              "recorded_terms": attempts, "eligible_terms": len(terms),
              "development_start": dates[0], "development_end": dates[-1],
              "seeds": [dict(seed=pair["seed"], evaluations=pair["evaluations"],
                             arms=_retrospective(pair["picks"], saved, cutoff)) for pair in pairs]}
    write_json(output / "historical_report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    report = historical(args.history, args.output)
    for seed in report["seeds"]:
        print(json.dumps({"seed": seed["seed"], "evaluations": seed["evaluations"],
                          "arms": {name: {key: arm[key] for key in ("selected", "scored", "median_later_sharpe")}
                                   for name, arm in seed["arms"].items()}}))


if __name__ == "__main__":
    main()
