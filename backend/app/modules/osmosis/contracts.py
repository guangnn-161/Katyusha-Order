"""Wire models for the Osmosis Allocator API."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue, StringConstraints
from pydantic import model_validator


EntityId = Annotated[str, StringConstraints(
    pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
)]
Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Scope = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9]*/D(?:0|[1-9][0-9]*)$")]
PolicyScope = Scope | Literal["*"]
Identifier = Annotated[str, StringConstraints(min_length=1)]


def _valid_timestamp(value: str) -> str:
    datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


UTC = Annotated[
    str,
    StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$"),
    AfterValidator(_valid_timestamp),
    Field(json_schema_extra={"format": "date-time"}),
]
Points = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
NativePoints = Points | None
PointMap = dict[Identifier, NativePoints]
JsonObject = dict[str, JsonValue]
Source = Literal["LIVE", "IMPORT"]
SnapshotStatus = Literal["COMPLETE", "PARTIAL"]
PolicyKind = Literal["BLACKLIST", "PROTECT"]
Action = Literal["APPLY", "CLEAR", "RESUME", "ROLLBACK"]
Method = Literal[
    "equal_weight", "shrinkage_max_sharpe", "min_variance", "risk_parity",
    "mixed_quality", "mdc", "inverse_vol", "greedy_sharpe",
]
PlanStatus = Literal["SEALED", "BLOCKED"]
Feasibility = Literal["FEASIBLE", "INFEASIBLE_POOL", "BLOCKED"]
JobStatus = Literal["QUEUED", "RUNNING", "VERIFYING", "APPLIED", "PARTIAL_APPLIED", "NEEDS_RECONCILE", "ABORTED"]
ReceiptStatus = Literal["PENDING", "SENT", "CONFIRMED", "FAILED", "AMBIGUOUS"]
HistoryStatus = PlanStatus | JobStatus | ReceiptStatus
PageLimit = Annotated[int, Field(ge=1, le=200)]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class EmptyRequest(RequestModel):
    pass


class AccountScope(BaseModel):
    account_id: Identifier
    scope_key: Scope


class Entity(AccountScope):
    id: EntityId
    created_at: UTC


class ScopeRequest(RequestModel):
    scope_key: Scope


class SnapshotCaptureRequest(ScopeRequest):
    pass


class SnapshotFields(AccountScope):
    source: Source
    status: SnapshotStatus
    as_of: UTC
    snapshot_hash: Hash


class SnapshotEvidence(BaseModel):
    # Pass through the stored evidence exactly. The service validates its semantics and seal.
    scope_state_json: dict[Identifier, JsonObject]
    eligibility_json: dict[Identifier, JsonObject]
    rules_json: JsonObject
    coverage_json: JsonObject
    pnl_json: dict[Identifier, JsonObject]
    correlation_json: dict[str, JsonObject]
    official_metrics_json: JsonObject


class SnapshotImportRequest(RequestModel, SnapshotFields, SnapshotEvidence):
    pass


class SnapshotSummary(Entity, SnapshotFields):
    pass


class SnapshotResponse(SnapshotSummary, SnapshotEvidence):
    pass


class SnapshotFilters(RequestModel):
    scope_key: Scope | None = None
    status: SnapshotStatus | None = None


class SnapshotListResponse(BaseModel):
    items: list[SnapshotSummary]


class PolicyEntry(RequestModel):
    policy_kind: PolicyKind
    alpha_id: Identifier
    reason: str | None
    active: Annotated[bool, Field(strict=True)]


class PolicyUpsertRequest(RequestModel):
    scope_key: PolicyScope
    entries: list[PolicyEntry]


class PolicyFilters(RequestModel):
    scope_key: PolicyScope


class PolicyRow(PolicyEntry, Entity):
    model_config = ConfigDict(extra="ignore")

    scope_key: PolicyScope
    updated_at: UTC


class PolicyConflict(BaseModel):
    code: Literal["POLICY_CONFLICT"]
    alpha_id: Identifier
    winner: Literal["PROTECT"]


class PolicyResponse(BaseModel):
    account_id: Identifier
    scope_key: PolicyScope
    entries: list[PolicyRow]
    blacklist_ids: list[Identifier]
    protect_ids: list[Identifier]
    conflicts: list[PolicyConflict]
    policy_conflicts: list[PolicyConflict]


class PlanPreviewRequest(ScopeRequest):
    snapshot_id: EntityId
    action: Literal["APPLY", "CLEAR"]
    method: Method | None = None
    config: JsonObject | None = None

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "APPLY" and self.method is None:
            raise ValueError("APPLY requires an allocation method.")
        if self.action == "CLEAR" and (self.method is not None or (self.config or {}).keys() - {"rule_overrides"}):
            raise ValueError("CLEAR accepts only rule overrides and a null method.")
        return self


class Seal(BaseModel):
    snapshot_hash: Hash
    config_hash: Hash
    plan_hash: Hash


class RollbackPayload(BaseModel):
    origin_job_id: EntityId | None
    restore_state: PointMap
    candidate_alpha_ids: list[Identifier]
    assumptions: list[str]


class PlanResponse(Entity, Seal):
    snapshot_id: EntityId
    action: Action
    method: Method | None
    config_json: JsonObject
    allocation_json: JsonObject
    target_state_json: PointMap | None
    rollback_plan_json: RollbackPayload | None
    comparison_report_json: JsonObject | None
    status: PlanStatus
    feasibility: Feasibility
    sealed_at: UTC | None


class ConfirmRequest(RequestModel, Seal):
    confirmation_id: EntityId


class PointDiff(BaseModel):
    before_points: NativePoints
    before_present: bool
    target_points: NativePoints
    target_present: bool
    readback_points: NativePoints
    readback_present: bool


class DiffRow(PointDiff):
    alpha_id: Identifier
    status: Literal["MATCH", "MISMATCH", "MISSING", "OUTSIDE_JOB"]
    reason: str | None


class SourceEvidence(BaseModel):
    source: str
    version: str | None
    as_of: UTC | None


class Readback(BaseModel):
    points_by_id: PointMap
    complete: bool
    missing_ids: list[Identifier]
    mismatched_ids: list[Identifier]
    outside_job_ids: list[Identifier]
    as_of: UTC
    source: SourceEvidence
    reasons: list[str]

    @model_validator(mode="before")
    @classmethod
    def expand_source(cls, data):
        if isinstance(data, dict) and isinstance(source := data.get("source"), str):
            return {**data, "source": {"source": source, "version": None, "as_of": data.get("as_of")}}
        return data


class ReceiptResponse(Entity):
    job_id: EntityId
    alpha_id: Identifier
    status: ReceiptStatus
    before_points: NativePoints
    target_points: NativePoints
    sent_points: NativePoints
    readback_points: NativePoints
    http_status: int | None
    error_code: str | None
    retry_after_seconds: int | None
    updated_at: UTC
    sent_at: UTC | None
    response_at: UTC | None
    readback_at: UTC | None
    resolved_at: UTC | None


class JobResponse(Entity, Seal):
    plan_id: EntityId
    parent_job_id: EntityId | None
    action: Action
    status: JobStatus
    holds_scope_lock: bool
    confirmation_id: EntityId
    before_state_json: PointMap
    target_state_json: PointMap
    readback_state_json: Readback | None
    rollback_plan_json: RollbackPayload
    error_code: str | None
    retry_not_before: UTC | None
    confirmed_at: UTC
    updated_at: UTC
    started_at: UTC | None
    finished_at: UTC | None
    reconciled_at: UTC | None
    receipts: list[ReceiptResponse]
    diff: list[DiffRow]


class JobFilters(SnapshotFilters):
    status: JobStatus | None = None
    limit: PageLimit = 50


class JobListResponse(BaseModel):
    items: list[JobResponse]


class ReconcileRequest(RequestModel):
    assume_settled: Annotated[bool, Field(strict=True)] = False


ReleaseLockResponse = JobResponse


class HistoryFilters(RequestModel):
    scope_key: Scope | None = None
    method: Method | None = None
    action: Action | None = None
    status: HistoryStatus | None = None
    date_from: UTC | None = None
    date_to: UTC | None = None


class HistoryQuery(HistoryFilters):
    limit: PageLimit = 50
    cursor: Identifier | None = None


class HistoryExportQuery(HistoryFilters):
    format: Literal["csv", "json"]


class HistoryItem(Entity, PointDiff):
    source: Source
    plan_id: EntityId
    job_id: EntityId | None
    receipt_id: EntityId | None
    action: Action
    method: Method | None
    status: HistoryStatus
    alpha_id: Identifier | None
    reason: str | None
    dossier_url: str | None


class HistoryExportResponse(BaseModel):
    items: list[HistoryItem]


class HistoryResponse(HistoryExportResponse):
    next_cursor: str | None


class ErrorResponse(BaseModel):
    error_code: str
    detail: str
    diagnostics: JsonObject | list[JsonObject] | None
