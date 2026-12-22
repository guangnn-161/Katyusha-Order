"""Account-specific catalog selection and Memetic Research notebook workflow."""
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from html import escape
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from uuid import uuid4

from filelock import FileLock, Timeout
from IPython.display import HTML as NotebookHTML
from IPython.display import display
from ipywidgets import HTML, Button, Checkbox, Dropdown, HBox, SelectMultiple, VBox
from wqb_sub.vault import VaultError

from . import alpha_templates, memetic, qualification, windows_runner, worker
from .client import WQ, RunnerAuth, SessionGone
from .legacy_pause import pause_requested
from .production_search import DEFAULT_SEARCH_WORKERS, search_worker_count, validate_search_limits
from .run_service import (
    CONTINUOUS,
    FINITE,
    RunStore,
    TelegramRunActive,
    account_lock,
    enqueue_telegram_test,
    phase_alpha_limits,
    planned_alpha_limit,
    private_vault,
    telegram_pending,
    telegram_progress_snapshot,
    telegram_runner_locks,
)
from .simulation_queue import SimulationPaused, SimulationQueue, queue_result_labels, unresolved


@dataclass(frozen=True)
class Settings:
    region: str = "USA"
    universe: str = "TOP3000"
    delay: int = 1
    pyramid: float | None = None
    require_pyramid_check: bool = False
    datasets: tuple[str, ...] = ()
    neutralization: str = "INDUSTRY"
    window: int = 22
    windows: tuple[int, ...] = ()
    rounds: int = 1
    seeds: int = 40
    concurrency: int = 4
    probe_batch_size: int = 2
    backfill_window: int | None = None
    smoothing_window: int | None = None
    template_set: str = alpha_templates.LEGACY
    mixed_datasets: bool = False
    mutations_enabled: bool = False
    mutation_probability: float = 0.30
    rng_seed: int | None = None
    research_only: bool = False
    extra_control: bool = False
    pruning_enabled: bool = False
    search_seeds: int | None = None
    search_budget_per_seed: int | None = worker.BUDGET
    search_max_workers: int | None = DEFAULT_SEARCH_WORKERS
    candidate_limit: int = worker.DEFAULT_CANDIDATE_LIMIT
    combination_mode: str = "neworder"
    field_scope: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        # JSON persists tuples as lists. Normalize only this new field, preserving old profiles.
        if not isinstance(self.field_scope, (tuple, list)):
            raise ValueError("Phạm vi field phải là danh sách cặp dataset và field.")
        pairs = set()
        for pair in self.field_scope:
            if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                    or not all(isinstance(x, str) for x in pair)
                    or not re.fullmatch(r"[A-Za-z0-9_]+", pair[0])
                    or not worker.FIELD_TOKEN.fullmatch(pair[1])):
                raise ValueError("Cặp dataset và field không hợp lệ.")
            pairs.add(tuple(pair))
        object.__setattr__(self, "field_scope", tuple(sorted(pairs)))

    @classmethod
    def from_saved(cls, settings):
        """Read an existing run using its original search and candidate settings."""
        values = {"search_seeds": 1, "search_budget_per_seed": None, "search_max_workers": None,
                  "candidate_limit": worker.N_SIM} | settings
        if values.get("combination_mode") == "legacy" and "search_budget_per_seed" not in settings:
            values["search_seeds"] = 1
        return cls(**values)

    @property
    def effective_search_seeds(self):
        if self.search_seeds is None:
            return 1 if self.combination_mode == "legacy" else 3
        return self.search_seeds

    @property
    def effective_search_budget(self):
        return worker.BUDGET if self.search_budget_per_seed is None else self.search_budget_per_seed

    @property
    def search_policy(self):
        return {"search_seeds": self.effective_search_seeds, "search_budget_per_seed": self.search_budget_per_seed,
                "search_max_workers": self.search_max_workers, "candidate_limit": self.candidate_limit}

    def with_round_search(self, checkpoint):
        policy = {key: checkpoint[key] for key in self.search_policy if key in checkpoint}
        saved = self.from_saved(policy)
        return replace(self, **saved.search_policy)

    @property
    def mutation_size(self):
        return self.probe_batch_size if self.mutations_enabled else 0

    @property
    def control_size(self):
        return self.probe_batch_size if self.extra_control else 0

    @property
    def pruning_size(self):
        return worker.PRUNING_LIMIT if self.pruning_enabled else 0

    @property
    def catalog_context(self):
        return self.region, self.universe, self.delay

    def validate(self):
        validate_search_limits(self.effective_search_seeds, self.effective_search_budget,
                               DEFAULT_SEARCH_WORKERS if self.search_max_workers is None else self.search_max_workers)
        if type(self.candidate_limit) is not int or self.candidate_limit not in worker.CANDIDATE_LIMITS:
            raise ValueError("Candidate shortlist limit must be 6, 10 or 20.")
        if self.template_set not in (alpha_templates.LEGACY, *alpha_templates.TEMPLATE_MODES):
            raise ValueError("Template set must be legacy, numeric_v1, or dune.")
        if type(self.mixed_datasets) is not bool:
            raise ValueError("Mixed datasets must be true or false.")
        worker.validate_combination(self.combination_mode, self.mixed_datasets)
        if type(self.mutations_enabled) is not bool:
            raise ValueError("Mutations must be enabled or disabled.")
        if type(self.pruning_enabled) is not bool:
            raise ValueError("Pruning must be enabled or disabled.")
        if (type(self.research_only) is not bool or type(self.extra_control) is not bool
                or (self.extra_control and (self.mutations_enabled or not self.research_only))):
            raise ValueError("Extra control requires research mode and a disabled mutation phase.")
        if (type(self.mutation_probability) not in (int, float)
                or not math.isfinite(self.mutation_probability) or not 0 <= self.mutation_probability <= 1):
            raise ValueError("Mutation probability must be between 0 and 1.")
        if self.rng_seed is not None and type(self.rng_seed) is not int:
            raise ValueError("The random seed must be an integer.")
        for value in (self.region, self.universe, self.neutralization, *self.datasets):
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_]+", value):
                raise ValueError(f"Invalid catalog setting: {value!r}")
        if self.field_scope and self.datasets and not {ds for ds, _ in self.field_scope} <= set(self.datasets):
            raise ValueError("Có field nằm ngoài danh sách dataset đã chọn.")
        if type(self.delay) is not int or self.delay < 0:
            raise ValueError("Delay must be a nonnegative integer listed by BRAIN.")
        if self.pyramid is not None and pyramid_multiplier(self.pyramid) is None:
            raise ValueError("Pyramid must be a positive multiplier or blank.")
        if type(self.concurrency) is not int or not 1 <= self.concurrency <= 4:
            raise ValueError("Concurrency must be 1–4.")
        if type(self.probe_batch_size) is not int or not 1 <= self.probe_batch_size <= 10:
            raise ValueError("Probe batch size must be 1–10.")
        if any(value is not None and (type(value) is not int or not 2 <= value <= 365)
               for value in (self.backfill_window, self.smoothing_window)):
            raise ValueError("Backfill and smoothing windows must be 2–365 or None.")
        if not (2 <= self.window <= 365 and 1 <= self.rounds <= 15 and 6 <= self.seeds <= 100):
            raise ValueError("Use window 2–365, rounds 1–15, initial terms 6–100.")
        if (
            any(type(window) is not int or not 2 <= window <= 365 for window in self.windows)
            or len(set(self.windows)) != len(self.windows)
            or len(self.windows) > self.seeds
        ):
            raise ValueError("Use distinct integer windows from 2 to 365 and at most one window per seed slot.")


