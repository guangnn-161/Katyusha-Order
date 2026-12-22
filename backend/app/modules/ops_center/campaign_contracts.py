from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Region = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{1,11}$")]
Ref = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")]
Count = Annotated[int, Field(strict=True, ge=0, le=300)]
Revision = Annotated[int, Field(strict=True, ge=0)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LocalScopeQuery(Strict):
    region: Region | None = None


class CampaignLocalScope(Strict):
    account: str
    region: Region
    regions: list[Region]
    scope_key: str
    live_available: bool


class ScopeQuery(Strict):
    region: Region


class ListQuery(ScopeQuery):
    limit: int = Field(50, ge=1, le=100)
    cursor: UUID | None = None
    status: Literal["DRAFT", "PREVIEWED", "RUNNING", "COMPLETED", "PAUSED", "STOPPED", "DRAINING"] | None = None


class Command(ScopeQuery):
    request_id: UUID
    expected_revision: Revision



Expression = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1800)]
ProposalText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=700)]
SourceKind = Literal["DATA", "STRATEGY", "ALPHA_LAB", "TEMPLATE", "AUTOPILOT", "LIBRARY"]


class ProposalHypothesis(Strict):
    idea: ProposalText
    fields: list[Ref] = Field(min_length=1, max_length=12)
    sign: Literal["+", "-"] | None = None
    horizon: Annotated[int, Field(strict=True, ge=1, le=1500)] | None = None
    mechanism: ProposalText | None = None
    transformation: ProposalText | None = None


class ProposalSource(Strict):
    kind: SourceKind
    method: Literal["SAVED", "LOCAL", "EXTERNAL", "RUNNER"] = "SAVED"
    universe: Ref
    delay: Annotated[int, Field(strict=True, ge=0, le=10)]
    instrument: Ref
    fields: list[Ref] = Field(default_factory=list, max_length=300)
    datasets: list[Ref] = Field(default_factory=list, max_length=100)
    expressions: list[Expression] = Field(default_factory=list, max_length=300)
    hypotheses: list[ProposalHypothesis] = Field(default_factory=list, max_length=60)
    template: Ref | None = None
    seed: Annotated[int, Field(strict=True, ge=0, le=2147483647)] | None = None
    saved_ref: Ref | None = None


class ProposalPlan(Strict):
    catalog_version: Ref
    sources: list[ProposalSource] = Field(max_length=20)
    datasets: list[Ref] = Field(default_factory=list, max_length=100)
    pyramid: Ref | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=300)] = 150
    per_field: Annotated[int, Field(strict=True, ge=1, le=300)] = 12
    per_template: Annotated[int, Field(strict=True, ge=1, le=300)] = 40
    per_family: Annotated[int, Field(strict=True, ge=1, le=300)] = 50
    clear: bool = False


class CampaignProposals(Command, ProposalPlan):
    pass


class SearchDirection(Strict):
    kind: Literal["MEMETIC_LEGACY", "MEMETIC_NEWORDER", "EVOLUTION", "VNS", "PATH", "COMBO"]
    origin: Literal["PILOT", "GEN1", "FIELDS"]
    seed: Annotated[int, Field(strict=True, ge=0, le=2147483647)] = 42
    seed_count: Annotated[int, Field(strict=True, ge=1, le=8)] = 1
    generations: Annotated[int, Field(strict=True, ge=1, le=6)] = 2
    sim_cap: Annotated[int, Field(strict=True, ge=1, le=40)] = 4
    local_cap: Annotated[int, Field(strict=True, ge=1, le=3000)] = 64
    per_line: Annotated[int, Field(strict=True, ge=1, le=20)] = 2
    max_workers: Annotated[int, Field(strict=True, ge=1, le=4)] = 1
    mixed: bool = False
    mutation: bool = False
    drop_term: bool = False
    source_campaign: UUID | None = None
    gen1_draft: UUID | None = None
    hypothesis: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,48}$")] = "default"
    reserve: bool = False
    weight: Annotated[int, Field(strict=True, ge=0, le=100)] = 1


