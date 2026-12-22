"""Public request and projection schemas for the Rescue Combo Tuner."""

import re
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from typing import Annotated, Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import (
    BaseModel, BeforeValidator, ConfigDict, Field, FiniteFloat, PlainSerializer,
    StrictBool, StrictStr, StringConstraints, WithJsonSchema, model_validator,
)

from app.modules.quality_guards.contracts import Bookmark, Digest, Region

SourceId = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Identifier = Annotated[str, StringConstraints(strict=True, pattern=r"\S")]
Reason = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)]
Count = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
PositiveInt = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
Seed = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
Number = Annotated[FiniteFloat, Field(strict=True)]
PositiveNumber = Annotated[Number, Field(gt=0)]
Correlation = Annotated[Number, Field(ge=-1, le=1)]
SettingsCap = Annotated[Count, Field(le=24)]
RobustnessCap = Annotated[Count, Field(le=48)]
Sign = Annotated[int, Field(strict=True), WithJsonSchema({"type": "integer", "enum": [-1, 1]})]
Comparator = Literal["<", "<=", "==", ">=", ">"]
CSV_MEDIA_TYPE = "text/csv; charset=utf-8"
JSON_MEDIA_TYPE = "application/json"


def _validate_json_data(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, (Decimal, float)) and isfinite(value):
        return float(value)
    if isinstance(value, list):
        return [_validate_json_data(item) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: _validate_json_data(item) for key, item in value.items()}
    raise ValueError("Expected finite JSON evidence.")


JsonData = Annotated[
    Any,
    BeforeValidator(_validate_json_data),
    WithJsonSchema({}, mode="validation"),
    WithJsonSchema({}, mode="serialization"),
]
Evidence = dict[str, JsonData]


def _utc_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", value,
    ):
        raise ValueError("Expected a UTC timestamp with six fractional places and Z.")
    return datetime.fromisoformat(value)


UtcTime = Annotated[
    datetime, BeforeValidator(_utc_timestamp),
    PlainSerializer(lambda value: value.isoformat(timespec="microseconds").replace("+00:00", "Z"), return_type=str),
    WithJsonSchema({"type": "string", "format": "date-time"}, mode="serialization"),
]


def _query_count(value: object) -> object:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        return int(value)
    return value


Offset = Annotated[Count, BeforeValidator(_query_count)]
Limit = Annotated[PositiveInt, Field(le=200), BeforeValidator(_query_count)]
ClinicKind = Literal["near-miss", "negation", "field-gap"]
SavedClinicKind = Literal["NEAR_MISS", "NEGATION", "FIELD_GAP"]
Completion = Literal["COMPLETE", "INCOMPLETE"]
ComboKind = Literal["COMPLEMENTARY", "CROSS_LINEAGE"]
StudyMode = Literal["TURNOVER_RESCUE_PRESET", "BRUTE_FORCE", "TPE"]
Objective = Literal["NET_CALMAR", "FITNESS"]
LifecycleStatus = Literal["DRAFT", "CONFIRMED", "RUNNING", "PAUSED", "NEEDS_RECONCILE", "SEALED", "CANCELLED"]
Verdict = Literal["PASS", "FAIL", "INCOMPLETE"]
Operation = Literal["SIMULATE", "POLL_RECEIPT"]
StepMode = Literal["NEXT", "RECONCILE", "RETRY"]
HandoffPurpose = Literal["RESEARCH", "STAGING_REVIEW"]
EventType = Literal[
    "POLICY_CHANGED", "CLINIC_SCAN", "COMBO_PLAN", "SETTINGS_PREVIEW", "ROBUSTNESS_PREVIEW",
    "SETTINGS_CREATED", "ROBUSTNESS_CREATED", "CONFIRMED", "STEP_STARTED", "INTERRUPTED",
    "RESUMED", "RETRY_ADMITTED", "CLOSED", "ATTEMPT_RESERVED", "ATTEMPT_SENT", "ATTEMPT_RESULT",
    "HANDOFF_RECORDED", "CORRECTION",
]
EventStatus = Literal[
    "OK", "COMPLETE", "INCOMPLETE", "DRAFT", "CONFIRMED", "RUNNING", "PAUSED", "NEEDS_RECONCILE",
    "SEALED", "CANCELLED", "RESERVED", "SENT", "COMPLETED", "FAILED", "ELIGIBLE", "NEEDS_SIMULATION",
]
ErrorCode = Literal[
    "INVALID_INPUT", "AUTH_REQUIRED", "NOT_FOUND", "REVISION_CONFLICT", "HASH_MISMATCH", "STATE_CONFLICT",
    "CONFIRMATION_REQUIRED", "BASIS_CHANGED", "PREFLIGHT_BLOCKED", "BUDGET_EXHAUSTED", "RATIONALE_REQUIRED",
    "INTERNAL_ERROR",
]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Projection(BaseModel):
    # Only declared fields from the local service projections enter the API.
    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)