def pyramid_multiplier(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def dataset_choices(items, config):
    config.validate()
    by_id = {item["id"]: pyramid_multiplier(item.get("pyramidMultiplier")) for item in items}
    if config.pyramid is not None:
        selected = pyramid_multiplier(config.pyramid)
        by_id = {dataset: multiplier for dataset, multiplier in by_id.items() if multiplier == selected}
    if config.datasets:
        missing = set(config.datasets) - by_id.keys()
        if missing:
            raise ValueError(f"Datasets do not match the current BRAIN catalog filters: {sorted(missing)}.")
        ids = list(dict.fromkeys(config.datasets))
    else:
        ids = list(by_id)
    if config.field_scope:
        scoped = {ds for ds, _ in config.field_scope}
        if not scoped <= set(ids):
            raise ValueError("Không tìm thấy dataset chứa field đã chọn.")
        ids = [ds for ds in ids if ds in scoped]
    if not ids:
        raise ValueError("No datasets match this region/universe/delay and Pyramid filter.")
    return [(d, by_id[d]) for d in ids]


class ContextPicker:
    def __init__(self, client):
        self.rows = {
            (row["Region"], int(row["Delay"])): row
            for row in client.settings_catalog() if row["Universe"] and row["Neutralization"]
        }
        if not self.rows:
            raise ValueError("BRAIN did not list EQUITY settings for this session.")
        defaults = Settings()
        regions = sorted({region for region, _ in self.rows})
        self.region = Dropdown(description="Region", options=regions,
                               value=defaults.region if defaults.region in regions else regions[0])
        self.delay = Dropdown(description="Delay")
        self.universe = Dropdown(description="Universe")
        self.neutralization = Dropdown(description="Neutralization",
                                       style={"description_width": "initial"})
        self.region.observe(self._refresh_delays, names="value")
        self.delay.observe(self._refresh_settings, names="value")
        self._refresh_delays()
        self.view = VBox([self.region, self.delay, self.universe, self.neutralization])

    def _refresh_delays(self, _=None):
        delays = sorted(delay for region, delay in self.rows if region == self.region.value)
        previous = self.delay.value
        self.delay.options = delays
        self.delay.value = previous if previous in delays else (1 if 1 in delays else delays[0])
        self._refresh_settings()

    def _refresh_settings(self, _=None):
        row = self.rows.get((self.region.value, self.delay.value))
        if row is None:
            return
        for widget, options, preferred in (
            (self.universe, row["Universe"], "TOP3000"),
            (self.neutralization, row["Neutralization"], "INDUSTRY"),
        ):
            previous = widget.value
            widget.options = options
            widget.value = previous if previous in options else (preferred if preferred in options else options[0])

    def selection(self):
        return Settings(region=self.region.value, universe=self.universe.value,
                        delay=self.delay.value, neutralization=self.neutralization.value)


class DatasetPicker:
    def __init__(self, client, context):
        self.account = client.account
        self.context = context.catalog_context
        self.catalog = client.datasets(*self.context)
        if not self.catalog:
            raise ValueError("BRAIN did not return datasets for the current context.")
        multipliers = {
            pyramid_multiplier(row.get("pyramidMultiplier")) for row in self.catalog
        } - {None}
        self.pyramid = Dropdown(description="Pyramid", options=[
            ("Để trống · tất cả", None), *((f"{number:g}×", number) for number in sorted(multipliers))
        ])
        self.datasets = SelectMultiple(description="Dataset", rows=10, layout={"width": "100%"})
        self.require_check = Checkbox(description="Yêu cầu MATCHES_PYRAMID PASS", indent=False)
        self.pyramid.observe(self._refresh_datasets, names="value")
        self._refresh_datasets()
        self.view = VBox([self.pyramid, self.datasets, self.require_check])

    def _refresh_datasets(self, _=None):
        selected = self.datasets.value
        labels = {row["id"]: row.get("name") or row["id"] for row in self.catalog}
        matching = dataset_choices(self.catalog, Settings(pyramid=self.pyramid.value))
        self.datasets.options = [(f"{key} — {labels[key]}", key) for key, _ in matching]
        matching_ids = {key for key, _ in matching}
        self.datasets.value = tuple(key for key in selected if key in matching_ids)

    def selection(self, config):
        if config.catalog_context != self.context:
            raise ValueError("Region, Universe or Delay changed. Reload the Dataset catalog cell.")
        config = replace(config, pyramid=self.pyramid.value, datasets=self.datasets.value,
                         require_pyramid_check=self.require_check.value)
        return config, dataset_choices(self.catalog, config)


class _ProgressOutput:
    def __init__(self, *, widgets=False):
        self._display_id = None if widgets else uuid4().hex
        self._display_lock = Lock()
        self._shown = False
        self.view = HTML() if widgets else NotebookHTML("")

    def show(self):
        with self._display_lock:
            if self._display_id is None:
                display(self.view)
            else:
                display(self.view, display_id=self._display_id)
            self._shown = True

    def _publish(self, html):
        with self._display_lock:
            if self._display_id is None:
                self.view.value = html
            else:
                self.view = NotebookHTML(html)
                if self._shown:
                    display(self.view, display_id=self._display_id, update=True)


class RunProgress(_ProgressOutput):
    ANALYSIS_PHASES = {
        "terms": "Đang phân tích term",
        "candidates": "Đang kiểm tra ứng viên",
        "mutations": "Đang kiểm tra mutation",
        "pruning": "Đang kiểm tra bản rút term",
    }

    def __init__(self, rounds, *, widgets=True):
        super().__init__(widgets=widgets)
        self._rounds = rounds
        self._round = 0
        self._dataset = ""
        self._phase = "Đang chuẩn bị cấu hình"
        self._counts = {}
        self._simulations = {}
        self._transport = {}
        self._paused = False
        self._lock = Lock()
        self._stop = Event()
        self._thread = Thread(target=self._refresh, name="notebook-progress", daemon=True)

    def __enter__(self):
        self._started_at = monotonic()
        self._render()
        self.show()
        self._thread.start()
        return self

    def __exit__(self, error_type, _error, _traceback):
        self._stop.set()
        self._thread.join()
        if error_type is None:
            status = "Đang chờ" if self._paused else "Hoàn tất"
        elif issubclass(error_type, KeyboardInterrupt):
            status = "Đã dừng"
        else:
            status = "Dừng do lỗi"
        self._render(status)

    def start_round(self, number):
        with self._lock:
            self._round = number
            self._dataset = ""
            self._phase = "Đang chuẩn bị vòng mới"
            self._counts.clear()
            self._simulations.clear()
            self._transport.clear()

    def phase(self, message, *, dataset=None):
        with self._lock:
            self._phase = message
            if dataset is not None:
                self._dataset = dataset

    def begin_batch(self, batch, total):
        with self._lock:
            self._phase = self.ANALYSIS_PHASES[batch]
            self._counts[batch] = (0, total)

    def advance(self, batch):
        with self._lock:
            completed, total = self._counts[batch]
            self._counts[batch] = (completed + 1, total)

    def queue_state(self, state):
        with self._lock:
            per_phase = dict(self._transport.get("per_phase", {}))
            if state.get("batch"):
                per_phase[state["batch"]] = state
            self._transport = {**state, "per_phase": per_phase}
            if state.get("batch") and "total" in state:
                self._simulations[state["batch"]] = (state["completed"] + state["reused"], state["total"])

    def pause(self, message):
        self._paused = True
        self.phase(message)

    def _refresh(self):
        while not self._stop.wait(1):
            self._render()

    def _render(self, status="Đang chạy"):
        minutes, seconds = divmod(int(monotonic() - self._started_at), 60)
        with self._lock:
            details = [status, f"Đã chạy {minutes:02d}:{seconds:02d}"]
            if self._round:
                details.insert(1, f"Vòng {self._round}/{self._rounds}")
            if self._dataset:
                details.insert(-1, f"Dataset {self._dataset}")
            table = _batch_table(self._simulations, self._counts)
            if self._transport:
                q = self._transport
                details.extend(_queue_details(q))
                details.append(f"Alpha tiếp nhận {q['accepted']}, đã xử lý {q['completed']}"
                               f", đã xác minh {q.get('verified', 0)}")
                if q.get("batch") == "mutations":
                    details.append(f"Mutation đã chọn {q['total']} · Thành công {q.get('verified', 0)}"
                                   f" · Giữ chỗ {q.get('reserved', 0)}")
                if q["reused"]:
                    details.append(f"Tái dùng {q['reused']} kết quả")
                if q["quota"] is not None:
                    details.append(f"Quota còn {q['quota']}")
                if (q.get("retry_at") or 0) > time():
                    details.append(f"Gửi tiếp sau {datetime.fromtimestamp(q['retry_at']):%H:%M:%S}")
            phase, search_table = _search_phase(self._phase)
        header = escape(" · ".join(details))
        self._publish(
            '<div style="padding:12px 14px;border:1px solid var(--vscode-panel-border,#777);border-radius:6px">'
            f"<strong>Dashboard Memetic · Notebook</strong><br>{header}<br>{escape(phase)}"
            + search_table
            + table
            + f"<div><small>Cập nhật lúc {datetime.now():%H:%M:%S}</small></div></div>"
        )


class TelegramRunProgress(_ProgressOutput):
    def __init__(self, account, snapshot, *, follow_latest=False, widgets=False):
        super().__init__(widgets=widgets)
        self.widgets = widgets
        self.account, self.follow_latest = account, follow_latest
        self.run_id = snapshot["run_id"] if snapshot else None
        self._stop = Event()
        self._render(snapshot)
        if not self._stop.is_set():
            Thread(target=self._watch, name="telegram-progress", daemon=True).start()

    def _watch(self):
        while not self._stop.wait(1):
            self.refresh()

    def refresh(self):
        try:
            snapshot = telegram_progress_snapshot(
                worker.RUNS, self.account, None if self.follow_latest else self.run_id)
        except sqlite3.OperationalError:
            return  # Retry on the next refresh if the runner is writing.
        self._render(snapshot)

    def close(self):
        self._stop.set()

    def _render(self, snapshot):
        if snapshot is None:
            self.run_id = None
            self._publish("<strong>Dashboard Memetic · Telegram</strong><br>Chưa có ca đã lưu cho tài khoản này.")
            if not self.follow_latest:
                self.close()
            return
        self.run_id = snapshot["run_id"]
        status = {
            "READY": "Đã giao cho runner", "RUNNING": "Đang chạy",
            "WAITING_AUTH": "Chờ xác thực BRAIN", "PAUSED": "Tạm dừng",
            "COMPLETED": "Hoàn tất", "CANCELLED": "Đã hủy", "BUDGET_EXHAUSTED": "Đã hết ngân sách",
        }.get(snapshot["status"], snapshot["status"])
        reason = {
            "WAITING_RATE": "Chờ hạn mức BRAIN", "NEEDS_RECONCILIATION": "Cần đối soát nhóm",
            "WAITING_SLOTS": "Chờ BRAIN giải phóng slot",
            "ACCOUNT_BUSY": "Tài khoản đang bận", "ACCESS_BLOCKED": "BRAIN từ chối quyền truy cập",
            "LOCAL_SEARCH_FAILED": "Tìm kiếm offline bị gián đoạn",
        }.get(snapshot["reason"], snapshot["reason"])
        if snapshot["status"] == "PAUSED" and reason:
            status = reason
        runner_present = snapshot["runner_present"]
        stopped = not snapshot["terminal"] and not runner_present
        if stopped and snapshot["status"] in {"READY", "RUNNING"}:
            status = "Runner đã dừng · Tiến độ đã lưu"
        elif runner_present and snapshot["auth_status"] == "opening":
            status = "Đang kiểm tra phiên BRAIN"
        end = snapshot["updated"] if snapshot["terminal"] else time()
        minutes, seconds = divmod(max(0, int(end - snapshot["created"])), 60)
        if self.follow_latest and snapshot["terminal"]:
            status = f"Chưa có ca đang chạy · Ca gần nhất: {status}"
        completed = snapshot.get("completed", snapshot["ordinal"] - (snapshot["status"] != "COMPLETED"))
        details = [f"Ca {self.run_id[:12]}"]
        if snapshot.get("mode") == CONTINUOUS:
            details.extend([f"Chu kỳ {snapshot['cycle']}",
                            f"Vòng {snapshot['cycle_ordinal']}/{snapshot['rounds']}",
                            f"Đã xong {completed} vòng toàn ca"])
        else:
            details.append(f"Đã xong {completed}/{snapshot['rounds']} vòng")
            if not snapshot["terminal"]:
                details.append(f"Vòng {snapshot['ordinal']}/{snapshot['rounds']}")
        if snapshot["dataset"]:
            details.append(f"Dataset {snapshot['dataset']}")
        details.append(f"Thời lượng {minutes:02d}:{seconds:02d}")
        if snapshot["terminal"]:
            details.append(f"Lần đổi trạng thái cuối {datetime.fromtimestamp(snapshot['updated']):%H:%M:%S}")
        if stopped and snapshot["status"] not in {"READY", "RUNNING"}:
            details.append("Runner đã dừng")
        queue = snapshot["queue"]
        if snapshot.get("mutation_budget"):
            details.append(f"Ngân sách mutation mỗi vòng {snapshot['mutation_budget']}")
        if snapshot.get("pruning_budget"):
            details.append(f"Lượt rút term tối đa mỗi vòng {snapshot['pruning_budget']}")
        if queue:
            details.extend(_queue_details(queue, saved=stopped))
            details.append(f"Alpha tiếp nhận {queue['accepted']}, đã xử lý {queue['completed']}"
                           f", đã xác minh {queue.get('verified', 0)}")
            if mutation := queue.get("per_phase", {}).get("mutations"):
                details.append(f"Mutation đã chọn {mutation['selected']} · Thành công {mutation['verified']}"
                               f" · Giữ chỗ {mutation['reserved']}")
            if queue.get("reused"):
                details.append(f"Tái dùng {queue['reused']} kết quả")
            if queue["quota"] is not None:
                details.append(f"Quota còn {queue['quota']}")
        phase = snapshot["phase"] or ""
        search_table = ""
        if snapshot["status"] == "WAITING_AUTH":
            if runner_present:
                phase = {
                    "opening": "Đang kiểm tra phiên API của tài khoản.",
                    "pending": "Mở BRAIN trên thẻ Telegram để xác minh, sau đó bấm Authenticated.",
                    "expired": "Link cũ không còn dùng được. Bấm Gửi lại trên Telegram để xin link mới.",
                    "rate": "Đang chờ BRAIN phản hồi hoặc hết thời gian giới hạn xác thực.",
                    "denied": "BRAIN chưa xác nhận quyền truy cập của tài khoản.",
                    "local": "Mở phiên API đúng tài khoản trên máy đang chạy để tiếp tục.",
                    "cancel_prompt": "Đang chờ xác nhận hủy trên Telegram.",
                }.get(snapshot["auth_status"], phase)
                if snapshot["auth_retry_at"] > time():
                    details.append(f"Kiểm tra lại sau {datetime.fromtimestamp(snapshot['auth_retry_at']):%H:%M:%S}")
        else:
            phase, search_table = _search_phase(phase)
            retry_at = max(snapshot["retry_at"], queue.get("retry_at") or 0)
            if retry_at > time():
                details.append(f"Gửi tiếp sau {datetime.fromtimestamp(retry_at):%H:%M:%S}")
            if stopped and phase:
                phase = f"Giai đoạn đã lưu — {phase}"
        header = escape(" · ".join(details))
        refreshed = f"Đọc lúc {datetime.now():%H:%M:%S}"
        self._publish(
            '<div style="padding:12px 14px;border:1px solid var(--vscode-panel-border,#777);border-radius:6px">'
            f"<strong>Dashboard Memetic · Telegram</strong><br><strong>{escape(status)}</strong>"
            f"<div>{header}</div><div>{escape(phase)}</div>"
            + search_table
            + _batch_table(snapshot["simulations"], snapshot["batches"])
            + f"<div><small>{refreshed}</small></div></div>"
        )
        if snapshot["terminal"] and not self.follow_latest:
            self.close()


def _queue_details(queue, *, saved=False):
    slots = f"/{queue['slots']}" if "slots" in queue else ""
    label = "Nhóm giữ slot lúc lưu" if saved else "Nhóm đang giữ slot"
    details = [f"{label} {queue['active']}{slots}"]
    if "queued" in queue:
        details.append(f"Lô chờ gửi {queue['queued']}")
    if queue.get("reconcile"):
        details.append(f"Lô cần đối soát {queue['reconcile']}")
    if queue.get("waiting_slots"):
        details.append("Chờ BRAIN giải phóng slot")
    details.extend(queue_result_labels(queue))
    return details


def _progress_cell(count):
    if count is None:
        return "—"
    completed, total = count
    bar = f' <progress value="{completed}" max="{total}"></progress>' if total else ""
    return f"<strong>{completed}/{total}</strong>{bar}"


def _search_phase(phase):
    # Runners already in progress persist the search counters in the phase text.
    match = re.fullmatch(
        r"Đang tìm tổ hợp memetic từ (\d+) term · (\d[\d,]*) lượt đánh giá "
        r"\(ngân sách (\d[\d,]*)\) · thế hệ (\d+)((?: · Seed \d+: \d[\d,]*/\d[\d,]*)*)",
        phase,
    )
    if match is None:
        return phase, ""
    *counts, seed_details = match.groups()
    terms, evaluated, budget, generation = (int(value.replace(",", "")) for value in counts)
    bar = f' <progress value="{evaluated}" max="{budget}"></progress>' if budget else ""
    per_seed = f'<div>{escape(seed_details.removeprefix(" · "))}</div>' if seed_details else ""
    return "Đang tìm tổ hợp memetic", (
        '<table style="margin-top:8px;text-align:left">'
        '<thead><tr><th scope="col">Thế hệ</th><th scope="col">Term trong pool</th>'
        '<th scope="col">Lượt đánh giá / Ngân sách</th></tr></thead>'
        f"<tbody><tr><td><strong>{generation}</strong></td><td>{terms:,}</td>"
        f"<td><strong>{evaluated:,}/{budget:,}</strong>{bar}</td></tr></tbody></table>"
        + per_seed
    )


def _batch_table(simulations, batches):
    rows = []
    for batch, label in (("terms", "Term"), ("candidates", "Ứng viên"), ("mutations", "Mutation"),
                         ("pruning", "Rút term")):
        if batch == "pruning" and batch not in simulations and batch not in batches:
            continue
        simulated = _progress_cell(simulations.get(batch))
        analyzed = _progress_cell(batches.get(batch))
        rows.append(f"<tr><th scope='row'>{label}</th><td>{simulated}</td><td>{analyzed}</td></tr>")
    return (
        '<table style="margin-top:8px;text-align:left">'
        "<thead><tr><th>Hạng mục</th><th>Mô phỏng đã xử lý</th><th>Runner đã phân tích</th></tr></thead>"
        "<tbody>" + "".join(rows) + "</tbody></table>"
    )


def show_telegram_progress(
    account=None, run_id=None, *, previous=None, active_only=False, follow_latest=False, widgets=False,
):
    if not account:
        try:
            config = private_vault("config").load()
            account = (config or {}).get("account")
        except VaultError:
            account = None
    follow_latest = follow_latest and not run_id and not active_only
    snapshot = telegram_progress_snapshot(worker.RUNS, account, run_id, active_only=active_only)
    if snapshot is None and not (account and follow_latest):
        if previous is not None:
            previous.close()
        return None
    if (isinstance(previous, TelegramRunProgress) and previous.account == account
            and getattr(previous, "widgets", False) == widgets
            and previous.follow_latest == follow_latest
            and (follow_latest or previous.run_id == snapshot["run_id"])):
        viewer = previous
        viewer.refresh()
    else:
        if previous is not None:
            previous.close()
        viewer = TelegramRunProgress(account, snapshot, follow_latest=follow_latest, widgets=widgets)
    viewer.show()
    return viewer


DEFAULT_SR, DEFAULT_FIT = memetic.SR_PICK, memetic.FIT_PICK


def worker_profile(account, config, available):
    profile = dict(region=config.region, universe=config.universe, delay=config.delay,
                   window=config.window, neut=config.neutralization,
                   datasets=[d for d, _ in available], require_pyramid_check=config.require_pyramid_check)
    if config.windows:
        profile.update(window=config.windows[0], windows=config.windows)
    if config.backfill_window is not None:
        profile["backfill_window"] = config.backfill_window
    if config.smoothing_window is not None:
        profile["smoothing_window"] = config.smoothing_window
    identity = dict(account=account, profile=profile, pyramid=config.pyramid)
    if config.field_scope:
        if not {ds for ds, _ in config.field_scope} <= set(profile["datasets"]):
            raise ValueError("Phạm vi field không khớp danh mục hiện tại.")
        profile["field_scope"] = config.field_scope
        identity["field_scope_v1"] = hashlib.sha256(json.dumps(config.field_scope).encode()).hexdigest()
    if config.template_set == alpha_templates.DUNE:
        identity["template_set"] = config.template_set
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:16]
    name = config.region + "_" + key
    return name, profile


