"""Request and response schemas for the Heuristics study and alpha dossier APIs."""

from datetime import date, datetime
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, AnyUrl, BaseModel, ConfigDict, Field, field_validator, model_validator


Id = Annotated[str, Field(min_length=1)]
Count = Annotated[int, Field(ge=0)]
PositiveCount = Annotated[int, Field(ge=1)]
Credit = Annotated[float, Field(ge=0, multiple_of=0.5)]
Number = Annotated[float, Field(allow_inf_nan=False)]
StudyType = Literal["single", "ab", "super_ab"]
Mode = Literal[
    "vns", "path_relinking", "adaptive_allocation", "evolution",
    "memetic_legacy", "memetic_neworder", "super_grid", "super_adaptive",
]
Kind = Literal["REGULAR", "SUPER"]
Source = Literal["brain", "saved_pnl", "estimated"]
Phase = Literal["train", "validation", "final_is"]
CheckState = Literal["PASS", "WARNING", "FAIL", "PENDING", "ERROR", "UNMEASURED"]
CandidateStatus = Literal["proposed", "excluded", "pending", "reconciling", "pass", "fail"]
AlphaStatus = Literal["pending", "corr_only", "fail", "pass"]
CorrelationName = Literal["SELF_CORRELATION", "PROD_CORRELATION"]


def _unique_checks(checks: list[CorrelationName]) -> list[CorrelationName]:
    if len(checks) != len(set(checks)):
        raise ValueError("Correlation check names must be unique.")
    return checks


CorrelationNames = Annotated[
    list[CorrelationName], Field(json_schema_extra={"uniqueItems": True}),
    AfterValidator(_unique_checks),
]


class ErrorResponse(BaseModel):
    code: str
    reason: str
    details: dict[str, Any] | None = None


class HeuristicsError(Exception):
    """A contract error that service hooks can raise for the router to render."""

    def __init__(self, status_code: int, code: str, reason: str, **details: Any):
        super().__init__(reason)
        self.status_code = status_code
        self.body = ErrorResponse(code=code, reason=reason, details=details or None)


class ProfileModel(BaseModel):
    instrument: str
    region: str
    universe: str
    delay: Count
    neutralization: str
    settings: dict[str, Any]


class WindowModel(BaseModel):
    start: date
    end: date


class CoverageModel(BaseModel):
    days: Count
    start: date | None
    end: date | None
    source: Source
    missing_reason: str | None


class CheckModel(BaseModel):
    name: str
    status: CheckState
    value: Number | None
    threshold: Number | dict[str, Any] | None
    source: str
    updated_at: datetime | None


class MetricsModel(BaseModel):
    coverage: CoverageModel
    sharpe: Number | None
    fitness: Number | None
    turnover: Number | None
    returns: Number | None
    drawdown: Number | None


# Optional, non-nullable properties use an unset default so explicit null is rejected.
class PhaseMetricsModel(BaseModel):
    train: MetricsModel = Field(default=None)
    validation: MetricsModel = Field(default=None)
    final_is: MetricsModel = Field(default=None)


class SuperTrialModel(BaseModel):
    selection: str
    combo: str
    expected_component_count: Count
    verified_component_count: Count
    verified_component_ids: list[Id]
    evidence_state: Literal["matched", "missing_components", "context_mismatch", "cohort_mismatch"]
    reason: str | None


class DecisionModel(BaseModel):
    stage: Literal["train", "validation"]
    direction: str
    attempts: Count
    excluded: Count
    reason: str
    reward: Number | None = None
    parent_refs: list[Id] = Field(default=None)
    origin_term_ids: list[Id] = Field(default=None)
    pair_overlap_days: Count = Field(default=None)
    pnl_correlation: Number | None = None
    structural_novelty: Number | None = None


class ProbeQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    region: str
    universe: str
    delay: Count
    neutralization: str
    dataset: str = Field(default=None)
    min_pnl_days: Count = Field(default=None)
    cross_dataset: bool = False


class ProbeProvenance(BaseModel):
    source: Literal["memetic"]
    generation: Literal[1]
    source_run_id: Id
    source_ref: Id
    evidence_window: WindowModel = Field(default=None)


class ProbeItem(BaseModel):
    term_id: Id
    expression: str
    dataset: str
    field: str
    profile: ProfileModel
    provenance: ProbeProvenance
    coverage: CoverageModel
    warnings: list[str]


class ProbeListResponse(BaseModel):
    items: list[ProbeItem]
    warnings: list[str]
    excluded: dict[str, Count]
    term_snapshot_id: Id
    catalog_snapshot_id: Id
    live_blockers: list[str]


