"""Typed public contracts for the offline Ops Center API."""

from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Generic, Literal, TypeVar
from unicodedata import category

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, WithJsonSchema, model_validator,
)

from app.ops_center.history import _EVENT_TYPES, _STATUSES

JSON_MEDIA_TYPE = "application/json"
CSV_MEDIA_TYPE = "text/csv; charset=utf-8"
NO_STORE = {"Cache-Control": "no-store", "X-Katyusha-Brain-Calls": "0"}
RESPONSE_HEADERS = {
    "Cache-Control": {"schema": {"type": "string", "const": "no-store"}},
    "X-Katyusha-Brain-Calls": {"schema": {"type": "string", "const": "0"}},
}
EXPORT_HEADERS = {**RESPONSE_HEADERS, "Content-Disposition": {"schema": {"type": "string"}}}


def _validate_json_data(value: object) -> object:
    if type(value) is dict and all(type(key) is str for key in value):
        out = {}
        for key, child in value.items():
            key.encode("utf-8")
            out[key] = _validate_json_data(child)
        return out
    if type(value) is list:
        return [_validate_json_data(child) for child in value]
    if type(value) is str:
        value.encode("utf-8")
        return value
    if value is None or type(value) in (int, bool):
        return value
    if type(value) is Decimal:
        if not value.is_finite():
            raise ValueError("Expected finite JSON data.")
        num = float(value)
        if not math.isfinite(num):
            raise ValueError("Expected finite JSON data.")
        return num
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError("Expected finite JSON data.")


JsonData = Annotated[
    Any, BeforeValidator(_validate_json_data),
    WithJsonSchema({}, mode="validation"), WithJsonSchema({}, mode="serialization"),
]
Evidence = dict[str, JsonData]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Projection(Model):
    # Only declared public fields are projected, including on older saved replies.
    model_config = ConfigDict(extra="ignore")


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("A nonblank string is required.")
    return value


def _identifier(value: str) -> str:
    if value.startswith("@") or any(category(char).startswith("C") for char in value):
        raise ValueError("An exact source identifier is required.")
    return _nonblank(value)


def _timestamp(value: str) -> str:
    return datetime.fromisoformat(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _query_count(value: object) -> object:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return value


Text = Annotated[str, Field(min_length=1), AfterValidator(_nonblank)]
Identifier = Annotated[str, Field(min_length=1), AfterValidator(_identifier)]
Region = Annotated[str, Field(pattern=r"^[A-Za-z0-9_]+$")]
ScopeKey = Annotated[str, Field(pattern=r"^[A-Z0-9_]+/D(?:0|[1-9][0-9]*)$")]
UUID = Annotated[str, Field(pattern=r"^[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$",
                            json_schema_extra={"format": "uuid"})]
SHA256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
UTC = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$",
                           json_schema_extra={"format": "date-time"}), AfterValidator(_timestamp)]
StoredUTC = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z$"),
                     AfterValidator(_timestamp)]
Count = Annotated[int, Field(ge=0)]
Positive = Annotated[int, Field(ge=1)]
QueryLimit = Annotated[int, BeforeValidator(_query_count), Field(ge=1, le=200)]
QueryOffset = Annotated[int, BeforeValidator(_query_count), Field(ge=0, le=2**63 - 1)]
QueryVersion = Annotated[int, BeforeValidator(_query_count), Field(ge=1, le=2**63 - 1)]
Bookmark = Annotated[str, Field(min_length=1, max_length=2048, pattern=r"^[A-Za-z0-9_-]+$")]
Ratio = Annotated[float, Field(ge=0, le=1)]
EvenBlocks = Annotated[int, Field(ge=2, le=32, multiple_of=2)]
Splits = Annotated[int, Field(ge=2, le=100)]
Buffer = Annotated[int, Field(ge=0, le=100000)]