class AlphaRef(RequestModel):
    kind: Literal["ALPHA"]
    id: SourceId


class NestedCandidateRef(RequestModel):
    kind: Literal["CLINIC_PROPOSAL", "COMBO_CHILD", "SETTINGS_RESULT"]
    id: UUID
    candidate_id: SourceId


CandidateRef = Annotated[AlphaRef | NestedCandidateRef, Field(discriminator="kind")]


class LineageRef(RequestModel):
    kind: Literal["LINEAGE"]
    id: SourceId


class CalendarRef(RequestModel):
    kind: Literal["CALENDAR"]
    id: SourceId


class SourceEvidenceRef(RequestModel):
    kind: Literal[
        "FIELD_CATALOG", "CATALOG_FIELD", "FIELD_AVAILABILITY", "SIM_RESULT", "SIMULATION_RESULT", "CHECK_BUNDLE", "ALPHA",
    ]
    id: SourceId


class ResourceEvidenceRef(RequestModel):
    kind: Literal["PREFLIGHT_RUN", "STAGING_ITEM", "CLINIC_SCAN", "COMBO_PLAN", "SETTINGS_STUDY", "ROBUSTNESS_AUDIT"]
    id: UUID


EvidenceRef = Annotated[SourceEvidenceRef | ResourceEvidenceRef, Field(discriminator="kind")]


class Period(RequestModel):
    start: UtcTime = Field(alias="from")
    end: UtcTime = Field(alias="to")
    calendar_ref: CalendarRef | SourceId

    @model_validator(mode="after")
    def ordered_bounds(self):
        if self.start >= self.end:
            raise ValueError("Expected an ordered half-open period.")
        return self


class RegionQuery(RequestModel):
    region: Region


class PageQuery(RegionQuery):
    limit: Limit = 50
    offset: Offset = 0


class ClinicQuery(PageQuery):
    status: Completion = Field(default=None)


class ComboQuery(ClinicQuery):
    cycle_id: UUID = Field(default=None)
    kind: ComboKind = Field(default=None)


class StudyQuery(PageQuery):
    status: LifecycleStatus = Field(default=None)


class AuditQuery(StudyQuery):
    fingerprint: Digest = Field(default=None)
    verdict: Verdict = Field(default=None)


class HistoryFilters(RegionQuery):
    event_type: EventType = Field(default=None)
    status: EventStatus = Field(default=None)
    start: UtcTime = Field(default=None, alias="from")
    end: UtcTime = Field(default=None, alias="to")

    @model_validator(mode="after")
    def ordered_bounds(self):
        if self.start is not None and self.end is not None and self.start >= self.end:
            raise ValueError("Expected an ordered half-open period.")
        return self


class HistoryQuery(HistoryFilters):
    cursor: Bookmark = Field(default=None)
    limit: Limit = 50


class HistoryExportQuery(HistoryFilters):
    format: Literal["csv", "json"]
    watermark: Bookmark


class Command(RequestModel):
    request_id: UUID
    region: Region
    expected_revision: Count


class PolicyChanges(RequestModel):
    near_miss_sharpe: Number = Field(default=None)
    near_miss_fitness: Number = Field(default=None)
    crowded_count: PositiveInt = Field(default=None)
    dead_zone_min_pairs: PositiveInt = Field(default=None)
    dead_zone_sharpe: Number = Field(default=None)
    anti_monopoly_temperature: PositiveNumber = Field(default=None)
    max_field_samples: Count = Field(default=None)
    hump_min: PositiveNumber | None = None
    max_parent_rho: Correlation = Field(default=None)
    max_lineages_per_companion: PositiveInt = Field(default=None)
    settings_send_cap: SettingsCap = Field(default=None)
    robustness_send_cap: RobustnessCap = Field(default=None)
    production_neighbours: StrictBool = Field(default=None)

    @model_validator(mode="after")
    def nonempty(self):
        if not self.model_fields_set:
            raise ValueError("Specify at least one policy change.")
        return self