class ArmInput(BaseModel):
    arm_id: Id
    mode: Mode
    seed: int
    allocation: Literal["adaptive", "fixed"] = Field(default=None)


class SendBatchModel(BaseModel):
    arm_id: Id
    batch: PositiveCount
    max_alphas: PositiveCount


class ScheduleModel(BaseModel):
    train: WindowModel
    validation: WindowModel
    final_is: WindowModel
    send_batches: list[SendBatchModel]


class BudgetModel(BaseModel):
    local_eval_cap: Count
    brain_sim_cap: Count = Field(json_schema_extra={"default": 20})
    batch_count: Count = Field(json_schema_extra={"default": 2})
    shortlist_cap: Count
    shared_probe_cap: Count
    total_brain_sim_cap: Count = Field(json_schema_extra={"default": 40})
    account_concurrency_cap: Count


class SuperControlModel(BaseModel):
    factor: Literal["selection", "combo"]
    fixed_expression: str
    component_scope_id: Id
    expected_component_count: Count
    cohort_rule: str
    trial_cap: Count
    candidate_values: list[str] = Field(default_factory=list)
    eligible_component_ids: list[Id] = Field(default_factory=list)
    expected_component_ids: list[Id] | None = None

    @field_validator("factor", mode="before")
    @classmethod
    def normalize_factor(cls, value):
        return value.lower() if isinstance(value, str) else value


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    study_type: StudyType
    execution: Literal["offline", "live"]
    profile: ProfileModel
    schedule: ScheduleModel
    arms: list[ArmInput] = Field(min_length=1, max_length=2)
    baseline_arm_id: Id = Field(default=None)
    comparison_factor: str = Field(default=None)
    catalog_snapshot_id: Id
    term_snapshot_id: Id = Field(default=None)
    campaign_probe_draft: Id = Field(default=None)
    term_ids: list[Id] = Field(default=None)
    dataset: str = Field(default=None)
    cross_dataset: bool = False
    min_pnl_days: Count = Field(default=None)
    selection_rule: str
    local_eval_cap: Count = Field(default=None)
    brain_sim_cap: Count = Field(default=None)
    shortlist_cap: Count = Field(default=None)
    shared_probe_cap: Count = Field(default=None)
    super_control: SuperControlModel = Field(default=None)
    pilot_sharpe_tolerance: Number = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_study_design(self) -> Self:
        arms = {arm.arm_id: arm.mode for arm in self.arms}
        if len(arms) != len(self.arms):
            raise ValueError("Arm IDs must be distinct.")
        if self.execution == "offline" and (self.brain_sim_cap or self.shared_probe_cap):
            raise ValueError("An offline study has a zero BRAIN simulation budget.")

        super_modes = {"super_grid", "super_adaptive"}
        if self.study_type == "super_ab":
            if set(arms.values()) != super_modes or self.super_control is None:
                raise ValueError("super_ab requires super_grid, super_adaptive and super_control.")
            if arms.get(self.baseline_arm_id) != "super_grid":
                raise ValueError("The super_ab baseline must be the super_grid arm.")
        else:
            count = 1 if self.study_type == "single" else 2
            if len(arms) != count or super_modes.intersection(arms.values()):
                raise ValueError(f"{self.study_type} requires {count} Regular arm(s).")
            if self.term_snapshot_id is None or self.term_ids is None:
                raise ValueError("Regular studies require term_snapshot_id and term_ids.")
            if self.study_type == "ab":
                if self.baseline_arm_id not in arms or self.comparison_factor is None:
                    raise ValueError("ab requires a baseline arm in the study and a comparison_factor.")
        return self


class VnsPolicy(BaseModel):
    neighborhood_order: list[Literal["numeric_parameter", "compatible_transform", "term_replace"]]
    group_caps: dict[str, Count]
    switch_criterion: str
    restart_rule: str


class PathRelinkingPolicy(BaseModel):
    quality_rule: str
    diversity_rule: str
    cross_dataset: bool
    min_overlap_days: Count
    step_cap: Count


class AdaptiveAllocationPolicy(BaseModel):
    objective: str
    min_observations: Count
    exploration_share: Number = Field(ge=0, le=1)
    direction_caps: dict[str, Count]
    fixed_fallback: str


class PoliciesModel(BaseModel):
    vns: VnsPolicy = Field(default=None)
    path_relinking: PathRelinkingPolicy = Field(default=None)
    adaptive_allocation: AdaptiveAllocationPolicy = Field(default=None)
    super_control: SuperControlModel = Field(default=None)