SourceBranch = Literal["MEMETIC", "EVOLUTION", "HEURISTICS", "OSMOSIS", "SUBMISSION_HUB", "RESCUE_TUNER", "STAGED_SIMULATION"]
JobStatus = Literal["QUEUED", "RESERVED", "POSTING", "RECEIPT_KNOWN", "POLLING", "EVIDENCE_PENDING",
                    "RECONCILE_REQUIRED", "COMPLETED", "FAILED", "CANCELLED"]
QueueStatus = Literal["QUEUED", "RESERVED", "PROCESSING", "RECONCILE_REQUIRED", "COMPLETED", "FAILED", "CANCELLED"]
Operation = Literal["DISPATCH", "TRACK_RECEIPT", "RECONCILE_READ"]
CheckKind = Literal["PRODUCTION", "SELF", "PP"]
Priority = Literal[0, 1, 2]
ResultStatus = Literal["COMPLETE", "INCOMPLETE"]
PreviewStatus = Literal["VALID", "INVALID", "INCOMPLETE"]
Verdict = Literal["PASS", "FAIL", "INCOMPLETE"]
SnapshotKind = Literal["DISTILL", "PLAYBOOK", "COST_ROI"]
EventType = Literal[*sorted(_EVENT_TYPES)]
EventStatus = Literal[*sorted(_STATUSES)]


class SourceRef(Model):
    kind: Identifier
    id: Identifier


Ref = Identifier | SourceRef


class ScopeQuery(Model):
    region: Region | None = None
    view: Literal["account"] | None = None

    @model_validator(mode="after")
    def check_partition(self):
        if (self.region is None) == (self.view is None):
            raise ValueError("Select a region or the account view.")
        return self


class RegionQuery(Model):
    region: Region


class OptionalRegion(Model):
    region: Region | None = None


class PageQuery(Model):
    limit: QueryLimit = 50
    offset: QueryOffset = 0


class OpsPeriod(Model):
    from_ts: UTC = Field(alias="from")
    to_ts: UTC = Field(alias="to")


class PeriodQuery(OpsPeriod, OptionalRegion):
    pass


class Command(Model):
    request_id: UUID
    expected_revision: Count


class ScopedCommand(Command, ScopeQuery):
    pass


class RegionalCommand(Command, RegionQuery):
    pass


class Local(Projection):
    brain_calls: Literal[0]


T = TypeVar("T")


class Page(Local, Generic[T]):
    items: list[T]
    next_offset: Count | None


class OpsEvidenceRef(Projection):
    kind: str
    id: str
    source: JsonData = None
    as_of: StoredUTC | None = None
    status: str | None = None
    reason: str | None = None


SourceEvidence = OpsEvidenceRef | str


class Metric(Projection):
    value: float | None
    status: Literal["OK", "MISSING", "INCOMPLETE", "UNDEFINED"]
    reason: str | None
    numerator: float | None
    denominator: float | None
    unit: str | None
    source_refs: list[SourceEvidence]


class OpsCoverage(Projection):
    expected: Count | None
    verified: Count | None
    missing: Count | None
    excluded: Count | None
    as_of: StoredUTC | None
    source_refs: list[SourceEvidence]
    reasons: list[str]


class OpsLinks(Projection):
    dossier_url: str | None
    osmosis_url: str | None
    osmosis_scope_key: ScopeKey | None
    link_reasons: dict[Literal["dossier", "osmosis"], str]


class ValidationIssue(Model):
    location: list[Literal["query", "body", "path", "header", "cookie"]]
    type: str


class Throttle(Projection):
    retry_not_before: StoredUTC | None
    wait_seconds: Count | None
    hold_reason: str | None


class ErrorDetails(Projection):
    reason: str | None = None
    current_revision: Count | None = None
    retry_not_before: StoredUTC | None = None
    wait_seconds: Count | None = None
    hold_reason: str | None = None
    account_slot: Literal["FREE", "HELD", "UNKNOWN"] | None = None
    account_waiting: Count | None = None
    field: str | None = None
    issues: list[ValidationIssue] | None = None


