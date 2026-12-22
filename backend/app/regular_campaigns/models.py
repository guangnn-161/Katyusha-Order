"""SQLite records for campaigns and their source-linked accounting."""
from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, JSON, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Campaign(Base):
    __tablename__ = "regular_campaigns"
    __table_args__ = (
        CheckConstraint("revision >= 1"),
        CheckConstraint("state IN ('DRAFT','PREVIEWED','RUNNING','PAUSED','DRAINING','STOPPED','COMPLETED')"),
        CheckConstraint("stop_mode IN ('NONE','AFTER_ROUND','NOW')"),
        Index("ix_regular_campaign_scope", "owner", "region", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String)
    stop_mode: Mapped[str] = mapped_column(String, default="NONE")
    draft: Mapped[dict] = mapped_column(JSON)
    preview: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class CampaignRun(Base):
    __tablename__ = "regular_campaign_runs"
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    profile: Mapped[dict] = mapped_column(JSON)
    pool: Mapped[dict] = mapped_column(JSON)


class ComparisonArm(Base):
    __tablename__ = "regular_comparison_arms"
    __table_args__ = (CheckConstraint("arm IN ('A','B')"),)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    arm: Mapped[str] = mapped_column(String, primary_key=True)
    design: Mapped[dict] = mapped_column(JSON)
    snapshot: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(Text)


class ComparisonRound(Base):
    __tablename__ = "regular_comparison_rounds"
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    stage: Mapped[str] = mapped_column(String, primary_key=True)
    plans: Mapped[dict] = mapped_column(JSON)
    groups: Mapped[list] = mapped_column(JSON)
    sealed_at: Mapped[str] = mapped_column(Text)


class ComparisonLock(Base):
    __tablename__ = "regular_comparison_locks"
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    bundle: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[str] = mapped_column(Text)


class ComparisonReport(Base):
    __tablename__ = "regular_comparison_reports"
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(Text)


class SearchRound(Base):
    __tablename__ = "regular_search_rounds"
    __table_args__ = (CheckConstraint("direction >= 0 AND generation >= 0"),)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    direction: Mapped[int] = mapped_column(Integer, primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot: Mapped[dict] = mapped_column(JSON)


class AllocationRound(Base):
    __tablename__ = "regular_allocation_rounds"
    __table_args__ = (CheckConstraint("arm = 'SINGLE' AND number >= 1"),)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    arm: Mapped[str] = mapped_column(String, primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot: Mapped[dict] = mapped_column(JSON)


class AuditSnapshot(Base):
    __tablename__ = "regular_campaign_audit"
    __table_args__ = (CheckConstraint("version >= 1"),)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON)


class GroupWork(Base):
    __tablename__ = "regular_campaign_group_work"
    __table_args__ = (Index("uq_regular_group_basis", "campaign_id", "basis", unique=True),)
    dispatch_id: Mapped[str] = mapped_column(ForeignKey("regular_campaign_dispatch.id"), primary_key=True)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), index=True)
    basis: Mapped[str] = mapped_column(String(64))
    stage: Mapped[str] = mapped_column(Text)
    outcomes: Mapped[dict] = mapped_column(JSON, default=dict)
    source_attempts: Mapped[dict] = mapped_column(JSON, default=dict)
    wait_until: Mapped[str | None] = mapped_column(Text)
    blocking: Mapped[str | None] = mapped_column(Text)
    reconcile_requested: Mapped[bool] = mapped_column(default=False)


class SimulationBackoff(Base):
    __tablename__ = "regular_simulation_backoff"
    owner: Mapped[str] = mapped_column(Text, primary_key=True)
    wait_until: Mapped[str | None] = mapped_column(Text)
    unknown: Mapped[bool] = mapped_column(default=False)


class Command(Base):
    __tablename__ = "regular_campaign_commands"
    owner: Mapped[str] = mapped_column(Text, primary_key=True)
    region: Mapped[str] = mapped_column(Text, primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)


class Event(Base):
    __tablename__ = "regular_campaign_events"
    cursor: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"))
    source_key: Mapped[str] = mapped_column(Text)
    time: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON)
    __table_args__ = (
        Index("ix_regular_events_campaign", "campaign_id", "cursor"),
        Index("uq_regular_event_source", "campaign_id", "source_key", unique=True),
    )