class PreviewResponse(BaseModel):
    preview_id: Id
    study_id: Id
    digest: Id
    expires_at: datetime
    inputs: PreviewRequest
    budget: BudgetModel
    policies: PoliciesModel
    source_terms: list[ProbeItem]
    exploratory: bool
    warnings: list[str]


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: Id
    digest: Id
    confirmed_live: bool = False


class CandidateResponse(BaseModel):
    candidate_id: Id
    kind: Kind
    alpha_id: str | None
    status: CandidateStatus
    arm_ids: list[Id]
    origin_refs: list[Id]
    expression: str = Field(default=None)
    selection: str = Field(default=None)
    combo: str = Field(default=None)
    settings: dict[str, Any]
    reason: str | None
    preflight: dict[str, Any] | None = None
    super_trial: SuperTrialModel = Field(default=None)
    checks: list[CheckModel]
    metrics: PhaseMetricsModel


class LedgerEntryResponse(BaseModel):
    candidate_id: Id
    arm_ids: list[Id]
    receipt_id: str | None
    batch_id: str | None
    state: Literal["reserved", "received", "reused", "pending", "reconciling", "released"]
    fresh_credit_by_arm: dict[str, Credit]
    fresh_pass_credit_by_arm: dict[str, Credit]
    reused_from_study_id: Id = Field(default=None)


class LedgerResponse(BaseModel):
    caps: BudgetModel
    local_evals: Count
    alpha_slots_allocated: Count
    batches_sent: Count
    fresh_received: Count
    shared: Count
    reused: Count
    pending: Count
    reconciling: Count
    entries: list[LedgerEntryResponse]


class FinalIsSummary(BaseModel):
    covered: Count
    missing: Count
    median_sharpe: Number | None
    pnl_correlation: Number | None
    overlap_days: Count


class CompareRowResponse(BaseModel):
    arm_id: Id
    pool_size: Count
    shortlist_size: Count
    shortlist_pass: Count
    shortlist_fail: Count
    shortlist_pending: Count
    shared: Count
    reused: Count
    pending: Count
    reconciling: Count
    fresh_received: Count
    fresh_credit: Credit
    fresh_pass_credit: Credit
    pass_per_100_fresh: Number | None
    field_families: Count
    template_families: Count
    local_eval_ms: Count
    final_is: FinalIsSummary = Field(default=None)


class ComparisonResponse(BaseModel):
    rows: list[CompareRowResponse]
    shortlist_overlap: Count
    fresh_received_total: Count
    provisional: bool
    exploratory: bool


class PilotGateResponse(BaseModel):
    decision: Literal["not_run", "insufficient_data", "keep_default", "recommend_change"]
    scope_ids: list[Id]
    reason: str
    pending_checks: Count


class ShortlistItemResponse(BaseModel):
    rank: PositiveCount
    candidate_id: Id
    expression: str = Field(default=None)
    selection: str = Field(default=None)
    combo: str = Field(default=None)
    settings: dict[str, Any]


class ArmResponse(BaseModel):
    arm_id: Id
    mode: Mode
    candidate_ids: list[Id]
    shortlist: list[ShortlistItemResponse]
    local_evals: Count
    brain_slots_allocated: Count
    decisions: list[DecisionModel]


class StudyResponse(BaseModel):
    study_id: Id
    status: Literal[
        "preview", "queued", "running", "waiting_auth", "waiting_brain",
        "reconciling", "completed", "failed", "cancelled",
    ]
    status_reason: str | None
    paused: bool
    preview: PreviewResponse
    shortlist_locked: bool
    arms: list[ArmResponse]
    candidates: list[CandidateResponse]
    ledger: LedgerResponse
    comparison: ComparisonResponse | None
    provisional: bool
    exploratory: bool
    pilot_gate: PilotGateResponse


class StudyListResponse(BaseModel):
    items: list[StudyResponse]


class SaveCandidateResponse(BaseModel):
    dossier_key: Id
    candidate_id: Id
    saved: bool


class ExportQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["csv", "json"]
    arm_id: Id = Field(default=None)
    status: CandidateStatus = Field(default=None)
    kind: Kind = Field(default=None)
    q: str = Field(default=None)


class ExportRowResponse(BaseModel):
    arm_id: Id
    candidate: CandidateResponse
    accounting: list[LedgerEntryResponse]


class ExportResponse(BaseModel):
    study_id: Id
    rows: list[ExportRowResponse]


class DossierQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    study_id: Id = Field(default=None)
    compare_to: Id = Field(default=None)


class OverviewModel(BaseModel):
    candidate_id: Id
    alpha_id: str | None
    brain_url: AnyUrl | None
    kind: Kind
    profile: ProfileModel
    expression: str = Field(default=None)
    selection: str = Field(default=None)
    combo: str = Field(default=None)
    sources: list[str]
    simulation_phase: Literal[
        "proposed", "filtered", "queued", "pending", "reconciling",
        "received", "completed", "failed",
    ]
    updated_at: datetime


class EvidenceModel(BaseModel):
    source: Source
    start: date | None
    end: date | None
    observed_days: Count
    missing_reason: str | None


class MeasureModel(EvidenceModel):
    value: Number | None


class PnlPoint(BaseModel):
    date: date
    value: Number


class SeriesModel(EvidenceModel):
    kind: Literal["daily", "cumulative"]
    points: list[PnlPoint]


class PerformanceMetricsModel(BaseModel):
    sharpe: MeasureModel = Field(default=None)
    fitness: MeasureModel = Field(default=None)
    turnover: MeasureModel = Field(default=None)
    returns: MeasureModel = Field(default=None)
    drawdown: MeasureModel = Field(default=None)


class PerformanceModel(BaseModel):
    pnl: list[SeriesModel]
    metrics: PerformanceMetricsModel


class PhasesPerformanceModel(BaseModel):
    train: PerformanceModel = Field(default=None)
    validation: PerformanceModel = Field(default=None)
    final_is: PerformanceModel = Field(default=None)


class DiffModel(BaseModel):
    field: str
    before: str | Number | None
    after: str | Number | None


class OriginProbeTermModel(BaseModel):
    term_id: Id
    dataset: str
    field: str


class OriginModel(BaseModel):
    parent_refs: list[Id]
    probe_terms: list[OriginProbeTermModel]
    changes: list[DiffModel]
    reason: str | None


class ObservationResponse(BaseModel):
    observation_id: Id
    study_id: str | None
    arm_id: str | None
    event: Literal["created", "filtered", "sent", "received", "check_changed", "reused", "reconciling"]
    attribution: Literal["fresh", "shared", "reused", "local"]
    source: str
    observed_at: datetime
    reason: str | None
    performance: PhasesPerformanceModel
    checks: list[CheckModel]


class ComparisonPhaseModel(BaseModel):
    overlap_days: Count
    missing_reason: str | None
    current: PerformanceModel | None
    baseline: PerformanceModel | None


class DossierComparisonModel(BaseModel):
    ref: Id
    phases: dict[Phase, ComparisonPhaseModel]


class SuperComponentsModel(BaseModel):
    selection: str
    combo: str
    expected_count: Count
    verified_count: Count
    verified_ids: list[Id]
    state: Literal["verified", "incomplete", "missing"]


class WatchResponse(BaseModel):
    dossier_key: Id
    kind: Kind
    watched: bool
    pinned_at: datetime | None
    status: AlphaStatus
    status_changed_at: datetime | None
    note: str | None


class DossierResponse(BaseModel):
    dossier_key: Id
    overview: OverviewModel
    pnl_performance: PhasesPerformanceModel
    checks: list[CheckModel]
    lineage: list[OriginModel]
    observations: list[ObservationResponse]
    comparison: DossierComparisonModel = Field(default=None)
    super_components: SuperComponentsModel = Field(default=None)
    watchlist: WatchResponse


class QueueItemResponse(BaseModel):
    queue_id: Id
    dossier_key: Id
    alpha_id: Id
    requested_checks: CorrelationNames = Field(min_length=1)
    status: Literal["queued", "running", "waiting_auth", "waiting_brain", "reserved", "processing",
                    "reconcile_required", "completed", "failed", "cancelled"]
    attempts: Count
    updated_at: datetime
    next_retry_at: datetime | None


class QueueListResponse(BaseModel):
    items: list[QueueItemResponse]


class RecheckAcceptedResponse(BaseModel):
    queued_checks: CorrelationNames
    existing_checks: CorrelationNames
    items: list[QueueItemResponse]


class WatchQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["all", "pending", "corr_only", "fail", "pass", "changed"] = "all"
    kind: Kind = Field(default=None)
    q: str = Field(default=None)


class WatchUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str | None = None


class WatchListResponse(BaseModel):
    items: list[WatchResponse]


class LibraryRowExtension(BaseModel):
    dossier_key: str | None = None
    watched: bool = Field(default=None)
    source: str = Field(default=None)
