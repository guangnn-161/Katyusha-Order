"""HTTP contracts for the account-scoped Submission Hub."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, StringConstraints,
    field_validator, model_validator,
)

SubmissionTrack = Literal["REGULAR", "POWER_POOL", "ATOM"]
CombinedLabel = Literal["PP+ATOM+REGULAR", "PP+REGULAR", "PP+ATOM", "PURE_PP",
                        "ATOM+REGULAR", "ATOM", "REGULAR", "NONE"]
ReviewBatchStatus = Literal["SEALED", "BLOCKED", "QUEUED", "RUNNING", "VERIFYING", "SUBMITTED",
                            "PARTIAL_SUBMITTED", "NEEDS_RECONCILE", "ABORTED"]
ReceiptStatus = Literal["PENDING", "SENT", "CONFIRMED", "FAILED", "AMBIGUOUS"]
OsPoolStatus = Literal["COMPLETE", "PARTIAL"]
StagingStatus = Literal["STAGED", "SUBMITTED", "REMOVED"]
SnapshotSource = Literal["LIVE", "IMPORT"]
Tier = Literal["EXPERT", "MASTER", "GRANDMASTER"]
Dimension = Literal["operatorCount", "fieldCount", "operatorAvg", "fieldAvg",
                    "communityActivity", "maxSimulationStreak"]
HistoryType = Literal["STAGING_ADD", "STAGING_REMOVE", "DIVERSITY_OVERRIDE", "CLASSIFICATION",
                      "OS_POOL_SYNC", "GENIUS_SNAPSHOT", "REVIEW_PREVIEW", "REVIEW_CONFIRM",
                      "SUBMISSION_RECEIPT"]
HistoryStatus = Literal["OK", "PARTIAL", "BLOCKED", "PENDING", "FAILED", "AMBIGUOUS"]
Pyramid = Literal["pv", "risk", "earnings", "other", "option", "model", "fundamental",
                  "institutions", "analyst", "shortinterest", "insiders", "socialmedia",
                  "news", "sentiment", "macro", "imbalance", "broker"]
ExportView = Literal["staging", "pyramids", "classifications", "history"]
ExportFormat = Literal["json", "csv"]
SubmissionErrorCode = Literal[
    "INVALID_INPUT", "AUTH_REQUIRED", "CAPTCHA_REQUIRED", "NOT_FOUND", "POOL_CHANGED",
    "REVISION_CONFLICT", "BATCH_BLOCKED", "SCOPE_LOCKED", "HASH_MISMATCH",
    "DAILY_QUOTA_EXCEEDED", "SAFETY_CORR_EXCEEDED", "DIVERSITY_OVERRIDE_REQUIRED",
    "CORRELATION_MISSING", "AC10_NATIVE_CHECK_PENDING", "RATE_LIMITED", "AMBIGUOUS_SUBMIT",
    "BRAIN_UNAVAILABLE", "DISPATCH_INTERRUPTED", "INTERNAL_ERROR",
]

Region = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
AlphaId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]+$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Revision = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
Priority = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
Number = Annotated[FiniteFloat, Field(strict=True)]
Evidence = dict[str, object]


def distinct(values):
    if len(set(values)) != len(values):
        raise ValueError("IDs must be distinct.")
    return values


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class RegionFilters(RequestModel):
    region: Region | None = None


class OsPoolFilters(RegionFilters):
    status: OsPoolStatus | None = None


class OsCaptureRequest(RequestModel):
    region: Region
    ttl_hours: PositiveInt = 24


class OsSnapshotSource(RequestModel):
    schema_version: Annotated[Literal[1], Field(description="Snapshot source schema version")]
    kind: Literal["os_pool"]
    account_id: NonBlank
    region: Region
    as_of: AwareDatetime
    ttl_hours: PositiveInt
    status: OsPoolStatus
    alphas_json: list[Evidence]
    pnl_json: dict[str, Evidence]
    coverage_json: Evidence


class OsImportRequest(RequestModel):
    snapshot_hash: Digest
    snapshot: OsSnapshotSource


class LocalCorrRequest(RequestModel):
    snapshot_id: UUID
    alpha_id: AlphaId


class ClassificationEvaluateRequest(RequestModel):
    alpha_id: AlphaId
    snapshot_id: UUID | None = None
    idea_rationale: str | None = None


class ClassificationFilters(RegionFilters):
    alpha_id: AlphaId | None = None
    combined_label: CombinedLabel | None = None


class StagingFilters(RegionFilters):
    status: StagingStatus | None = None
    track: SubmissionTrack | None = None


class StagingAddRequest(RequestModel):
    classification_id: UUID
    track: SubmissionTrack
    priority_order: Priority | None = None
    allow_diversity_override: StrictBool = False
    diversity_override_reason: str | None = None


class StagingUpdateRequest(RequestModel):
    expected_revision: Revision
    priority_order: Priority | None = None
    track: SubmissionTrack | None = None
    classification_id: UUID | None = None
    allow_diversity_override: StrictBool | None = None
    diversity_override_reason: str | None = None

    @model_validator(mode="after")
    def requires_change(self):
        if not self.model_dump(exclude={"expected_revision"}, exclude_none=True):
            raise ValueError("At least one staging change is required.")
        return self


class StagingRemoveRequest(RequestModel):
    expected_revision: Revision
    reason: NonBlank


class StagingReorderEntry(RequestModel):
    item_id: UUID
    expected_revision: Revision
    priority_order: Priority | None = None


class StagingReorderRequest(RequestModel):
    items: Annotated[list[StagingReorderEntry], Field(min_length=1)]

    @field_validator("items")
    @classmethod
    def unique_items(cls, entries):
        distinct([entry.item_id for entry in entries])
        return entries


class ReviewFilters(RegionFilters):
    status: ReviewBatchStatus | None = None


class ReviewPreviewRequest(RequestModel):
    region: Region
    selected_alpha_ids: Annotated[list[AlphaId], Field(min_length=1)]

    @field_validator("selected_alpha_ids")
    @classmethod
    def unique_selection(cls, values):
        return distinct(values)


class ReviewConfirmRequest(RequestModel):
    confirmation_id: NonBlank
    batch_hash: Digest
    pool_hash: Digest


class ReviewReconcileRequest(RequestModel):
    pass


class GeniusFilters(RequestModel):
    quarter_date: date | None = None


class GeniusCaptureRequest(RequestModel):
    quarter_date: date


class GeniusSnapshotSource(GeniusCaptureRequest):
    schema_version: Literal[1]
    kind: Literal["genius_board"]
    account_id: NonBlank
    as_of: AwareDatetime
    board_json: Evidence


class GeniusImportRequest(RequestModel):
    snapshot_hash: Digest
    snapshot: GeniusSnapshotSource


class GainBounds(RequestModel):
    min: Number
    max: Number


class GeniusWhatIfRequest(RequestModel):
    tier: Tier
    changes: Annotated[dict[Dimension, Number], Field(min_length=1)]
    gain_bounds: dict[Dimension, GainBounds] | None = None


class HistoryFilters(RegionFilters):
    event_type: HistoryType | None = None
    status: HistoryStatus | None = None
    alpha_id: AlphaId | None = None
    from_date: date | AwareDatetime | None = Field(None, alias="from")
    to: date | AwareDatetime | None = None


class HistoryQuery(HistoryFilters):
    cursor: str | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class ExportQuery(HistoryFilters):
    format: ExportFormat
    status: HistoryStatus | StagingStatus | None = None
    track: SubmissionTrack | None = None
    combined_label: CombinedLabel | None = None
    watermark: str | None = None


class SubmissionError(BaseModel):
    code: SubmissionErrorCode
    message: str
    details: Evidence


class SubmissionErrorResponse(BaseModel):
    error: SubmissionError


class SubmissionBlocker(BaseModel):
    code: str
    message: str
    alpha_id: AlphaId | None = None
    details: Evidence | None = None


class OsSnapshotMetadata(BaseModel):
    id: UUID
    schema_version: Literal[1]
    kind: Literal["os_pool"]
    region: Region
    as_of: AwareDatetime
    ttl_hours: int
    status: OsPoolStatus
    coverage_json: Evidence
    snapshot_hash: Digest
    source: SnapshotSource
    created_at: AwareDatetime
    expires_at: AwareDatetime
    expired: bool
    latest_complete_snapshot_id: UUID | None


class OsSnapshotDetail(OsSnapshotMetadata):
    account_id: str
    alphas_json: list[Evidence]
    pnl_json: dict[str, Evidence]


class OsSnapshotList(BaseModel):
    items: list[OsSnapshotMetadata]


class LocalCorrelationEvidence(BaseModel):
    status: Literal["OK", "MISSING", "UNKNOWN", "NO_COMPARATORS"]
    value: float | None
    observed_max_abs: float | None
    comparator_alpha_id: AlphaId | None
    matched_increments: int
    window: tuple[date, date] | None
    evaluated_pairs: int
    required_pairs: int
    reason: str | None


class LocalCorrResponse(BaseModel):
    snapshot_id: UUID
    alpha_id: AlphaId
    source: Literal["local_os_pnl"]
    brain_corr_slots_used: Literal[0]
    self_corr: LocalCorrelationEvidence
    pp_corr: LocalCorrelationEvidence


class NativeCheckEvidence(BaseModel):
    raw: list[Evidence]
    normalized_statuses: dict[str, list[str]]


class ClassificationTrackEvidence(BaseModel):
    eligible: bool
    atom_estimated: bool | None = None
    live_rules_verified: bool | None = None


class ClassificationTrackResults(BaseModel):
    REGULAR: ClassificationTrackEvidence
    POWER_POOL: ClassificationTrackEvidence
    ATOM: ClassificationTrackEvidence


class ClassificationDescriptionCheck(BaseModel):
    ok: bool
    length_ok: bool
    character_count: int
    minimum_characters: Literal[100]
    native_checks: list[Evidence]
    native_statuses: list[str]
    source: str
    description_missing: bool
    required: bool


class SubmissionClassificationResponse(BaseModel):
    id: UUID
    alpha_id: AlphaId
    region: Region
    delay: int
    os_pool_snapshot_id: UUID | None
    evidence_hash: Digest
    evaluated_at: AwareDatetime
    created_at: AwareDatetime
    language: str
    expression_hash: Digest | None
    operator_count_source: Literal["BRAIN_GROSS", "BRAIN_PP_NET", "LOCAL", "UNKNOWN"]
    operators_pp: int | None
    n_fields: int | None
    expression_budget_json: Evidence
    free_operators_json: dict[str, int]
    excluded_grouping_fields_json: list[str]
    fields_json: list[str]
    datasets_json: dict[str, str | None]
    single_dataset: bool | None
    combined_label: CombinedLabel
    track_results: ClassificationTrackResults
    native_checks: NativeCheckEvidence
    local_corr: Evidence
    ac10_submit_locked: bool
    regular_blockers: list[str]
    pp_blockers: list[str]
    atom_blockers: list[str]
    pp_themes_matched: list[object]
    description_missing: bool
    description_check: ClassificationDescriptionCheck


class SubmissionClassificationList(BaseModel):
    items: list[SubmissionClassificationResponse]


class MutualCorrelationEvidence(BaseModel):
    other_alpha_id: AlphaId
    status: Literal["OK", "MISSING", "UNKNOWN"]
    source: str | None
    as_of: AwareDatetime | None
    r: float | None
    abs_r: float | None
    overlap_days: int | None
    period: tuple[date, date] | None
    reason: str | None
    safety_threshold: float
    diversity_threshold: float
    region: Region
    revision: int


class StagingItemResponse(BaseModel):
    id: UUID
    classification_id: UUID
    alpha_id: AlphaId
    region: Region
    delay: int
    track: SubmissionTrack
    status: StagingStatus
    priority_order: int
    revision: int
    pyramid: Pyramid | None
    pyramid_multiplier: float | None
    metrics: Evidence
    native_checks: NativeCheckEvidence
    local_corr: Evidence
    mutual_corr: dict[str, MutualCorrelationEvidence]
    diversity_override: bool
    diversity_override_reason: str | None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    staged_at: AwareDatetime
    removed_at: AwareDatetime | None
    submitted_at: AwareDatetime | None


class StagingListResponse(BaseModel):
    items: list[StagingItemResponse]


class PyramidRow(BaseModel):
    pyramid: Pyramid
    submitted: int | None
    staged: int | None
    total: int | None
    pyramid_multiplier: float | None
    source: str | None
    status: Literal["COVERED", "UNCOVERED", "UNKNOWN"]
    reason: str | None


class PyramidGaps(BaseModel):
    Expert: float | None
    Master: float | None
    Grandmaster: float | None


class PyramidMatrixResponse(BaseModel):
    items: list[PyramidRow]
    covered_groups: Annotated[int, Field(ge=0, le=17)] | None
    pyramid_count: float | None
    gaps: PyramidGaps
    missing_regions: list[Region]
    coverage_reasons: list[str]


class ReviewSelectionEntry(BaseModel):
    alpha_id: AlphaId
    staging_item_id: UUID
    revision: int
    delay: int
    track: SubmissionTrack
    quota_bucket_keys: list[str]


class SubmissionReceiptResponse(BaseModel):
    id: UUID
    alpha_id: AlphaId
    sequence_no: int
    track: SubmissionTrack
    staging_revision: int
    status: ReceiptStatus
    send_attempts: Literal[0, 1]
    platform_receipt_id: str | None
    error_code: str | None
    sent_at: AwareDatetime | None
    resolved_at: AwareDatetime | None
    readback_json: Evidence


class ReviewStopReason(SubmissionBlocker):
    http_status: int | None = None
    retry_after: int | None = None


class ReviewBatchMetadata(BaseModel):
    id: UUID
    region: Region
    status: ReviewBatchStatus
    selected_alpha_ids: list[AlphaId]
    selection: list[ReviewSelectionEntry]
    pool_hash: Digest
    batch_hash: Digest
    daily_submit_cap: int | None
    brain_day: date | None
    quota: Evidence
    projected_impact_json: Evidence
    pyramid_after_json: Evidence
    blockers: list[SubmissionBlocker]
    confirmation_id: str | None
    diff: list[Evidence]
    stop_reason: ReviewStopReason | None
    confirmed_at: AwareDatetime | None
    sealed_at: AwareDatetime
    updated_at: AwareDatetime
    finished_at: AwareDatetime | None


class ReviewBatchResponse(ReviewBatchMetadata):
    receipts: list[SubmissionReceiptResponse]


class ReviewBatchList(BaseModel):
    items: list[ReviewBatchMetadata]


class GeniusSnapshotMetadata(BaseModel):
    id: UUID
    quarter_date: date
    as_of: AwareDatetime
    created_at: AwareDatetime
    source: SnapshotSource
    snapshot_hash: Digest
    coverage: Evidence | None


class GeniusStanding(BaseModel):
    user_id: str
    values: dict[Dimension, float | None]
    ranks: dict[Dimension, int | None]
    rank_sum: int | None
    position: int | None
    tie_end_position: int | None
    quota_qualified: bool | None
    at_quota_boundary_tie: bool
    positions_to_spare: int | None
    positions_short: int | None


class GeniusCoverage(BaseModel):
    cohort_complete: bool
    standings_complete: bool
    board_reasons: list[str]
    unknown_eligibility_user_ids: list[str]
    incomplete_dimensions: list[Dimension]


class GeniusTierAnalysis(BaseModel):
    tier: Tier
    n_eligible: int | None
    estimated_quota: int | None
    quota_label: str
    cohort_size: int | None
    standings: list[GeniusStanding]
    user: GeniusStanding | None
    user_tier_eligible: bool | None
    quota_boundary_tie: list[str]
    median_inside_quota: dict[Dimension, float] | None
    median_inside_quota_reason: str | None
    coverage: GeniusCoverage


class GeniusGain(BaseModel):
    gain: float | None
    reason: str | None


class GeniusDimensionGain(BaseModel):
    current_value: float | None
    step: float | None
    min: float | None
    max: float | None
    enter_quota: GeniusGain
    beat_median_inside_quota: GeniusGain


class GeniusBaseline(GeniusTierAnalysis):
    dimension_gains: dict[Dimension, GeniusDimensionGain]


class GeniusSnapshotDetail(GeniusSnapshotMetadata):
    board_json: Evidence
    analysis_json: dict[Tier, GeniusTierAnalysis]
    steering_json: Evidence


class GeniusSnapshotList(BaseModel):
    items: list[GeniusSnapshotMetadata]


class GeniusWhatIfResponse(BaseModel):
    snapshot_id: UUID
    tier: Tier
    baseline: GeniusBaseline
    scenario: GeniusTierAnalysis
    dimension_gains: dict[Dimension, GeniusDimensionGain]
    steering_json: Evidence


class SubmissionHistoryEvent(BaseModel):
    id: UUID
    created_at: AwareDatetime
    actor_id: str
    region: Region | None
    alpha_id: AlphaId | None
    event_type: HistoryType
    status: HistoryStatus
    reason: str | None
    evidence: Evidence
    os_pool_snapshot_id: UUID | None
    classification_id: UUID | None
    staging_item_id: UUID | None
    batch_id: UUID | None
    receipt_id: UUID | None
    genius_snapshot_id: UUID | None
    dossier_url: str | None


class SubmissionHistoryExport(BaseModel):
    items: list[SubmissionHistoryEvent]


class SubmissionHistoryPage(SubmissionHistoryExport):
    next_cursor: str | None
    watermark: str


SubmissionExportResponse = (
    StagingListResponse | PyramidMatrixResponse | SubmissionClassificationList | SubmissionHistoryExport
)