class Dispatch(Base):
    __tablename__ = "regular_campaign_dispatch"
    __table_args__ = (CheckConstraint("lease_until > 0"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), index=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("ops_durable_jobs.id"), unique=True)
    lease_owner: Mapped[str] = mapped_column(Text)
    lease_until: Mapped[int] = mapped_column(Integer)


class Claim(Base):
    __tablename__ = "regular_campaign_claims"
    __table_args__ = (
        CheckConstraint("arm IN ('SINGLE','A','B')"),
        CheckConstraint("state IN ('HELD','RECEIVED','RELEASED','REUSED')"),
        Index("ix_regular_claim_caps", "campaign_id", "arm", "step", "state"),
    )
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"), primary_key=True)
    arm: Mapped[str] = mapped_column(Text, primary_key=True)
    trial: Mapped[str] = mapped_column(Text, primary_key=True)
    step: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    proof: Mapped[str | None] = mapped_column(Text)


class Member(Base):
    __tablename__ = "regular_campaign_members"
    __table_args__ = (
        CheckConstraint("state IN ('HELD','RECEIVED','RELEASED')"),
        Index("uq_regular_active_trial", "owner", "trial", unique=True,
              sqlite_where=text("state = 'HELD'")),
    )
    dispatch_id: Mapped[str] = mapped_column(ForeignKey("regular_campaign_dispatch.id"), primary_key=True)
    trial: Mapped[str] = mapped_column(Text, primary_key=True)
    owner: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, default="HELD")
    receipt: Mapped[str | None] = mapped_column(Text)


TABLES = [m.__table__ for m in (Campaign, Command, Event, Dispatch, Claim, Member)]

class Candidate(Base):
    __tablename__ = "regular_campaign_candidates"
    __table_args__ = (
        CheckConstraint("arm IN ('SINGLE','A','B')"),
        CheckConstraint("role IN ('PRIMARY','REPAIR','PROBE','ROBUSTNESS')"),
        Index("uq_regular_candidate_context", "campaign_id", "arm", "local_ref", unique=True),
        Index("ix_regular_candidate_alpha", "alpha_id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"))
    arm: Mapped[str] = mapped_column(String)
    local_ref: Mapped[str] = mapped_column(Text)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("regular_campaign_candidates.id"))
    expression: Mapped[str] = mapped_column(Text)
    settings: Mapped[dict] = mapped_column(JSON)
    trial: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String)
    alpha_id: Mapped[str | None] = mapped_column(Text)
    binding_conflict: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[str] = mapped_column(Text)


class CampaignAlpha(Base):
    __tablename__ = "regular_campaign_alpha_bindings"
    owner: Mapped[str] = mapped_column(Text, primary_key=True)
    alpha_id: Mapped[str] = mapped_column(Text, primary_key=True)
    trial: Mapped[str] = mapped_column(Text)
    conflict: Mapped[bool] = mapped_column(default=False)


class Observation(Base):
    __tablename__ = "regular_campaign_observations"
    __table_args__ = (
        CheckConstraint("phase IN ('TRAIN','VALIDATION','LOCKED','FINAL')"),
        Index("uq_regular_observation_source", "candidate_id", "source_key", unique=True),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("regular_campaign_candidates.id"))
    source_key: Mapped[str] = mapped_column(Text)
    phase: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(Text)


class Handoff(Base):
    __tablename__ = "regular_campaign_handoffs"
    __table_args__ = (
        CheckConstraint("initial_state IN ('ACCEPTED','WAITING','REJECTED')"),
        CheckConstraint("state IN ('ACCEPTED','WAITING','REJECTED','COMPLETED')"),
        Index("ix_regular_handoff_candidate", "candidate_id", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("regular_campaign_candidates.id"))
    campaign_id: Mapped[str] = mapped_column(ForeignKey("regular_campaigns.id"))
    arm: Mapped[str] = mapped_column(Text)
    sender: Mapped[str] = mapped_column(Text)
    receiver: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    version: Mapped[str] = mapped_column(Text)
    initial_state: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    decision: Mapped[dict] = mapped_column(JSON)
    previous: Mapped[str | None] = mapped_column(ForeignKey("regular_campaign_handoffs.id"))
    work_id: Mapped[str | None] = mapped_column(String(36), unique=True)
    observation: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)


US2_TABLES = [row.__table__ for row in (Candidate, CampaignAlpha, Observation, Handoff)]