ErrorCode = Literal[
    "INVALID_INPUT", "AUTH_REQUIRED", "SCOPE_UNAVAILABLE", "LOCAL_ACCESS_DENIED", "POLICY_DENIED", "NOT_FOUND",
    "METHOD_NOT_ALLOWED", "REVISION_CONFLICT", "HASH_MISMATCH", "STATE_CONFLICT", "SCOPE_LOCKED",
    "QUEUE_HEAD_CHANGED", "CONFIRMATION_REQUIRED", "BASIS_CHANGED", "PREFLIGHT_BLOCKED",
    "BUDGET_EXHAUSTED", "RECONCILE_REQUIRED", "THROTTLED", "INTERNAL_ERROR", "AUDIT_UNAVAILABLE",
]


class OpsError(Projection):
    code: ErrorCode
    message: str
    details: ErrorDetails


class ErrorResponse(Projection):
    error: OpsError


class OpsPolicy(Local):
    revision: Count
    updated_at: StoredUTC | None
    dsr_threshold: Ratio
    pbo_threshold: Ratio
    cscv_blocks: EvenBlocks
    n_splits: Splits
    purge: Buffer
    embargo: Buffer
    mcp_osmosis_preview: bool
    mcp_queue_enqueue: bool


class OpsPolicyChanges(Model):
    dsr_threshold: Ratio | None = None
    pbo_threshold: Ratio | None = None
    cscv_blocks: EvenBlocks | None = None
    n_splits: Splits | None = None
    purge: Buffer | None = None
    embargo: Buffer | None = None
    mcp_osmosis_preview: bool | None = None
    mcp_queue_enqueue: bool | None = None

    @model_validator(mode="after")
    def check_changes(self):
        values = self.model_dump(exclude_unset=True)
        if not values or any(value is None for value in values.values()):
            raise ValueError("Supply one or more policy values.")
        return self


class OpsPatchPolicy(Command):
    reason: Text
    changes: OpsPolicyChanges


class JobQuery(ScopeQuery, PageQuery):
    status: JobStatus | None = None
    source_branch: SourceBranch | None = None


class CreateJob(Command, OptionalRegion):
    view: Literal["account"] | None = None
    source_branch: SourceBranch
    source_ref: Ref
    action: Identifier
    scope_key: ScopeKey | None = None


class ApprovalRequest(Model):
    plan_revision: Count
    plan_hash: SHA256
    target_ref: Identifier
    operation: Annotated[list[Operation], Field(min_length=1, max_length=3)]
    approved_send_cap: Count
    expires_at: UTC
    acknowledged_warning_ids: list[Identifier]


class JobTransition(ScopedCommand):
    action: Literal["CONFIRM", "PAUSE_TRACKING", "DISPATCH", "TRACK_RECEIPT"]
    approval: ApprovalRequest | None = None
    confirmation_id: UUID | None = None
    evidence_ref: Ref | None = None


class JobReconcile(ScopedCommand):
    mode: Literal["LOCAL_EVIDENCE", "AUTHORIZED_READ", "CLOSE_SETTLED", "RETRY"]
    reason: Text
    approval: ApprovalRequest | None = None
    confirmation_id: UUID | None = None
    evidence_refs: list[Ref] = Field(default_factory=list)


class JobCancel(ScopedCommand):
    reason: Text
    settlement_ref: Ref | None = None


class Approval(Projection):
    confirmation_id: UUID
    confirmation_hash: SHA256
    confirmed_at: StoredUTC
    expires_at: StoredUTC
    approved_send_cap: Count
    allowed_operations: list[Operation]
    status: Literal["RECORDED", "EXPIRED"]
    reason: str | None


class OpsBudget(Projection):
    cap: Count
    used: Count
    remaining: Count


class Receipt(Projection):
    id: SHA256
    received_at: StoredUTC
    status: JobStatus
    source: SourceBranch