def make_worker(client, config, available, *, progress=None, operator_names=None):
    name, profile = worker_profile(client.account, config, available)
    return worker.Worker(name, client, profile, seeds=config.seeds, threads=config.concurrency,
                         progress=progress, operator_names=operator_names, template_set=config.template_set,
                         mixed_datasets=config.mixed_datasets, mutations_enabled=config.mutations_enabled,
                         mutation_probability=config.mutation_probability, rng_seed=config.rng_seed,
                         research_only=config.research_only, extra_control=config.control_size,
                         pruning_enabled=config.pruning_enabled, search_seeds=config.effective_search_seeds,
                         search_budget_per_seed=config.search_budget_per_seed, search_max_workers=config.search_max_workers,
                         candidate_limit=config.candidate_limit, combination_mode=config.combination_mode)


def preview_simulations(client, config):
    result = {
        "Đánh giá offline mỗi seed": config.effective_search_budget,
        "Số seed tìm tổ hợp": config.effective_search_seeds,
        "Trần tiến trình CPU": DEFAULT_SEARCH_WORKERS if config.search_max_workers is None else config.search_max_workers,
        "Tiến trình CPU khả dụng": search_worker_count(config.effective_search_seeds, config.search_max_workers),
        "Đánh giá offline mỗi lượt tìm": config.effective_search_seeds * config.effective_search_budget,
        "probe_max": config.rounds * config.seeds,
        "candidate_max": config.rounds * config.candidate_limit,
        "base_max": planned_alpha_limit(config.seeds, config.rounds, candidate_limit=config.candidate_limit),
        "mutation_per_round": config.mutation_size,
        "mutation_max": config.mutation_size * config.rounds,
        "control_max": config.control_size * config.rounds,
        "pruning_max": config.pruning_size * config.rounds,
        "alpha_max": planned_alpha_limit(config.seeds, config.rounds, config.mutation_size + config.control_size,
                                         pruning_size=config.pruning_size, candidate_limit=config.candidate_limit),
    }
    result["alpha_per_round"] = result["alpha_max"] // config.rounds
    if config.template_set in alpha_templates.TEMPLATE_MODES:
        templates = alpha_templates.available_templates(client.regular_operators(), config.template_set)
        if not templates:
            raise ValueError(f"Catalog REGULAR không có mẫu phù hợp với {config.template_set}.")
        result["Mẫu REGULAR"] = [template.operator for template in templates]
    return result