class AllocationPolicy(Strict):
    mode: Literal["FIXED", "ADAPTIVE"]
    rounds: Annotated[int, Field(strict=True, ge=1, le=12)] = 2
    round_cap: Annotated[int, Field(strict=True, ge=1, le=80)] = 10
    exploration_pct: Annotated[int, Field(strict=True, ge=0, le=100)] = 20
    minimum_samples: Annotated[int, Field(strict=True, ge=1, le=40)] = 4
    corr_cap: Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)] = 0.7
    min_overlap_days: Annotated[int, Field(strict=True, ge=2, le=252)] = 20


class DirectionPlan(Strict):
    directions: list[SearchDirection] = Field(max_length=8)
    sim_cap: Annotated[int, Field(strict=True, ge=0, le=80)]
    local_cap: Annotated[int, Field(strict=True, ge=1, le=6000)] = 160
    minutes: Annotated[int, Field(strict=True, ge=1, le=1440)] = 60
    allocation: AllocationPolicy | None = None


class CampaignDirections(Command, DirectionPlan):
    pass


class Draft(Command):
    profile_ref: Ref
    pool_ref: Ref
    mode: Literal["SINGLE", "AB"]
    budget: Annotated[int, Field(strict=True, ge=1, le=300)]
    pilot: Count
    rescue: Count
    robustness: Count
    proposal_plan: ProposalPlan | None = None
    direction_plan: DirectionPlan | None = None
    playbook_version: Annotated[int, Field(strict=True, ge=1)] | None = None
    overfit: bool = False


class Start(Command):
    digest: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    mode: Literal["OFFLINE", "DURABLE_OFFLINE", "LIVE"]


class CampaignJobCommand(Command):
    job_id: UUID
    job_revision: Revision


class CampaignApproval(CampaignJobCommand):
    operation: Literal["DISPATCH", "TRACK_RECEIPT", "RECONCILE_READ"]
    manifest_digest: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    minutes: Annotated[int, Field(strict=True, ge=1, le=30)] = 10


class CampaignControl(Command):
    command: Literal["PAUSE", "RESUME", "STOP_NOW", "STOP_AFTER_ROUND"]


class Choice(Strict):
    ref: Ref
    label: str


class ProfileChoice(Choice):
    catalog_version: str | None = None
    universe: str | None = None
    delay: int | None = None
    instrument: str | None = None


class Bootstrap(Strict):
    region: Region
    offline_available: bool
    durable_available: bool = False
    live_available: bool
    admission_enabled: bool
    profiles: list[ProfileChoice]
    pools: list[Choice]


class CampaignView(Strict):
    id: UUID
    region: Region
    revision: Revision
    state: str
    draft: dict
    preview: dict | None
    result: dict | None


class CampaignJob(Strict):
    id: UUID
    status: str
    revision: Revision
    stage: str
    arm: str = "SINGLE"
    digest: str
    warnings: list[str]
    alpha_id: str | None
    manifest: list[dict]
    sends: Count
    source_charged: Count
    reason: str | None
    wait_until: str | None
    updated_at: str
    state_changed_at: str
    approval: dict | None
    members: list[dict]


class CampaignExecution(Strict):
    campaign: CampaignView
    durable: bool
    admission_enabled: bool
    stop_mode: Literal["NONE", "AFTER_ROUND", "NOW"]
    jobs: list[CampaignJob]


class ObserverQuery(ScopeQuery):
    after: Annotated[str, StringConstraints(max_length=100)] | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 100
    arm: Literal["SINGLE", "A", "B"] | None = None
    lab: Ref | None = None
    round: Annotated[int, Field(ge=1, le=10_000)] | None = None
    family: Ref | None = None
    status: Ref | None = None
    node: Ref | None = None


class CampaignObserver(Strict):
    directions: list[dict] | None = None
    allocations: list[dict] | None = None
    mode: Literal["FULL", "DELTA", "RESET"]
    bookmark: str
    watermark: int
    more: bool
    scope_key: str
    campaign: CampaignView
    filters: dict
    durable: bool
    admission_enabled: bool
    jobs: list[CampaignJob]
    stop_mode: Literal["NONE", "AFTER_ROUND", "NOW"]
    nodes: list[dict]
    rows: list[dict]
    budget: dict
    account: dict
    source: dict
    funnel: list[dict]
    events: list[dict]
    comparison: dict | None = None