class PatchPolicy(Command):
    changes: PolicyChanges
    reason: Reason


class FieldGapScan(Command):
    include_low_usage: StrictBool = False


class ComboCommand(Command):
    cycle_id: UUID = Field(default=None)
    weights: Annotated[list[PositiveNumber], Field(min_length=1)] = Field(default=None)
    signs: Annotated[list[Sign], Field(min_length=1, max_length=2)] = Field(default=None)

    @model_validator(mode="after")
    def valid_plan(self):
        if self.weights and len(set(self.weights)) != len(self.weights):
            raise ValueError("Weights must be distinct.")
        if self.signs and (set(self.signs) - {-1, 1} or len(set(self.signs)) != len(self.signs)):
            raise ValueError("Signs must be distinct and equal to -1 or +1.")
        return self


class ComplementaryPlan(ComboCommand):
    kind: Literal["COMPLEMENTARY"]
    parent_ref: AlphaRef
    companion_refs: list[AlphaRef] = Field(default=None)

    @model_validator(mode="after")
    def distinct_alphas(self):
        ids = [self.parent_ref.id, *(ref.id for ref in self.companion_refs or ())]
        if len(set(ids)) != len(ids):
            raise ValueError("Alpha references must be distinct.")
        return self


class CrossLineagePlan(ComboCommand):
    kind: Literal["CROSS_LINEAGE"]
    lineage_refs: Annotated[list[LineageRef], Field(min_length=2, max_length=2)]

    @model_validator(mode="after")
    def distinct_lineages(self):
        if self.lineage_refs[0].id == self.lineage_refs[1].id:
            raise ValueError("Lineage references must be distinct.")
        return self


ComboPlanRequest = Annotated[ComplementaryPlan | CrossLineagePlan, Field(discriminator="kind")]


class SettingsLevels(RequestModel):
    delay: list[Count]
    universe: list[Identifier]
    neutralization: list[Identifier]
    decay: list[Count]
    truncation: list[Annotated[Number, Field(ge=0)]]
    maxTrade: list[Literal["ON", "OFF"] | StrictBool]


class NewPreview(Command):
    candidate_ref: CandidateRef
    holdout_period: Period
    seed: Seed = 0
    allow_none: StrictBool = False


class SettingsPreviewRequest(NewPreview):
    study_period: Period
    mode: StudyMode
    levels: SettingsLevels = Field(default=None)
    objective: Objective = "NET_CALMAR"
    send_cap: SettingsCap = Field(default=None)

    @model_validator(mode="after")
    def valid_configuration(self):
        if self.study_period.start < self.holdout_period.end and self.holdout_period.start < self.study_period.end:
            raise ValueError("Study and holdout periods must be disjoint.")
        if self.mode == "TURNOVER_RESCUE_PRESET":
            if self.levels is not None:
                raise ValueError("The preset uses fixed levels.")
        elif self.levels is None or not all(self.levels.model_dump().values()):
            raise ValueError("Specify levels for all six tunable settings.")
        return self


class RefreshStudy(Command):
    study_id: UUID


class RobustnessPreviewRequest(NewPreview):
    rationales: dict[Identifier, StrictStr] = Field(default=None)
    send_cap: RobustnessCap = Field(default=None)


class RefreshAudit(Command):
    audit_id: UUID


class CreateStudy(Command):
    preview_id: UUID
    preview_hash: Digest


class CreateAudit(CreateStudy):
    rationales: dict[Identifier, StrictStr]


class Confirm(Command):
    preview_id: UUID
    preview_hash: Digest
    approved_send_cap: RobustnessCap
    acknowledged_warning_ids: list[Identifier]


class ConfirmStudy(Confirm):
    approved_send_cap: SettingsCap


class StepCommand(Command):
    confirmation_id: UUID


class RunStep(StepCommand):
    mode: Literal["NEXT", "RECONCILE"]


class RetryTrial(StepCommand):
    trial_id: UUID