def _notebook_mutation_run(instance, config, *, create=False, frozen_run=None):
    """Freeze the local run cursor until its rounds complete or are handed off."""
    plan = instance._read("notebook_run.json", None)
    completed = instance.state.get("completed_run")
    settings = json.loads(json.dumps(asdict(config) | config.search_policy, allow_nan=False))

    def matches(saved):
        frozen = Settings.from_saved(saved["settings"])
        frozen.validate()
        return json.loads(json.dumps(asdict(frozen) | frozen.search_policy)) == (settings | frozen.search_policy)

    if frozen_run and (not matches(frozen_run) or len(frozen_run["round_ids"]) != config.rounds):
        raise ValueError("Frozen notebook plan does not match the confirmed configuration.")
    if frozen_run and completed == frozen_run["round_ids"][-1]:
        return frozen_run, config.rounds
    if plan and completed != plan["round_ids"][-1]:
        if not matches(plan) or (frozen_run and plan != frozen_run):
            raise ValueError("Dùng cấu hình đã lưu để tiếp tục ca của notebook.")
        rounds = plan["round_ids"]
        return plan, rounds.index(completed) + 1 if completed in rounds else 0
    if not create or not (config.mutations_enabled or config.extra_control or config.research_only
                          or config.pruning_enabled):
        return None, 0
    pending = instance._read("round_pending.json", None)
    if pending and pending["id"] != completed:
        if pending.get("combination_mode", "neworder") != config.combination_mode:
            raise ValueError("Giữ cơ chế ghép của vòng đang dở.")
        if (pending.get("mutation_probability") != (config.mutation_probability if config.mutations_enabled else None)
                or pending.get("research_only", False) != config.research_only
                or pending.get("extra_control", 0) != config.control_size
                or pending.get("pruning_enabled", False) != config.pruning_enabled):
            raise ValueError("Kết thúc vòng đang dở trước khi đổi cấu hình nghiên cứu.")
        first = pending["id"]
        settings.update(config.with_round_search(pending).search_policy)
        if frozen_run and first != frozen_run["round_ids"][0]:
            raise ValueError("A different round is already pending in this profile.")
    else:
        first = uuid4().hex
    plan = frozen_run or {"id": uuid4().hex, "settings": settings,
                          "round_ids": [first, *(uuid4().hex for _ in range(config.rounds - 1))]}
    instance._write("notebook_run.json", plan)
    return plan, 0


