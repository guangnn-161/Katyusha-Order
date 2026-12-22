from __future__ import annotations

import json
import math
import random
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, datetime
from itertools import zip_longest
from pathlib import Path
from uuid import uuid4

import numpy as np

from wqtool import alpha_templates
from wqtool import memetic as M
from wqtool import niche as N
from wqtool import qualification as Q
from wqtool.benchmark import digest
from wqtool.client import SessionGone
from wqtool.production_search import (
    DEFAULT_SEARCH_WORKERS, MAX_SEARCH_SEEDS, run_parallel_search, search_worker_count, validate_search_limits,
)
from wqtool.simulation_queue import (
    EXTRA_CONTROL, MUTATIONS, PRUNING, PRUNING_LIMIT, RESEARCH_CANDIDATES, SimulationPaused, payload_matches,
)

RUNS = N.ROOT
RUN_PROFILE = re.compile(r"[A-Z0-9_]+_[a-f0-9]{16}")
N_SIM = 6  # Frozen rounds and controlled studies used this shortlist size.
DEFAULT_CANDIDATE_LIMIT = 20
CANDIDATE_BATCH_SIZE = 10
CANDIDATE_LIMITS = (N_SIM, CANDIDATE_BATCH_SIZE, DEFAULT_CANDIDATE_LIMIT)
MIXED_SOURCE_LIMIT = 50
ROTATE_AFTER = 4
BUDGET = 20000
OPS = ("", *alpha_templates.LEGACY_OPERATORS)
FORMULA_OPERATORS = {"rank", "vec_avg", "ts_backfill", "add", "subtract"}
TERM_CALL = re.compile(r"\b([A-Za-z_]\w*)\(")
FIELD_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ALPHA_ID = re.compile(r"[A-Za-z0-9_-]+")
TERM_INPUT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b(?!\s*\()")
TERM_KEYWORDS = {"std", "dense", "filter", "constant", "true", "false", "factor", "hump", "minimum", "maximum"}
META = re.compile(r"currency|_dt$|date|period|status|flag|numest|num_est|stddev|_std$|code|count|_hi$|_lo$|"
                  r"high_est|low_est|number_of|_id$|fiscal|ticker", re.I)
VERSION = "v5.5"
IGNORE = Q.INFORMATIONAL
DROP_LOG = threading.Lock()
CAL_FROM = "v5"                               # rows of older proxy versions do not calibrate it
CAL_MIN = 4                                   # real sims of the current proxy before thresholds self-calibrate
SR_LIMIT, FIT_LIMIT, MARGIN = 1.58, 1.0, 1.05
REAL_TEST_KEEP = 0.6                          # gate on the REAL PnL; M.TEST_KEEP is the search-side cut
# A dataset that has proved barren (>= WEAK_MIN_SIMS real sims, < WEAK_PASS pass rate) is still visited each cycle
# (exploration is kept) but gets ONE dry round instead of ROTATE_AFTER.
WEAK_MIN_SIMS, WEAK_PASS = 60, 0.03
_DS_STATS = {"at": 0.0, "rows": {}}


def study_terms(train_rows, dates, datasets, *, mixed):
    """Fit the research pool entirely on the already frozen Train view."""
    groups = {key: [] for key in datasets}
    rejected = Counter()
    diagnostics, seen = [], set()
    selected_sources = set(datasets if mixed else datasets[:1])
    for key, row in sorted(train_rows.items()):
        payload = row["payload"]
        expression = payload["regular"]
        term = row.get("term")
        direct = re.fullmatch(r"\s*rank\(\s*([A-Za-z_]\w*)\s*\)\s*", expression)
        if term is None and direct and len(datasets) == 1:
            term = {"field": direct[1], "dataset": datasets[0], "operator": "id", "window": 0}
        field = term.get("field") if isinstance(term, dict) else None
        calls = TERM_CALL.findall(expression)
        if not isinstance(field, str) or not FIELD_TOKEN.fullmatch(field) or not calls or calls[0] != "rank":
            rejected["term_metadata"] += 1
            continue
        dataset, op, window = term.get("dataset"), term.get("operator"), term.get("window")
        if (not isinstance(dataset, str) or dataset not in selected_sources or op not in ("id", *calls)
                or type(window) is not int or window < 0 or payload["settings"].get("decay", 0) != 0):
            rejected["term_metadata"] += 1
            continue
        inputs = set(TERM_INPUT.findall(expression))
        if field not in inputs or inputs - TERM_KEYWORDS - {field}:
            rejected["term_metadata"] += 1
            continue
        pnl = row["daily_pnl"]
        if any(day not in pnl for day in dates):
            rejected["train_dates"] += 1
            continue
        values = np.asarray([pnl[day] for day in dates], dtype=float)
        with np.errstate(over="ignore", invalid="ignore"):
            sr = M.sharpe(values)
            std = float(values.std())
        if not Q.finite(std) or std <= 0 or values.min() == values.max() or not Q.finite(sr):
            rejected["train_pnl"] += 1
            continue
        turnover = row["turnover"]
        if turnover is None:
            rejected["train_turnover"] += 1
            diagnostics.append({"fingerprint": key, "sessions": len(dates), "sharpe": sr,
                                "reason": "MISSING_TRAIN_TURNOVER"})
            continue
        if expression in seen:
            rejected["duplicate_expression"] += 1
            continue
        seen.add(expression)
        groups[dataset].append((key, M.Term(expression, field, op, window, values, sr, turnover["value"], dataset)))
    if mixed:
        for rows in groups.values():
            rows.sort(key=lambda item: (-abs(item[1].sharpe), item[0]))
            del rows[MIXED_SOURCE_LIMIT:]
    terms = sorted((item for rows in groups.values() for item in rows), key=lambda item: item[0])
    return terms, dict(rejected), diagnostics


def _calibrated_picks(sr_ratio, fit_ratio):
    return (min(3.0, max(1.3, SR_LIMIT / max(sr_ratio, 0.2) * MARGIN)),
            min(2.5, max(0.9, FIT_LIMIT / max(fit_ratio, 0.2) * MARGIN)))


def study_calibration(rows, scope, dates):
    """Use explicitly dated observations from this scope. Never update worker globals."""
    accepted, seen, seen_ids = [], set(), set()
    settings = {key: value for key, value in scope["settings"].items() if key != "decay"}
    for row in rows:
        if not isinstance(row, dict) or row.get("account") != scope["account"] or row.get("profile") != scope["profile"]:
            continue
        source = row.get("source")
        payload, alpha = row.get("payload"), row.get("alpha")
        if not isinstance(source, str) or not source.strip() or not isinstance(payload, dict) or not isinstance(alpha, dict):
            continue
        supplied = payload.get("settings")
        if (payload.get("type") != "REGULAR" or not isinstance(payload.get("regular"), str)
                or not payload["regular"].strip() or not isinstance(supplied, dict)
                or digest({key: value for key, value in supplied.items() if key != "decay"}) != digest(settings)):
            continue
        aid = alpha.get("id")
        if (not isinstance(aid, str) or not ALPHA_ID.fullmatch(aid) or aid in seen_ids
                or not payload_matches(payload, alpha, scope["account"], aid)):
            continue
        key = digest(payload)
        if key in seen or row.get("start") != dates[0] or row.get("end") != dates[-1]:
            continue
        native = row.get("native_train")
        standard, research = row.get("pred"), row.get("research_prediction")
        if standard is not None and research is not None and standard != research:
            continue
        predicted = standard if standard is not None else research
        if not isinstance(predicted, dict) or not isinstance(native, dict):
            continue
        sr, fit = predicted.get("sr_train"), predicted.get("fit")
        actual_sr, actual_fit = native.get("sharpe"), native.get("fitness")
        if not all(Q.finite(value) and value > 0 for value in (sr, fit, actual_sr, actual_fit)):
            continue
        sr_ratio, fit_ratio = actual_sr / sr, actual_fit / fit
        if not Q.finite(sr_ratio) or not Q.finite(fit_ratio):
            continue
        seen.add(key)
        seen_ids.add(aid)
        accepted.append({"fingerprint": key, "alpha_id": aid, "source": source,
                         "sharpe_ratio": sr_ratio, "fitness_ratio": fit_ratio})
    strong_sr, strong_fit = M.DEFAULT_SR_PICK, M.DEFAULT_FIT_PICK
    if len(accepted) >= CAL_MIN:
        sr_ratio = float(np.median([row["sharpe_ratio"] for row in accepted]))
        fit_ratio = float(np.median([row["fitness_ratio"] for row in accepted]))
        strong_sr, strong_fit = _calibrated_picks(sr_ratio, fit_ratio)
    return {"mode": "TRAIN_DATED" if len(accepted) >= CAL_MIN else "FIXED",
            "sr_pick": strong_sr, "fit_pick": strong_fit, "accepted": sorted(accepted, key=lambda row: row["fingerprint"])}


def dataset_stats() -> dict:
    """dataset -> (real sims, passes) over every account's sims.jsonl since v5; re-read at most every 30 minutes."""
    if time.time() - _DS_STATS["at"] < 1800:
        return _DS_STATS["rows"]
    rows: dict = {}
    for f in RUNS.glob("*/sims.jsonl"):
        if not RUN_PROFILE.fullmatch(f.parent.name) or f.parent.name.startswith("DEMO_"):
            continue
        try:
            for line in f.open():
                try:
                    a = json.loads(line)
                except ValueError:
                    continue
                if a.get("version", "v2") < CAL_FROM or not a.get("alpha_id"):
                    continue
                n, p = rows.get(a.get("dataset"), (0, 0))
                rows[a.get("dataset")] = (n + 1, p + (a.get("verdict") == "pass"))
        except OSError:
            continue
    _DS_STATS.update(at=time.time(), rows=rows)
    return rows


def dry_limit(ds: str) -> int:
    n, p = dataset_stats().get(ds, (0, 0))
    return 1 if n >= WEAK_MIN_SIMS and p / n < WEAK_PASS else ROTATE_AFTER


# WQ's CONCENTRATED_WEIGHT check fails on a few FIELDS, not whole datasets (e.g. option volatility levels, pcr_oi_*,
# forward_price_*). Terms on such fields stay probed (exploration) but are left out of the ensemble search; never
# applied when it would leave < 6 usable terms. Re-read every 30 minutes.
CW_MIN_SIMS, CW_RATE = 10, 0.7
_CW_STATS = {"at": 0.0, "bad": set()}
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NOT_FIELD = {"rank", "ts_backfill", "vec_avg", "add", "subtract", "multiply", "filter", "true", "false",
              *[o for o in OPS if o]}


def cw_fields() -> set:
    """fields in >= CW_MIN_SIMS real sims (every account) of which >= CW_RATE failed CONCENTRATED_WEIGHT."""
    if time.time() - _CW_STATS["at"] < 1800:
        return _CW_STATS["bad"]
    cnt: dict = {}
    for f in RUNS.glob("*/sims.jsonl"):
        if not RUN_PROFILE.fullmatch(f.parent.name) or f.parent.name.startswith("DEMO_"):
            continue
        try:
            for line in f.open():
                try:
                    a = json.loads(line)
                except ValueError:
                    continue
                if not a.get("alpha_id") or a.get("verdict") not in ("pass", "fail", "check_fail"):
                    continue
                cw = "CONCENTRATED_WEIGHT" in str(a.get("fails"))
                flds = {t for k, _ in (a.get("terms") or []) for t in _TOKEN.findall(str(k)) if t not in _NOT_FIELD}
                for fl in flds:
                    n, c = cnt.get(fl, (0, 0))
                    cnt[fl] = (n + 1, c + cw)
        except OSError:
            continue
    bad = {k for k, (n, c) in cnt.items() if n >= CW_MIN_SIMS and c / n >= CW_RATE}
    _CW_STATS.update(at=time.time(), bad=bad)
    return bad


COMBINATION_MODES = {"neworder": "Neworder", "legacy": "Memetic cũ"}


def validate_combination(mode, mixed_datasets):
    if not isinstance(mode, str) or mode not in COMBINATION_MODES:
        raise ValueError("Chọn cơ chế ghép Neworder hoặc Memetic cũ.")
    if mode == "legacy" and mixed_datasets:
        raise ValueError("Memetic cũ chỉ dùng term của một dataset mỗi vòng. Bỏ chọn ghép dataset.")


class Worker:
    def __init__(self, name, client, profile, *, seeds=20, threads=1, budget=BUDGET,
                 rng_seed=None, progress=None, operator_names=None, queue=None, batch_size=1,
                 template_set=alpha_templates.LEGACY, mixed_datasets=False,
                 mutations_enabled=False, mutation_probability=.30, research_only=False, extra_control=0,
                 pruning_enabled=False, search_seeds=1, candidate_limit=N_SIM, combination_mode="neworder",
                 search_budget_per_seed=None, search_max_workers=None):
        validate_combination(combination_mode, mixed_datasets)
        self.combination_mode = combination_mode
        if type(candidate_limit) is not int or candidate_limit not in CANDIDATE_LIMITS:
            raise ValueError("Shortlist phải có giới hạn 6, 10 hoặc 20 ứng viên.")
        self.candidate_limit = candidate_limit
        if type(search_seeds) is not int or not 1 <= search_seeds <= MAX_SEARCH_SEEDS:
            raise ValueError(f"Số seed tìm tổ hợp phải nằm trong khoảng 1–{MAX_SEARCH_SEEDS}.")
        self.search_seeds = search_seeds
        if search_budget_per_seed is not None:
            validate_search_limits(search_seeds, search_budget_per_seed,
                                   DEFAULT_SEARCH_WORKERS if search_max_workers is None else search_max_workers)
        self.search_budget_per_seed = search_budget_per_seed
        self.search_max_workers = search_max_workers
        self.name = name
        self.dir = RUNS / name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.logf = self.dir / "worker.log"
        self.w = client
        self.acc = client.account
        self.state = self._read("state.json", {"rounds": 0, "dry": 0, "datasets": {}})
        self.niche = dict(profile, idx=self.state.get("dataset_idx", 0) % len(profile["datasets"]))
        self.field_scope = {}
        for dataset, field in profile.get("field_scope", ()):
            self.field_scope.setdefault(dataset, set()).add(field)
        self.seeds, self.threads = seeds, threads
        self.budget = budget if search_budget_per_seed is None else search_budget_per_seed
        self.ignore = IGNORE - ({"MATCHES_PYRAMID"} if profile["require_pyramid_check"] else set())
        self.rng = random.Random(rng_seed)
        self.progress = progress
        self.queue, self.batch_size = queue, batch_size
        self.checkpoint = None
        self.template_set = template_set
        self.mixed_datasets = mixed_datasets
        self.mutations_enabled = mutations_enabled
        self.mutation_probability = mutation_probability
        self.pruning_enabled = pruning_enabled
        self.study_only, self.extra_control = research_only, extra_control
        self._active_catalogs = {}
        default_names = FORMULA_OPERATORS | {template.operator for template in alpha_templates.DUNE_TEMPLATES}
        self.operator_names = default_names if operator_names is None else operator_names
        helpers = {"rank", "add", "subtract"} if self.numeric_templates else FORMULA_OPERATORS
        helpers = helpers | ({"ts_mean"} if profile.get("smoothing_window") else set())
        missing = helpers - self.operator_names
        pending = self._read("round_pending.json", {}) if (mutations_enabled or pruning_enabled) and operator_names is not None else {}
        can_poll = ("mutation_plan" in pending or "pruning_plan" in pending) and pending["id"] != self.state.get("completed_run")
        if missing and not can_poll:
            raise ValueError(f"BRAIN did not advertise required REGULAR operators: {', '.join(sorted(missing))}.")
        self.windows = profile.get("windows") or (profile["window"],)
        eligible_ops = OPS[1:] if profile.get("windows") else OPS
        self.operators = tuple(op for op in eligible_ops if not op or op in self.operator_names)
        self.templates = (alpha_templates.available_templates(self.operator_names, self.template_set)
                          if self.numeric_templates else ())
        if self.numeric_templates:
            self.operators = tuple(template.operator for template in self.templates)
        if not self.operators and not can_poll:
            raise ValueError("BRAIN did not advertise any supported time-series operator for this window sweep.")

    @property
    def numeric_templates(self):
        return getattr(self, "template_set", alpha_templates.LEGACY) in alpha_templates.TEMPLATE_MODES

    @property
    def research_only(self):
        return (self.numeric_templates or getattr(self, "mixed_datasets", False)
                or getattr(self, "mutations_enabled", False) or getattr(self, "study_only", False))

    def rotate(self):
        self.niche["idx"] = (self.niche["idx"] + 1) % len(self.niche["datasets"])
        self.state["dataset_idx"] = self.niche["idx"]
        return self.niche

    # ---------- io ----------
    def log(self, msg: str):
        line = f"{datetime.now():%F %T} {msg}"
        print(line, flush=True)
        with DROP_LOG, self.logf.open("a") as f:
            f.write(line + "\n")

    def _read(self, name, default):
        p = self.dir / name
        return json.loads(p.read_text()) if p.exists() else default

    def _write(self, name, obj):
        p = self.dir / name
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, indent=1, default=str))
        self._replace_saved_file(tmp, p)

    @staticmethod
    def _replace_saved_file(source, target):
        # A Windows reader holding the previous file open can briefly block an atomic replace.
        for retry_delay in (0.05, 0.1, 0.2, 0.4, 0.8, 0):
            try:
                source.replace(target)
                return
            except PermissionError as error:
                if not retry_delay or getattr(error, "winerror", None) not in {5, 32, 33}:
                    raise
                time.sleep(retry_delay)

    def _append(self, name, obj):
        with DROP_LOG, (self.dir / name).open("a") as f:
            f.write(json.dumps(obj, default=str) + "\n")

    def _phase(self, message, *, dataset=None):
        if self.progress is not None:
            self.progress.phase(message, dataset=dataset)

    def _map_batch(self, executor, function, items, batch):
        progress = self.progress
        map_items = map if executor is None else executor.map
        if progress is None:
            return map_items(function, items)
        progress.begin_batch(batch, len(items))

        def track(item):
            result = function(item)
            progress.advance(batch)
            return result

        # Report completed calls immediately while preserving the original write order.
        return map_items(track, items)

    # ---------- settings ----------
    def _simulate(self, expr: str, decay: int = 0) -> dict:
        n = self.niche
        return self.w.simulate(expr, n["region"], n["universe"], n["delay"], n["neut"], decay=decay)

    def _payload(self, expr, decay=0):
        n = self.niche
        return self.w.simulation_payload(expr, n["region"], n["universe"], n["delay"], n["neut"], decay=decay)

    def _queue_phase(self, phase, requests, size, *, payloads=None):
        if self.queue is None:
            return [None] * len(requests)
        if payloads is None:
            payloads = [self._payload(expr, decay) for expr, decay in requests]
        if getattr(self, "field_scope", None):
            # All paths pass here, including persisted mutation, pruning and candidate plans.
            for (expr, decay), payload in zip(requests, payloads, strict=True):
                self._check_fields(expr)
                if payload != self._payload(expr, decay):
                    raise ValueError("Payload đã lưu không khớp công thức và phạm vi field.")
        unsupported = {op for expr, _ in requests for op in TERM_CALL.findall(expr) if op not in self.operator_names}
        self._phase(f"Đang theo dõi BRAIN · {phase}")
        guard = {"blocked_ops": unsupported} if unsupported else {}
        return self.queue.execute(f"{self.checkpoint['id']}:{phase}", payloads, size,
                                  progress=self._queue_progress(phase), **guard)

    def _queue_progress(self, phase):
        if self.progress is None:
            return None
        batch = "candidates" if phase == RESEARCH_CANDIDATES else phase
        return lambda state: self.progress.queue_state({**state, "batch": batch})

    # ---------- probe ----------
    def _check_fields(self, expression, dataset=None, field=None):
        if not getattr(self, "field_scope", None):
            return
        sources = [dataset] if dataset is not None else self.field_scope
        allowed = {row["id"] for ds in sources for row in self._fields(ds)}
        inputs = set(TERM_INPUT.findall(expression)) - TERM_KEYWORDS
        if not inputs or not inputs <= allowed or (field is not None and inputs != {field}):
            raise ValueError("Công thức chứa field ngoài phạm vi đã chốt.")

    def _eligible_pool(self, dataset, pool):
        scoped = getattr(self, "field_scope", None)
        if not scoped and not getattr(self.w, "katyusha_regular", False):
            return pool
        owner = digest(self.acc)[:16]
        fields = {row["id"]: row["type"] for row in self._fields(dataset)}
        eligible = {}
        for body, row in pool.items():
            if not isinstance(row, dict):
                continue
            field = row.get("field")
            if (not isinstance(field, str) or field not in fields
                    or row.get("dataset") != dataset or row.get("profile") != self.name
                    or row.get("account_key") != owner or row.get("account", self.acc) != self.acc
                    or row.get("field_type", fields[field]) != fields[field]
                    or ("vec_avg" in TERM_CALL.findall(body)) != (fields[field] == "VECTOR")
                    or set(TERM_INPUT.findall(body)) - TERM_KEYWORDS != {field}
                    or not set(TERM_CALL.findall(body)) <= self.operator_names
                    or (row.get("alpha_id") and not ALPHA_ID.fullmatch(str(row["alpha_id"])))
                    or (row.get("payload") is not None and row["payload"] != self._payload(body))):
                continue
            eligible[body] = row
        return eligible

    def _fields(self, ds: str, *, refresh=False) -> list[dict]:
        cache = self.dir / f"fields_{ds}.json"
        scope = getattr(self, "field_scope", None)
        if scope and ds not in scope:
            return []
        if not refresh and ds in self._active_catalogs:
            current = self._active_catalogs[ds]
            return [row for row in current if row["id"] in scope[ds]] if scope else current
        if not scope and not refresh and cache.exists() and not self.research_only:
            return [f for f in json.loads(cache.read_text()) if FIELD_TOKEN.fullmatch(f["id"])]
        fs = [f for f in self.w.fields(ds, self.niche.get("region", "USA"), self.niche["universe"], self.niche["delay"])
              if f.get("type") in ("MATRIX", "VECTOR") and FIELD_TOKEN.fullmatch(f["id"]) and not META.search(f["id"])]
        # some datasets report the same placeholder coverage (e.g. 0.5) on every field -> cap the cut at the
        # dataset's best reported coverage
        fs = [f for f in fs if Q.finite(f.get("coverage")) and f["coverage"] > 0]
        cut = min(0.6, max((f["coverage"] for f in fs), default=0))
        fs = [f for f in fs if f["coverage"] >= cut]
        if scope:
            fs = [row for row in fs if row["id"] in scope[ds]]
            if not fs:
                raise ValueError("Không còn field hợp lệ trong phạm vi đã chọn.")
        if fs:      # never cache an empty list (e.g. fetched during a network outage)
            self._write(cache.name, fs)
        self._active_catalogs[ds] = fs
        return fs

    def _term_backfill(self, field, window, *, template=None):
        if template is not None and not template.backfill:
            return None
        if (field.get("coverage") or 0) < 0.95:
            return self.niche.get("backfill_window") or window or self.windows[0]
        return None

    def _term_body(self, field, op, window, *, template=None, value=None):
        x = alpha_templates.field_expression(field, self.operator_names)
        backfill = self._term_backfill(field, window, template=template)
        if backfill is not None:
            x = f"ts_backfill({x}, {backfill})"
        if template is not None:
            x = template.render(x, value, self.windows)
        elif op:
            x = f"{op}({x}, {window})"
        if self.niche.get("smoothing_window"):
            x = f"ts_mean({x}, {self.niche['smoothing_window']})"
        return f"rank({x})"

    def _new_terms(self, fields, pool, count):
        weights = [(f.get("coverage") or 0.6) / math.log(10 + (f.get("alphaCount") or 0)) for f in fields]
        known = Counter(row.get("window") for row in pool.values())
        windows = sorted(self.windows, key=known.__getitem__)
        per_window, extra = divmod(count, len(windows))
        remaining = {window: per_window + (i < extra) for i, window in enumerate(windows)}
        todo, seen = [], set(pool)
        for _ in range(count * 20):
            if len(todo) == count:
                break
            field = self.rng.choices(fields, weights)[0]
            op = self.rng.choice(self.operators)
            # Reuse each field/operator pair across horizons for a matched comparison.
            for window in windows:
                if not remaining[window]:
                    continue
                body = self._term_body(field, op, window)
                if body in seen or (self.queue is not None and self.queue.replay_source(digest(self._payload(body)))):
                    continue
                seen.add(body)
                actual_window = window if op or (field.get("coverage") or 0) < 0.95 else None
                todo.append((body, field["id"], actual_window))
                remaining[window] -= 1
        return todo

    def _numeric_term_plan(self, fields, pool, count):
        if count <= 0:
            return [], {}
        dune = self.template_set == alpha_templates.DUNE
        eligible = [
            field for field in fields
            if (field["type"] == "MATRIX" or "vec_avg" in self.operator_names)
            and (dune or (field.get("coverage") or 0) >= 0.95 or "ts_backfill" in self.operator_names)
        ]
        self.rng.shuffle(eligible)

        def options(template):
            for field in eligible:
                for value in template.values(self.windows):
                    yield template, field, value

        terms, bindings = [], {}

        def prepare(template, field, value):
            window = value if template.parameter == "window" else None
            backfill = self._term_backfill(field, window, template=template)
            if backfill is not None and "ts_backfill" not in self.operator_names:
                return None
            expr = self._term_body(field, template.operator, window, template=template, value=value)
            if expr in bindings:
                return None
            payload = self._payload(expr)
            key = digest(payload)
            saved = pool.get(expr, {})
            if (saved.get("payload_key") == key and saved.get("alpha_id")) or (
                self.queue is not None and self.queue.replay_source(key)
            ):
                return None
            binding = {
                "template_id": template.operator, "template_version": template.version,
                "template_params": template.parameters(value),
                "adapter": "vec_avg" if field["type"] == "VECTOR" else None,
                "field_type": field["type"], "backfill_window": backfill,
                "smoothing_window": self.niche.get("smoothing_window"),
                "payload": payload, "payload_key": key,
            }
            return (expr, field["id"], window), binding

        if dune:
            choices = alpha_templates.dune_choices(self.templates, eligible, self.windows, prepare=prepare)
        else:
            choices = (prepare(*choice) for row in zip_longest(*(options(t) for t in self.templates))
                       for choice in row if choice is not None)
        for choice in choices:
            if choice is None:
                continue
            entry, binding = choice
            bindings[entry[0]] = binding
            terms.append(entry)
            if len(terms) == count:
                break
        return terms, bindings

    def probe(self, ds: str, n: int):
        stored = self._read(f"terms_{ds}.json", {})
        pool = self._eligible_pool(ds, stored)
        bindings = {}
        if self.checkpoint and "terms" in self.checkpoint:
            todo = self.checkpoint["terms"]
            fields = self.checkpoint["fields"] if "fields" in self.checkpoint else {
                f["id"]: f for f in self._fields(ds)
            }
            bindings = self.checkpoint.get("template_probes", {})
            for body, field, _ in todo:
                self._check_fields(body, ds, field)
        else:
            fs = self._fields(ds)
            if not fs:
                return
            fields = {f["id"]: f for f in fs}
            if self.numeric_templates:
                todo, bindings = self._numeric_term_plan(fs, pool, n)
            else:
                todo = self._new_terms(fs, pool, n)
            if self.checkpoint is not None:
                self.checkpoint["terms"] = todo
                self.checkpoint["fields"] = {fid: {"type": fields[fid]["type"]} for _, fid, _ in todo}
                if self.numeric_templates:
                    self.checkpoint["template_probes"] = bindings
                self._write("round_pending.json", self.checkpoint)
        if self.numeric_templates and len(todo) < n:
            self._phase(f"Chỉ có {len(todo)}/{n} công thức mẫu mới hợp lệ", dataset=ds)
        self.log(f"PROBE {ds}: {len(todo)}/{n} fresh random terms ({len(pool)} known)")
        if self.niche.get("windows"):
            planned = Counter(window for _, _, window in todo)
            self.log(f"WINDOWS {ds}: " + ", ".join(f"{w}d={planned[w]}" for w in self.windows))

        requests = [(body, 0) for body, _, _ in todo]
        if bindings:
            alphas = self._queue_phase("terms", requests, self.batch_size,
                                       payloads=[bindings[body]["payload"] for body, _, _ in todo])
        else:
            alphas = self._queue_phase("terms", requests, self.batch_size)
        bounded_pnl = self.queue is not None and callable(getattr(self.w, "pnl_status", None))
        pending_pnl = {}

        def save_pnl(aid, values):
            path = self.dir / f"pnl_{aid}.npy"
            temp = path.with_suffix(".npy.tmp")
            with temp.open("wb") as stream:
                np.save(stream, np.array([values[0], values[1].astype(str)]))
            self._replace_saved_file(temp, path)

        def one(pair):
            item, alpha = pair
            body, fid, window = item
            binding = bindings.get(body)
            cached = pool.get(body)
            if cached and not binding:
                return body, cached
            a = alpha if alpha is not None else self._simulate(body)
            calls = TERM_CALL.findall(body)
            main_ops = [op for op in calls if op in self.operators]
            if self.niche.get("smoothing_window") and main_ops:
                main_ops.pop(0)
            rec = {"field": fid, "field_type": fields.get(fid, {}).get("type"), "window": window,
                   "operator": main_ops[0] if main_ops else "id", "dataset": ds,
                   "backfill_window": (self.niche.get("backfill_window") or window) if "ts_backfill" in calls else None,
                   "smoothing_window": self.niche.get("smoothing_window"),
                   "at": datetime.now().astimezone().isoformat()}
            if self.checkpoint:
                rec["run_id"] = self.checkpoint["id"]
            rec.update(account_key=digest(self.acc)[:16], profile=self.name)
            if binding:
                rec.update(binding, operator=binding["template_id"])
                if (cached and cached.get("pnl") and cached.get("payload_key") == binding["payload_key"]
                        and cached.get("alpha_id") == a.get("id")):
                    return body, {**cached, **rec}
            if "error" in a:
                rec["error"] = a["error"]
                if "status" in a:
                    rec["simulation_status"] = a["status"]
                return body, rec
            is_ = a.get("is") or {}
            rec.update(alpha_id=a["id"], sharpe=is_.get("sharpe"), turnover=is_.get("turnover"),
                       fitness=is_.get("fitness"))
            if abs(is_.get("sharpe") or 0) >= 0.3 and (is_.get("turnover") or 1) < 0.7:
                if bounded_pnl:
                    fp = binding["payload_key"] if binding else digest(self._payload(body))
                    rec["pnl_state"] = "PENDING"
                    pending_pnl[fp] = (body, rec)
                else:
                    p = self.w.pnl(a["id"])
                    if p:
                        save_pnl(a["id"], p)
                        rec["pnl"] = True
            return body, rec

        evidence_file = f"probe_templates_{digest(self.checkpoint['id'])}.json" if bindings and self.checkpoint else None
        evidence = self._read(evidence_file, {}) if evidence_file else None
        round_records = {}

        def persist(body, rec):
            round_records[body] = rec
            prior = pool.get(body, {})
            if rec.get("pnl") or not (prior.get("alpha_id") and prior.get("pnl")):
                pool[body] = rec
                stored[body] = rec
                self._write(f"terms_{ds}.json", stored)
            if evidence is not None and rec.get("alpha_id"):
                identity = f"{self.checkpoint['id']}:{rec['payload_key']}"
                if identity not in evidence:
                    evidence[identity] = dict(rec, expr=body, account_key=digest(self.acc)[:16])
                    self._write(evidence_file, evidence)

        if bounded_pnl:
            if self.progress is not None:
                self.progress.begin_batch("terms", len(todo))
            for pair in zip(todo, alphas):
                body, rec = one(pair)
                if rec.get("pnl_state") != "PENDING":
                    persist(body, rec)
                    if self.progress is not None:
                        self.progress.advance("terms")
            if pending_pnl:
                self._phase("Đang đọc PnL của term", dataset=ds)
                attempts = [(fp, rec["alpha_id"]) for fp, (_, rec) in pending_pnl.items()]
                for fp, state in self.queue.term_pnls(f"{self.checkpoint['id']}:terms", attempts, save_pnl,
                                                      progress=self._queue_progress("terms")):
                    body, rec = pending_pnl[fp]
                    rec["pnl_state"] = state
                    if state == "VERIFIED" and (self.dir / f"pnl_{rec['alpha_id']}.npy").is_file():
                        rec["pnl"] = True
                    persist(body, rec)
                    if self.progress is not None:
                        self.progress.advance("terms")
        else:
            with ThreadPoolExecutor(self.threads) as ex:
                for body, rec in self._map_batch(ex, one, list(zip(todo, alphas)), "terms"):
                    persist(body, rec)
        if self.niche.get("windows"):
            with_pnl = Counter(window for body, _, window in todo if round_records[body].get("pnl"))
            self.log(f"NEW PNL {ds}: " + ", ".join(f"{w}d={with_pnl[w]}/{planned[w]}" for w in self.windows))
            report = []
            for window in self.windows:
                records = [round_records[body] for body, _, w in todo if w == window]
                reasons = Counter(r.get("error") or ("Quá 10 phút chờ PnL" if r.get("pnl_state") == "PNL_TIMED_OUT"
                                  else "Không đủ bằng chứng PnL" if not r.get("pnl") else "")
                                  for r in records)
                reasons.pop("", None)
                report.append({"Dataset": ds, "Window": window, "Dự kiến": planned[window],
                               "Có Alpha ID": sum(bool(r.get("alpha_id")) for r in records),
                               "Có PnL": with_pnl[window],
                               "Lý do thiếu": ", ".join(f"{reason} ({count})" for reason, count in reasons.items())})
            self._write("probe_summary.json", report)
        ok = sum(1 for r in pool.values() if r.get("pnl"))
        self.log(f"PROBE {ds} done: {ok}/{len(pool)} usable terms")

    @staticmethod
    def _load_pnl(path: Path):
        d, v = np.load(path)
        return dict(zip(d.tolist(), v.astype(float)))

    def _mixed_pnl(self, alpha_id):
        path = self.dir / f"pnl_{alpha_id}.npy"
        if not path.is_file() or path.resolve().parent != self.dir.resolve():
            return {}
        try:
            days, values = np.load(path)
            dates = [date.fromisoformat(day).isoformat() for day in days.tolist()]
            if len(dates) != len(values) or len(set(dates)) != len(dates):
                return {}
            return {day: value for day, value in zip(dates, values.astype(float))
                    if isinstance(day, str) and np.isfinite(value)}
        except (OSError, EOFError, TypeError, ValueError):
            return {}

    def _term_info(self, body, row, dataset):
        op = re.match(r"rank\((\w+)\(", body)
        calls = TERM_CALL.findall(body)
        legacy_window = self.niche["window"] if any(name.startswith("ts_") for name in calls) else None
        legacy_op = op.group(1) if op and op.group(1) not in ("ts_backfill", "vec_avg") else "id"
        return {**{key: row[key] for key in ("field", "alpha_id", "sharpe", "turnover")},
                "dataset": dataset, "window": row.get("window", legacy_window),
                "operator": row.get("operator", legacy_op)}

    def _mixed_source(self, dataset, bad):
        path = self.dir / f"terms_{dataset}.json"
        if not path.is_file() or path.resolve().parent != self.dir.resolve():
            return []
        try:
            pool = self._read(path.name, {})
        except (OSError, ValueError):
            return []
        if not isinstance(pool, dict) or not pool:
            return []
        pool = self._eligible_pool(dataset, pool)
        fields = {field["id"]: field["type"] for field in self._fields(dataset)}
        account_key = digest(self.acc)[:16]
        eligible = []
        for body, row in pool.items():
            if not isinstance(row, dict) or not row.get("pnl"):
                continue
            field, alpha_id = row.get("field"), row.get("alpha_id")
            operators = set(TERM_CALL.findall(body))
            inputs = set(TERM_INPUT.findall(body))
            if (not isinstance(field, str) or field not in fields or field in bad
                    or row.get("dataset") not in (None, dataset) or row.get("profile") not in (None, self.name)
                    or row.get("account_key") not in (None, account_key)
                    or row.get("account") not in (None, self.acc)
                    or row.get("field_type") not in (None, fields[field])
                    or ("vec_avg" in operators) != (fields[field] == "VECTOR")
                    or not isinstance(alpha_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", alpha_id)
                    or not Q.finite(row.get("sharpe")) or not Q.finite(row.get("turnover"))
                    or not operators <= self.operator_names
                    or field not in inputs or inputs - TERM_KEYWORDS - {field}):
                continue
            payload = row.get("payload")
            if payload is not None and payload != self._payload(body):
                continue
            series = self._mixed_pnl(alpha_id)
            if len(series) >= M.TEST_DAYS + 250:
                eligible.append((body, self._term_info(body, row, dataset), series))
        return sorted(eligible, key=lambda term: (-abs(term[1]["sharpe"]), term[0]))

    @staticmethod
    def _aligned_plan(sources):
        # Select a reference calendar from the most common observed calendars.
        # Each chosen term must cover the fixed grid on its own.
        required = M.TEST_DAYS + 250
        calendars = [Counter(tuple(sorted(series)) for _, _, series in source)
                     for source in sources]
        if any(not calendar for calendar in calendars):
            return None
        left = [set(days) for days, _ in calendars[0].most_common()]
        right = [set(days) for days, _ in calendars[1].most_common()] if len(sources) == 2 else None
        shared = (days & other for days in left for other in right) if right is not None else iter(left)
        seen_grids = set()
        for common in shared:
            if len(common) < required:
                continue
            dates = tuple(sorted(common)[-required:])
            if dates in seen_grids:
                continue
            seen_grids.add(dates)
            grid, chosen, seen = set(dates), {}, set()
            alpha_ids = set()
            for source in sources:
                count = 0
                for body, row, series in source:
                    key = "".join(body.split())
                    if key in seen or row["alpha_id"] in alpha_ids or not grid <= series.keys():
                        continue
                    sample = np.array([series[day] for day in dates])
                    spread = sample.std()
                    if not np.isfinite(spread) or spread <= 0:
                        continue
                    chosen[body] = row
                    seen.add(key)
                    alpha_ids.add(row["alpha_id"])
                    count += 1
                    if count == MIXED_SOURCE_LIMIT:
                        break
            if len(chosen) >= 6 and (len(sources) == 1 or (
                    len({r["dataset"] for r in chosen.values()}) == 2
                    and len({r["field"] for r in chosen.values()}) >= 2
            )):
                return {"terms": chosen, "dates": list(dates)}
        return None

    def _mixed_pool(self, dataset):
        bad = self._concentrated_fields()
        primary = self._mixed_source(dataset, bad)
        if not primary:
            return None, f"{dataset} thiếu term đủ PnL và còn hợp lệ theo catalog."
        for secondary in dict.fromkeys(self.niche["datasets"]):
            if secondary == dataset:
                continue
            plan = self._aligned_plan((primary, self._mixed_source(secondary, bad)))
            if plan is not None:
                return plan, None
        return None, "Chưa có nguồn thứ hai với field khác và lịch PnL chung đủ dài."

    def _concentrated_fields(self):
        pinned = getattr(self, "excluded_fields", None)
        return cw_fields() if pinned is None else pinned

    def _terms_from_plan(self, plan):
        terms = []
        for body, row in plan["terms"].items():
            self._check_fields(body, row["dataset"], row["field"])
            series = self._mixed_pnl(row["alpha_id"])
            if any(day not in series for day in plan["dates"]):
                raise ValueError("Chuỗi PnL đã lưu của pool không còn đủ ngày.")
            pnl = np.array([series[day] for day in plan["dates"]])
            spread = pnl.std()
            if not np.isfinite(spread) or spread <= 0:
                raise ValueError("Chuỗi PnL đã lưu của pool không còn biến động hợp lệ.")
            terms.append(M.Term(body, row["field"], row["operator"], row["window"] or self.niche["window"],
                                pnl, row["sharpe"], row["turnover"], dataset=row["dataset"]))
        return terms

    # ---------- book (what new alphas must not resemble) ----------
    def book(self, dates: list[str]) -> list[np.ndarray]:
        out = []
        cache = self.dir / "book"
        cache.mkdir(exist_ok=True)
        for aid in dict.fromkeys(a["id"] for a in self.w.active()):
            f = cache / f"{aid}.npy"
            if not f.exists():
                p = self.w.pnl(aid)
                if not p:
                    continue
                np.save(f, np.array([p[0], p[1].astype(str)]))
            m = self._load_pnl(f)
            out.append(np.array([m.get(d, 0.0) for d in dates]))
        return out

    # ---------- one round ----------
    def round(self, *, round_id=None, catalog=None):
        if round_id is not None and self.state.get("completed_run") == round_id:
            return self.state.get("completed_run_outcome")
        ds = N.dataset(self.niche)
        self._active_catalogs.clear()
        if catalog is not None:
            self._active_catalogs[ds] = catalog
        pruning = getattr(self, "pruning_enabled", False)
        if pruning and self.queue is None:
            raise ValueError("Bỏ từng term cần hàng đợi BRAIN đã xác minh.")
        if self.queue is not None:
            checkpoint = self._read("round_pending.json", None)
            if checkpoint and checkpoint["id"] == self.state.get("completed_run"):
                checkpoint = None
            if round_id is not None and checkpoint and checkpoint["id"] != round_id:
                raise SimulationPaused("Profil còn checkpoint của ca khác. Tiếp tục ca cũ trước.")
            self.checkpoint = checkpoint or {"id": round_id or uuid4().hex, "dataset": ds,
                                             "seeds": self.seeds, "size": self.batch_size}
            scope = self.niche.get("field_scope", ())
            if scope and not checkpoint:
                self.checkpoint["field_scope"] = scope
            if digest(scope) != digest(self.checkpoint.get("field_scope", ())):
                raise ValueError("Phạm vi field khác với checkpoint của vòng đang dở.")
            if not checkpoint:
                limit = getattr(self, "candidate_limit", N_SIM)
                if limit != N_SIM:
                    self.checkpoint.update(candidate_limit=limit, candidate_batch_size=CANDIDATE_BATCH_SIZE)
                for key in ("search_seeds", "search_budget_per_seed", "search_max_workers"):
                    value = getattr(self, key, None)
                    if value is not None and (key != "search_seeds" or value != 1):
                        self.checkpoint[key] = value
            combination_mode = getattr(self, "combination_mode", "neworder")
            if not checkpoint and combination_mode == "legacy":
                self.checkpoint["combination_mode"] = combination_mode
            if self.checkpoint.get("combination_mode", "neworder") != combination_mode:
                raise ValueError("Để tiếp tục, giữ cơ chế ghép của vòng đang dở.")
            if not checkpoint and self.numeric_templates:
                self.checkpoint["template_set"] = self.template_set
            if not checkpoint and self.mixed_datasets:
                self.checkpoint["mixed_datasets"] = True
            if not checkpoint and self.mutations_enabled:
                self.checkpoint["mutation_probability"] = self.mutation_probability
            if not checkpoint and pruning:
                self.checkpoint["pruning_enabled"] = True
            if not checkpoint and self.study_only:
                self.checkpoint.update(research_only=True, extra_control=self.extra_control)
            if self.checkpoint.get("template_set", alpha_templates.LEGACY) != self.template_set:
                raise ValueError("Để tiếp tục, dùng tập mẫu đã lưu của vòng đang dở.")
            if self.checkpoint.get("mixed_datasets", False) != self.mixed_datasets:
                raise ValueError("Để tiếp tục, giữ tùy chọn ghép dataset của vòng đang dở.")
            if self.checkpoint.get("mutation_probability") != (
                    self.mutation_probability if self.mutations_enabled else None):
                raise ValueError("Để tiếp tục, giữ cấu hình mutation của vòng đang dở.")
            if self.checkpoint.get("pruning_enabled", False) != pruning:
                raise ValueError("Để tiếp tục, giữ tùy chọn bỏ từng term của vòng đang dở.")
            if (self.checkpoint.get("research_only", False) != self.study_only or
                    self.checkpoint.get("extra_control", 0) != self.extra_control):
                raise ValueError("Để tiếp tục, giữ cấu hình đối chứng của vòng đang dở.")
            if (self.checkpoint["dataset"], self.checkpoint["seeds"], self.checkpoint["size"]) != (
                ds, self.seeds, self.batch_size,
            ):
                raise ValueError("Để tiếp tục, dùng cùng dataset, số probe và kích thước batch của lượt đang dở.")
            self._write("round_pending.json", self.checkpoint)
        outcome = self._round(ds) or "search_complete"
        if self.checkpoint is not None:
            self.state["completed_run"] = self.checkpoint["id"]
            self.state["completed_run_outcome"] = outcome
            self.checkpoint = None
        self._write("state.json", self.state)
        return outcome

    def _single_pool(self, ds):
        self._phase("Đang sàng lọc term có PnL")
        pool = self._eligible_pool(ds, self._read(f"terms_{ds}.json", {}))
        usable = [k for k, r in pool.items() if r.get("pnl") and
                  set(TERM_CALL.findall(k)) <= self.operator_names]
        bad = self._concentrated_fields()
        keep = [k for k in usable if pool[k].get("field") not in bad]
        if 6 <= len(keep) < len(usable):
            self.log(f"{ds}: {len(usable) - len(keep)} terms left out (field fails CONCENTRATED_WEIGHT "
                     f">= {CW_RATE:.0%} of >= {CW_MIN_SIMS} sims)")
            usable = keep
        if len(usable) < 6:
            self.log(f"{ds}: only {len(usable)} usable terms")
            if not self.mutations_enabled:
                self.state["dry"] += 1
                if self.state["dry"] >= dry_limit(ds):
                    self.rotate()
                    self.state["dry"] = 0
                    self.log(f"ROTATE -> {N.dataset(self.niche)}")
            self._phase(f"Chưa đủ term có PnL để tìm tổ hợp ({len(usable)}/6)")
            return
        series = {k: self._load_pnl(self.dir / f"pnl_{pool[k]['alpha_id']}.npy") for k in usable}
        dates = sorted(set.intersection(*[set(s) for s in series.values()]))
        if len(dates) < M.TEST_DAYS + 250:
            self.log(f"{ds}: only {len(dates)} common dates")
            self._phase(f"Chuỗi PnL chỉ có {len(dates)} ngày giao nhau")
            return
        terms, term_windows = [], {}
        for k in usable:
            x = np.array([series[k][d] for d in dates])
            if x.std() <= 0:
                continue
            row = self._term_info(k, pool[k], ds)
            term_windows[k] = row["window"]
            terms.append(M.Term(k, row["field"], row["operator"], row["window"] or self.niche["window"],
                                x, float(row["sharpe"]), float(row["turnover"])))
        if len(terms) < 6:
            self.log(f"{ds}: fewer than six non-constant usable terms")
            self._phase(f"Chưa đủ term có PnL biến động ({len(terms)}/6)")
            return
        return terms, dates, term_windows

    def _mixed_candidates(self, ds, simmed):
        checkpoint = self.checkpoint
        frozen_fallback = checkpoint is not None and "fallback_plan" in checkpoint
        if frozen_fallback:
            plan, reason = None, checkpoint["fallback_reason"]
        elif checkpoint is not None and "mixed_plan" in checkpoint:
            plan = checkpoint["mixed_plan"]
            reason = checkpoint.get("mixed_unavailable")
        else:
            plan, reason = self._mixed_pool(ds)
            if checkpoint is not None:
                checkpoint.update(mixed_plan=plan, mixed_unavailable=reason)
                self._write("round_pending.json", checkpoint)
        stats = {}
        if plan is not None:
            try:
                terms = self._terms_from_plan(plan)
            except ValueError as error:
                reason = str(error)
            else:
                pair = tuple(dict.fromkeys(term.dataset for term in terms))
                picks, stats = self._search(ds, terms, self.book(plan["dates"]), simmed, source_pair=pair)
                if picks:
                    return picks, stats, self._search_context(plan, "mixed")
                reason = "Không tìm được tổ hợp khác nguồn đạt điều kiện chọn."
        self.log(f"MIXED {ds}: fallback to one dataset")
        self._phase(f"Quay về {ds} · {reason}", dataset=ds)
        if frozen_fallback:
            single = checkpoint["fallback_plan"]
        else:
            single = self._aligned_plan((self._mixed_source(ds, self._concentrated_fields()),))
            if checkpoint is not None:
                checkpoint.update(fallback_plan=single, fallback_reason=reason)
                self._write("round_pending.json", checkpoint)
        if single is None:
            return [], stats, self._search_context(None, "fallback", reason)
        try:
            terms = self._terms_from_plan(single)
        except ValueError as error:
            return [], stats, self._search_context(None, "fallback", f"{reason} {error}")
        picks, stats = self._search(ds, terms, self.book(single["dates"]), simmed)
        return picks, stats, self._search_context(single, "fallback", reason)

    @staticmethod
    def _search_context(plan, mode, reason=None):
        terms = {} if plan is None else plan["terms"]
        return {"term_count": len(terms), "windows": {key: row["window"] for key, row in terms.items()},
                "search_mode": mode, "fallback_reason": reason, "source_terms": terms,
                "alignment_dates": [] if plan is None else plan["dates"]}

    def _mutation_replacements(self, body, dataset, context, catalogs):
        origin = context.get("source_terms", {}).get(body, {})
        dataset = origin.get("dataset", dataset)
        fields = [name for name in set(TERM_INPUT.findall(body)) if name in catalogs.get(dataset, {})]
        if len(fields) != 1:
            return []
        field = fields[0]
        kind = catalogs[dataset][field]
        alternatives = [(field, other, source) for source, entries in catalogs.items() if source != dataset
                        for other, type_ in entries.items() if type_ == kind and other != field]
        return self.rng.sample(alternatives, min(10, len(alternatives)))

    def _mutation_options(self, candidate, dataset, context, catalogs):
        ensemble = candidate.ens
        if "ts_mean" in self.operator_names:
            for window in (3, 5):
                yield f"ts_mean({ensemble.expr()}, {window})", {"kind": "smooth", "before": None, "after": window}
        bodies = dict(ensemble.terms)
        for index, (body, sign) in enumerate(ensemble.terms):
            replacements = self._mutation_replacements(body, dataset, context, catalogs)
            for edit in alpha_templates.term_edits(
                    body, index, self.windows, self.operator_names, replacements=replacements,
                    smoothing_window=self.niche.get("smoothing_window"),
                    template_set=self.template_set):
                changed = edit.pop("body")
                if changed in bodies:
                    continue
                terms = {key: value for key, value in bodies.items() if key != body}
                terms[changed] = sign
                expression = M.Ens(tuple(sorted(terms.items())), ensemble.decay).expr()
                yield expression, {**edit, "original_term": body, "mutated_term": changed}

    def _mutation_plan(self, picks, alphas, payloads, dataset, context):
        count = self.batch_size
        # Only verified native parents with enough metrics for a comparison are eligible.
        parents = {}
        for candidate, alpha, payload in zip(picks, alphas, payloads, strict=True):
            alpha_id = alpha.get("id")
            metrics = alpha.get("is") or {}
            if (isinstance(alpha_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", alpha_id)
                    and payload_matches(payload, alpha, self.acc, alpha_id)
                    and all(Q.finite(metrics.get(key)) for key in ("sharpe", "fitness", "turnover"))):
                parents.setdefault(alpha_id, (candidate, payload, metrics))
        catalogs = {}
        if parents and self.mutation_probability and len(self.niche["datasets"]) > 1:
            origins = [row["dataset"] for row in context.get("source_terms", {}).values()]
            sources = list(dict.fromkeys([dataset, *origins, *self.niche["datasets"]]))[:2]
            catalogs = {ds: {field["id"]: field["type"] for field in self._fields(ds)}
                        for ds in sources}
        p = self.mutation_probability
        weights = {"smooth": (1-p)*45/70, "window": (1-p)*25/70, "data": p*2/3, "operator": p/3}
        options = {}
        for alpha_id, (candidate, _, _) in parents.items():
            families = {}
            for expression, edit in self._mutation_options(candidate, dataset, context, catalogs):
                if weights[edit["kind"]] > 0:
                    families.setdefault(edit["kind"], []).append((expression, edit))
            options[alpha_id] = families
        seen = {digest({**payload, "regular": "".join(payload["regular"].split())}) for payload in payloads}
        chosen, per_parent, tries = [], Counter(), 0
        for pass_index in range(2):
            for alpha_id, (_, parent_payload, metrics) in parents.items():
                families = options[alpha_id]
                while families and tries < 10 * count and per_parent[alpha_id] <= pass_index:
                    kind = self.rng.choices(list(families), weights=[weights[key] for key in families])[0]
                    variants = families[kind]
                    expression, edit = variants.pop(self.rng.randrange(len(variants)))
                    if not variants:
                        del families[kind]
                    tries += 1
                    payload = {**parent_payload, "regular": expression}
                    normalized = digest({**payload, "regular": "".join(expression.split())})
                    if normalized in seen:
                        continue
                    seen.add(normalized)
                    chosen.append({"parent_alpha_id": alpha_id, "parent_payload_key": digest(parent_payload),
                                   "parent_metrics": {key: metrics[key] for key in ("sharpe", "fitness", "turnover")},
                                   "edit": edit, "payload": payload, "payload_key": digest(payload)})
                    per_parent[alpha_id] += 1
                    if len(chosen) == count:
                        return {"target": count, "attempts": chosen, "reason": None}
        reason = ("Thiếu alpha cha đủ bằng chứng" if len(parents)*2 < count
                  else "Thiếu biến thể khác nhau và hợp lệ")
        return {"target": count, "attempts": chosen, "reason": reason}

    def _mutation_pnl(self, alpha_id):
        saved = self._mixed_pnl(alpha_id)
        if saved:
            return saved
        series = self.w.pnl(alpha_id)
        if series:
            days, values = series
            np.save(self.dir / f"pnl_{alpha_id}.npy", np.array([days, np.asarray(values).astype(str)]))
            return self._mixed_pnl(alpha_id)
        return {}

    def _assess_mutation(self, attempt, alpha, dataset):
        row = {key: attempt[key] for key in ("parent_alpha_id", "parent_payload_key", "payload_key", "edit")}
        row.update(at=datetime.now().astimezone().isoformat(), version=VERSION, dataset=dataset, role="mutation", terms=[],
                   research_only=True, phase=MUTATIONS, expr=attempt["payload"]["regular"],
                   run_id=self.checkpoint["id"])
        if alpha.get("error"):
            row.update(verdict="error", error=alpha["error"])
            if "status" in alpha:
                row["simulation_status"] = alpha["status"]
            if "preflight" in alpha:
                row["preflight"] = alpha["preflight"]
        else:
            alpha_id = alpha["id"]
            metrics = alpha.get("is") or {}
            checks = Q.gate_map(metrics.get("checks"))
            checks.update(Q.gate_map(self.w.check(alpha_id)))
            child = self._mutation_pnl(alpha_id)
            parent = self._mutation_pnl(attempt["parent_alpha_id"])
            days = sorted(child.keys() & parent.keys())
            paired = {"observations": len(days), "correlation": None}
            if len(days) >= 2:
                y, x = np.array([[series[day] for day in days] for series in (child, parent)])
                if x.std() > 0 and y.std() > 0:
                    corr = float(np.corrcoef(x, y)[0, 1])
                    if np.isfinite(corr):
                        paired["correlation"] = corr
            for key, old in attempt["parent_metrics"].items():
                value = metrics.get(key)
                row[key] = value
                paired[f"delta_{key}"] = value - old if Q.finite(value) else None
            verdict, fails = Q.assess(metrics, checks, has_pnl=len(child) >= M.TEST_DAYS + 250,
                                      region=self.niche["region"], delay=self.niche["delay"],
                                      require_pyramid=self.niche["require_pyramid_check"])
            row.update(alpha_id=alpha_id, verdict=verdict, fails=fails, checks=checks, paired=paired)
        self._append("sims.jsonl", row)
        return row

    def _run_mutations(self, picks, alphas, payloads, dataset, context):
        if self.queue is None:
            return {"target": self.batch_size, "selected": 0, "reason": "Cần queue BRAIN đã xác minh."}
        if "mutation_plan" not in self.checkpoint:
            self.checkpoint["mutation_plan"] = self._mutation_plan(picks, alphas, payloads, dataset, context)
            self._write("round_pending.json", self.checkpoint)
        plan = self.checkpoint["mutation_plan"]
        attempts = plan["attempts"]
        self._phase(f"Mutation đã chọn {len(attempts)}/{plan['target']}" +
                    (f" · {plan['reason']}" if plan["reason"] else ""))
        frozen = [attempt["payload"] for attempt in attempts]
        requests = [(p["regular"], p["settings"].get("decay", 0)) for p in frozen]
        results = self._queue_phase(MUTATIONS, requests, self.batch_size, payloads=frozen)
        existing = {row.get("payload_key"): row for row in self._rows()
                    if row.get("role") == "mutation" and row.get("run_id") == self.checkpoint["id"]}
        # Save each successfully assessed child before advancing the progress bar.
        if self.progress is not None:
            self.progress.begin_batch(MUTATIONS, len(attempts))
        for attempt, alpha in zip(attempts, results, strict=True):
            if attempt["payload_key"] not in existing:
                self._assess_mutation(attempt, alpha, dataset)
            if self.progress is not None:
                self.progress.advance(MUTATIONS)
        return {"target": plan["target"], "selected": len(attempts), "reason": plan["reason"]}

    def _run_extra_control(self, ds, context, stats):
        """Use a separate phase to run ordinary candidates remaining after the main shortlist."""
        planned = stats.get("control_candidates", [])
        summary = {"target": self.extra_control, "selected": len(planned)}
        if len(planned) < self.extra_control:
            summary["reason"] = "Thiếu ứng viên bổ sung đạt điều kiện."
        if self.queue is None:
            return {"target": self.extra_control, "selected": 0, "reason": "Cần queue BRAIN đã xác minh."}
        if "control_payloads" not in self.checkpoint:
            self.checkpoint["control_payloads"] = [
                self._payload(M.Ens(tuple(tuple(t) for t in row["terms"]), row["decay"]).expr(), row["decay"])
                for row in planned
            ]
            self._write("round_pending.json", self.checkpoint)
        payloads = self.checkpoint["control_payloads"]
        alphas = self._queue_phase(EXTRA_CONTROL, [(p["regular"], p["settings"]["decay"]) for p in payloads],
                                   self.batch_size, payloads=payloads)
        saved = {row.get("payload_key") for row in self._rows()
                 if row.get("role") == EXTRA_CONTROL and row.get("run_id") == self.checkpoint["id"]}
        for row, payload, alpha in zip(planned, payloads, alphas, strict=True):
            key = digest(payload)
            if key not in saved:
                ens = M.Ens(tuple(tuple(t) for t in row["terms"]), row["decay"])
                self.evaluate(M.Rec(ens, row["H"], None, row["info"]), ds, context["windows"], alpha=alpha,
                              provenance={"role": EXTRA_CONTROL, "phase": EXTRA_CONTROL, "payload_key": key})
        return summary

    def _pruning_plan(self, picks, alphas, payloads):
        from .sparse_research import leave_one_out

        parents = []
        for pick, alpha, payload in zip(picks, alphas, payloads, strict=True):
            aid = alpha.get("id")
            if len(pick.ens.terms) != PRUNING_LIMIT or not aid or not payload_matches(payload, alpha, self.acc, aid):
                continue
            metrics = alpha.get("is") or {}
            sharpe, fitness = metrics.get("sharpe"), metrics.get("fitness")
            basic = {"LOW_SHARPE", "LOW_FITNESS"}
            checks = Q.gate_map(metrics.get("checks"))
            if not Q.finite(sharpe) or not Q.finite(fitness) or any(
                checks.get(name, [None])[0] in {"FAIL", "ERROR", "WARNING"} for name in basic
            ) or any(failure.startswith(("METRIC_SHARPE", "METRIC_FITNESS")) for failure in
                     Q.threshold_failures(metrics, self.niche["region"], self.niche["delay"])):
                continue
            parents.append(((-sharpe, -fitness, aid), pick, payload))
        if not parents:
            return []
        (_, _, aid), pick, payload = min(parents, key=lambda candidate: candidate[0])
        existing = {digest(payload) for payload in payloads}
        return [row for row in leave_one_out(aid, payload, pick.ens.terms) if row["fingerprint"] not in existing]

    def _run_pruning(self, picks, alphas, payloads, base, dataset, context):
        if "pruning_plan" not in self.checkpoint:
            self.checkpoint["pruning_plan"] = self._pruning_plan(picks, alphas, payloads)
            self._write("round_pending.json", self.checkpoint)
        attempts = self.checkpoint["pruning_plan"]
        rows = list(base)
        if attempts:
            frozen = [attempt["payload"] for attempt in attempts]
            requests = [(payload["regular"], payload["settings"].get("decay", 0)) for payload in frozen]
            results = self._queue_phase(PRUNING, requests, min(PRUNING_LIMIT, self.batch_size), payloads=frozen)
            saved = {row.get("payload_key"): row for row in self._rows()
                     if row.get("run_id") == self.checkpoint["id"] and row.get("role") == PRUNING}
            if self.progress is not None:
                self.progress.begin_batch(PRUNING, len(attempts))
            for attempt, (_, decay), alpha in zip(attempts, requests, results, strict=True):
                key = attempt["fingerprint"]
                row = saved.get(key)
                if row is None:
                    terms = tuple(tuple(term) for term in attempt["terms"])
                    provenance = {"role": PRUNING, "phase": PRUNING, "payload_key": key,
                                  "parent_alpha_id": attempt["parents"]["prune"][0],
                                  "dropped_term": attempt["dropped_term"]}
                    if self.mixed_datasets:
                        sources = [dict(context["source_terms"][name], term=name, sign=sign) for name, sign in terms]
                        provenance.update(source_terms=sources, source_datasets=sorted({r["dataset"] for r in sources}),
                                          search_mode=context["search_mode"], fallback_reason=context["fallback_reason"])
                    row = self.evaluate(M.Rec(M.Ens(terms, decay), 0., None), dataset, context["windows"],
                                        alpha=alpha, provenance=provenance, pruning=True)
                rows.append(row)
                if self.progress is not None:
                    self.progress.advance(PRUNING)

        eligible = []
        for row in rows:
            state, corr = row.get("checks", {}).get("PROD_CORRELATION", (None, None))
            if row["verdict"] == "pass" and state == "PASS" and Q.finite(corr) and -1 <= corr <= 1:
                eligible.append((row, corr))
        ranked = sorted(eligible, key=lambda item: (len(item[0]["terms"]) != 3, item[1], -item[0]["sharpe"],
                                                    -item[0]["fitness"], item[0]["alpha_id"]))
        selected = ranked[0][0] if ranked else None
        return selected, {
            "attempts": len(attempts), "parent_alpha_id": attempts[0]["parents"]["prune"][0] if attempts else None,
            "selected_alpha_id": selected["alpha_id"] if selected else None,
            "ranked": [{"alpha_id": row["alpha_id"], "term_count": len(row["terms"]), "prod_corr": corr,
                        "sharpe": row["sharpe"], "fitness": row["fitness"]} for row, corr in ranked],
        }

    def _pruning_checks(self, aid):
        if getattr(self.w, "katyusha_regular", False):
            # The bridge only exposes read-only native checks. It owns rate and session handling.
            return Q.gate_map(self.w.check(aid))
        from .submission_gateway import BrainWait, SubmissionGateway, alpha_path

        clock = self.queue.clock
        retry_at = self.checkpoint.get("pruning_check_retry_at", 0)
        if retry_at > clock():
            raise SimulationPaused("Đang chờ BRAIN cho đọc lại kiểm tra.", reason="WAITING_RATE", retry_at=retry_at)
        gateway = SubmissionGateway(self.w, self.acc, clock=clock)
        path = alpha_path(aid) + "/check"
        deadline = clock() + 45
        while True:
            try:
                data = gateway.read(path)
            except BrainWait as error:
                if error.auth:
                    raise SessionGone(str(error), status=error.status or 401) from None
                retry_at = clock() + error.delay
                self.checkpoint["pruning_check_retry_at"] = retry_at
                self._write("round_pending.json", self.checkpoint)
                raise SimulationPaused(str(error), reason="WAITING_RATE", retry_at=retry_at) from None
            checks = Q.gate_map((data.get("is") or {}).get("checks"))
            remaining = deadline - clock()
            if remaining <= 0 or not any(state == "PENDING" for state, _ in checks.values()):
                return checks
            self.queue.sleep(min(10, remaining))

    def _candidate_policy(self):
        checkpoint = getattr(self, "checkpoint", None)
        if checkpoint is None:
            limit = getattr(self, "candidate_limit", N_SIM)
            return limit, CANDIDATE_BATCH_SIZE if limit > N_SIM else 1
        policy = (checkpoint.get("candidate_limit", N_SIM), checkpoint.get("candidate_batch_size", 1))
        if policy not in ((N_SIM, 1), (CANDIDATE_BATCH_SIZE, CANDIDATE_BATCH_SIZE),
                          (DEFAULT_CANDIDATE_LIMIT, CANDIDATE_BATCH_SIZE)):
            raise ValueError("Giới hạn ứng viên và batch trong checkpoint không hợp lệ.")
        return policy

    def _round(self, ds):
        shortlist_limit, candidate_batch_size = self._candidate_policy()
        pruning = getattr(self, "pruning_enabled", False)
        simmed = self._read("simmed.json", {})
        context = self.checkpoint.get("search_context") if self.checkpoint else None
        if context is None:
            self._phase("Đang đọc field và chuẩn bị term", dataset=ds)
            self.probe(ds, self.seeds)
            if self.mixed_datasets:
                picks, search_stats, context = self._mixed_candidates(ds, simmed)
            else:
                pool = self._single_pool(ds)
                if pool is None:
                    if not (self.mutations_enabled or self.study_only):
                        return "insufficient_terms"
                    picks, search_stats, context = [], {}, {"term_count": 0, "windows": {}}
                else:
                    terms, dates, term_windows = pool
                    context = {"term_count": len(terms), "windows": term_windows}
                    if not (self.checkpoint and "candidates" in self.checkpoint):
                        self._phase("Đang đọc PnL của alpha ACTIVE")
                        picks, search_stats = self._search(ds, terms, self.book(dates), simmed)
        if self.checkpoint and "candidates" in self.checkpoint:
            picks = [M.Rec(M.Ens(tuple(tuple(t) for t in row["terms"]), row["decay"]),
                           row["H"], None, row["info"]) for row in self.checkpoint["candidates"]]
            search_stats = self.checkpoint["search_stats"]
        elif self.checkpoint is not None:
            self.checkpoint.update(candidates=[{"terms": r.ens.terms, "decay": r.ens.decay,
                                                "H": r.H, "info": r.info} for r in picks],
                                   search_stats=search_stats, search_context=context)
            self._write("round_pending.json", self.checkpoint)
        if self.checkpoint:
            archives = self.checkpoint.get("search_archives", {})
            for name, rows in archives.items():
                if not re.fullmatch(r"archive_[A-Za-z0-9_-]+\.json", name):
                    raise ValueError("Tên archive trong checkpoint không hợp lệ.")
                self._write(name, rows)
            if archives:
                self.checkpoint.pop("search_archives")
                self._write("round_pending.json", self.checkpoint)
        phase = RESEARCH_CANDIDATES if self.research_only else "candidates"
        requests = [(r.ens.expr(), r.ens.decay) for r in picks]
        if len(requests) > shortlist_limit:
            raise ValueError("Shortlist đã lưu vượt giới hạn ứng viên của vòng.")
        payload_keys = {}
        if self.mixed_datasets or self.mutations_enabled or pruning or candidate_batch_size > 1:
            payloads = (self.checkpoint.get("candidate_payloads", self.checkpoint.get("mixed_candidate_payloads"))
                        if self.checkpoint else None)
            if payloads is None:
                payloads = [self._payload(expr, decay) for expr, decay in requests]
                if self.checkpoint is not None:
                    self.checkpoint["candidate_payloads"] = payloads
                    self._write("round_pending.json", self.checkpoint)
            payload_keys = {key: digest(payload) for key, payload in zip(requests, payloads, strict=True)}
            alphas = self._queue_phase(phase, requests, candidate_batch_size, payloads=payloads)
        else:
            alphas = self._queue_phase(phase, requests, candidate_batch_size)
        existing = {(r.get("expr"), r.get("decay")): r for r in self._rows()
                    if self.checkpoint is not None and r.get("run_id") == self.checkpoint["id"]
                    and r.get("role") not in {"mutation", PRUNING, EXTRA_CONTROL}}

        def assess(pair):
            candidate, alpha = pair
            extra = {}
            if self.mixed_datasets:
                footprints = [dict(context["source_terms"][key], term=key, sign=sign)
                              for key, sign in candidate.ens.terms]
                extra["provenance"] = {
                    "search_mode": context["search_mode"], "fallback_reason": context["fallback_reason"],
                    "source_datasets": sorted({term["dataset"] for term in footprints}), "source_terms": footprints,
                    "phase": phase, "payload_key": payload_keys[candidate.ens.expr(), candidate.ens.decay],
                }
            if pruning:
                extra["pruning"] = True
                extra.setdefault("provenance", {
                    "phase": phase, "payload_key": payload_keys[candidate.ens.expr(), candidate.ens.decay],
                })
            return existing.get((candidate.ens.expr(), candidate.ens.decay)) or self.evaluate(
                candidate, ds, context["windows"], alpha=alpha, **extra,
            )

        passed, results = 0, []
        base = []
        with (nullcontext() if pruning else ThreadPoolExecutor(self.threads)) as ex:
            batch = self._map_batch(ex, assess, list(zip(picks, alphas)), "candidates")
            for r, res in zip(picks, batch):
                base.append(res)
                simmed[r.ens.expr() + f"|{r.ens.decay}"] = res.get("verdict")
                self._write("simmed.json", simmed)
                passed += res.get("verdict") == "pass"
                results.append({"pred_sr": r.info.get("sr_train"), "pred_fit": r.info.get("fit"),
                                "pred_to": r.info.get("turnover_est"), "sr": res.get("sharpe"),
                                "fit": res.get("fitness"), "to": res.get("turnover"), "verdict": res.get("verdict"),
                                "fails": res.get("fails")})
        winner, pruning_report = self._run_pruning(picks, alphas, payloads, base, ds, context) if pruning else (None, None)
        mutation = self._run_mutations(picks, alphas, payloads, ds, context) if self.mutations_enabled else None
        control = self._run_extra_control(ds, context, search_stats) if self.extra_control else None
        run_id = self.checkpoint["id"] if self.checkpoint else None
        if pruning:
            passed = len(pruning_report["ranked"])
            ready = self.dir / "ready.jsonl"
            if winner and not self.research_only and not (
                ready.exists() and any(json.loads(line).get("run_id") == run_id
                                       for line in ready.read_text().splitlines() if line.strip())
            ):
                self._append("ready.jsonl", {**winner, "submit": "manual_review_only"})
        previous_rounds = self.dir / "rounds.jsonl"
        already_logged = run_id and previous_rounds.exists() and any(
            json.loads(line).get("run_id") == run_id for line in previous_rounds.read_text().splitlines() if line.strip()
        )
        if not already_logged:
            mixed_evidence = {}
            if self.mixed_datasets:
                mixed_evidence = {"search_mode": context["search_mode"], "fallback_reason": context["fallback_reason"],
                                  "account_key": digest(self.acc)[:16], "alignment_dates": context["alignment_dates"],
                                  "source_datasets": sorted({row["dataset"] for row in context["source_terms"].values()})
                                  or [ds]}
            if mutation is not None:
                mixed_evidence["mutation"] = mutation
            if control is not None:
                mixed_evidence["control"] = control
            if pruning_report is not None:
                mixed_evidence["pruning"] = pruning_report
            self._append("rounds.jsonl", {"at": datetime.now().astimezone().isoformat(), "version": VERSION, "dataset": ds,
                                          "run_id": run_id, "terms": context["term_count"], **search_stats, **mixed_evidence,
                                          "passed": passed, "results": results})
        self.state["rounds"] += 1
        st = self.state["datasets"].setdefault(ds, {"rounds": 0, "pass": 0})
        st["rounds"] += 1
        st["pass"] += passed
        self.state["dry"] = 0 if passed else self.state["dry"] + 1
        if self.state["dry"] >= dry_limit(ds):
            self.rotate()
            self.state["dry"] = 0
            self.log(f"ROTATE -> {N.dataset(self.niche)} (dry limit {dry_limit(ds)} on {ds})")
        summary = (f"Đã xử lý {len(picks)} ứng viên · {passed} qua sàng lọc"
                   if picks else "Không tìm được tổ hợp mới · chuyển vòng")
        if context.get("fallback_reason"):
            summary += f" · Dùng {ds}: {context['fallback_reason']}"
        if mutation is not None:
            summary += f" · Mutation {mutation['selected']}/{mutation['target']}"
            if mutation["reason"]:
                summary += f" · {mutation['reason']}"
        if pruning_report is not None:
            summary += f" · Đã thử {pruning_report['attempts']} bản rút term"
            summary += f" · Chọn {winner['alpha_id']}" if winner else " · Chưa có bản qua kiểm tra BRAIN"
        self._phase(summary)
        return "insufficient_terms" if context["term_count"] < 6 else "search_complete"

    def _parallel_seed_plan(self, archive_name, search_seeds, budget):
        checkpoint = self.checkpoint
        plans = checkpoint.setdefault("search_seed_plans", {}) if checkpoint is not None else {}
        if archive_name not in plans:
            plans[archive_name] = {"seeds": self.rng.sample(range(2**32), search_seeds), "budget": budget}
            if checkpoint is not None:
                self._write("round_pending.json", checkpoint)
        return plans[archive_name]

    def _search(self, ds, terms, book, simmed, *, source_pair=None):
        self._phase(f"Đang tìm tổ hợp memetic từ {len(terms)} term")
        policy = self.checkpoint if self.checkpoint is not None else vars(self)
        search_seeds = policy.get("search_seeds", 1)
        configured_budget = policy.get("search_budget_per_seed")
        max_workers = policy.get("search_max_workers")
        budget = self.budget if configured_budget is None else configured_budget
        if configured_budget is not None:
            validate_search_limits(search_seeds, budget, DEFAULT_SEARCH_WORKERS if max_workers is None else max_workers)
        keys = {term.key for term in terms}
        archive = f"archive_mixed_{'_'.join(sorted(source_pair))}.json" if source_pair else f"archive_{ds}.json"
        rng = self.rng
        if self.checkpoint is not None and configured_budget is not None and search_seeds == 1:
            plan = self._parallel_seed_plan(archive, 1, budget)
            if len(plan["seeds"]) != 1 or plan["budget"] != budget:
                raise ValueError("Kế hoạch seed đã lưu không khớp cấu hình vòng.")
            rng = random.Random(plan["seeds"][0])
        search = M.Search(terms, book, rng=rng, budget=budget, require_mixed=source_pair is not None,
                          strict_budget=configured_budget is not None)
        for row in self._read(archive, []):
            if all(key in keys for key, _ in row["terms"]):
                ens = M.Ens(tuple(tuple(t) for t in row["terms"]), row["decay"])
                if not source_pair or search.is_mixed(ens.terms):
                    search.archive.append({"ens": ens, "pnl": search._pnl(ens), "w_at": -10 ** 9})
        failed = 0
        for row in self._rows():
            if row.get("role") in ("mutation", PRUNING, EXTRA_CONTROL) or (row.get("search_mode") == "mixed") != bool(source_pair):
                continue
            term_keys = row.get("terms")
            if row.get("verdict") in ("fail", "check_fail") and term_keys and all(k in keys for k, _ in term_keys):
                ens = M.Ens(tuple(sorted(tuple(t) for t in term_keys)), row["decay"])
                if source_pair and not search.is_mixed(ens.terms):
                    continue
                search.archive.append({"ens": ens, "pnl": search._pnl(ens), "w_at": 10 ** 12})
                failed += 1
        calibration = self.calibrate()
        start = time.time()

        def report_search(evaluations, generation):
            self._phase(f"Đang tìm tổ hợp memetic từ {len(terms)} term · "
                        f"{evaluations:,} lượt đánh giá (ngân sách {budget:,}) · "
                        f"thế hệ {generation}")

        seed_runs = []
        if search_seeds > 1:
            plan = self._parallel_seed_plan(archive, search_seeds, budget)
            seeds, budget = plan["seeds"], plan["budget"]
            if len(seeds) != search_seeds or (configured_budget is not None and budget != configured_budget):
                raise ValueError("Kế hoạch seed đã lưu không khớp cấu hình vòng.")

            def report_seeds(progress):
                snapshots = [progress.get(seed, (0, 0)) for seed in seeds]
                done = sum(value for value, _ in snapshots)
                generation = max(gen for _, gen in snapshots)
                detail = " · ".join(f"Seed {i}: {value:,}/{budget:,}"
                                    for i, (value, _) in enumerate(snapshots, 1))
                self._phase(f"Đang tìm tổ hợp memetic từ {len(terms)} term · {done:,} lượt đánh giá "
                            f"(ngân sách {len(seeds) * budget:,}) · thế hệ {generation} · {detail}")

            source_archive = [{"ens": row["ens"], "w_at": row["w_at"]} for row in search.archive]
            try:
                runs = run_parallel_search(terms, book, source_archive, seeds, budget,
                                           source_pair is not None, progress=report_seeds, max_workers=max_workers)
            except (OSError, RuntimeError) as error:
                raise SimulationPaused(f"Tìm kiếm CPU bị gián đoạn: {error}",
                                       reason="LOCAL_SEARCH_FAILED", retry_at=time.time() + 30) from error
            by_seed = {run.seed: run for run in runs}
            if len(runs) != len(seeds) or by_seed.keys() != set(seeds):
                raise SimulationPaused(f"Chưa có đủ kết quả tìm kiếm của {search_seeds} seed.",
                                       reason="LOCAL_SEARCH_FAILED", retry_at=time.time() + 30)
            runs = [by_seed[seed] for seed in seeds]
            unique = {}
            for run in runs:
                seed_runs.append({"seed": run.seed, "evaluations": run.evaluations, "restarts": run.restarts})
                for record in run.records:
                    unique.setdefault(record.ens, record)
            records = sorted(unique.values(), key=lambda record: (-record.H, record.ens.terms, record.ens.decay))
            archive_terms = dict.fromkeys(
                entry["ens"] for entries in zip_longest(*(run.archive for run in runs))
                for entry in entries if entry is not None
            )
            saved_archive = [{"terms": e.terms, "decay": e.decay} for e in list(archive_terms)[:M.ARCHIVE_MAX]]
        else:
            records = search.run(progress=report_search if self.progress is not None else None)
            saved_archive = [{"terms": a["ens"].terms, "decay": a["ens"].decay} for a in search.archive]
        self._phase("Đang chọn tổ hợp đa dạng để mô phỏng")
        if seed_runs and self.checkpoint is not None:
            self.checkpoint.setdefault("search_archives", {})[archive] = saved_archive
        else:
            self._write(archive, saved_archive)
        eligible = [r for r in records if r.ens.expr() + f"|{r.ens.decay}" not in simmed]
        if source_pair:
            seen = {"".join(key.split()) for key in simmed}
            distinct = []
            for record in eligible:
                key = "".join(record.ens.expr().split()) + f"|{record.ens.decay}"
                if key not in seen and search.is_mixed(record.ens.terms):
                    distinct.append(record)
                    seen.add(key)
            eligible = distinct
        pnl_options = {"pnl_for": search._pnl} if seed_runs else {}
        shortlist_limit, _ = self._candidate_policy()
        picks = M.pick_diverse(eligible, shortlist_limit, book, **pnl_options)
        if getattr(self, "pruning_enabled", False) and not any(len(r.ens.terms) == PRUNING_LIMIT for r in picks):
            kept = picks[:shortlist_limit - 1]
            parents = [r for r in eligible if len(r.ens.terms) == PRUNING_LIMIT]
            choice = M.pick_diverse(parents, 1, [*book, *(r.pnl for r in kept)], **pnl_options)
            if choice:
                picks = kept + choice
        evaluations = sum(run["evaluations"] for run in seed_runs) if seed_runs else search.evals
        restarts = sum(run["restarts"] for run in seed_runs) if seed_runs else search.restarts
        self.log(f"SEARCH {ds}: {len(terms)} terms, {evaluations} evals in {time.time() - start:.0f}s, "
                 f"{len(eligible)} valid, restarts {restarts}, tabu {len(saved_archive)} ({failed} rejected), "
                 f"pick SR>={M.SR_PICK:.2f} FIT>={M.FIT_PICK:.2f} ({calibration}), sim {len(picks)}")
        stats = {"evals": evaluations, "restarts": restarts, "tabu": len(saved_archive),
                 "failed_tabu": failed, "calibration": calibration, "sr_pick": M.SR_PICK, "fit_pick": M.FIT_PICK}
        if getattr(self, "combination_mode", "neworder") == "legacy":
            stats["combination_mode"] = "legacy"
        if seed_runs:
            stats["seed_runs"] = seed_runs
            stats["search_workers"] = search_worker_count(search_seeds, max_workers)
        if self.extra_control:
            remaining = [row for row in eligible if row.ens not in {pick.ens for pick in picks}]
            controls = M.pick_diverse(remaining, self.extra_control, [*book, *(pick.pnl for pick in picks)], **pnl_options)
            stats["control_candidates"] = [
                {"terms": row.ens.terms, "decay": row.ens.decay, "H": row.H, "info": row.info} for row in controls
            ]
        return picks, stats

    def _rows(self) -> list[dict]:
        f = self.dir / "sims.jsonl"
        rows = [json.loads(l) for l in f.read_text().splitlines() if l.strip()] if f.exists() else []
        for r in rows:          # old rows may carry only the expression
            if "terms" not in r and r.get("expr"):
                r["terms"] = [[p.lstrip("+- ").strip(), -1 if p.startswith("-") else 1]
                              for p in re.split(r" (?=[+-] rank\()", r["expr"])]
        return rows

    def calibrate(self) -> str:
        """Pick thresholds follow how optimistic the proxy really was on this account's sims
        (rows that carry pred 'fit'): threshold = WQ limit / median(real/pred) x MARGIN."""
        rows = [r for r in self._rows() if r.get("sharpe") is not None and (r.get("pred") or {}).get("fit")
                and r.get("version", "v2") >= CAL_FROM and Q.finite(r.get("sharpe")) and Q.finite(r.get("fitness"))
                and Q.finite(r["pred"].get("sr_train")) and r["pred"]["sr_train"] > 0
                and Q.finite(r["pred"]["fit"]) and r["pred"]["fit"] > 0]
        if len(rows) < CAL_MIN:
            return f"default, {len(rows)}/{CAL_MIN} calibrating sims"
        k_sr = float(np.median([r["sharpe"] / r["pred"]["sr_train"] for r in rows if r["pred"]["sr_train"] > 0]))
        k_fit = float(np.median([r["fitness"] / r["pred"]["fit"] for r in rows if r["pred"]["fit"] > 0]))
        M.SR_PICK, M.FIT_PICK = _calibrated_picks(k_sr, k_fit)
        return f"real/pred SR {k_sr:.2f} FIT {k_fit:.2f} on {len(rows)} sims"

    def evaluate(self, r: M.Rec, ds: str, term_windows, *, alpha=None, provenance=None, pruning=False) -> dict:
        expr = r.ens.expr()
        a = alpha if alpha is not None else self._simulate(expr, r.ens.decay)
        row = {"at": datetime.now().astimezone().isoformat(), "version": VERSION, "dataset": ds, "expr": expr,
               "terms": [list(t) for t in r.ens.terms], "decay": r.ens.decay, "H": r.H, "pred": r.info,
               "rubric": Q.VERSION, "windows": sorted({term_windows[key] for key, _ in r.ens.terms} - {None})}
        if self.research_only:
            row.update(role="base", research_only=True, research_prediction=row.pop("pred"))
        if provenance:
            row.update(provenance)
        if getattr(self, "checkpoint", None):
            row["run_id"] = self.checkpoint["id"]
        if "error" in a:
            row.update(verdict="error", error=a["error"])
            if "status" in a:
                row["simulation_status"] = a["status"]
            self._append("sims.jsonl", row)
            return row
        is_ = a.get("is") or {}
        checks = Q.gate_map(is_.get("checks"))
        if pruning:
            for name in ("PROD_CORRELATION", "SELF_CORRELATION"):
                checks.pop(name, None)
        fails = [f"{name}({value})" for name, (state, value) in checks.items()
                 if state in {"FAIL", "ERROR"} and name not in self.ignore]
        fails += Q.threshold_failures(is_, self.niche["region"], self.niche["delay"])
        row.update(alpha_id=a["id"], sharpe=is_.get("sharpe"), fitness=is_.get("fitness"),
                   turnover=is_.get("turnover"), fails=fails)
        p = None if fails else self.w.pnl(a["id"])
        has_pnl = p is not None and len(p[1]) >= M.TEST_DAYS + 250 and np.isfinite(p[1]).all()
        if has_pnl:
            x = p[1]
            tr, te = M.sharpe(x[:-M.TEST_DAYS]), M.sharpe(x[-M.TEST_DAYS:])
            row.update(sr_train=round(tr, 3), sr_test=round(te, 3))
            if tr > 0 and te < REAL_TEST_KEEP * tr:
                fails.append(f"TEST_PERIOD({te:.2f}<{REAL_TEST_KEEP}x{tr:.2f})")
        if fails:
            row["verdict"] = "fail"
            self.log(f"SIM {a['id']} SR {is_.get('sharpe')} FIT {is_.get('fitness')} TO {is_.get('turnover')}: "
                     f"{', '.join(fails)}")
            self._append("sims.jsonl", row)
            return row
        latest = self._pruning_checks(a["id"]) if pruning else Q.gate_map(self.w.check(a["id"]))
        checks.update(latest)
        recent_gate = ("IS_LADDER_SHARPE" if pruning and "LOW_2Y_SHARPE" not in checks
                       and "IS_LADDER_SHARPE" in checks else "LOW_2Y_SHARPE")
        verdict, reasons = Q.assess(is_, checks, has_pnl=has_pnl, region=self.niche["region"],
                                    delay=self.niche["delay"], require_pyramid=self.niche["require_pyramid_check"],
                                    recent_gate=recent_gate)
        row.update(verdict=verdict, fails=reasons, checks=checks)
        self.log(f"CHECK {a['id']}: {verdict} {reasons}")
        if verdict == "pass" and not pruning and not self.research_only:
            row["submit"] = "manual_review_only"
            self._append("ready.jsonl", row)
        self._append("sims.jsonl", row)
        return row
