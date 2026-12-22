"""Run independent production search seeds against one local PnL snapshot."""

from __future__ import annotations

import os
import random
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .memetic import Rec

MAX_SEARCH_SEEDS = 8
MIN_SEED_BUDGET = 1_000
MAX_SEED_BUDGET = 60_000
MAX_SEARCH_EVALUATIONS = 180_000
DEFAULT_SEARCH_WORKERS = 3
MAX_SEARCH_WORKERS = 4


def validate_search_limits(count, budget, max_workers):
    if type(count) is not int or not 1 <= count <= MAX_SEARCH_SEEDS:
        raise ValueError(f"Số seed tìm tổ hợp phải nằm trong khoảng 1–{MAX_SEARCH_SEEDS}.")
    if type(budget) is not int or not MIN_SEED_BUDGET <= budget <= MAX_SEED_BUDGET:
        raise ValueError(f"Ngân sách mỗi seed phải từ {MIN_SEED_BUDGET:,} đến {MAX_SEED_BUDGET:,} lượt.")
    if count * budget > MAX_SEARCH_EVALUATIONS:
        raise ValueError(f"Tổng ngân sách mỗi lượt tìm vượt {MAX_SEARCH_EVALUATIONS:,} lượt.")
    if type(max_workers) is not int or not 1 <= max_workers <= MAX_SEARCH_WORKERS:
        raise ValueError(f"Trần tiến trình CPU phải nằm trong khoảng 1–{MAX_SEARCH_WORKERS}.")


def search_worker_count(count, max_workers=None):
    cap = DEFAULT_SEARCH_WORKERS if max_workers is None else max_workers
    return min(count, cap, os.process_cpu_count() or 1)


@dataclass
class SeedResult:
    seed: int
    evaluations: int
    restarts: int
    records: list[Rec]
    archive: list[dict]


_worker_inputs = None


def _snapshot(path, terms, book):
    import numpy as np

    metadata = [(term.key, term.field, term.op, int(term.window), float(term.sharpe), float(term.turnover), term.dataset)
                for term in terms]
    book = [values for values in book if values is not None]
    np.savez(path, *(term.pnl for term in terms), *book, allow_pickle=False)
    return metadata, len(book)


def _init_worker(snapshot, metadata, book_count, archive, counters):
    global _worker_inputs

    # Set limits before NumPy loads in the worker without editing the notebook's environment.
    for variable in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ[variable] = "1"

    import numpy as np

    from .memetic import Ens, Term

    with np.load(snapshot, allow_pickle=False) as arrays:
        terms = []
        for index, (key, field, op, window, sharpe, turnover, dataset) in enumerate(metadata):
            pnl = arrays[f"arr_{index}"]
            pnl.flags.writeable = False
            terms.append(Term(key, field, op, window, pnl, sharpe, turnover, dataset))
        book = [arrays[f"arr_{len(terms) + i}"] for i in range(book_count)]
        for pnl in book:
            pnl.flags.writeable = False

    _worker_inputs = terms, book, [(Ens(keys, decay), age) for keys, decay, age in archive], counters


def _run_seed(index, seed, budget, require_mixed):
    from .memetic import Search

    terms, book, archive, counters = _worker_inputs
    search = Search(terms, book, rng=random.Random(seed), budget=budget, require_mixed=require_mixed,
                    retain_pnl=False, strict_budget=True)
    search.archive = [{"ens": ens, "pnl": search._pnl(ens), "w_at": age} for ens, age in archive]

    def report(evaluations, generation):
        counters[2 * index:2 * index + 2] = (evaluations, generation)

    records = search.run(progress=report if counters is not None else None)
    return SeedResult(seed, search.evals, search.restarts, records,
                      [{"ens": row["ens"], "w_at": row["w_at"]} for row in search.archive])


def _read_progress(counters, seeds):
    lock = counters.get_lock()
    if not lock.acquire(timeout=0.05):
        return None
    try:
        values = counters.get_obj()[:]
    finally:
        lock.release()
    return {seed: (values[2 * i], values[2 * i + 1]) for i, seed in enumerate(seeds)}


def run_parallel_search(terms, book, archive, seeds, budget, require_mixed, *, progress=None,
                        max_workers=None) -> list[SeedResult]:
    """Run one production-score search per seed and return results in input order."""
    seeds = tuple(seeds)
    if (not 1 <= len(seeds) <= MAX_SEARCH_SEEDS or any(type(seed) is not int or seed < 0 for seed in seeds)
            or len(set(seeds)) != len(seeds)):
        raise ValueError(f"Memetic search requires up to {MAX_SEARCH_SEEDS} distinct non-negative integer seeds.")
    if (type(budget) is not int or not 1 <= budget <= MAX_SEED_BUDGET
            or len(seeds) * budget > MAX_SEARCH_EVALUATIONS):
        raise ValueError("Memetic search budget exceeds the allowed range.")
    if max_workers is not None and (type(max_workers) is not int or not 1 <= max_workers <= MAX_SEARCH_WORKERS):
        raise ValueError(f"Memetic search requires a CPU worker cap from 1 to {MAX_SEARCH_WORKERS}.")

    terms = list(terms)
    # Keep the spawn arguments import-safe by packing only primitive archive metadata.
    archive = [(entry["ens"].terms, entry["ens"].decay, int(entry["w_at"])) for entry in archive]
    context = get_context("spawn")
    counters = context.Array("q", 2 * len(seeds)) if progress is not None else None
    workers = search_worker_count(len(seeds), max_workers)
    results = {}
    last = None
    with TemporaryDirectory(prefix="memetic-production-", ignore_cleanup_errors=True) as directory:
        snapshot = Path(directory) / "pnl.npz"
        metadata, book_count = _snapshot(snapshot, terms, book)
        pool = ProcessPoolExecutor(max_workers=workers, mp_context=context, initializer=_init_worker,
                                   initargs=(snapshot, metadata, book_count, archive, counters))
        try:
            pending = {pool.submit(_run_seed, i, seed, budget, require_mixed): seed for i, seed in enumerate(seeds)}
            while pending:
                finished, _ = wait(pending, timeout=1 if progress is not None else None, return_when=FIRST_COMPLETED)
                for future in finished:
                    seed = pending.pop(future)
                    try:
                        results[seed] = future.result()
                    except Exception as error:
                        raise RuntimeError(f"Memetic search failed for seed {seed}.") from error
                if progress is not None and (current := _read_progress(counters, seeds)) is not None and current != last:
                    progress(current)
                    last = current
        except BaseException:
            pool.terminate_workers()
            raise
        else:
            pool.shutdown()
    return [results[seed] for seed in seeds]