class JobSummary(Local):
    id: UUID
    region: Region | None
    scope_key: ScopeKey | None
    source_branch: SourceBranch
    source_ref: str
    status: JobStatus
    revision: Positive
    updated_at: StoredUTC
    state_changed_at: StoredUTC
    reason: str | None
    links: OpsLinks


class Job(JobSummary):
    operation_kind: Literal["LOCAL", "BRAIN"]
    action: str
    target_ref: str
    attempt_no: Positive
    retry_of_job_id: UUID | None
    plan_revision: Count
    plan_hash: SHA256
    approval: Approval | None
    budget: OpsBudget
    receipt: Receipt | None
    terminal_at: StoredUTC | None
    checkpoint: Evidence
    evidence: Evidence
    blockers: list[str] | None = None
    monitoring_status: Literal["ACTIVE", "PAUSED", "SETTLED", "NONE"]
    available_actions: list[Literal["CONFIRM", "DISPATCH", "CANCEL", "TRACK_RECEIPT", "PAUSE_TRACKING", "RECONCILE"]]


class AdmittedOperation(Local):
    operation_id: UUID
    job_id: UUID
    region: Region | None
    admitted_revision: Positive
    action: Operation
    status: Literal["ADMITTED"]


class QueueQuery(RegionQuery, PageQuery):
    status: QueueStatus | None = None
    check_kind: CheckKind | None = None


class QueueEnqueue(RegionalCommand):
    alpha_id: Identifier
    check_kind: CheckKind
    source_ref: Ref
    priority: Annotated[int, Field(ge=0, le=2)] = 1


class QueueClaim(RegionalCommand):
    candidate_id: UUID
    confirmation_id: UUID


class QueueSettle(RegionalCommand):
    disposition: Literal["RECEIPT_RECOVERED", "BRAIN_RELEASED", "NOT_ACQUIRED", "TERMINAL_FAILED",
                         "CANCELLED_UNSENT", "THROTTLE_VERIFIED"]
    evidence_refs: list[Ref]
    reason: Text
    retry_deadline_ref: Ref | None = None


class QueueRequester(Projection):
    region: Region
    source_branch: SourceBranch
    source_ref: str


class QueueItem(Throttle):
    id: UUID
    region: Region
    alpha_id: str
    check_kind: CheckKind
    priority: Priority
    position: Positive | None
    status: QueueStatus
    revision: Positive
    holds_slot: bool
    job_id: UUID | None
    requesters: list[QueueRequester]
    receipt: Receipt | None
    receipt_history: list[Receipt]
    created_at: StoredUTC
    updated_at: StoredUTC
    reason: str | None
    links: OpsLinks


class QueueDetail(QueueItem, Local):
    pass


class QueuePage(Page[QueueItem], Throttle):
    account_slot: Literal["FREE", "HELD", "UNKNOWN"]
    account_waiting: Count


class QueueEnqueueResult(Local):
    acknowledged: Literal[True]
    deduplicated: bool
    item: QueueItem | None = None


class QueueSettlement(Local):
    item: QueueItem
    job: Job


class EvaluateOverfit(RegionalCommand):
    campaign_ref: Ref
    candidate_ref: Ref
    period: OpsPeriod
    benchmark_ref: Ref | None = None
    cscv_seed: Annotated[int, Field(ge=0, le=2**53 - 1)] = 0


class OverfitQuery(RegionQuery, PageQuery):
    campaign_ref: Identifier | None = None
    status: ResultStatus | None = None


class DsrResult(Projection):
    value: float | None
    verdict: Verdict
    reason: str | None
    sr: float | None
    t: Count | None
    skewness: float | None
    kurtosis: float | None
    n: Positive | None
    trial_sr_sd: float | None
    expected_max_sr: float | None
    threshold: Ratio | None
    trial_refs: list[str]
    method_version: str
    assumption: str
    source_refs: list[SourceEvidence]
    coverage: OpsCoverage


