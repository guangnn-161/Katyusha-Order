"""HTTP request and response contracts for the offline Quality Guards API."""

import re
from datetime import datetime, timezone
from math import isfinite
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, FiniteFloat,
    PlainSerializer, StrictBool, StringConstraints, WithJsonSchema, model_validator,
)

Region = Annotated[str, StringConstraints(to_upper=True, pattern=r"^[A-Za-z]{3}$")]
AlphaId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"\S")]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Count = Annotated[int, Field(strict=True, ge=0)]
Revision = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
PositiveInt = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Number = Annotated[FiniteFloat, Field(strict=True)]
Similarity = Annotated[Number, Field(ge=0, le=1)]
Seed = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
Bookmark = Annotated[str, StringConstraints(min_length=1, max_length=2048, pattern=r"^[A-Za-z0-9_-]+$")]
def _validate_json_data(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError("Non-finite numbers are not valid JSON.")
        return value
    if isinstance(value, list):
        return [_validate_json_data(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _validate_json_data(v) for k, v in value.items()}
    raise ValueError("Unsupported JSON evidence value.")


JsonData = Annotated[
    Any,
    BeforeValidator(_validate_json_data),
    WithJsonSchema({}, mode="validation"),
    WithJsonSchema({}, mode="serialization"),
]
Evidence = dict[str, JsonData]


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value,
    ):
        raise ValueError("Use an ISO 8601 timestamp with a UTC offset.")
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("The UTC timestamp is outside the supported range.") from exc


UtcTime = Annotated[
    AwareDatetime, BeforeValidator(_timestamp, json_schema_input_type=AwareDatetime),
    PlainSerializer(lambda value: value.isoformat(timespec="microseconds").replace("+00:00", "Z"), return_type=str),
    WithJsonSchema({"type": "string", "format": "date-time"}, mode="serialization"),
]

DeadCoreStatus = Literal["ACTIVE", "RELEASED", "EXPIRED"]
FieldScope = Literal["SESSION", "PERSISTENT"]
FieldStatus = Literal["ACTIVE", "RELEASED"]
FieldReason = Literal["MISSING_DATA", "LOW_COVERAGE", "INACCESSIBLE", "REPEATED_FIELD_FAILURE"]
CorpusKind = Literal["ACTIVE", "STAGED", "CANDIDATE", "BATCH"]
PreflightVerdict = Literal["PASS", "WARN", "REJECT", "QUARANTINED"]
DirectionKind = Literal["BATCH", "CAMPAIGN", "DATASET", "ALPHA_FAMILY"]
RadarSignal = Literal["GREEN", "YELLOW", "RED", "DEAD"]
ReportKind = Literal["IS_LADDER", "FAILURE_TAXONOMY"]
FailureBucket = Literal["RESEARCH_HYPOTHESIS", "PLATFORM_PERMISSION_RULE", "TECHNICAL_NOISE", "UNCLASSIFIED"]
EventType = Literal[
    "POLICY_CHANGED", "PREFLIGHT_RUN", "EXPR_FINDING", "DEAD_CORE_ATTEMPT", "DEAD_CORE_BANNED",
    "DEAD_CORE_EXTENDED", "DEAD_CORE_RELEASED", "DEAD_CORE_EXPIRED", "FIELD_ADDED", "FIELD_RELEASED",
    "FIELD_EXPIRED", "FIELD_OVERRIDDEN", "FIELD_OVERRIDE_ENDED", "RADAR_SNAPSHOT", "IS_LADDER",
    "FAILURE_TAXONOMY", "FAILURE_CLASSIFIED", "CORRECTION",
]
EventStatus = Literal[
    "OK", "PASS", "WARN", "REJECT", "QUARANTINED", "STRICT_REJECT", "ACTIVE", "RELEASED", "EXPIRED",
    "GREEN", "YELLOW", "RED", "DEAD", "FAIL", "NOT_EVALUATED", "RESEARCH_HYPOTHESIS",
    "PLATFORM_PERMISSION_RULE", "TECHNICAL_NOISE", "UNCLASSIFIED",
]
ErrorCode = Literal[
    "INVALID_INPUT", "AUTH_REQUIRED", "NOT_FOUND", "REVISION_CONFLICT", "STATE_CONFLICT",
    "HASH_MISMATCH", "INTERNAL_ERROR",
]
ExportFormat = Literal["csv", "json"]
CSV_MEDIA_TYPE = "text/csv; charset=utf-8"


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class EvidenceRef(RequestModel):
    kind: Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")]
    id: Identifier


class CandidateRef(RequestModel):
    kind: Literal["ACTIVE", "STAGED", "CANDIDATE"]
    id: Identifier


class RegionQuery(RequestModel):
    region: Region


class OptionalRegionQuery(RequestModel):
    region: Region | None = None


class DeadCoreQuery(RegionQuery):
    status: DeadCoreStatus | None = None


class FieldBlacklistQuery(RegionQuery):
    scope: FieldScope | None = None
    status: FieldStatus | None = None
    field_name: Identifier | None = None


class RadarQuery(RegionQuery):
    direction_kind: DirectionKind | None = None
    direction_key: Identifier | None = None


class DiagnosticQuery(OptionalRegionQuery):
    report_kind: ReportKind | None = None
    alpha_id: AlphaId | None = None


class HistoryFilters(OptionalRegionQuery):
    event_type: EventType | None = None
    status: EventStatus | None = None
    alpha_id: AlphaId | None = None
    from_ts: UtcTime | None = Field(default=None, alias="from")
    to_ts: UtcTime | None = Field(default=None, alias="to")


class HistoryQuery(HistoryFilters):
    cursor: Bookmark | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class HistoryExportQuery(HistoryFilters):
    format: ExportFormat
    watermark: Bookmark | None = None


class ChangeRequest(RequestModel):
    expected_revision: Revision
    reason: Reason


class ExpiryChangeRequest(ChangeRequest):
    expires_at: UtcTime


class PolicyPatchRequest(ChangeRequest):
    region: Region
    strict_self_ratio: StrictBool = Field(default=None)
    dedup_similarity_threshold: Similarity = Field(default=None)
    dead_core_ttl_hours: PositiveInt = Field(default=None)
    dead_core_exhaustion_threshold: PositiveInt = Field(default=None)
    radar_sharpe_threshold: Number = Field(default=None)

    @model_validator(mode="after")
    def require_change(self):
        if not self.model_fields_set - {"region", "expected_revision", "reason"}:
            raise ValueError("Specify at least one policy change.")
        return self


class DeadCoreBanRequest(ChangeRequest):
    region: Region
    core_hash: Digest
    ttl_hours: PositiveInt = Field(default=None)


class FieldAddRequest(ChangeRequest):
    region: Region
    field_name: Identifier
    scope: FieldScope
    reason_code: FieldReason
    evidence_ref: EvidenceRef
    expires_at: UtcTime = Field(default=None)


class SettingsOptions(BaseModel):
    instrument: Identifier = Field(default=None)
    region: Region = Field(default=None)
    universe: Identifier = Field(default=None)
    delay: Count = Field(default=None)
    neutralization: Identifier = Field(default=None)
    decay: Count = Field(default=None)
    truncation: Number = Field(default=None)
    test_period: Identifier = Field(default=None)
    pasteurization: Identifier = Field(default=None)
    unit_handling: Identifier = Field(default=None)
    nan_handling: Identifier = Field(default=None)
    max_trade: Identifier = Field(default=None)
    visualization: StrictBool = Field(default=None)
    language: Identifier = Field(default=None)
    engine_version: Identifier = Field(default=None)
    simulation_version: Identifier = Field(default=None)


class SimulationSettings(SettingsOptions, RequestModel):
    # Expose both supported 021 spellings in the body schema and let the service
    # normalize them when it resolves the result-affecting context.
    instrument: Identifier = Field(default=None)
    instrumentType: Identifier = Field(default=None)
    test_period: Identifier = Field(default=None)
    testPeriod: Identifier = Field(default=None)
    unit_handling: Identifier = Field(default=None)
    unitHandling: Identifier = Field(default=None)
    nan_handling: Identifier = Field(default=None)
    nanHandling: Identifier = Field(default=None)
    max_trade: Identifier = Field(default=None)
    maxTrade: Identifier = Field(default=None)

    @model_validator(mode="after")
    def admit_one_spelling(self):
        for canonical, alias in (
            ("instrument", "instrumentType"), ("test_period", "testPeriod"), ("unit_handling", "unitHandling"),
            ("nan_handling", "nanHandling"), ("max_trade", "maxTrade"),
        ):
            if {canonical, alias} <= self.model_fields_set:
                raise ValueError("Use one spelling for each simulation setting.")
        return self


class PreflightCandidate(RequestModel):
    candidate_id: Identifier
    expression: str
    settings: SimulationSettings
    planned_slot_id: Identifier = Field(default=None)
    candidate_ref: CandidateRef = Field(default=None)


class EvaluationRequest(RequestModel):
    request_id: UUID


class PreflightRequest(EvaluationRequest):
    region: Region
    candidates: Annotated[list[PreflightCandidate], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_batch(self):
        if len({row.candidate_id for row in self.candidates}) != len(self.candidates):
            raise ValueError("Candidate IDs must be distinct.")
        if any(row.settings.region not in (None, self.region) for row in self.candidates):
            raise ValueError("Candidate settings region must match the preflight region.")
        return self


class ObservationRequest(RequestModel):
    evidence_ref: EvidenceRef


class PassCountsRequest(RequestModel):
    # Signed integers retain invalid counts as evidence for the pass-rate pillar.
    passed: Annotated[int, Field(strict=True)] | None = None
    total: Annotated[int, Field(strict=True)] | None = None
    evidence_ref: EvidenceRef = Field(default=None)


def _check_distinct(refs: list[EvidenceRef]) -> None:
    if len({(ref.kind, ref.id) for ref in refs}) != len(refs):
        raise ValueError("Evidence references must be distinct.")


class RadarRequest(EvaluationRequest):
    region: Region
    direction_kind: DirectionKind
    direction_key: Identifier
    as_of: UtcTime
    observations: Annotated[list[ObservationRequest], Field(min_length=1)]
    pass_counts: PassCountsRequest = Field(default=None)
    attempted_expression_refs: list[EvidenceRef] = Field(default_factory=list)
    previous_observations: list[ObservationRequest] = Field(default_factory=list)
    round_refs: list[EvidenceRef] = Field(default_factory=list)
    seed: Seed = 0

    @model_validator(mode="after")
    def check_samples(self):
        for sample in (self.observations, self.previous_observations):
            _check_distinct([item.evidence_ref for item in sample])
        return self


class IsLadderRequest(EvaluationRequest):
    region: Region
    evidence_ref: EvidenceRef
    alpha_id: AlphaId = Field(default=None)


class FailureRequest(EvaluationRequest):
    evidence_refs: Annotated[list[EvidenceRef], Field(min_length=1)]
    region: Region = Field(default=None)
    alpha_id: AlphaId = Field(default=None)

    @model_validator(mode="after")
    def check_refs(self):
        _check_distinct(self.evidence_refs)
        return self


class CorrectionRequest(RequestModel):
    reason: Reason
    evidence_ref: EvidenceRef = Field(default=None)


class ValidationIssue(BaseModel):
    location: list[str | int]
    type: str


class ErrorDetails(BaseModel):
    issues: list[ValidationIssue] | None = None
    current_revision: Revision | None = None


class QualityGuardsErrorBody(BaseModel):
    code: ErrorCode
    message: str
    details: ErrorDetails


class QualityGuardsErrorResponse(BaseModel):
    error: QualityGuardsErrorBody


class QualityPolicy(BaseModel):
    region: Region
    strict_self_ratio: bool
    dedup_similarity_threshold: Similarity
    dead_core_ttl_hours: PositiveInt
    dead_core_exhaustion_threshold: PositiveInt
    radar_sharpe_threshold: Number
    revision: Revision
    updated_at: UtcTime | None


class DeadCoreItem(BaseModel):
    id: UUID
    region: Region
    core_hash: Digest
    core_preview: str
    status: DeadCoreStatus
    attempt_count: Count
    reason: str
    source: str
    activated_at: UtcTime | None
    expires_at: UtcTime | None
    ended_at: UtcTime | None
    updated_at: UtcTime
    revision: Revision


class DeadCoreList(BaseModel):
    items: list[DeadCoreItem]


class EvidenceProvenance(BaseModel):
    reference: EvidenceRef | None = None
    source: str | None = None
    as_of: UtcTime | None = None
    original_verdict: str | None = None
    region: Region | None = None
    alpha_id: AlphaId | None = None
    settings: Evidence | None = None
    verified: bool | None = None


InvalidSample = Literal["NULL", "NAN", "POS_INF", "NEG_INF", "INVALID"]


class InvalidObservation(BaseModel):
    kind: InvalidSample


class FiniteObservation(BaseModel):
    kind: Literal["FINITE"]
    value: Number


Observation = FiniteObservation | InvalidObservation


class FieldHealthEvidence(EvidenceProvenance):
    field_name: str
    criteria_version: int
    coverage: Number | InvalidObservation | None
    repeated_failures: int | None
    attributed: bool
    reason_code: FieldReason


class FieldOverride(BaseModel):
    entry_id: UUID
    starts_at: UtcTime
    expires_at: UtcTime
    reason: str
    source: str
    effective: bool


class FieldItem(BaseModel):
    id: UUID
    region: Region
    field_name: str
    scope: FieldScope
    status: FieldStatus
    reason_code: FieldReason
    reason: str
    source: str
    evidence: FieldHealthEvidence
    blocked_at: UtcTime
    expires_at: UtcTime | None
    released_at: UtcTime | None
    updated_at: UtcTime
    revision: Revision
    effective_blocked: bool
    override: FieldOverride | None


class FieldList(BaseModel):
    items: list[FieldItem]


class CoverageVersions(BaseModel):
    grammar: int
    identifiers: int
    operators: int
    field_catalog: Digest
    settings: int
    field_health: int


class CorpusCoverage(BaseModel):
    scope: Literal["ACCOUNT"]
    scanned: Count
    eligible: Count
    unparsed: Count
    versions: CoverageVersions


class PreflightCounts(BaseModel):
    PASS: Count
    WARN: Count
    REJECT: Count
    QUARANTINED: Count


class PreflightReason(BaseModel):
    code: str
    message: str
    offset: Count | None
    end_offset: Count | None
    evidence: Evidence


class ExpressionFinding(PreflightReason):
    severity: Literal["STRICT_REJECT", "WARN"]


class CoverageGap(BaseModel):
    kind: Literal["operator", "field", "argument", "signature", "group"]
    symbol: str
    span_start: Count
    span_end: Count
    reason: str


class ExpressionDetail(BaseModel):
    verdict: Literal["STRICT_REJECT", "WARN", "PASS"]
    findings: list[ExpressionFinding]
    coverage_gaps: list[CoverageGap]
    not_evaluated: list[str]
    policy: QualityPolicy


class FieldDetail(BaseModel):
    datafields: list[str]
    matched_entries: list[FieldItem]
    active_overrides: list[FieldOverride]
    unresolved_fields: list[CoverageGap]


class DeadCoreDetail(BaseModel):
    core_hash: Digest
    entry: DeadCoreItem | None


class ExactMatch(BaseModel):
    id: Identifier
    corpus_kind: CorpusKind
    region: Region
    context_match: Literal["SAME", "DIFFERENT", "UNKNOWN"]


class StructuralMatch(ExactMatch):
    score: Similarity


class DedupDetail(BaseModel):
    exact_matches: list[ExactMatch]
    highest_similarity: StructuralMatch | None
    score: Similarity | None
    reason: str | None
    high_similarity: bool
    similarity_threshold: Similarity
    coverage: CorpusCoverage


class PreflightStep[T](BaseModel):
    status: Literal["EVALUATED", "NOT_EVALUATED"]
    reason: str | None
    detail: T | None


class ExpressionStep(PreflightStep[ExpressionDetail]):
    step: Literal["EXPRESSION_GUARD"]


class FieldStep(PreflightStep[FieldDetail]):
    step: Literal["FIELD_BLACKLIST"]


class DeadCoreStep(PreflightStep[DeadCoreDetail]):
    step: Literal["DEAD_CORE"]


class DedupStep(PreflightStep[DedupDetail]):
    step: Literal["AST_DEDUP"]


class SettingsContext(BaseModel):
    settings: SettingsOptions
    complete: bool
    unresolved: list[str]


class PreflightResult(BaseModel):
    candidate_id: Identifier
    expression: str
    planned_slot_id: Identifier | None
    status: PreflightVerdict
    canonical_expr_hash: Digest | None
    core_hash: Digest | None
    settings_context: SettingsContext
    reasons: list[PreflightReason]
    warnings: list[PreflightReason]
    steps: tuple[ExpressionStep, FieldStep, DeadCoreStep, DedupStep]


class PreflightRun(BaseModel):
    id: UUID
    region: Region
    created_at: UtcTime
    input_hash: Digest
    policy: QualityPolicy
    coverage: CorpusCoverage
    counts: PreflightCounts
    sim_slots_saved: Count
    saved_slot_ids: list[Identifier]
    brain_calls: Literal[0]
    results: list[PreflightResult]


class PreflightList(BaseModel):
    items: list[PreflightRun]


class DiscardedObservation(BaseModel):
    position: Count
    reason: InvalidSample


class RadarPillars(BaseModel):
    s_ttest: Similarity | None
    s_ceiling: Similarity | None
    s_passrate: Similarity | None
    s_consist: Similarity | None


class RadarMetrics(BaseModel):
    finite_count: Count
    discarded: list[DiscardedObservation]
    mean: Number | None
    sample_sd: Number | None
    max_sharpe: Number | None
    method: Literal["STUDENT_T", "BOOTSTRAP_PERCENTILE", "NOT_EVALUATED"]
    p_value: Number | None
    upper_bound: Number | None
    flat_student_limit: bool
    pass_rate_source: Literal["VERIFIED_CHECKS", "SHARPE_THRESHOLD_PROXY", "UNAVAILABLE"]
    passed: int | None
    total: int | None
    pass_rate_label: str | None
    pillars: RadarPillars
    initial_signal: RadarSignal
    action: str
    reasons: dict[str, str]


class RoundMean(BaseModel):
    as_of: UtcTime | None = None
    round_id: str | int | None = None
    comparable: bool | None = None
    mean: Number | None
    mean_kind: InvalidSample | Literal["FINITE"]


class MannWhitneyComparison(BaseModel):
    u1: Number | None
    n_current: Count
    n_previous: Count
    r: Number | None
    reason: str | None


class SpearmanComparison(BaseModel):
    rho: Number | None
    trend: Literal["CONVERGING", "DIVERGING", "UNCLEAR", "NOT_EVALUATED"]
    rounds: list[RoundMean]
    reason: str | None


class RadarComparison(BaseModel):
    mann_whitney: MannWhitneyComparison
    spearman: SpearmanComparison


OperatorFamily = Literal[
    "time_series", "cross_sectional_group", "math_transform", "conditional_boolean",
    "global_rank_scale", "lag_shift",
]


class OperatorExpression(BaseModel):
    position: Count
    expression: str | None
    parsed: bool
    reason: str | None
    offset: Count | None = None
    family_counts: dict[OperatorFamily, Count]
    unclassified_counts: dict[str, Count]
    occurrences: Count


class OperatorCoverage(BaseModel):
    version: int
    grammar_version: int | None
    attempted_count: Count
    parsed_count: Count
    fully_classified_expression_count: Count
    occurrences: Count
    classified_occurrences: Count
    families: list[OperatorFamily]
    family_counts: dict[OperatorFamily, Count]
    unclassified_operators: list[str]
    unclassified_counts: dict[str, Count]
    expressions: list[OperatorExpression]
    complete: bool


class RadarThresholds(BaseModel):
    sharpe: Number
    significance: Number
    confidence: Number
    green_dsi: Number
    red_dsi: Number
    dead_dsi: Number
    wilson_z: Number


class BootstrapConvention(BaseModel):
    resamples: PositiveInt
    rng: str
    p_value: str
    upper_bound: str


class ObservationProvenance(EvidenceProvenance):
    observation_id: str | int | None = None
    reason: str | None = None


class RoundProvenance(EvidenceProvenance):
    round_id: str | int | None = None
    reason: str | None = None


class AttemptProvenance(EvidenceProvenance):
    attempt_id: str | int | None = None
    reason: str | None = None


class RadarSources(BaseModel):
    observations: list[ObservationProvenance]
    previous_observations: list[ObservationProvenance]
    rounds: list[RoundProvenance]
    attempted_expressions: list[AttemptProvenance]
    pass_counts: EvidenceProvenance | None


class InvalidCount(BaseModel):
    kind: Literal["INVALID_COUNT"]
    observed: Observation


class SavedPassCounts(BaseModel):
    passed: int | InvalidCount | None = None
    total: int | InvalidCount | None = None
    verified: bool | None = None


class RadarInput(BaseModel):
    observations: list[Observation]
    discarded: list[DiscardedObservation]
    pass_counts: SavedPassCounts | None
    previous_observations: list[Observation]
    previous_discarded: list[DiscardedObservation]
    rounds: list[RoundMean]
    operator_coverage: OperatorCoverage
    seed: Seed
    method_version: int
    thresholds: RadarThresholds
    bootstrap: BootstrapConvention
    region: Region
    direction_kind: DirectionKind
    direction_key: Identifier
    as_of: UtcTime | None
    policy_revision: Revision | None
    expressions_complete: bool
    sources: RadarSources


class SampleSizeEvidence(BaseModel):
    finite_count: Count
    minimum_for_inference: Count
    yellow_only_below: Count
    protect_below: Count


class HighCeilingEvidence(BaseModel):
    max_sharpe: Number | None
    threshold: Number


class BimodalityCoefficient(BaseModel):
    value: Number | None
    eligible: bool
    triggered: bool
    reason: str | None
    threshold: Number
    skew: Number | None = None
    excess_kurtosis: Number | None = None
    kurt_adj: Number | None = None


class RadarCluster(BaseModel):
    count: Count
    range: tuple[Number, Number]
    sample_sd: Number | None


class ClusterSplit(BaseModel):
    low: RadarCluster
    high: RadarCluster


class BimodalityGap(BaseModel):
    ratio: Number | None
    eligible: bool
    triggered: bool
    split: ClusterSplit | None
    largest_splits: list[Count]
    reason: str | None
    threshold: Number


class BimodalityEvidence(BaseModel):
    bc: BimodalityCoefficient
    gap: BimodalityGap
    potential_hidden_high_sharpe_cluster: bool


class TrendEvidence(SpearmanComparison):
    threshold: Number


class NarrowSeedsEvidence(BaseModel):
    coverage: OperatorCoverage
    p_value: Number | None
    family_limit: Count
    significance: Number


class RadarGuard[T](BaseModel):
    status: Literal["TRIGGERED", "NOT_TRIGGERED", "NOT_EVALUATED"]
    reason: str
    evidence: T
    constraint: Literal["YELLOW_ONLY", "AT_LEAST_YELLOW", "AT_LEAST_RED"]
    before_signal: RadarSignal
    after_signal: RadarSignal


class SampleSizeGuard(RadarGuard[SampleSizeEvidence]):
    code: Literal["SAMPLE_SIZE"]


class HighCeilingGuard(RadarGuard[HighCeilingEvidence]):
    code: Literal["HIGH_CEILING"]


class BimodalityGuard(RadarGuard[BimodalityEvidence]):
    code: Literal["BIMODALITY"]


class ImprovingTrendGuard(RadarGuard[TrendEvidence]):
    code: Literal["IMPROVING_TREND"]


class NarrowSeedsGuard(RadarGuard[NarrowSeedsEvidence]):
    code: Literal["NARROW_SEEDS"]


class RadarSummary(BaseModel):
    id: UUID
    region: Region
    direction_kind: DirectionKind
    direction_key: Identifier
    as_of: UtcTime
    created_at: UtcTime
    input_hash: Digest
    signal: RadarSignal
    dsi: Similarity | None
    brain_calls: Literal[0]


class RadarSnapshot(RadarSummary):
    input: RadarInput
    metrics: RadarMetrics
    guards: tuple[SampleSizeGuard, HighCeilingGuard, BimodalityGuard, ImprovingTrendGuard, NarrowSeedsGuard]
    comparison: RadarComparison


class RadarList(BaseModel):
    items: list[RadarSummary]


StepNumber = Annotated[int, Field(ge=1, le=9)]
Comparator = Literal["<", "<=", ">", ">="]


class NextRequirement(BaseModel):
    step: StepNumber | None
    status: Literal["FAIL", "NOT_EVALUATED", "COMPLETE"]
    margin: Number | None
    reason: str | None


class LadderSummary(BaseModel):
    first_failed_step: StepNumber | None
    highest_sharpe_grade: Literal["1.00", "0.85", "0.75"] | None
    next_requirement: NextRequirement


class LadderStep(BaseModel):
    step: StepNumber
    key: Literal[
        "max_weight", "self_corr", "sharpe_075", "sharpe_085", "sharpe_100", "fitness",
        "delay1_sharpe", "subuniverse_sharpe", "illiquid_after_cost_sharpe",
    ]
    verdict: Literal["PASS", "FAIL", "CONDITION_INACTIVE", "NOT_EVALUATED"]
    reason_code: Literal[
        "MASKED_AFTER_FAILURE", "CONDITION_FALSE", "CONDITION_UNKNOWN", "MISSING_METRIC",
        "MISSING_REQUIREMENT", "UNVERIFIED_WEIGHT_BANDS", "MISSING_PLATFORM_VERDICT",
        "CONFLICTING_PLATFORM_VERDICT", "WARN_OS", "REQUIREMENT_CLEARED", "REQUIREMENT_FAILED",
    ]
    reason: str
    condition: Literal["ACTIVE", "INACTIVE", "UNKNOWN", "MASKED"]
    observed: JsonData
    threshold: Number | None
    comparator: Comparator | None
    margin: Number | None
    weight_band: Literal["PASS", "WARN_OS", "FAIL_IS"] | None
    remedy: str | None
    source: str | None


class LadderEvidence(BaseModel):
    metrics: Evidence
    weight_bands: Evidence
    sharpe_min: dict[str, JsonData]
    fitness_min: dict[str, JsonData]
    self_corr_max: Number
    subuniverse_rule: Evidence
    source: str | None
    correlation_equivalent: bool
    effective_correlation: JsonData
    provenance: EvidenceProvenance
    reason: str | None = None


class LadderPayload(BaseModel):
    steps: Annotated[list[LadderStep], Field(min_length=9, max_length=9)]
    rule_version: int
    evidence: LadderEvidence


class FailureCounts(BaseModel):
    RESEARCH_HYPOTHESIS: Count
    PLATFORM_PERMISSION_RULE: Count
    TECHNICAL_NOISE: Count
    UNCLASSIFIED: Count


class FailureSummary(BaseModel):
    bucket_counts: FailureCounts


class ClassifiedError(BaseModel):
    error_id: str | int | None
    bucket: FailureBucket
    code: str | None
    reason: str
    source: str | None
    region: Region | None
    alpha_id: AlphaId | None
    original_verdict: str | None
    original_excerpt: Annotated[str, Field(max_length=512)] | None
    truncated: bool
    warning: Literal["Không dùng để nhận định nghiên cứu"] | None


class FactChannelRow(BaseModel):
    check_code: str
    count: Count
    denominator: PositiveInt | None
    source: str
    scope: JsonData
    original_verdict: str | None


class WeakSignalRow(BaseModel):
    check_code: Literal["LOW_SHARPE", "LOW_FITNESS", "LOW_SUB_UNIVERSE_SHARPE"]
    interpretation: Annotated[str, StringConstraints(pattern=r"^[^0-9]*$")]


class TaxonomyProvenance(EvidenceProvenance):
    check_code: str | None = None
    result_id: str | int | None = None
    code: str | int | None = None
    http_status: str | int | None = None
    native_quality_check: bool | None = None
    conflicting: bool | None = None
    denominator: int | None = None
    scope: JsonData = None
    transport_envelope: bool | None = None


class TaxonomyEvidence(BaseModel):
    errors: list[TaxonomyProvenance]
    check_results: list[TaxonomyProvenance]


class FailurePayload(BaseModel):
    errors: list[ClassifiedError]
    fact_channel: list[FactChannelRow]
    weak_signal_channel: list[WeakSignalRow]
    rule_version: int
    evidence: TaxonomyEvidence


class DiagnosticSummary(BaseModel):
    id: UUID
    region: Region | None
    alpha_id: AlphaId | None
    as_of: UtcTime
    created_at: UtcTime
    evidence_hash: Digest


class IsLadderSummary(DiagnosticSummary):
    region: Region
    report_kind: Literal["IS_LADDER"]
    summary: LadderSummary


class FailureTaxonomySummary(DiagnosticSummary):
    report_kind: Literal["FAILURE_TAXONOMY"]
    summary: FailureSummary


class IsLadderReport(IsLadderSummary):
    payload: LadderPayload


class FailureTaxonomyReport(FailureTaxonomySummary):
    payload: FailurePayload


class DiagnosticList(BaseModel):
    items: list[IsLadderSummary | FailureTaxonomySummary]


class HistoryEvent(BaseModel):
    id: UUID
    occurred_at: UtcTime
    region: Region | None
    alpha_id: AlphaId | None
    actor_id: str
    source: str
    event_type: EventType
    status: EventStatus
    reason: str
    evidence: Evidence
    dead_core_id: UUID | None
    field_entry_id: UUID | None
    preflight_run_id: UUID | None
    radar_snapshot_id: UUID | None
    diagnostic_report_id: UUID | None
    corrected_event_id: UUID | None
    dossier_url: str | None


class HistoryExport(BaseModel):
    items: list[HistoryEvent]


class HistoryPage(HistoryExport):
    next_cursor: Bookmark | None
    watermark: Bookmark