class RetryVariants(StepCommand):
    variant_ids: Annotated[list[Digest], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def distinct_variants(self):
        if len(set(self.variant_ids)) != len(self.variant_ids):
            raise ValueError("Variant IDs must be distinct.")
        return self


class RetryAuditStep(RetryVariants):
    mode: Literal["RETRY"]


class CloseAudit(Command):
    reason: Reason


class CloseStudy(CloseAudit):
    action: Literal["SEAL", "CANCEL"]


class Handoff(Command):
    candidate_ref: CandidateRef
    purpose: HandoffPurpose
    audit_id: UUID = Field(default=None)


class Correction(Command):
    reason: Reason
    evidence_ref: EvidenceRef = Field(default=None)


InternalUrl = Annotated[str, StringConstraints(strict=True, pattern=r"^/[^/\\\s][^\\\s]*$")]
TradingInterval = tuple[date, date]
Scalar = StrictStr | StrictBool | Annotated[int, Field(strict=True)] | Number
SettingTuple = tuple[Count, StrictStr, StrictStr, Count, Number, StrictStr]
ContextTuple = tuple[Region, Count, StrictStr]
EntryState = Literal["PENDING", "BLOCKED", "RESERVED", "SENT", "NEEDS_RECONCILE", "COMPLETED", "FAILED", "CANCELLED"]
LinkReasons = dict[Literal["dossier", "staging", "preflight"], Literal[
    "ALPHA_ID_MISSING", "ALPHA_NOT_VERIFIED_AT_RECORDING", "ALPHA_UNAUTHORIZED_OR_UNVERIFIED",
    "TARGET_MISSING", "TARGET_NOT_VERIFIED_AT_RECORDING", "TARGET_UNAUTHORIZED_OR_UNVERIFIED",
]]


class Links(Projection):
    dossier_url: InternalUrl | None
    staging_url: InternalUrl | None
    preflight_url: InternalUrl | None
    link_reasons: LinkReasons


class RescuePreflightReason(Projection):
    code: StrictStr
    message: StrictStr
    evidence: Evidence = Field(default_factory=dict)
    offset: Count | None = None
    end_offset: Count | None = None


class PreflightWarning(RescuePreflightReason):
    id: Digest
    text: StrictStr


class PreflightBasis(Projection):
    run_id: UUID
    candidate_id: Identifier
    status: Literal["PASS", "WARN", "REJECT", "QUARANTINED"]
    eligible: StrictBool
    blocking_checks_complete: StrictBool
    reasons: list[RescuePreflightReason]
    warnings: list[PreflightWarning]
    input_hash: Digest
    decision_hash: Digest


class Policy(Projection):
    region: Region
    revision: Count
    updated_at: UtcTime | None
    near_miss_sharpe: Number
    near_miss_fitness: Number
    crowded_count: PositiveInt
    dead_zone_min_pairs: PositiveInt
    dead_zone_sharpe: Number
    anti_monopoly_temperature: PositiveNumber
    max_field_samples: Count
    hump_min: PositiveNumber | None
    max_parent_rho: Correlation
    max_lineages_per_companion: PositiveInt
    settings_send_cap: SettingsCap
    robustness_send_cap: RobustnessCap
    production_neighbours: StrictBool


class Coverage(Projection):
    source_ids: list[Identifier]
    expected: Count
    verified: Count
    missing: Count
    period: TradingInterval | None
    reasons: list[StrictStr]


class Evaluation(Projection):
    id: UUID
    revision: Literal[1]
    region: Region
    as_of: UtcTime
    created_at: UtcTime
    status: Completion
    policy_revision: Count
    input_hash: Digest
    coverage: Coverage
    brain_calls: Literal[0]


class Gate(Projection):
    code: StrictStr | None
    kind: Literal["QUALITY", "TECHNICAL", "PERMISSION"]
    applicability: Literal["APPLICABLE", "NOT_APPLICABLE", "UNKNOWN"] | None
    verdict: Literal["PASS", "FAIL", "UNKNOWN", "NOT_APPLICABLE"] | None
    observed: Number | None
    threshold: Number | None
    comparator: Comparator | None
    margin: Number | None
    reason: StrictStr | None
    evidence: list[Evidence]


class TurnoverTrap(Projection):
    recomputed_fitness: Number | None
    floor_fitness: Number | None
    target_fitness: Number | None
    target_max_turnover: Number | None
    turnover_reduction: Number | None
    comparator: Comparator | None
    strict_target: StrictBool
    rescuable: StrictBool
    assumptions: list[StrictStr]
    reason: StrictStr | None


class SuggestionChange(Projection):
    value: Scalar
    expression: StrictStr
    settings: Evidence


class RescueSuggestion(Projection):
    parameter: Literal["decay", "truncation", "neutralization", "hump"]
    current: Scalar | None
    change: SuggestionChange | None
    reason: StrictStr | None


class NearMissRow(Projection):
    alpha_id: SourceId
    expression: StrictStr
    settings: Evidence
    eligibility: Literal["NEAR_MISS", "INELIGIBLE"]
    sharpe: Number | None
    fitness: Number | None
    failed_gate_count: Count
    gates: list[Gate]
    turnover_trap: TurnoverTrap | None
    suggestions: list[RescueSuggestion]
    reasons: list[StrictStr]
    links: Links


class Proposal(Projection):
    id: Digest
    expression: StrictStr | None
    settings: Evidence | None
    alpha_refs: list[SourceId] = Field(default_factory=list)
    status: Literal["ELIGIBLE", "REFERENCE"]
    preflight: PreflightBasis | None
    reasons: list[StrictStr]
    links: Links


class FieldProposal(Proposal):
    field_id: Identifier
    template_ref: Identifier | None


class NegationPair(Projection):
    id: Digest
    pos_alpha_ids: list[SourceId]
    neg_alpha_ids: list[SourceId]
    pos_sharpe: Number | None
    neg_sharpe: Number | None
    gap: Number | None
    settings: Evidence
    period: TradingInterval
    status: Literal["OK", "UNKNOWN"]
    reasons: list[StrictStr]


class UnresolvedPair(Projection):
    alpha_id: SourceId | None
    reason: StrictStr


class NegationField(Projection):
    id: Identifier
    valid_pair_count: Count
    pairs: list[NegationPair]
    unresolved: list[UnresolvedPair]
    negation_dominant: StrictBool | None
    dead_zone: StrictBool | None
    reasons: list[StrictStr]


class FieldUsage(Projection):
    id: Identifier
    group: Identifier
    uses: Count
    usage_status: Literal["VERIFIED", "LOWER_BOUND"]
    crowded: StrictBool | None
    saturated: StrictBool | None
    dead_zone: StrictBool | None
    weight: Number | None
    reasons: list[StrictStr]
    provenance: list[tuple[SourceId, Literal["SUBMITTED", "OS"]]]


class Ratio(Projection):
    numerator: Count | None
    denominator: Count
    value: Annotated[Number, Field(ge=0, le=1)] | None
    status: Literal["OK", "UNKNOWN"]
    reason: StrictStr | None


class FieldGroup(Projection):
    id: Identifier
    used: Count
    unused: Count | None
    total: Count
    coverage: Ratio
    gap: Ratio


class Weighting(Projection):
    cohort: list[Identifier]
    temperature: PositiveNumber
    include_low_usage: StrictBool


class NearMissResults(Projection):
    rows: list[NearMissRow]


class NegationResults(Projection):
    fields: list[NegationField]
    proposals: list[Proposal]
    unresolved: list[UnresolvedPair]


class FieldGapResults(Projection):
    fields: list[FieldUsage]
    groups: list[FieldGroup]
    gini: Number | None
    gini_reason: StrictStr | None
    portfolio_status: Literal["COMPLETE", "VERIFIED_EMPTY", "INCOMPLETE"]
    reasons: list[StrictStr]
    weighting: Weighting
    sample_cap: Count
    proposal_count: Count
    proposals: list[FieldProposal]


class NearMissCounts(Projection):
    alpha_count: Count
    near_miss_count: Count


class ProposalCounts(Projection):
    field_count: Count
    proposal_count: Count


class NearMissSummary(Evaluation):
    kind: Literal["NEAR_MISS"]
    summary: NearMissCounts


class NegationSummary(Evaluation):
    kind: Literal["NEGATION"]
    summary: ProposalCounts


class FieldGapSummary(Evaluation):
    kind: Literal["FIELD_GAP"]
    summary: ProposalCounts


class NearMissScan(NearMissSummary):
    results: NearMissResults


class NegationScan(NegationSummary):
    results: NegationResults


class FieldGapScanResult(FieldGapSummary):
    results: FieldGapResults


ClinicSummary = Annotated[NearMissSummary | NegationSummary | FieldGapSummary, Field(discriminator="kind")]
ClinicScan = Annotated[NearMissScan | NegationScan | FieldGapScanResult, Field(discriminator="kind")]


class ComboCaps(Projection):
    max_lineages_per_companion: PositiveInt
    max_parent_rho: Correlation
    max_merges_per_cycle: PositiveInt
    max_merge_terms: PositiveInt


class ComboLimits(Projection):
    current: ComboCaps
    frozen: ComboCaps
    effective: ComboCaps
    selected_before: Count
    selected_in_plan: Count
    selected_count: Count


class ComboCycle(Projection):
    id: UUID
    region: Region
    revision: PositiveInt
    created_at: UtcTime
    updated_at: UtcTime
    policy_revision: Count
    limits: ComboCaps
    selected_count: Count


class OsSnapshot(Projection):
    id: UUID | None = None
    source: StrictStr | None = None
    as_of: UtcTime | None = None
    expires_at: UtcTime | None = None
    coverage: Evidence | None = None
    status: Literal["COMPLETE", "VERIFIED_EMPTY", "PARTIAL", "EXPIRED", "MISSING"]
    reason: StrictStr | None


class ComboParent(Projection):
    alpha_id: SourceId
    expression: StrictStr | None
    root_id: SourceId | None
    grade: StrictStr | None
    grade_verified: StrictBool | None
    fitness: Number | None
    sharpe: Number | None
    role: Literal["LEADING", "COMPANION"]


class CurvePoint(Projection):
    previous_date: date
    current_date: date
    increment: Number


class ComboComparator(Projection):
    kind: Literal["OS", "OTHER_LINEAGE", "CYCLE_CHILD"]
    id: SourceId
    period: TradingInterval | None
    overlap_days: Count
    rho: Correlation | None
    abs_rho: Annotated[Number, Field(ge=0, le=1)] | None
    status: Literal["CLEAR", "VETO", "MISSING", "UNKNOWN"]
    reason: StrictStr | None


class ComboCandidate(Projection):
    id: Digest
    parents: tuple[ComboParent, ComboParent]
    lineages: list[SourceId | None]
    mode: Literal["STANDARDIZED", "WEIGHTED"]
    weight: PositiveNumber
    sign: Sign
    term_counts: list[Count]
    coefficients: tuple[Number, Number] | None
    period: TradingInterval | None
    overlap_days: Count
    raw_rho: Correlation | None
    signed_rho: Correlation | None
    theoretical_sharpe: Number | None
    curve_sharpe: Number | None
    curve: list[CurvePoint]
    returns: Number | None
    turnover: Number | None
    fitness: Number | None
    fitness_delta: Number | None
    turnover_reduction: Number | None
    estimate_label: StrictStr
    assumptions: list[StrictStr]
    target_met: StrictBool | None
    comparators: list[ComboComparator]
    preflight: PreflightBasis | None
    expression: StrictStr | None
    settings: Evidence | None
    selection_rank: PositiveInt
    status: Literal["SELECTED", "REFERENCE", "VETOED", "BLOCKED"]
    reasons: list[StrictStr]
    links: Links


class ComboSummary(Evaluation):
    cycle_id: UUID
    cycle_revision: PositiveInt
    kind: ComboKind
    os_snapshot: OsSnapshot
    limits: ComboLimits
    selected_child_ids: list[Digest]


class ComboPlan(ComboSummary):
    candidates: list[ComboCandidate]


Item = TypeVar("Item")


class ResourcePage(Projection, Generic[Item]):
    items: list[Item]
    next_offset: Count | None


class FieldMetadata(Projection):
    field: Identifier
    status: Literal["VERIFIED", "MISSING", "CONFLICTING"]
    triples: list[ContextTuple]
    evidence: Evidence
    reason: StrictStr | None


class SettingsTuple(Projection):
    tuple_id: Digest
    ordinal: Count
    values: SettingTuple
    settings: Evidence
    preflight: PreflightBasis | None
    reuse_ref: StrictStr | Evidence | None
    status: EntryState | Literal["ELIGIBLE", "REUSE"]
    reasons: list[StrictStr]


class ExcludedTuple(Projection):
    values: SettingTuple
    reason: StrictStr


class TpeObservation(Projection):
    tuple_id: Digest
    score: Number | None


class TpeSelection(Projection):
    tuple_id: Digest
    selection_ordinal: Count
    tuple_ordinal: Count
    observed_completion_prefix: list[TpeObservation]


class TpeRules(Projection):
    startup_scored_completions: Count
    good_fraction: Number
    smoothing: StrictStr
    tie_break: StrictStr
    acquisition: StrictStr


class Preview(Projection):
    preview_id: UUID
    preview_hash: Digest
    region: Region
    expression: StrictStr
    base_settings: Evidence
    fingerprint: Digest
    holdout_period: Period
    seed: Seed
    reuse_count: Count
    can_confirm: StrictBool
    blockers: list[StrictStr]
    warnings: list[PreflightWarning]
    policy_revision: Count
    allowed_operations: list[Operation]
    brain_calls: Literal[0]
    subject_revision: PositiveInt = Field(default=None)


class SettingsPreview(Preview):
    study_period: Period
    mode: StudyMode
    objective: Objective
    status: Literal["VERIFIED", "UNKNOWN", "EMPTY"]
    contexts: list[ContextTuple]
    field_metadata: list[FieldMetadata]
    levels: SettingsLevels
    tuples: list[SettingsTuple]
    excluded: list[ExcludedTuple]
    planned_order: list[Digest] | None
    max_new_sends: SettingsCap
    required_new_sends: Count | None
    send_cap: SettingsCap
    selector_version: PositiveInt = Field(default=None)
    selection_rules: TpeRules = Field(default=None)
    chosen_prefix: list[TpeSelection] = Field(default_factory=list)


VariantKind = Literal[
    "BASELINE", "NEIGHBOUR", "OTHER_NEUTRALIZATION", "LAG1", "FLIP", "GATE_INVERSION", "FILTER_REMOVAL",
]
VariantState = EntryState | Literal["REUSED", "EXCLUDED", "UNKNOWN"]


class RobustnessParameter(Projection):
    id: Identifier
    role: Literal["constant", "threshold", "window", "decay", "truncation", "neutralization", "maxTrade"]
    token_start: Count | None
    token_end: Count | None
    original_value: Scalar | None
    domain: Evidence
    rationale_required: StrictBool
    rationale_status: Literal["MISSING", "SHORT", "VALID"]
    reason: StrictStr | None


class VariantChange(Projection):
    parameter_id: Identifier = Field(default=None)
    token_start: Count | None
    token_end: Count | None
    before: Scalar | None
    after: Scalar | None


class Attempt(Projection):
    id: UUID
    ordinal: PositiveInt
    state: EntryState
    charged: StrictBool
    reserved_at: UtcTime
    sent_at: UtcTime | None
    disposition: StrictStr = Field(default=None)


class Variant(Projection):
    variant_id: Digest | None
    parameter_id: Identifier | None
    kind: VariantKind
    expression: StrictStr
    settings: Evidence
    changes: list[VariantChange]
    obligation_ids: list[Identifier]
    preflight: PreflightBasis | None
    reuse_ref: StrictStr | Evidence | None
    state: VariantState
    reasons: list[StrictStr]
    reason: StrictStr | None = None
    attempts: list[Attempt] = Field(default_factory=list)


class Obligation(Projection):
    id: Identifier
    kind: VariantKind
    parameter_id: Identifier | None
    variant_id: Digest | None
    state: VariantState
    reason: StrictStr | None
    change: VariantChange | None


class RationaleValidation(Projection):
    valid: StrictBool
    missing_param_ids: list[Identifier]
    short_param_ids: list[Identifier]
    unknown_param_ids: list[Identifier]
    fingerprint: Digest
    reason: Literal["RATIONALE_FINGERPRINT_MISMATCH", "UNKNOWN_PARAMETER_ID", "RATIONALE_REQUIRED"] | None


class RobustnessPreview(Preview):
    parameters: list[RobustnessParameter]
    variants: list[Variant]
    obligations: list[Obligation]
    rationale_validation: RationaleValidation
    batch_limit: Literal[8]
    required_new_sends: Count
    send_cap: RobustnessCap


class Confirmation(Projection):
    confirmation_id: UUID
    confirmation_hash: Digest
    confirmed_at: UtcTime
    expires_at: UtcTime
    approved_send_cap: RobustnessCap
    allowed_operations: list[Operation]


class Budget(Projection):
    cap: RobustnessCap
    used: RobustnessCap
    remaining: RobustnessCap


class Step(Projection):
    operation_id: UUID
    mode: StepMode
    planned_item_ids: list[Digest]
    status: Literal["ADMITTED", "RUNNING", "DONE", "PAUSED", "NEEDS_RECONCILE"]
    reason: StrictStr | None


class StepReceipt(Projection):
    operation_id: UUID
    subject_id: UUID
    region: Region
    admitted_revision: PositiveInt
    mode: StepMode
    planned_item_ids: list[Digest]
    status: Literal["ADMITTED"]
    brain_calls: Literal[0]


class Progress(Projection):
    PENDING: Count
    BLOCKED: Count
    COMPLETED: Count
    FAILED: Count
    CANCELLED: Count
    RESERVED: Count
    SENT: Count
    NEEDS_RECONCILE: Count


class Lifecycle(Projection):
    id: UUID
    region: Region
    revision: PositiveInt
    created_at: UtcTime
    updated_at: UtcTime
    sealed_at: UtcTime | None
    status: LifecycleStatus
    fingerprint: Digest
    expression: StrictStr
    base_settings: Evidence
    preview_id: UUID
    preview_hash: Digest
    confirmation: Confirmation | None
    budget: Budget
    step: Step | None
    progress: Progress
    reasons: list[StrictStr]
    links: Links
    seed: Seed
    holdout_period: Period


class Trial(Projection):
    trial_id: UUID
    tuple_id: Digest
    selection_ordinal: Count
    state: EntryState
    reused: StrictBool
    source: StrictStr | Evidence | None
    score: Number | None
    reason: StrictStr | None
    attempts: list[Attempt]


class Rank(Projection):
    trial_id: UUID
    tuple_id: Digest
    score: Number
    rank: PositiveInt


class SettingsStudySummary(Lifecycle):
    mode: StudyMode
    objective: Objective
    study_period: Period


class SettingsStudy(SettingsStudySummary):
    tuples: list[SettingsTuple]
    trials: list[Trial]
    ranking: list[Rank]
    chosen_prefix: list[TpeSelection]


class AuditRule(Projection):
    code: Literal[
        "BASELINE", "NEIGHBOUR_SPIKE", "MEDIUM_SHARPE_RATIO", "GATE_INVERSION", "FILTER_REMOVAL", "FLIP",
        "LAG1", "OTHER_NEUTRALIZATION", "DROP_YEAR", "HALF_SAMPLE", "BOOTSTRAP", "PRODUCTION_NEIGHBOUR",
    ]
    obligation_id: Identifier | None
    parameter_id: Identifier | None
    variant_ids: list[Digest]
    status: Literal["PASS", "FAIL", "INCOMPLETE", "NOT_APPLICABLE"]
    observed: Number | None
    comparator: Comparator
    threshold: Number
    coverage: Evidence
    reason: StrictStr | None
    evidence: Evidence
    provisional: StrictBool = False


class AuditSummary(Lifecycle):
    verdict: Verdict | None
    expires_at: UtcTime | None
    valid_for_handoff: StrictBool


class RobustnessAudit(AuditSummary):
    rationales: dict[Identifier, StrictStr]
    variants: list[Variant]
    obligations: list[Obligation]
    rules: list[AuditRule]


class HistoryEvent(Projection):
    id: UUID
    occurred_at: UtcTime
    region: Region
    alpha_id: SourceId | None
    actor_id: Identifier
    source: Literal["UI", "SERVICE", "EXECUTOR"]
    event_type: EventType
    status: EventStatus
    reason: StrictStr
    evidence: Evidence
    clinic_scan_id: UUID | None
    combo_plan_id: UUID | None
    study_id: UUID | None
    audit_id: UUID | None
    operation_id: UUID | None
    attempt_id: UUID | None
    preflight_run_id: UUID | None
    corrected_event_id: UUID | None
    dossier_url: InternalUrl | None
    staging_url: InternalUrl | None
    preflight_url: InternalUrl | None
    link_reasons: LinkReasons


class HistoryExport(Projection):
    items: list[HistoryEvent]


class HistoryPage(HistoryExport):
    next_cursor: Bookmark | None
    watermark: Bookmark


class ValidationIssue(Projection):
    location: list[Literal["body", "query", "path", "header", "cookie"]]
    type: StrictStr


class ErrorDetails(Projection):
    issues: list[ValidationIssue] = Field(default_factory=list)
    current_revision: Count = Field(default=None)
    refresh_required: StrictBool = Field(default=None)
    parameter_ids: list[Identifier] = Field(default_factory=list)
    required_warning_ids: list[Digest] = Field(default_factory=list)
    preflight: PreflightBasis | None = None


class Error(Projection):
    code: ErrorCode
    message: StrictStr
    details: ErrorDetails


class RescueTunerErrorResponse(Projection):
    error: Error