class PboSplit(Projection):
    rank_id: Count
    is_blocks: list[Count]
    oos_blocks: list[Count]
    is_scores: dict[str, float | None]
    oos_scores: dict[str, float | None]
    winner_id: str | None
    oos_rank: float | None
    percentile: Ratio | None
    logit: float | None
    reason: str | None


class PboResult(Projection):
    value: Ratio | None
    verdict: Verdict
    reason: str | None
    threshold: Ratio | None
    mode: Literal["EXACT", "SAMPLED"] | None
    seed: Count
    configuration_count: Count | None
    blocks: EvenBlocks
    possible_splits: Count | None
    evaluated_splits: Count
    nonpositive_logits: Count
    dropped_observations: Count
    splits: list[PboSplit]
    estimate: bool
    sampled_pairs: Count | None = None
    method_version: str
    source_refs: list[SourceEvidence]
    coverage: OpsCoverage


class FoldExclusion(Projection):
    index: Count
    reasons: list[Literal["INFLUENCE_OVERLAP", "PURGE", "EMBARGO"]]


class FoldMetrics(Projection):
    sample_size: Count
    mean_return: float | None
    sharpe: float | None
    reason: str | None


class FoldCounts(Projection):
    train: Count
    test: Count
    excluded: Count


class FoldViolations(Projection):
    indices: Count
    influence: Count
    buffer: Count


class Fold(Projection):
    train_indices: list[Count]
    test_indices: list[Count]
    train_ids: list[str]
    test_ids: list[str]
    excluded: list[FoldExclusion]
    train_metrics: FoldMetrics
    test_metrics: FoldMetrics
    violations: FoldViolations
    coverage: FoldCounts
    verdict: Verdict
    reason: str | None


class KFoldResult(Projection):
    verdict: Verdict
    reason: str | None
    n_splits: Splits
    purge: Buffer
    embargo: Buffer
    folds: list[Fold]
    source_refs: list[SourceEvidence]
    coverage: OpsCoverage


Direction = Literal["bull", "bear", "sideways"]
Volatility = Literal["high-volatility", "normal-volatility", "low-volatility"]


class RegimeWindow(Projection):
    start: str
    end: str
    benchmark: JsonData
    cumulative_return: float | None
    annualized_volatility: float | None
    direction: Direction | None
    volatility: Volatility | None
    reason: str | None


class Contribution(Projection):
    observed: Count
    nonzero: Count
    missing: Count
    signed_contribution: Metric
    positive_contribution: Metric
    annualized_sharpe: Metric


class RegimeGroup(Contribution):
    direction: Direction
    volatility: Volatility
    positive_share: Metric


class RegimeWarning(Projection):
    direction: Direction
    volatility: Volatility
    share: Ratio
    numerator: float
    denominator: float


class RegimeCoverage(Projection):
    expected: Count
    observed: Count
    nonzero: Count
    missing: Count
    unlabelled: Count
    unlabelled_sessions: Count


class RegimeResult(Projection):
    reason: str | None
    benchmark: JsonData
    windows: list[RegimeWindow]
    groups: list[RegimeGroup]
    unlabelled: Contribution | None
    coverage: RegimeCoverage | None
    signed_total: float | None
    positive_labelled_total: float | None
    dominance_warnings: list[RegimeWarning]
    method_version: str
    source_refs: list[SourceEvidence]


class OverfitResults(Projection):
    dsr: DsrResult
    pbo: PboResult
    kfold: KFoldResult
    regime: RegimeResult


class OverfitSummary(Local):
    id: UUID
    revision: Literal[1]
    region: Region
    campaign_ref: str
    alpha_id: str | None
    as_of: StoredUTC
    period: OpsPeriod
    status: ResultStatus
    policy_revision: Count
    method_version: str
    input_hash: SHA256
    coverage: OpsCoverage
    results: OverfitResults
    links: OpsLinks


