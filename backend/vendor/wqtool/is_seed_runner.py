"""Train-only seed execution for offline IS studies."""

from __future__ import annotations

import json
import os
import platform
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from hashlib import file_digest
from multiprocessing import get_context
from pathlib import Path
from time import monotonic, sleep

import numpy as np

from . import benchmark as bench
from . import memetic

SCHEMA_VERSION = 1


def _write_progress(path, content):
    for attempt in range(3):
        try:
            bench.write_json(path, content)
            return
        except PermissionError:
            if attempt < 2:
                sleep(0.02)
    # A progress reader can temporarily prevent replacement on Windows.


def _file_sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def prepare_snapshot(directory, terms, book, dates, settings, calibration):
    directory.mkdir(parents=True, exist_ok=True)
    term_path, book_path = directory / "terms.npy", directory / "book.npy"
    np.save(term_path, np.stack([term.pnl for _, term in terms]), allow_pickle=False)
    np.save(book_path, np.stack(book) if book else np.empty((0, len(dates))), allow_pickle=False)
    content = {
        "term_ids": [key for key, _ in terms],
        "term_metadata": [[t.key, t.field, t.op, t.window, t.sharpe, t.turnover, t.dataset] for _, t in terms],
        "dates": dates,
        "settings": settings,
        "calibration": calibration,
        "terms_sha256": _file_sha256(term_path),
        "book_sha256": _file_sha256(book_path),
    }
    meta_path = directory / "snapshot.json"
    bench.freeze(meta_path, content)
    return meta_path, bench.digest(content)


def seed_task(directory, snapshot, protocol_hash, arm, seed, budget, policy, *, evaluation_index):
    snapshot_path, snapshot_hash = snapshot
    identity = {
        "schema_version": SCHEMA_VERSION,
        "kernel": {"name": "reference", "source": _file_sha256(Path(memetic.__file__)),
                   "search_rows": _file_sha256(Path(__file__).with_name("is_validation.py")),
                   "seed_runner": _file_sha256(Path(__file__)),
                   "python": platform.python_version(), "numpy": np.__version__},
        "protocol_sha256": protocol_hash,
        "train_inputs_sha256": snapshot_hash,
        "seed": seed,
        "budget": budget,
        "max_generations": policy["max_generations"],
        "evaluation_index": evaluation_index,
    }
    key = bench.digest(identity)
    return {**identity, "seed_key": key, "arm": arm, "snapshot": str(snapshot_path),
            "artifact_path": str(directory / "seed_runs" / f"{key}.json"),
            "heartbeat": str(directory / "seed_progress" / f"{seed}.json"),
            "pool_mode": policy["pool_mode"]}


def _status(task, status, *, evaluations=0, generation=0, elapsed_seconds=0.0, **extra):
    fields = ("seed_key", "arm", "seed", "budget", "schema_version", "max_generations", "artifact_path")
    return {**{key: task[key] for key in fields}, "status": status, "evaluations": evaluations,
            "generation": generation, "elapsed_seconds": elapsed_seconds, "attempt": task["attempt"],
            "reason": None, "reused": False, **extra}


def run_seed_task(task, *, progress=None):
    from .is_validation import _search_rows

    started = monotonic()
    path = Path(task["snapshot"])
    metadata = bench.read_frozen(path)
    term_path, book_path = path.with_name("terms.npy"), path.with_name("book.npy")
    if (bench.digest(metadata) != task["train_inputs_sha256"]
            or _file_sha256(term_path) != metadata["terms_sha256"]
            or _file_sha256(book_path) != metadata["book_sha256"]):
        raise ValueError("The Train-only seed inputs failed integrity verification.")
    terms = []
    data = np.load(term_path, mmap_mode="r", allow_pickle=False)
    for term_id, row, pnl in zip(metadata["term_ids"], metadata["term_metadata"], data, strict=True):
        name, field, op, window, sharpe, turnover, dataset = row
        terms.append((term_id, memetic.Term(name, field, op, window, pnl, sharpe, turnover, dataset)))
    book = np.load(book_path, mmap_mode="r", allow_pickle=False)
    generation = 0

    def report(evaluations, current_generation):
        nonlocal generation
        generation = current_generation
        row = _status(task, "RUNNING", evaluations=evaluations, generation=generation,
                      elapsed_seconds=monotonic() - started)
        _write_progress(task["heartbeat"], row)
        if progress is not None:
            progress(row)

    rows, evaluations = _search_rows(
        terms, list(book), {"settings": metadata["settings"], "seed": task["seed"]}, task,
        metadata["calibration"], progress=report, retain_pnl=False,
        record_evaluation=task["evaluation_index"],
    )
    status = "COMPLETE" if evaluations == task["budget"] else "INCOMPLETE_BUDGET"
    result = _status(task, status, evaluations=evaluations, generation=generation,
                     elapsed_seconds=monotonic() - started,
                     candidate_count=len(rows), candidate_sha256=bench.digest(rows),
                     reason=None if status == "COMPLETE" else "Search stopped before the frozen budget.")
    if status == "COMPLETE":
        content = {"run": result, "candidates": rows}
        bench.write_json(task["artifact_path"], {"sha256": bench.digest(content), "content": content})
    return result