class CampaignAllocationQuery(ScopeQuery):
    round: Annotated[int, Field(ge=1, le=12)] | None = None


class CampaignAllocations(Strict):
    campaign_id: UUID
    region: str
    policy: AllocationPolicy | None
    items: list[dict]
    settlements: list[dict]


class AuditSelectors(ScopeQuery):
    view: Literal["observer", "history", "report"] = "observer"
    version: Annotated[int, Field(ge=1)] | None = None
    arm: Literal["SINGLE", "A", "B"] | None = None
    lab: Ref | None = None
    round: Annotated[int, Field(ge=1, le=10_000)] | None = None
    family: Ref | None = None
    status: Ref | None = None
    node: Ref | None = None


AuditBookmark = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]


class CampaignAuditQuery(AuditSelectors):
    bookmark: AuditBookmark | None = None
    cursor: Annotated[int, Field(ge=1)] | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class CampaignExportQuery(AuditSelectors):
    bookmark: AuditBookmark


class CampaignAuditPage(Strict):
    campaign_id: UUID
    region: Region
    revision: int
    watermark: int
    as_of: str
    ops_watermark: int
    items: list[dict]
    version: int | None
    view: str
    filters: dict
    archives: list[dict]
    report: dict
    bookmark: AuditBookmark
    count: int
    next_cursor: int | None


class CampaignAuditVersion(Strict):
    version: int
    previous_version: int | None
    created_at: str


class CampaignReportQuery(ScopeQuery):
    version: Annotated[int, Field(ge=1)] | None = None


class CampaignComparisonReport(Strict):
    campaign_id: UUID
    version: int
    source: Literal["SYNTHETIC_FIXTURE"]
    label: Literal["EXPLORATORY", "DESCRIPTIVE", "MATCHED_PILOT"]
    comparison_available: bool
    reasons: list[str]
    joint_lock: str | None
    physical_received: Count
    shared_received: Count
    physical_held: Count
    absolute_pass_unique: Count
    posted_alphas: Count
    duplicate_posts: Count
    uncertain_posts: Count
    duplicate_rate: float | None
    arms: dict
    timing: dict
    delta: float | None
    final: dict | None


class CampaignRechecks(Command):
    candidate_id: UUID
    kinds: Annotated[list[Literal["SELF", "PRODUCTION"]], Field(min_length=1, max_length=2)]


class CampaignRecheckResult(Strict):
    campaign_id: UUID
    candidate_id: UUID
    revision: Revision
    items: list[dict]


class DossierQuery(ScopeQuery):
    compare_to: UUID | None = None


class DraftQuery(ScopeQuery):
    target: Literal["EVOLUTION", "HEURISTICS"]


class CampaignDossier(Strict):
    dossier_key: UUID
    campaign_id: UUID
    region: Region
    arm: Literal["SINGLE", "A", "B"]
    overview: dict
    pnl_performance: dict
    checks: list[dict]
    observations: list[dict]
    lineage: dict
    handoffs: list[dict]
    comparison: dict | None = None
    rechecks: dict | None = None
    revision: Revision | None = None


class Gen1Draft(Strict):
    id: UUID
    campaign_id: UUID
    region: Region
    target: Literal["EVOLUTION", "HEURISTICS"]
    candidate_id: UUID
    version: str
    source: Literal["probe"]
    market: dict
    profile: dict
    settings: dict
    terms: list[dict]
    expressions: list[str]
    fields: list[list[str]]
    datasets: list[str]
    parent_ids: list[str]
    conflicts: list[str]
    revision: Revision
    catalog_ref: str
    schedule: dict[str, list[str]]
    synthetic: bool
    minimum_train_days: Count


class CampaignPage(Strict):
    items: list[CampaignView]
    cursor: UUID | None