class OverfitOptions(Projection):
    dsr_threshold: Ratio
    pbo_threshold: Ratio
    cscv_blocks: EvenBlocks
    n_splits: Splits
    purge: Buffer
    embargo: Buffer


class OverfitInputs(Projection):
    cohort: Evidence
    candidate: Evidence
    benchmark: Evidence
    calendar: Evidence
    campaign_ref: SourceRef
    candidate_ref: SourceRef
    period: OpsPeriod
    as_of: StoredUTC
    method_version: str
    policy_revision: Count
    options: OverfitOptions
    cscv_seed: Count
    coverage: OpsCoverage


class OverfitReport(OverfitSummary):
    inputs: OverfitInputs


class DistillRequest(RegionalCommand):
    cohort_ref: Ref | None = None


class PlaybookQuery(OptionalRegion, PageQuery):
    version: QueryVersion | None = None


class SnapshotQuery(OptionalRegion):
    kind: SnapshotKind


class SnapshotPageQuery(SnapshotQuery, PageQuery):
    status: ResultStatus | None = None


class RoiRequest(Command, OpsPeriod):
    pass


class Snapshot(Local):
    id: UUID
    kind: SnapshotKind
    revision: Literal[1]
    region: Region | None
    created_at: StoredUTC
    as_of: StoredUTC
    status: ResultStatus
    policy_revision: Count
    rules_version: str
    input_hash: SHA256
    source_refs: list[SourceEvidence]


class RoiCoverage(Projection):
    simulator: bool
    usage: bool
    outcomes: bool


class OutcomeCounts(Projection):
    survivor_count: Count
    submitted_alpha_count: Count
    accepted_alpha_count: Count


class Money(Projection):
    currency: str
    amount: str


class ObservedMoney(Money):
    status: Literal["OK", "INCOMPLETE"]


class MonetaryMetric(Metric):
    value: str | None
    numerator: str | None


class RoiMetrics(Projection):
    sims_per_survivor: Metric
    sims_per_submitted_alpha: Metric
    cost_per_survivor: MonetaryMetric
    cost_per_accepted_alpha: MonetaryMetric


class RoiBranch(Projection):
    simulation_count: Count | None
    observed_simulation_count: Count
    usage_event_count: Count
    tokens: Count | None
    observed_tokens: Count
    events_missing_tokens: Count
    events_missing_cost: Count
    expected_usage_ids_missing: Count
    pending_count: Count
    unreconciled_count: Count
    survivor_count: Count | None
    submitted_alpha_count: Count | None
    accepted_alpha_count: Count | None
    observed_outcomes: OutcomeCounts
    monetary_totals: list[Money] | None
    observed_cost_subtotals: list[ObservedMoney]
    metrics: RoiMetrics
    coverage: RoiCoverage
    reasons: list[str]


class CommonRoiBranches(Projection):
    memetic: RoiBranch
    evolution: RoiBranch
    heuristics: RoiBranch
    rescue_tuner: RoiBranch
    submission_hub: RoiBranch


class OsmosisRoiBranches(CommonRoiBranches):
    osmosis: RoiBranch


class RoiBranches(CommonRoiBranches):
    forge: RoiBranch


class UnattributedRecord(Projection):
    kind: Literal["simulator", "usage", "outcomes"]
    source: str | None
    id: str | None
    reason: str


class Unattributed(Projection):
    count: Count
    records: list[UnattributedRecord]


class CostRoi(Local):
    period: OpsPeriod
    branches: OsmosisRoiBranches | RoiBranches
    unattributed: Unattributed
    coverage: RoiCoverage


class RoiSnapshot(Snapshot, CostRoi):
    kind: Literal["COST_ROI"]


Skeleton = list[list[str | int | float | bool | list[int] | None]]


class DistillEvidence(Projection):
    alpha_id: str
    source_id: str
    verdict: Literal["PASS", "FAIL", "UNKNOWN"]
    region: Region
    as_of: StoredUTC
    expression: str
    skeleton: Skeleton | None = None