def run(client, config, filters, *, progress=None, receipt_overrides=None, alpha_overrides=None, frozen_run=None):
    if not client.account or client.account != filters.account:
        raise ValueError("Reload the Dataset catalog for the signed-in BRAIN account.")
    config, available = filters.selection(config)
    w = make_worker(client, config, available)
    with account_lock(worker.RUNS, client.account), FileLock(str(w.dir / "notebook.lock"), timeout=0):
        from .benchmark_native import native_pending

        if telegram_pending(worker.RUNS, client.account):
            raise TelegramRunActive("Tài khoản đã giao ca cho runner Telegram.")
        if native_pending(client.account):
            raise RuntimeError("Tài khoản còn simulation từ benchmark USA đang chờ hoặc đối soát.")
        # Reload under the lock; a second kernel may have just finished this profile.
        if progress is not None:
            progress.phase("Đang kiểm tra operator REGULAR")
        w = make_worker(client, config, available, progress=progress,
                        operator_names=client.regular_operators())
        memetic.SR_PICK, memetic.FIT_PICK = DEFAULT_SR, DEFAULT_FIT
        print(f"REGULAR operators: {', '.join(op for op in w.operators if op)}")
        print(f"Results: {w.dir}. Submission disabled.")
        local_plan, completed = None, 0
        if isinstance(client, WQ):
            local_plan, completed = _notebook_mutation_run(w, config, create=True, frozen_run=frozen_run)
            if local_plan is not None:
                config = replace(config, **Settings.from_saved(local_plan["settings"]).search_policy)
            elif (pending := w._read("round_pending.json", None)) and pending["id"] != w.state.get("completed_run"):
                config = config.with_round_search(pending)
            w.search_seeds, w.candidate_limit = config.effective_search_seeds, config.candidate_limit
            w.search_budget_per_seed, w.search_max_workers = config.search_budget_per_seed, config.search_max_workers
            w.budget = config.effective_search_budget
            round_ids = local_plan["round_ids"] if local_plan else ()
            if local_plan and (worker.RUNS / "telegram_runs.sqlite").is_file():
                if RunStore(worker.RUNS).get(local_plan["id"]) is not None:
                    raise TelegramRunActive("Ca đã bàn giao cho runner Telegram.")
            w.queue = SimulationQueue(
                worker.RUNS, client, w.name, slots=config.concurrency, reuse=True,
                phase_limits=phase_alpha_limits(config.seeds, config.mutation_size, config.control_size,
                                                pruning_size=config.pruning_size, candidate_limit=w.candidate_limit),
                alpha_limit=(planned_alpha_limit(config.seeds, config.rounds, config.mutation_size + config.control_size,
                                                 pruning_size=config.pruning_size, candidate_limit=w.candidate_limit)
                             if local_plan else None),
                run_rounds=round_ids,
            )
            w.batch_size = config.probe_batch_size
        try:
            for group, receipt in (receipt_overrides or {}).items():
                if w.queue is None:
                    raise ValueError("Receipt reconciliation requires a verified BRAIN client.")
                w.queue.attach_receipt(group, receipt)
            for group, alpha_id in (alpha_overrides or {}).items():
                if w.queue is None:
                    raise ValueError("Alpha ID reconciliation requires a verified BRAIN client.")
                w.queue.attach_alpha(group, alpha_id)
            for number in range(completed + 1, config.rounds + 1):
                if progress is not None:
                    progress.start_round(number)
                if local_plan:
                    w.round(round_id=local_plan["round_ids"][number - 1])
                else:
                    w.round()
        except (SimulationPaused, SessionGone) as error:
            if progress is not None:
                progress.pause(str(error))
            print(str(error))
        finally:
            if w.queue is not None:
                w.queue.close()
                w.queue = None
    return w


