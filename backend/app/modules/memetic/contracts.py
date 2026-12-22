"""P1 wire types. OpenAPI publishes the stable projection, leaving worker diagnostics extensible."""

from datetime import date
from typing import Any, Literal
from typing_extensions import TypedDict, NotRequired, Required
from pydantic import BaseModel, ConfigDict, Field


class RegularError(TypedDict):
    code: str
    message: str
    request_id: str
    retry_at: NotRequired[float]


ERRORS = {status: {"model": RegularError} for status in (401, 403, 404, 409, 422, 429, 503)}


class RegularRequest(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)


class RegularConfig(RegularRequest, total=False):
    catalog_revision: Required[str]
    probes: Required[int]
    mode: Literal["finite", "continuous"]
    rounds: int
    region: str
    universe: str
    delay: int
    neutralization: str
    pyramid: float | None
    require_pyramid_check: bool
    datasets: list[str]
    field_scope: list[list[str]]
    combination_mode: Literal["legacy", "neworder"]
    template_set: Literal["legacy", "numeric_v1", "dune"]
    mixed_datasets: bool
    windows: list[int]
    backfill_window: int | None
    smoothing_window: int | None
    concurrency: int
    probe_batch_size: int
    search_seeds: int | None
    search_max_workers: int | None
    search_budget_per_seed: int | None
    candidate_limit: int
    mutations_enabled: bool
    mutation_probability: float
    pruning_enabled: bool


class RegularSeal(RegularRequest):
    preview_id: str
    digest: str


class RegularLaunch(RegularSeal):
    request_id: str


class RegularCommand(RegularRequest):
    command_id: str
    action: Literal["pause", "resume", "stop_new", "stop_after_round", "handoff"]
    control_revision: int
    confirmed: NotRequired[bool]


class GrandOrderRunnerCommand(RegularRequest):
    owner: str
    action: Literal["pause", "resume"]


class RegularRecheckCommand(RegularRequest):
    command_id: str
    action: Literal["pause", "resume"]


class AlphaLibraryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field("", max_length=30)
    kind: Literal["", "REGULAR", "SUPER"] = ""
    region: str = Field("", max_length=24)
    universe: str = Field("", max_length=48)
    delay: int | None = Field(None, ge=0, le=1)
    q: str = Field("", max_length=256)
    status: Literal["", "pass", "fail", "warning", "corr_only", "pending", "unverified"] = ""
    date_from: date | None = None
    date_to: date | None = None
    offset: int = Field(0, ge=0)
    limit: int = Field(50, ge=1, le=200)
    format: Literal["page", "csv", "json"] = "page"


class AlphaLibraryItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    dossier_key: str | None = None
    watched: bool = False
    check_status: Literal["pass", "fail", "warning", "corr_only", "pending", "unverified"] | None = None


class AlphaLibraryPage(TypedDict):
    items: list[AlphaLibraryItem]
    total: int
    next_offset: int | None


class RegularFilters(RegularRequest):
    filters: dict[str, Any]


class RegularDraftInput(RegularRequest, total=False):
    source: Literal["data", "results", "probe"]
    target: Literal["memetic", "simulation", "evolution"]
    previous: str
    revision: int
    key: str
    market: dict[str, Any]
    datasets: list[str]
    fields: list[list[str]]
    expressions: list[str]


class BotChange(RegularRequest):
    revision: int
    command_id: str


class BotNotificationChange(BotChange):
    enabled: bool


class RegularJob(TypedDict):
    run_id: str
    status: str
    cycle: int
    cycle_ordinal: int
    dataset: str | None


class RegularJobs(TypedDict):
    run: RegularJob | None


class RegularRun(RegularJob):
    state: str
    control_revision: int
    controller: str
    origin: str
    rounds: int
    ordinal: int
    completed: int
    updated: float
    phase: str | None
    progress: NotRequired[dict[str, Any]]
    results: list[dict[str, Any]]


class RegularHistory(TypedDict):
    runs: list[RegularRun]
    next_cursor: int | None


class GrandOrderRunnerState(TypedDict):
    occupied: bool
    pause_requested: bool
    can_pause: bool
    can_resume: bool


class RegularCapabilities(TypedDict):
    version: int
    can_run: bool
    can_read: bool
    offline: bool
    runner: str
    owner: str
    run: RegularRun | None
    auto_recovery: bool
    restart_limited: bool
    scheduler: str | None
    grand_order_runner: GrandOrderRunnerState


class RegularCatalog(TypedDict):
    region: str
    universe: str
    delay: int
    markets: list[dict[str, Any]]
    datasets: list[dict[str, Any]]
    fields: list[dict[str, Any]]
    exclusions: list[str]
    operators: list[str]
    catalog_revision: str


class RegularBudget(TypedDict):
    probe_max: int
    candidate_max: int
    alpha_max: int
    alpha_per_round: int
    alpha_per_cycle: int
    mutation_max: int
    pruning_max: int
    offline_evaluations: int
    workers: int
    quota: int | None
    reuse_min: int


class RegularPreview(TypedDict):
    preview_id: str
    digest: str
    expires_at: float
    budget: RegularBudget
    effective_settings: dict[str, Any]
    catalog_revision: str
    warnings: list[str]
    exclusions: list[str]


class RegularAdmission(TypedDict):
    run_id: str
    status: str
    duplicate: bool


class RegularCommandReceipt(TypedDict):
    run_id: str
    command_id: str
    action: str
    control_revision: int
    target_ordinal: int | None


class RegularDraft(TypedDict):
    draft_id: str
    previous: str | None
    revision: int
    owner: str
    source: str
    target: str
    settings: dict[str, Any]
    parent_ids: list[str]
    market: dict[str, Any]
    datasets: list[str]
    fields: list[list[str]]
    expressions: list[str]
    conflicts: list[str]


class RegularResult(TypedDict):
    key: str
    alpha_id: str | None
    alpha_url: str | None
    run_id: str | None
    expression: str | None
    eligible: bool
    pass_recorded: bool
    submitted: bool
    fields: list[list[str]]
    settings: dict[str, Any]
    pnl: NotRequired[list[list[Any]] | None]


class RegularResults(TypedDict):
    items: list[RegularResult]
    total: int
    unique_ids: int
    runs: int
    passed: int
    submitted: int
    next_cursor: int | None


class RegularRecheckPreview(TypedDict):
    preview_id: str
    digest: str
    expires_at: float
    sorted_alpha_ids: list[str]
    count: int
    evidence_revision: str


class RegularRecheck(TypedDict, total=False):
    status: Required[str]
    id: str
    total: int
    checked: int
    missing: int
    with_values: int
    attempts: int
    due: float


class RegularTelegram(TypedDict):
    available: bool
    linked: bool
    revision: int
    state: str
    masked_recipient: str | None
    receiver_state: str
    last_delivery_state: str | None
    reason: str
    notifications: bool
    test_id: NotRequired[str]