class DistillGroup(Projection):
    key: str | list[str]
    denominator: Count
    pass_count: Count
    fail_count: Count
    unknown_count: Count
    excluded_count: Count
    rate: Ratio | None
    reason: str | None
    source_refs: list[str]
    provenance: list[DistillEvidence]


class FailurePattern(Projection):
    gate_code: str
    group_key: list[str]
    count: Count
    suggestion: str | None
    status: Literal["RESEARCH_PROPOSAL", "UNMAPPED"]
    reason: str | None = None
    rules_version: str
    effectiveness: Metric | None
    source_refs: list[str]
    evidence: list[DistillEvidence]


class DistillExclusion(Projection):
    alpha_id: str | None
    source_id: str | None
    reason: str


class DistillCoverage(Projection):
    as_of: StoredUTC
    verified: Count
    excluded: Count
    exclusions: list[DistillExclusion]
    unresolved_fields: list[str]


class Publication(Projection):
    status: Literal["PUBLISHED", "REUSED", "INCOMPLETE", "DENIED"]
    id: UUID | None
    version: Positive | None


class Distillation(Snapshot):
    kind: Literal["DISTILL"]
    skeleton_groups: list[DistillGroup]
    operator_dataset_groups: list[DistillGroup]
    operator_category_groups: list[DistillGroup]
    failure_patterns: list[FailurePattern]
    coverage: DistillCoverage


class DistillResult(Distillation):
    playbook_publication: Publication


class Exemplar(Projection):
    alpha_id: str
    region: Region
    sharpe: float
    verdict: Literal["PASS"]
    observation_date: StoredUTC
    campaign: str
    skeleton: Skeleton
    expression: str
    source_id: str
    rule_version: str
    links: OpsLinks


class Playbook(Snapshot, Page[Exemplar]):
    kind: Literal["PLAYBOOK"]
    version: Positive
    previous_id: UUID | None
    previous_version: Positive | None
    publication_status: Literal["PUBLISHED"]


class EmptyPlaybook(Page[Exemplar]):
    version: None
    publication_status: Literal["EMPTY"]


SnapshotDetail = Distillation | Playbook | RoiSnapshot
PlaybookView = Playbook | EmptyPlaybook


class OsmosisScope(RegionQuery):
    scope_key: ScopeKey


class OrderQuery(RegionQuery, PageQuery):
    scope_key: ScopeKey | None = None
    status: PreviewStatus | None = None


class OrderRequest(RegionalCommand, OsmosisScope):
    plan_ref: Ref


class SpcQuery(RegionQuery, PageQuery):
    entry_id: Identifier | None = None
    status: PreviewStatus | None = None


class SpcRequest(RegionalCommand):
    entry_ref: Ref
    target_weight: float
    unit: Identifier


class HoldingJob(Projection):
    id: str
    status: str


class LockStatus(Local):
    region: Region
    scope_key: ScopeKey
    observed_at: StoredUTC | None
    timezone: Literal["America/New_York"]
    timezone_source: Literal["ZONEINFO", "US_EASTERN_POST_2007_V1"] | None
    next_lock_local: str | None
    next_lock_utc: StoredUTC | None
    remaining_seconds: float | None
    warning_under_six_hours: bool | None
    effective_date: str | None
    holding_job: HoldingJob | None
    reason: str | None


class OrderChange(Projection):
    alpha_id: str
    phase: Literal["REDUCTION", "INCREASE"]
    before_points: Count | None
    target_points: Count | None
    total_before: Count
    total_after: Count


class OrderPreview(Local):
    id: UUID
    region: Region
    scope_key: ScopeKey
    action: str | None = None
    plan_ref: str | None = None
    plan_hash: SHA256 | None = None
    order_version: str
    status: PreviewStatus
    reasons: list[str]
    order_changes: list[OrderChange]
    total_before: Count | None
    total_after_reductions: Count | None
    total_target: Count | None
    effective_cap: Count | None
    protected_points: Count | None
    lock: LockStatus | None
    links: OpsLinks