def telegram_controls(project, *, show_handoff=True):
    """Show the notebook controls without starting any external process."""
    enabled = Checkbox(description="Bật Telegram cho bước 4", indent=False)
    configure = Button(description="Cấu hình Telegram")
    test = Button(description="Test Telegram")
    status = HTML()

    def open_config(_):
        configure.disabled = True
        try:
            process = subprocess.Popen(
                [sys.executable, str(project / "telegram_runner.py"), "--configure"],
                cwd=project.parent, creationflags=subprocess.CREATE_NEW_CONSOLE,
            )
        except (OSError, AttributeError):
            status.value = "Không mở được cửa sổ cấu hình. Chạy notebook từ Windows."
            configure.disabled = False
            return
        status.value = "Nhập thông tin trong cửa sổ cấu hình vừa mở."

        def finish():
            if process.wait() == 0:
                status.value = ("Đã lưu cấu hình. Tích ô Telegram rồi chạy bước 4." if show_handoff
                                else "Đã lưu cấu hình Telegram.")
            else:
                status.value = "Cấu hình chưa hoàn tất. Bạn có thể mở lại để thử tiếp."
            configure.disabled = False

        Thread(target=finish, daemon=True).start()

    def send_test(_):
        test.disabled = True
        try:
            start_telegram_test(project)
            status.value = "Đã yêu cầu gửi thẻ [TEST]. Mở chat với bot để thử các nút."
        except (RuntimeError, ValueError) as error:
            status.value = escape(str(error))
        except (OSError, AttributeError, VaultError):
            status.value = "Không mở được ca test. Kiểm tra cấu hình Telegram trên Windows."
        finally:
            test.disabled = False

    configure.on_click(open_config)
    test.on_click(send_test)
    controls = [configure, test, enabled] if show_handoff else [configure, test]
    display(VBox([HBox(controls), status]))
    return enabled


def _lock_is_held(lock):
    try:
        with lock:
            return False
    except Timeout:
        return True


def start_telegram_runner(project, account):
    """Reuse a ready runner for this account or start a detached Windows child."""
    vault = private_vault("config")
    config = vault.load()
    if not config:
        raise ValueError("Bấm Cấu hình Telegram trước khi chạy bước 4.")
    if config.get("account") != account:
        raise ValueError("Cấu hình Telegram thuộc tài khoản BRAIN khác.")
    if pause_requested(worker.RUNS, account):
        raise ValueError("Runner Grand Order đang tạm dừng. Chọn Cho phép Grand Order chạy lại trong Katyusha.")
    return _start_telegram_process(project, vault.state_dir.parent, config, mode="live")