def _checkpoint(task):
    path = Path(task["artifact_path"])
    if not path.is_file():
        return None
    try:
        saved = bench.read_frozen(path)
        run, rows = saved["run"], saved["candidates"]
        if (run["status"] == "COMPLETE" and run["seed_key"] == task["seed_key"]
                and run["evaluations"] == run["budget"] == task["budget"] and run["seed"] == task["seed"]
                and run["candidate_count"] == len(rows) and run["candidate_sha256"] == bench.digest(rows)):
            return saved
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        pass
    return None


def _last_progress(task):
    path = Path(task["heartbeat"])
    try:
        with path.open(encoding="utf-8") as stream:
            row = json.load(stream)
        if row["seed_key"] == task["seed_key"] and row["attempt"] == task.get("attempt", row["attempt"]):
            return row
    except (OSError, ValueError, KeyError):
        pass
    return None


def run_batch(directory, tasks, workers, progress, *, run_seed=run_seed_task):
    if type(workers) is not int or workers < 1:
        raise ValueError("Workers must be a positive integer.")
    available = min(workers, len(tasks), os.process_cpu_count() or 1)
    states, pending = {}, []
    status_path = directory / "search_status.json"
    try:
        with status_path.open(encoding="utf-8") as stream:
            attempts = {row["seed_key"]: row["attempt"] for row in json.load(stream)["runs"]}
    except (OSError, ValueError, KeyError, TypeError):
        attempts = {}

    def publish(row):
        states[row["seed"]] = row
        _write_progress(status_path,
                        {"workers": available, "runs": [states[t["seed"]] for t in tasks if t["seed"] in states]})
        if progress is not None:
            progress({"event": "seed", **row})

    for task in tasks:
        saved = _checkpoint(task)
        heartbeat = _last_progress(task)
        if saved is not None:
            publish({**saved["run"], "reused": True})
            del saved
        else:
            task["attempt"] = max(attempts.get(task["seed_key"], 0), heartbeat["attempt"] if heartbeat else 0) + 1
            pending.append(task)
            publish(_status(task, "QUEUED"))

    def failed(task, error):
        saved = _checkpoint(task)
        if saved is not None:
            publish(saved["run"])
            return
        last = states[task["seed"]]
        publish(_status(task, "FAILED", evaluations=last["evaluations"], generation=last["generation"],
                        elapsed_seconds=last["elapsed_seconds"], reason=f"{type(error).__name__}: {error}"))

    if available == 1:
        for task in pending:
            try:
                publish(run_seed(task, progress=publish))
            except Exception as error:  # noqa: BLE001 - isolate failures to the seed boundary
                failed(task, error)
    elif pending:
        with ProcessPoolExecutor(max_workers=available, mp_context=get_context("spawn")) as pool:
            futures = {pool.submit(run_seed, task): task for task in pending}
            while futures:
                finished, _ = wait(futures, timeout=1.0, return_when=FIRST_COMPLETED)
                for task in futures.values():
                    heartbeat = _last_progress(task)
                    if heartbeat is not None and heartbeat != states[task["seed"]]:
                        publish(heartbeat)
                for future in finished:
                    task = futures.pop(future)
                    try:
                        publish(future.result())
                    except Exception as error:  # noqa: BLE001 - isolate failures to the seed boundary
                        failed(task, error)

    runs = [states[task["seed"]] for task in tasks]
    return runs, available


def merge_candidates(tasks, *, include_source):
    distinct = {}
    for task in tasks:
        saved = _checkpoint(task)
        if saved is None:
            raise ValueError(f"Seed {task['seed']} checkpoint changed before merging.")
        for row in saved["candidates"]:
            key = row["fingerprint"]
            if key != bench.digest(row["payload"]):
                raise ValueError(f"Invalid payload fingerprint for seed {task['seed']}.")
            if key not in distinct:
                distinct[key] = row
                if include_source:
                    row["source_seed"] = task["seed"]
    return [distinct[key] for key in sorted(distinct)]