class SpcPreview(Local):
    id: UUID
    revision: Literal[1]
    region: Region
    entry_id: str
    as_of: StoredUTC
    source: JsonData
    before_weight: float | None
    target_weight: float | None
    unit: str | None
    minimum_weight: float | None
    maximum_weight: float | None
    prompt: str | None
    model: str | None
    frequency: str | int | float | None
    withdrawal_intent: bool
    status: PreviewStatus
    reasons: list[str]


class HistoryFilters(ScopeQuery):
    event_type: EventType | None = None
    status: EventStatus | None = None
    from_ts: UTC | None = Field(None, alias="from")
    to_ts: UTC | None = Field(None, alias="to")


class HistoryQuery(HistoryFilters):
    cursor: Bookmark | None = None
    limit: QueryLimit = 50


class HistoryExportQuery(HistoryFilters):
    format: Literal["csv", "json"]
    watermark: Bookmark


class OpsCorrection(ScopedCommand):
    reason: Text
    correction: Evidence
    evidence_refs: list[SourceRef] = Field(default_factory=list)


class Event(OpsLinks):
    id: UUID
    ingest_seq: Positive
    occurred_at: StoredUTC
    region: Region | None
    actor_id: str
    channel: Literal["UI", "HTTP_MCP", "STDIO_MCP", "SERVICE", "WORKER"]
    event_type: EventType
    status: EventStatus
    reason: str | None
    alpha_id: str | None
    job_id: UUID | None
    queue_id: UUID | None
    overfit_id: UUID | None
    knowledge_id: UUID | None
    spc_id: UUID | None
    corrected_event_id: UUID | None
    tool_name: str | None
    latency_ms: Count | None
    evidence: Evidence


class HistoryEvent(Event, Local):
    pass


class HistoryPage(Local):
    items: list[Event]
    next_cursor: Bookmark | None
    watermark: Bookmark


class HistoryExport(Projection):
    items: list[Event]


class ToolAnnotations(Projection):
    readOnlyHint: bool
    destructiveHint: Literal[False]
    idempotentHint: Literal[True]
    openWorldHint: Literal[False]


class Tool(Projection):
    name: str
    description: str
    inputSchema: Evidence
    outputSchema: Evidence
    annotations: ToolAnnotations


class ToolAvailability(Tool):
    enabled: bool
    denied_reason: str | None


class ToolDiscovery(Local):
    tools: list[ToolAvailability]
    policy_revision: Count


class RPCClient(Model):
    name: Identifier
    version: Identifier


class InitializeParams(Model):
    protocolVersion: Literal["2025-11-25"]
    capabilities: Evidence
    clientInfo: RPCClient


class ToolCallParams(Model):
    name: Identifier
    arguments: Evidence


class RPCRequest(Model):
    jsonrpc: Literal["2.0"]
    method: str
    id: str | int = None
    params: InitializeParams | ToolCallParams | Model = None


class RPCToolsCapability(Projection):
    listChanged: Literal[False]


class RPCCapabilities(Projection):
    tools: RPCToolsCapability


class RPCInitialized(Projection):
    protocolVersion: Literal["2025-11-25"]
    serverInfo: RPCClient
    capabilities: RPCCapabilities


class RPCTools(Projection):
    tools: list[Tool]


class MCPText(Projection):
    type: Literal["text"]
    text: str


class RPCToolResult(Projection):
    content: list[MCPText]
    structuredContent: Evidence
    isError: bool


class RPCSuccess(Projection):
    jsonrpc: Literal["2.0"]
    id: str | int
    result: RPCInitialized | RPCTools | RPCToolResult | Model


class RPCError(Projection):
    code: Literal[-32700, -32600, -32601, -32602, -32603]
    message: str


class RPCFailure(Projection):
    jsonrpc: Literal["2.0"]
    id: str | int | None
    error: RPCError