def resume_active_telegram_run(project, account=None, *, previous=None, run_id=None, widgets=False):
    viewer = show_telegram_progress(account, run_id, previous=previous, active_only=True, widgets=widgets)
    if viewer is not None:
        log_path = start_telegram_runner(project, viewer.account)
        print(f"Đang theo dõi ca Telegram đã lưu {viewer.run_id[:12]}.")
        if log_path is not None:
            print(f"Đã mở lại runner. Nhật ký — {log_path}")
    return viewer


def start_telegram_test(project):
    vault = private_vault("config")
    config = vault.load()
    if not config:
        raise ValueError("Bấm Cấu hình Telegram trước khi chạy test.")
    _start_telegram_process(project, vault.state_dir.parent, config, mode="test")
    return enqueue_telegram_test(RunStore(worker.RUNS), config)


def launch_windows_background(project, args):
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        return False
    command = subprocess.list2cmdline([str(pythonw), *args])
    env = dict(os.environ, MEMETIC_RUNNER_COMMAND=command, MEMETIC_RUNNER_CWD=str(project.parent))
    script = """
$ErrorActionPreference = 'Stop'
$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }
$result = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $env:MEMETIC_RUNNER_COMMAND
    CurrentDirectory = $env:MEMETIC_RUNNER_CWD
    ProcessStartupInformation = $startup
}
exit $result.ReturnValue
"""
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=8, check=False,
        )
    except OSError:
        return False
    except subprocess.TimeoutExpired:
        # The creation request may already have reached the local Windows service.
        return True
    return result.returncode == 0


def _start_telegram_process(project, root, config, *, mode):
    bot_lock, ready_lock = telegram_runner_locks(root, config, mode=mode)
    if _lock_is_held(ready_lock):
        return None
    if mode == "test":
        _, compatible_runner = telegram_runner_locks(root, config, mode="live_test")
        if _lock_is_held(compatible_runner):
            return None
        _, old_runner = telegram_runner_locks(root, config)
        if _lock_is_held(old_runner):
            raise RuntimeError("Runner đang dùng bản cũ. Khởi động lại runner sau khi ca kết thúc để dùng Test Telegram.")
    else:
        _, test_runner = telegram_runner_locks(root, config, mode="test")
        if _lock_is_held(test_runner):
            raise RuntimeError("Bot đang chạy ca test. Hoàn tất test hoặc hủy trên thẻ [TEST] rồi chạy lại bước 4.")
    scheduled = windows_runner.task_state(project) if mode == "live" else "missing"
    if scheduled == "enabled":
        if not _lock_is_held(bot_lock):
            windows_runner.request_start()
        deadline = monotonic() + 20
        while monotonic() < deadline:
            if _lock_is_held(ready_lock):
                return windows_runner.runner_log_path()
            sleep(0.1)
        raise RuntimeError(f"Task Windows chưa báo runner sẵn sàng. Xem {windows_runner.runner_log_path()}.")
    if scheduled in {"mismatch", "unavailable"}:
        raise RuntimeError("Không xác minh được task Windows của thư mục này. Kiểm tra Task Scheduler.")
    if _lock_is_held(bot_lock):
        raise RuntimeError("Bot đang được dùng bởi runner khác. Dừng runner đó rồi thử lại.")

    command = "--telegram-test" if mode == "test" else "--live"
    log_path = root / ("telegram_test.log" if mode == "test" else "telegram_runner.log")
    process = None
    if mode != "live" or not launch_windows_background(
        project, [str(project / "telegram_runner.py"), command, "--log-file", str(log_path)],
    ):
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        with log_path.open("ab") as log:
            args = [sys.executable, str(project / "telegram_runner.py"), command]
            streams = dict(cwd=project.parent, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            try:
                process = subprocess.Popen(
                    args, **streams, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB,
                )
            except PermissionError as error:
                if error.winerror != 5:
                    raise
                # A Windows job can disallow breakaway. Keep startup usable in that host.
                process = subprocess.Popen(args, **streams, creationflags=flags)
    deadline = monotonic() + 8
    while monotonic() < deadline:
        if _lock_is_held(ready_lock):
            return log_path
        if process is not None and process.poll() is not None:
            break
        sleep(0.1)
    raise RuntimeError(f"Runner chưa báo sẵn sàng. Xem nhật ký ở {log_path}.")


def handoff_telegram(client, config, filters, *, mode=FINITE):
    """Publish a confirmed notebook run for the separately started runner."""
    if not isinstance(client, WQ) or not client.account or client.account != filters.account:
        raise ValueError("Tải catalog của phiên API BRAIN đang dùng trước khi giao ca.")
    config, available = filters.selection(config)
    vault = private_vault("config")
    local = vault.load()
    if not local or local.get("account") != client.account:
        raise ValueError("Chạy telegram_runner.py --configure cho đúng tài khoản trước khi giao ca.")
    if config.mutations_enabled and local.get("token"):
        root = vault.state_dir.parent
        _, live_lock = telegram_runner_locks(root, local)
        _, mutation_lock = telegram_runner_locks(root, local, mode="live_mutations")
        if _lock_is_held(live_lock) and not _lock_is_held(mutation_lock):
            raise RuntimeError("Runner hiện tại chưa hỗ trợ mutation. Mở Memetic runner hiện tại trước khi giao ca.")
    from .benchmark_native import native_pending

    with account_lock(worker.RUNS, client.account):
        instance = make_worker(client, config, available)
        state = RunStore(worker.RUNS)
        local_plan, completed = _notebook_mutation_run(instance, config)
        if mode == CONTINUOUS and local_plan is not None:
            raise ValueError("Ca notebook đang dở đã khóa số vòng. Tiếp tục ca đó trước khi chạy liên tục.")
        active = state.current(client.account)
        active_settings = json.loads(active["manifest"])["settings"] if active is not None else None
        if local_plan is not None or active_settings is not None:
            saved = Settings.from_saved(local_plan["settings"] if local_plan is not None else active_settings)
            config = replace(config, **saved.search_policy)
        resume_round = None
        if active is None:
            pending = instance._read("round_pending.json", None)
            if pending and pending["id"] != instance.state.get("completed_run"):
                if mode == CONTINUOUS:
                    raise ValueError("Profil còn vòng notebook đang dở. Hoàn tất vòng đó trước khi chạy liên tục.")
                dataset = worker.N.dataset(instance.niche)
                if pending["dataset"] != dataset:
                    raise RuntimeError("Dataset của checkpoint không khớp trạng thái vòng đã lưu.")
                if (pending["seeds"], pending["size"]) != (config.seeds, config.probe_batch_size):
                    raise ValueError(
                        f"Vòng {dataset} đang dở. Đặt PROBE_TERMS_PER_ROUND = {pending['seeds']} "
                        f"và PROBE_BATCH_SIZE = {pending['size']} để tiếp tục."
                    )
                if pending.get("template_set", alpha_templates.LEGACY) != config.template_set:
                    raise ValueError("Chọn đúng tập mẫu của vòng đang dở trước khi giao Telegram.")
                if pending.get("combination_mode", "neworder") != config.combination_mode:
                    raise ValueError("Giữ cơ chế ghép của vòng đang dở trước khi giao Telegram.")
                if pending.get("mixed_datasets", False) != config.mixed_datasets:
                    raise ValueError("Giữ tùy chọn ghép dataset của vòng đang dở trước khi giao Telegram.")
                if pending.get("mutation_probability") != (
                        config.mutation_probability if config.mutations_enabled else None):
                    raise ValueError("Giữ cấu hình mutation của vòng đang dở trước khi giao Telegram.")
                if pending.get("pruning_enabled", False) != config.pruning_enabled:
                    raise ValueError("Giữ tùy chọn bỏ từng term của vòng đang dở trước khi giao Telegram.")
                resume_round = (pending["id"], dataset)
                if local_plan is None:
                    config = config.with_round_search(pending)
            if local.get("token"):
                root = vault.state_dir.parent
                _, live_lock = telegram_runner_locks(root, local)
                if _lock_is_held(live_lock):
                    if mode == CONTINUOUS:
                        _, continuous_lock = telegram_runner_locks(root, local, mode="live_continuous")
                        if not _lock_is_held(continuous_lock):
                            raise RuntimeError("Khởi động lại runner trước khi giao ca chạy liên tục.")
                    if config.combination_mode == "legacy":
                        _, combination_lock = telegram_runner_locks(root, local, mode="live_combination_mode")
                        if not _lock_is_held(combination_lock):
                            raise RuntimeError("Runner đang dùng bản cũ. Khởi động lại runner để dùng Memetic cũ.")
                    if (config.candidate_limit == worker.DEFAULT_CANDIDATE_LIMIT
                            or config.search_budget_per_seed is not None or config.search_max_workers is not None
                            or config.effective_search_seeds not in (1, 3)):
                        _, budget_lock = telegram_runner_locks(root, local, mode="live_search_budget")
                        if not _lock_is_held(budget_lock):
                            raise RuntimeError("Khởi động lại runner để dùng top 20 và cấu hình giới hạn CPU.")
                    if config.effective_search_seeds > 1:
                        _, parallel_lock = telegram_runner_locks(root, local, mode="live_search_seeds")
                        if not _lock_is_held(parallel_lock):
                            raise RuntimeError("Khởi động lại runner trước khi giao ca nhiều seed.")
                    if config.candidate_limit >= worker.CANDIDATE_BATCH_SIZE:
                        _, candidate_lock = telegram_runner_locks(root, local, mode="live_candidate_multi")
                        if not _lock_is_held(candidate_lock):
                            raise RuntimeError("Khởi động lại runner để gửi ứng viên qua multi-simulation.")
            resuming = (instance.name, resume_round[0]) if resume_round else None
            if native_pending(client.account) or unresolved(worker.RUNS, client.account, resuming=resuming,
                                                            allow_detached=True):
                raise RuntimeError("Tài khoản còn nhóm cần đối soát hoặc đang xử lý ở ca khác. "
                                   "Mở đúng ca để xử lý trước.")
            RunnerAuth.save_session(private_vault("brain"), client)
        instance.search_seeds = config.effective_search_seeds
        instance.candidate_limit = config.candidate_limit
        instance.search_budget_per_seed, instance.search_max_workers = config.search_budget_per_seed, config.search_max_workers
        instance.budget = config.effective_search_budget
        saved_settings = asdict(config) | config.search_policy
        if config.combination_mode == "neworder":
            saved_settings.pop("combination_mode")
        if config.effective_search_seeds == 1 and (active_settings is None or "search_seeds" not in active_settings):
            saved_settings.pop("search_seeds")
        for key in ("search_budget_per_seed", "search_max_workers"):
            if saved_settings[key] is None and (active_settings is None or key not in active_settings):
                saved_settings.pop(key)
        if config.candidate_limit == worker.N_SIM and (active_settings is None or "candidate_limit" not in active_settings):
            saved_settings.pop("candidate_limit")
        if config.template_set == alpha_templates.LEGACY:
            saved_settings.pop("template_set")
        if not config.mixed_datasets:
            saved_settings.pop("mixed_datasets")
        if not config.mutations_enabled:
            saved_settings.pop("mutations_enabled")
            saved_settings.pop("mutation_probability")
        if config.rng_seed is None:
            saved_settings.pop("rng_seed")
        if not config.research_only:
            saved_settings.pop("research_only")
        if not config.extra_control:
            saved_settings.pop("extra_control")
        if not config.pruning_enabled:
            saved_settings.pop("pruning_enabled")
        handoff = ({"planned_rounds": local_plan["round_ids"], "run_id": local_plan["id"],
                    "completed_rounds": completed} if local_plan else {})
        run_id = state.enqueue(client.account, saved_settings, available, resume_round=resume_round, mode=mode, **handoff)
        if resume_round:
            print(f"Tiếp tục vòng đang dở của {resume_round[1]} từ checkpoint đã lưu.")
        return run_id, instance


def results(w, top=12):
    rows = w._rows()
    unique = {}
    for row in reversed(rows):
        key = row.get("alpha_id") or row.get("expr")
        if key and key not in unique:
            unique[key] = row
    ranked = sorted(unique.values(), key=lambda r: (r.get("verdict") != "pass",
                    -(r.get("fitness") if r.get("fitness") is not None else -999)))
    return [{
        "#": i,
        "Alpha ID": r.get("alpha_id") or "—",
        "Status": (("PASS — manual review only" if r.get("rubric") == qualification.VERSION else "PASS cũ — chưa kiểm lại")
                   if r.get("verdict") == "pass" else r.get("verdict")),
        "Formula": r.get("expr"),
        "Sharpe": r.get("sharpe"),
        "BRAIN Fitness": r.get("fitness"),
        "Dataset": r.get("dataset"),
        "Windows": ", ".join(map(str, r.get("windows") or ())) or "—",
        "Pyramid": r.get("checks", {}).get("MATCHES_PYRAMID"),
        "Notes": r.get("fails") or r.get("error"),
    } for i, r in enumerate(ranked[:top], 1)]


def probe_results(w):
    return w._read("probe_summary.json", [])
