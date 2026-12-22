"""ORM models for the knowledge database.

Kept intentionally small but expressive: datasets and fields are stored per (id, region,
delay) so the same concept seen in different regions accumulates as separate rows the
similarity layer can link. JSON columns hold flexible payloads (selected ids, hypotheses)
without a table per shape.
"""

from __future__ import annotations

import time
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    REAL,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _now() -> float:
    return time.time()


class Dataset(Base):
    __tablename__ = "datasets"
    __table_args__ = (UniqueConstraint("dataset_id", "region", "delay", name="uq_dataset_region_delay"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String, index=True)
    region: Mapped[str] = mapped_column(String, index=True)
    delay: Mapped[int] = mapped_column(Integer, index=True)
    instrument: Mapped[str] = mapped_column(String, default="EQUITY")
    universe: Mapped[str] = mapped_column(String, default="")
    category: Mapped[str] = mapped_column(String, default="", index=True)
    name: Mapped[str] = mapped_column(String, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    coverage: Mapped[float] = mapped_column(Float, default=0.0)
    value_score: Mapped[float] = mapped_column(Float, default=0.0)
    alpha_count: Mapped[int] = mapped_column(Integer, default=0)
    fetch_count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[float] = mapped_column(Float, default=_now)
    last_seen: Mapped[float] = mapped_column(Float, default=_now)


class Field(Base):
    __tablename__ = "fields"
    __table_args__ = (UniqueConstraint("field_id", "region", "delay", name="uq_field_region_delay"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    field_id: Mapped[str] = mapped_column(String, index=True)
    dataset_id: Mapped[str] = mapped_column(String, index=True)
    region: Mapped[str] = mapped_column(String, index=True)
    delay: Mapped[int] = mapped_column(Integer, index=True)
    type: Mapped[str] = mapped_column(String, default="MATRIX")
    prefix: Mapped[str] = mapped_column(String, default="", index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    alpha_count: Mapped[int] = mapped_column(Integer, default=0)
    is_virgin: Mapped[bool] = mapped_column(Boolean, default=False)
    first_seen: Mapped[float] = mapped_column(Float, default=_now)
    last_seen: Mapped[float] = mapped_column(Float, default=_now)


class DatasetConcept(Base):
    __tablename__ = "catalog_dataset_concepts"
    dataset_id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String, default="", index=True)
    subcategory: Mapped[str] = mapped_column(String, default="", index=True)
    first_seen: Mapped[float] = mapped_column(Float, default=_now)
    last_seen: Mapped[float] = mapped_column(Float, default=_now)


class DatasetAvailability(Base):
    __tablename__ = "catalog_dataset_availability"
    __table_args__ = (UniqueConstraint("dataset_id", "instrument", "region", "delay", "universe",
                                      name="uq_catalog_dataset_context"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String, index=True)
    instrument: Mapped[str] = mapped_column(String, default="EQUITY", index=True)
    region: Mapped[str] = mapped_column(String, index=True)
    delay: Mapped[int] = mapped_column(Integer, index=True)
    universe: Mapped[str] = mapped_column(String, index=True)
    coverage: Mapped[float] = mapped_column(Float, default=0.0)
    value_score: Mapped[float] = mapped_column(Float, default=0.0)
    alpha_count: Mapped[int] = mapped_column(Integer, default=0)
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    last_verified: Mapped[float] = mapped_column(Float, default=_now, index=True)


class FieldConcept(Base):
    __tablename__ = "catalog_field_concepts"
    field_id: Mapped[str] = mapped_column(String, primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String, index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    type: Mapped[str] = mapped_column(String, default="MATRIX", index=True)
    prefix: Mapped[str] = mapped_column(String, default="", index=True)
    nature: Mapped[str] = mapped_column(String, default="", index=True)
    first_seen: Mapped[float] = mapped_column(Float, default=_now)
    last_seen: Mapped[float] = mapped_column(Float, default=_now)


class FieldAvailability(Base):
    __tablename__ = "catalog_field_availability"
    __table_args__ = (UniqueConstraint("field_id", "instrument", "region", "delay", "universe",
                                      name="uq_catalog_field_context"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    field_id: Mapped[str] = mapped_column(String, index=True)
    instrument: Mapped[str] = mapped_column(String, default="EQUITY", index=True)
    region: Mapped[str] = mapped_column(String, index=True)
    delay: Mapped[int] = mapped_column(Integer, index=True)
    universe: Mapped[str] = mapped_column(String, index=True)
    coverage: Mapped[float] = mapped_column(Float, default=0.0)
    date_coverage: Mapped[float] = mapped_column(Float, default=0.0)
    alpha_count: Mapped[int] = mapped_column(Integer, default=0)
    is_virgin: Mapped[bool] = mapped_column(Boolean, default=False)
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    last_verified: Mapped[float] = mapped_column(Float, default=_now, index=True)


class CatalogSyncRun(Base):
    __tablename__ = "catalog_sync_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    status: Mapped[str] = mapped_column(String, default="planned", index=True)
    scope_json: Mapped[str] = mapped_column(Text, default="{}")
    request_budget: Mapped[int] = mapped_column(Integer, default=100)
    requests_used: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")


class CatalogSyncTask(Base):
    __tablename__ = "catalog_sync_tasks"
    __table_args__ = (UniqueConstraint("run_id", "kind", "context_key", "target_id",
                                      name="uq_catalog_sync_task"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String, index=True)  # datasets|fields
    context_key: Mapped[str] = mapped_column(String, index=True)
    target_id: Mapped[str] = mapped_column(String, default="")
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    records: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class Usage(Base):
    """Per-user usage counters (operators / fields / categories / datasets / regions), the
    substrate for the diversity engine. Populated as generation and simulation land."""
    __tablename__ = "usage"
    __table_args__ = (UniqueConstraint("kind", "key", "region", name="uq_usage"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String, index=True)     # operator|field|category|dataset|region
    key: Mapped[str] = mapped_column(String, index=True)
    region: Mapped[str] = mapped_column(String, default="", index=True)
    count: Mapped[int] = mapped_column(Integer, default=0)
    sum_abs_fitness: Mapped[float] = mapped_column(Float, default=0.0)
    last_at: Mapped[float] = mapped_column(Float, default=_now)


class ResearchSession(Base):
    __tablename__ = "research_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    category: Mapped[str] = mapped_column(String, default="")
    region: Mapped[str] = mapped_column(String, default="")
    delay: Mapped[int] = mapped_column(Integer, default=1)
    goal: Mapped[str] = mapped_column(Text, default="")
    datasets_json: Mapped[str] = mapped_column(Text, default="[]")
    fields_json: Mapped[str] = mapped_column(Text, default="[]")
    provider: Mapped[str] = mapped_column(String, default="")
    model: Mapped[str] = mapped_column(String, default="")
    paper_name: Mapped[str] = mapped_column(String, default="")
    hypotheses_json: Mapped[str] = mapped_column(Text, default="[]")
    expressions_json: Mapped[str] = mapped_column(Text, default="[]")
    templates_json: Mapped[str] = mapped_column(Text, default="[]")


class ResearchDocument(Base):
    __tablename__ = "research_documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    name: Mapped[str] = mapped_column(String, default="")
    sha256: Mapped[str] = mapped_column(String, unique=True, index=True)
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    selected_pages: Mapped[str] = mapped_column(String, default="")
    chars: Mapped[int] = mapped_column(Integer, default=0)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")


class ResearchChunk(Base):
    __tablename__ = "research_chunks"
    __table_args__ = (UniqueConstraint("document_id", "page", "chunk_index", name="uq_research_chunk"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(Integer, index=True)
    page: Mapped[int] = mapped_column(Integer, default=0, index=True)
    chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="")
    token_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class SavedHypothesis(Base):
    """A reusable, deduplicated research thesis, independent of any one expression."""
    __tablename__ = "saved_hypotheses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String, unique=True, index=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    title: Mapped[str] = mapped_column(Text, default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    context_json: Mapped[str] = mapped_column(Text, default="{}")
    use_count: Mapped[int] = mapped_column(Integer, default=0)


class EvolutionRun(Base):
    __tablename__ = "evolution_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    status: Mapped[str] = mapped_column(String, default="running", index=True)
    hypothesis: Mapped[str] = mapped_column(Text, default="")
    protocol_json: Mapped[str] = mapped_column(Text, default="{}")
    result_json: Mapped[str] = mapped_column(Text, default="{}")


class EvolutionIndividual(Base):
    __tablename__ = "evolution_individuals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    generation: Mapped[int] = mapped_column(Integer, default=0, index=True)
    expression: Mapped[str] = mapped_column(Text)
    parent_expression: Mapped[str] = mapped_column(Text, default="")
    mutation: Mapped[str] = mapped_column(String, default="seed")
    metrics_json: Mapped[str] = mapped_column(Text, default="{}")
    pareto_rank: Mapped[int] = mapped_column(Integer, default=999)
    survived: Mapped[bool] = mapped_column(Boolean, default=False)




class MarketRegimeSeries(Base):
    __tablename__ = "market_regime_series"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    instrument: Mapped[str] = mapped_column(String, default="EQUITY", index=True)
    region: Mapped[str] = mapped_column(String, index=True)
    benchmark_id: Mapped[str] = mapped_column(String, index=True)
    source_name: Mapped[str] = mapped_column(String, default="")
    source_type: Mapped[str] = mapped_column(String, default="user_import", index=True)
    status: Mapped[str] = mapped_column(String, default="ready", index=True)
    methodology_version: Mapped[str] = mapped_column(String, default="independent-benchmark-v1", index=True)
    methodology_json: Mapped[str] = mapped_column(Text, default="{}")
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    fingerprint: Mapped[str] = mapped_column(String, unique=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    point_count: Mapped[int] = mapped_column(Integer, default=0)
    start_date: Mapped[str] = mapped_column(String, default="")
    end_date: Mapped[str] = mapped_column(String, default="")
    regime_counts_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class MarketRegimePoint(Base):
    __tablename__ = "market_regime_points"
    __table_args__ = (UniqueConstraint("series_id", "date", name="uq_market_regime_series_date"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(Integer, index=True)
    date: Mapped[str] = mapped_column(String, index=True)
    benchmark_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    benchmark_level: Mapped[float | None] = mapped_column(Float, nullable=True)
    realized_volatility: Mapped[float | None] = mapped_column(Float, nullable=True)
    trend_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    drawdown: Mapped[float | None] = mapped_column(Float, nullable=True)
    liquidity_stress: Mapped[float | None] = mapped_column(Float, nullable=True)
    trend_state: Mapped[str] = mapped_column(String, default="unclassified", index=True)
    vol_state: Mapped[str] = mapped_column(String, default="unclassified", index=True)
    liquidity_state: Mapped[str] = mapped_column(String, default="unclassified", index=True)
    regime_label: Mapped[str] = mapped_column(String, default="unclassified", index=True)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")

class PortfolioRun(Base):
    __tablename__ = "portfolio_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    kind: Mapped[str] = mapped_column(String, default="builder", index=True)
    status: Mapped[str] = mapped_column(String, default="done", index=True)
    settings_json: Mapped[str] = mapped_column(Text, default="{}")
    source_alpha_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    correlation_json: Mapped[str] = mapped_column(Text, default="{}")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class PortfolioGenome(Base):
    __tablename__ = "portfolio_genomes"
    __table_args__ = (UniqueConstraint("run_id", "genome_hash", name="uq_portfolio_run_genome"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    generation: Mapped[int] = mapped_column(Integer, default=0, index=True)
    genome_hash: Mapped[str] = mapped_column(String, index=True)
    parent_genome_hash: Mapped[str] = mapped_column(String, default="", index=True)
    operation: Mapped[str] = mapped_column(String, default="seed", index=True)
    members_json: Mapped[str] = mapped_column(Text, default="[]")
    weights_json: Mapped[str] = mapped_column(Text, default="[]")
    objectives_json: Mapped[str] = mapped_column(Text, default="{}")
    pareto_rank: Mapped[int] = mapped_column(Integer, default=999, index=True)
    survived: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class MetaAlphaProposal(Base):
    __tablename__ = "meta_alpha_proposals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    mode: Mapped[str] = mapped_column(String, default="rank_blend", index=True)
    status: Mapped[str] = mapped_column(String, default="proposal", index=True)
    expression: Mapped[str] = mapped_column(Text, default="")
    source_alpha_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    dependencies_json: Mapped[str] = mapped_column(Text, default="[]")
    type_contract_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class AccountAlphaSnapshot(Base):
    """Read-only local snapshot of one alpha owned by the authenticated BRAIN user."""
    __tablename__ = "account_alpha_snapshots"
    alpha_id: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=0, index=True)
    fetched_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    status: Mapped[str] = mapped_column(String, default="", index=True)
    region: Mapped[str] = mapped_column(String, default="", index=True)
    delay: Mapped[int] = mapped_column(Integer, default=1)
    universe: Mapped[str] = mapped_column(String, default="")
    expression: Mapped[str] = mapped_column(Text, default="")
    operators_json: Mapped[str] = mapped_column(Text, default="[]")
    fields_json: Mapped[str] = mapped_column(Text, default="[]")
    datasets_json: Mapped[str] = mapped_column(Text, default="[]")
    metrics_json: Mapped[str] = mapped_column(Text, default="{}")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")


class AccountResearchSync(Base):
    __tablename__ = "account_research_syncs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    quarter: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="running", index=True)
    fetched: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    summary_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class SimResult(Base):
    """A simulated alpha and its verdict against the success gate. `passed_gate` and
    `gate_reasons` capture exactly which metrics passed/failed, so the success-rate engine
    and reporting can reason over real, per-metric outcomes."""
    __tablename__ = "sim_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    alpha_id: Mapped[str] = mapped_column(String, default="", index=True)
    expression: Mapped[str] = mapped_column(Text, default="")
    region: Mapped[str] = mapped_column(String, default="", index=True)
    delay: Mapped[int] = mapped_column(Integer, default=1)
    universe: Mapped[str] = mapped_column(String, default="")
    neutralization: Mapped[str] = mapped_column(String, default="")
    sharpe: Mapped[float] = mapped_column(Float, nullable=True)
    fitness: Mapped[float] = mapped_column(Float, nullable=True)
    turnover: Mapped[float] = mapped_column(Float, nullable=True)
    returns: Mapped[float] = mapped_column(Float, nullable=True)
    margin: Mapped[float] = mapped_column(Float, nullable=True)
    drawdown: Mapped[float] = mapped_column(Float, nullable=True)
    self_corr: Mapped[float] = mapped_column(Float, nullable=True)
    prod_corr: Mapped[float] = mapped_column(Float, nullable=True)
    powerpool_corr: Mapped[float] = mapped_column(Float, nullable=True)
    tests_failed: Mapped[int] = mapped_column(Integer, default=0)
    passed_gate: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    gate_reasons: Mapped[str] = mapped_column(Text, default="[]")
    n_ops: Mapped[int] = mapped_column(Integer, default=0)
    tagged: Mapped[str] = mapped_column(String, default="")
    test_period: Mapped[str] = mapped_column(String, default="P0Y0M0D", index=True)
    inversion_candidate: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    evidence_json: Mapped[str] = mapped_column(Text, default="{}")
    metrics_json: Mapped[str] = mapped_column(Text, default="{}")
    transfer_study_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    alpha_owner: Mapped[str] = mapped_column(String, default="", server_default="", index=True)
    alpha_source: Mapped[str] = mapped_column(String, default="", server_default="")
    configuration_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")


class TransferStudy(Base):
    """Persistent cross-market or D0/D1 research protocol and its exact shared data."""
    __tablename__ = "transfer_studies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    name: Mapped[str] = mapped_column(String, default="Transfer study")
    mode: Mapped[str] = mapped_column(String, default="regions")
    instrument: Mapped[str] = mapped_column(String, default="EQUITY")
    status: Mapped[str] = mapped_column(String, default="draft", index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    current_stage: Mapped[str] = mapped_column(String, default="setup")
    active_job_id: Mapped[str] = mapped_column(String, default="")
    contexts_json: Mapped[str] = mapped_column(Text, default="[]")
    datasets_json: Mapped[str] = mapped_column(Text, default="[]")
    selected_datasets_json: Mapped[str] = mapped_column(Text, default="[]")
    fields_json: Mapped[str] = mapped_column(Text, default="[]")
    selected_fields_json: Mapped[str] = mapped_column(Text, default="[]")
    checkpoints_json: Mapped[str] = mapped_column(Text, default="{}")
    settings_json: Mapped[str] = mapped_column(Text, default="{}")


class TransferCandidate(Base):
    __tablename__ = "transfer_candidates"
    __table_args__ = (UniqueConstraint("study_id", "fingerprint", name="uq_transfer_candidate"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    study_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    expression: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String, index=True)
    origin: Mapped[str] = mapped_column(String, default="research")
    lineage_json: Mapped[str] = mapped_column(Text, default="{}")


class AccountOptionCache(Base):
    __tablename__ = "account_option_cache"
    key: Mapped[str] = mapped_column(String, primary_key=True, default="active")
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    payload_json: Mapped[str] = mapped_column(Text, default="[]")


class OperatorRef(Base):
    """The Operator Lab's single source of truth for how each operator is used correctly:
    signature, parameter kinds (positional vs keyword), a canonical example the LLM copies,
    and notes. Seeded from the account's operator definitions + curated examples; the user can
    edit any row (user_edited=True protects it from re-seeding)."""
    __tablename__ = "operator_ref"

    # Composite key: the same operator name (add, multiply, …) exists under REGULAR/SELECTION/COMBO.
    name: Mapped[str] = mapped_column(String, primary_key=True)
    scope: Mapped[str] = mapped_column(String, primary_key=True, default="REGULAR")   # REGULAR|SELECTION|COMBO
    signature: Mapped[str] = mapped_column(String, default="")
    params_json: Mapped[str] = mapped_column(Text, default="[]")   # [{name, kind, required, default}]
    example: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    user_edited: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class Prompt(Base):
    __tablename__ = "prompts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    name: Mapped[str] = mapped_column(String, default="")
    scope: Mapped[str] = mapped_column(String, default="generate")   # generate|template
    category: Mapped[str] = mapped_column(String, default="")
    region: Mapped[str] = mapped_column(String, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    datasets_json: Mapped[str] = mapped_column(Text, default="[]")
    source_research_id: Mapped[int] = mapped_column(Integer, default=0)


class PromptRevision(Base):
    __tablename__ = "prompt_revisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    prompt_id: Mapped[int] = mapped_column(Integer, index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    body: Mapped[str] = mapped_column(Text, default="")
    protocol_json: Mapped[str] = mapped_column(Text, default="{}")
    evidence_json: Mapped[str] = mapped_column(Text, default="{}")


class ResearchCollection(Base):
    """Reusable fields/data nugget with its economic context and applicability."""
    __tablename__ = "research_collections"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    name: Mapped[str] = mapped_column(String, default="")
    theme: Mapped[str] = mapped_column(String, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    fields_json: Mapped[str] = mapped_column(Text, default="[]")
    context_json: Mapped[str] = mapped_column(Text, default="{}")


class TemplateAsset(Base):
    __tablename__ = "template_assets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    name: Mapped[str] = mapped_column(String, default="")
    template_text: Mapped[str] = mapped_column(Text, default="")
    nugget: Mapped[str] = mapped_column(Text, default="")
    context_json: Mapped[str] = mapped_column(Text, default="{}")


class TemplateRevision(Base):
    __tablename__ = "template_revisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    asset_id: Mapped[int] = mapped_column(Integer, index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    template_text: Mapped[str] = mapped_column(Text, default="")
    nugget: Mapped[str] = mapped_column(Text, default="")
    context_json: Mapped[str] = mapped_column(Text, default="{}")


class ResearchAudit(Base):
    """Immutable provenance for generation, simulation, evaluation and maintenance actions."""
    __tablename__ = "research_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    stage: Mapped[str] = mapped_column(String, index=True)
    experiment_id: Mapped[str] = mapped_column(String, default="", index=True)
    fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    provider: Mapped[str] = mapped_column(String, default="")
    model: Mapped[str] = mapped_column(String, default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    request_count: Mapped[int] = mapped_column(Integer, default=0)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")


class CatalogSnapshot(Base):
    __tablename__ = "catalog_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    name: Mapped[str] = mapped_column(String, default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")

# ── Normalized experiment intelligence kernel ──────────────────────────────────────

class Experiment(Base):
    __tablename__ = "experiments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    kind: Mapped[str] = mapped_column(String, default="research", index=True)
    status: Mapped[str] = mapped_column(String, default="active", index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    goal: Mapped[str] = mapped_column(Text, default="")
    policy: Mapped[str] = mapped_column(String, default="balanced", index=True)
    budget_json: Mapped[str] = mapped_column(Text, default="{}")
    context_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class Candidate(Base):
    __tablename__ = "candidates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String, unique=True, index=True)
    grammar: Mapped[str] = mapped_column(String, default="regular-v1", index=True)
    canonical_expression: Mapped[str] = mapped_column(Text)
    expression: Mapped[str] = mapped_column(Text)
    semantic_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    last_seen: Mapped[float] = mapped_column(Float, default=_now)


class CandidateLineage(Base):
    __tablename__ = "candidate_lineage"
    __table_args__ = (UniqueConstraint("parent_fingerprint", "child_fingerprint", "event_fingerprint", name="uq_candidate_lineage"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    experiment_id: Mapped[str] = mapped_column(String, default="", index=True)
    parent_fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    child_fingerprint: Mapped[str] = mapped_column(String, index=True)
    strategy: Mapped[str] = mapped_column(String, default="", index=True)
    operation: Mapped[str] = mapped_column(String, default="")
    event_fingerprint: Mapped[str] = mapped_column(String, index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class Configuration(Base):
    __tablename__ = "configurations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String, unique=True, index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Trial(Base):
    __tablename__ = "trials"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String, unique=True, index=True)
    experiment_id: Mapped[str] = mapped_column(String, default="", index=True)
    candidate_fingerprint: Mapped[str] = mapped_column(String, index=True)
    configuration_fingerprint: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    alpha_id: Mapped[str] = mapped_column(String, default="", index=True)
    source: Mapped[str] = mapped_column(String, default="brain")
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    error_class: Mapped[str] = mapped_column(String, default="", index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class Metric(Base):
    __tablename__ = "trial_metrics"
    __table_args__ = (UniqueConstraint("trial_fingerprint", "name", "source", name="uq_trial_metric"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trial_fingerprint: Mapped[str] = mapped_column(String, index=True)
    name: Mapped[str] = mapped_column(String, index=True)
    value: Mapped[float] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String, default="brain")
    version: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Evidence(Base):
    __tablename__ = "evidence"
    __table_args__ = (UniqueConstraint("subject_fingerprint", "kind", "context_fingerprint", name="uq_evidence_subject_kind_context"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subject_fingerprint: Mapped[str] = mapped_column(String, index=True)
    trial_fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    kind: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="available", index=True)
    context_fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    value_json: Mapped[str] = mapped_column(Text, default="{}")
    assumptions_json: Mapped[str] = mapped_column(Text, default="{}")
    uncertainty_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class OptimizerRun(Base):
    __tablename__ = "optimizer_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    experiment_id: Mapped[str] = mapped_column(String, default="", index=True)
    strategy: Mapped[str] = mapped_column(String, index=True)
    version: Mapped[str] = mapped_column(String, default="1")
    seed: Mapped[int] = mapped_column(Integer, default=0)
    budget: Mapped[int] = mapped_column(Integer, default=0)
    spent: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String, default="running", index=True)
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class ProposalEvent(Base):
    __tablename__ = "proposal_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    experiment_id: Mapped[str] = mapped_column(String, default="", index=True)
    candidate_fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    strategy: Mapped[str] = mapped_column(String, default="", index=True)
    prompt_revision_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    provider: Mapped[str] = mapped_column(String, default="")
    model: Mapped[str] = mapped_column(String, default="")
    accepted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class CandidateFeature(Base):
    __tablename__ = "candidate_features"
    __table_args__ = (UniqueConstraint("candidate_fingerprint", "version", name="uq_candidate_feature_version"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    candidate_fingerprint: Mapped[str] = mapped_column(String, index=True)
    version: Mapped[str] = mapped_column(String, default="structural-v1")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    vector_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class ModelRun(Base):
    __tablename__ = "model_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    kind: Mapped[str] = mapped_column(String, index=True)
    version: Mapped[str] = mapped_column(String, default="1")
    training_fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    calibration_json: Mapped[str] = mapped_column(Text, default="{}")
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class BrainCall(Base):
    """Privacy-preserving observability for external BRAIN operations.

    Deliberately stores no request payload, expression, credentials, session material or
    response body. It is operational provenance only: what category of call happened,
    how many attempts it needed, how long it took, and how it failed.
    """
    __tablename__ = "brain_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    call_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    trace_id: Mapped[str] = mapped_column(String, default="", index=True)
    operation: Mapped[str] = mapped_column(String, default="", index=True)
    status: Mapped[str] = mapped_column(String, default="running", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    error_class: Mapped[str] = mapped_column(String, default="", index=True)
    error_summary: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    trace_id: Mapped[str] = mapped_column(String, default="", index=True)
    experiment_id: Mapped[str] = mapped_column(String, default="", index=True)
    candidate_fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    trial_fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    actor: Mapped[str] = mapped_column(String, default="system")
    event_type: Mapped[str] = mapped_column(String, index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class JobRun(Base):
    __tablename__ = "job_runs"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    trace_id: Mapped[str] = mapped_column(String, default="", index=True)
    kind: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="queued", index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    total: Mapped[int] = mapped_column(Integer, default=0)
    done: Mapped[int] = mapped_column(Integer, default=0)
    checkpoint_json: Mapped[str] = mapped_column(Text, default="{}")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    heartbeat_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class JobEvent(Base):
    __tablename__ = "job_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(String, index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    level: Mapped[str] = mapped_column(String, default="info")
    event_type: Mapped[str] = mapped_column(String, default="progress", index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)


class EvaluationLease(Base):
    __tablename__ = "evaluation_leases"
    fingerprint: Mapped[str] = mapped_column(String, primary_key=True)
    owner_job_id: Mapped[str] = mapped_column(String, default="", index=True)
    acquired_at: Mapped[float] = mapped_column(Float, default=_now)
    expires_at: Mapped[float] = mapped_column(Float, index=True)

# ── Research OS P5: revisioned hypotheses + notebook ───────────────────────────────

class HypothesisRevision(Base):
    """Immutable revision of a saved research hypothesis.

    The payload is intentionally split into thesis/rationale/assumptions/falsification and
    implementation-family JSON so speculative economic reasoning cannot be silently rewritten
    as empirical evidence. Evidence summaries are descriptive links to measured trials only.
    """
    __tablename__ = "hypothesis_revisions"
    __table_args__ = (UniqueConstraint("hypothesis_id", "revision", name="uq_hypothesis_revision"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    hypothesis_id: Mapped[int] = mapped_column(Integer, index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1, index=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    status: Mapped[str] = mapped_column(String, default="draft", index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    statement: Mapped[str] = mapped_column(Text, default="")
    rationale: Mapped[str] = mapped_column(Text, default="")
    falsification: Mapped[str] = mapped_column(Text, default="")
    assumptions_json: Mapped[str] = mapped_column(Text, default="[]")
    source_fields_json: Mapped[str] = mapped_column(Text, default="[]")
    source_datasets_json: Mapped[str] = mapped_column(Text, default="[]")
    context_json: Mapped[str] = mapped_column(Text, default="{}")
    implementation_families_json: Mapped[str] = mapped_column(Text, default="[]")
    evidence_json: Mapped[str] = mapped_column(Text, default="{}")
    note: Mapped[str] = mapped_column(Text, default="")


class NotebookEntry(Base):
    """A durable research-journal timeline entry with optional links to ACE objects."""
    __tablename__ = "notebook_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now, index=True)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)
    kind: Mapped[str] = mapped_column(String, default="note", index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    hypothesis_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    hypothesis_revision_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    experiment_id: Mapped[str] = mapped_column(String, default="", index=True)
    candidate_fingerprint: Mapped[str] = mapped_column(String, default="", index=True)
    evolution_run_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    context_json: Mapped[str] = mapped_column(Text, default="{}")


class MemeticPreview(Base):
    """One immutable plan and at most one allocated Regular run per preview."""
    __tablename__ = "memetic_previews"

    preview_id: Mapped[str] = mapped_column(String, primary_key=True)
    owner: Mapped[str] = mapped_column(String)
    session_epoch: Mapped[int] = mapped_column(Integer)
    engine: Mapped[str] = mapped_column(String)
    draft_revision: Mapped[int] = mapped_column(Integer)
    digest: Mapped[str] = mapped_column(String)
    catalog_revision: Mapped[str] = mapped_column(String)
    budget: Mapped[str] = mapped_column(Text)
    plan: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[float] = mapped_column(Float)
    reserved_run_id: Mapped[str | None] = mapped_column(String, unique=True)
    state: Mapped[str] = mapped_column(String)

class MemeticDraft(Base):
    """Append-only, account-owned drafts. One successor per immutable revision."""
    __tablename__ = "memetic_drafts"
    draft_id: Mapped[str] = mapped_column(String, primary_key=True)
    previous: Mapped[str | None] = mapped_column(String, unique=True)
    owner: Mapped[str] = mapped_column(String)
    revision: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String)
    target: Mapped[str] = mapped_column(String)
    parent_ids: Mapped[str] = mapped_column(Text)
    market: Mapped[str] = mapped_column(Text)
    datasets: Mapped[str] = mapped_column(Text)
    fields: Mapped[str] = mapped_column(Text)
    expressions: Mapped[str] = mapped_column(Text)
    settings: Mapped[str] = mapped_column(Text)
    conflicts: Mapped[str] = mapped_column(Text)


class SearchRun(Base):
    __tablename__ = "search_runs"
    run_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner: Mapped[str] = mapped_column(String, index=True)
    kind: Mapped[str] = mapped_column(String, default="evolution")
    preview_id: Mapped[str] = mapped_column(String, unique=True)
    digest: Mapped[str] = mapped_column(String)
    protocol_json: Mapped[str] = mapped_column(Text)
    seed: Mapped[int] = mapped_column(Integer)
    budget: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String, default="preview")
    command: Mapped[str] = mapped_column(String, default="")
    job_id: Mapped[str] = mapped_column(String, default="", index=True)
    checkpoint_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)
    updated_at: Mapped[float] = mapped_column(Float, default=_now)


class SearchTrial(Base):
    __tablename__ = "search_trials"
    __table_args__ = (UniqueConstraint("owner", "run_id", "ordinal"),
                      UniqueConstraint("owner", "run_id", "fingerprint"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner: Mapped[str] = mapped_column(String, index=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String, index=True)
    generation: Mapped[int] = mapped_column(Integer)
    phase: Mapped[str] = mapped_column(String)
    group_id: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String)
    source: Mapped[str] = mapped_column(String)
    receipt: Mapped[str] = mapped_column(String, default="")
    data_json: Mapped[str] = mapped_column(Text)


class ResearchStudy(Base):
    __tablename__ = "research_studies"
    __table_args__ = (
        UniqueConstraint("account_id", "id", name="uq_research_studies_account_id"),
        Index("ix_research_studies_account_created", "account_id", "created_at"),
        Index("ix_research_studies_account_status", "account_id", "status"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    design: Mapped[str] = mapped_column(Text)
    execution_mode: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    is_phase: Mapped[str] = mapped_column(Text)
    profile: Mapped[str] = mapped_column(Text)
    profile_key: Mapped[str] = mapped_column(Text)
    catalog_version: Mapped[str] = mapped_column(Text)
    catalog_hash: Mapped[str] = mapped_column(Text)
    probe_terms: Mapped[str] = mapped_column(Text)
    train_dates: Mapped[str] = mapped_column(Text)
    validation_dates: Mapped[str] = mapped_column(Text)
    final_dates: Mapped[str] = mapped_column(Text)
    seed: Mapped[int] = mapped_column(BigInteger)
    comparison_factor: Mapped[str | None] = mapped_column(Text)
    protocol: Mapped[str] = mapped_column(Text)
    budget: Mapped[str] = mapped_column(Text)
    exploratory: Mapped[bool] = mapped_column(Boolean)
    exploratory_reasons: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    config_locked_at: Mapped[datetime | None] = mapped_column(DateTime)
    live_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    shortlist_locked_at: Mapped[datetime | None] = mapped_column(DateTime)


class ResearchArm(Base):
    __tablename__ = "research_arms"
    __table_args__ = (
        UniqueConstraint("account_id", "id", name="uq_research_arms_account_id"),
        UniqueConstraint("account_id", "study_id", "role", name="uq_research_arms_account_study_role"),
        ForeignKeyConstraint(
            ["account_id", "study_id"],
            ["research_studies.account_id", "research_studies.id"],
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    study_id: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    method: Mapped[str] = mapped_column(Text)
    allocation_policy: Mapped[str | None] = mapped_column(Text)
    config: Mapped[str] = mapped_column(Text)
    checkpoint: Mapped[str] = mapped_column(Text)
    shortlist: Mapped[str | None] = mapped_column(Text)
    shortlist_hash: Mapped[str | None] = mapped_column(Text)


class ResearchCandidate(Base):
    __tablename__ = "research_candidates"
    __table_args__ = (
        UniqueConstraint("account_id", "id", name="uq_research_candidates_account_id"),
        UniqueConstraint("account_id", "arm_id", "candidate_key", name="uq_research_candidates_account_arm_key"),
        ForeignKeyConstraint(
            ["account_id", "study_id"],
            ["research_studies.account_id", "research_studies.id"],
        ),
        ForeignKeyConstraint(["account_id", "arm_id"], ["research_arms.account_id", "research_arms.id"]),
        ForeignKeyConstraint(
            ["account_id", "simulation_owner_id"],
            ["research_candidates.account_id", "research_candidates.id"],
        ),
        ForeignKeyConstraint(
            ["account_id", "reused_observation_id"],
            ["alpha_observations.account_id", "alpha_observations.id"],
        ),
        Index("ix_research_candidates_account_study", "account_id", "study_id"),
        Index("ix_research_candidates_account_dossier", "account_id", "dossier_key"),
        Index(
            "uq_rc_active_eval",
            "account_id",
            "evaluation_key",
            unique=True,
            sqlite_where=text(
                "evaluation_key IS NOT NULL AND simulation_use = 'NEW' "
                "AND simulation_state IN ('RESERVED','SENDING','RECONCILING','ACCEPTED','COMPLETE')"
            ),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    study_id: Mapped[str] = mapped_column(Text)
    arm_id: Mapped[str] = mapped_column(Text)
    candidate_key: Mapped[str] = mapped_column(Text)
    evaluation_key: Mapped[str | None] = mapped_column(Text)
    dossier_key: Mapped[str] = mapped_column(Text)
    expression: Mapped[str | None] = mapped_column(Text)
    selection: Mapped[str | None] = mapped_column(Text)
    combo: Mapped[str | None] = mapped_column(Text)
    settings: Mapped[str] = mapped_column(Text)
    lineage: Mapped[str] = mapped_column(Text)
    decision: Mapped[str] = mapped_column(Text)
    decision_reason: Mapped[str | None] = mapped_column(Text)
    simulation_use: Mapped[str] = mapped_column(Text)
    simulation_state: Mapped[str] = mapped_column(Text)
    simulation_owner_id: Mapped[str | None] = mapped_column(Text)
    reused_observation_id: Mapped[str | None] = mapped_column(Text)
    attempt_no: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    group_key: Mapped[str | None] = mapped_column(Text)
    child_index: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class AlphaObservation(Base):
    __tablename__ = "alpha_observations"
    __table_args__ = (
        UniqueConstraint("account_id", "id", name="uq_alpha_observations_account_id"),
        UniqueConstraint("account_id", "event_key", name="uq_alpha_observations_account_event_key"),
        ForeignKeyConstraint(
            ["account_id", "study_id"],
            ["research_studies.account_id", "research_studies.id"],
        ),
        ForeignKeyConstraint(["account_id", "arm_id"], ["research_arms.account_id", "research_arms.id"]),
        ForeignKeyConstraint(
            ["account_id", "candidate_id"],
            ["research_candidates.account_id", "research_candidates.id"],
        ),
        Index("ix_alpha_observations_account_dossier", "account_id", "dossier_key", "recorded_at"),
        Index("ix_alpha_observations_account_study", "account_id", "study_id"),
        Index("ix_alpha_observations_account_arm", "account_id", "arm_id"),
        Index("ix_alpha_observations_account_candidate", "account_id", "candidate_id"),
        Index(
            "uq_ao_dossier_opened",
            "account_id",
            "dossier_key",
            unique=True,
            sqlite_where=text("event = 'DOSSIER_OPENED'"),
        ),
        Index(
            "uq_ao_dossier_linked",
            "account_id",
            "dossier_key",
            unique=True,
            sqlite_where=text("event = 'DOSSIER_LINKED'"),
        ),
        Index(
            "uq_ao_alpha_bound_id",
            "account_id",
            "alpha_id",
            unique=True,
            sqlite_where=text("event = 'ALPHA_BOUND' AND alpha_id IS NOT NULL"),
        ),
        Index(
            "uq_ao_alpha_bound_key",
            "account_id",
            "dossier_key",
            unique=True,
            sqlite_where=text("event = 'ALPHA_BOUND'"),
        ),
        Index(
            "uq_ao_sim_accepted_cand",
            "account_id",
            "candidate_id",
            unique=True,
            sqlite_where=text("event = 'SIM_ACCEPTED' AND candidate_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    event_key: Mapped[str] = mapped_column(Text)
    dossier_key: Mapped[str] = mapped_column(Text)
    canonical_dossier_key: Mapped[str | None] = mapped_column(Text)
    alpha_id: Mapped[str | None] = mapped_column(Text)
    study_id: Mapped[str | None] = mapped_column(Text)
    arm_id: Mapped[str | None] = mapped_column(Text)
    candidate_id: Mapped[str | None] = mapped_column(Text)
    event: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    is_slice: Mapped[str] = mapped_column(Text)
    provider_group_id: Mapped[str | None] = mapped_column(Text)
    provider_child_id: Mapped[str | None] = mapped_column(Text)
    attempt_no: Mapped[int | None] = mapped_column(Integer)
    evidence: Mapped[str] = mapped_column(Text)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime)
    recorded_at: Mapped[datetime] = mapped_column(DateTime)


class AlphaWatchlist(Base):
    __tablename__ = "alpha_watchlist"
    __table_args__ = (
        Index("ix_alpha_watchlist_account_watched", "account_id", "is_watched", "changed_at"),
    )

    account_id: Mapped[str] = mapped_column(Text, primary_key=True)
    dossier_key: Mapped[str] = mapped_column(Text, primary_key=True)
    is_watched: Mapped[bool] = mapped_column(Boolean)
    note: Mapped[str | None] = mapped_column(Text)
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime)
    changed_at: Mapped[datetime] = mapped_column(DateTime)


class CorrelationRecheckJob(Base):
    __tablename__ = "correlation_recheck_jobs"
    __table_args__ = (
        Index("ix_correlation_recheck_jobs_account_due", "account_id", "status", "retry_at"),
        Index("ix_correlation_recheck_jobs_account_dossier", "account_id", "dossier_key"),
        Index(
            "uq_crj_open",
            "account_id",
            "alpha_id",
            "check_type",
            unique=True,
            sqlite_where=text("status IN ('QUEUED','RUNNING','WAITING_AUTH','RETRY_WAIT')"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    dossier_key: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str] = mapped_column(Text)
    check_type: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class OsmosisSnapshot(Base):
    __tablename__ = "osmosis_snapshots"
    __table_args__ = (
        CheckConstraint("length(account_id) > 0", name="ck_osmosis_snapshots_account_id"),
        CheckConstraint("length(scope_key) > 0", name="ck_osmosis_snapshots_scope_key"),
        CheckConstraint("source IN ('LIVE', 'IMPORT')", name="ck_osmosis_snapshots_source"),
        CheckConstraint("status IN ('COMPLETE', 'PARTIAL')", name="ck_osmosis_snapshots_status"),
        CheckConstraint(
            "length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_snapshots_snapshot_hash",
        ),
        CheckConstraint(
            "json_valid(scope_state_json) AND json_type(scope_state_json) = 'object'",
            name="ck_osmosis_snapshots_scope_state_json",
        ),
        CheckConstraint(
            "json_valid(eligibility_json) AND json_type(eligibility_json) = 'object'",
            name="ck_osmosis_snapshots_eligibility_json",
        ),
        CheckConstraint(
            "json_valid(rules_json) AND json_type(rules_json) = 'object'",
            name="ck_osmosis_snapshots_rules_json",
        ),
        CheckConstraint(
            "json_valid(coverage_json) AND json_type(coverage_json) = 'object'",
            name="ck_osmosis_snapshots_coverage_json",
        ),
        CheckConstraint(
            "json_valid(pnl_json) AND json_type(pnl_json) = 'object'",
            name="ck_osmosis_snapshots_pnl_json",
        ),
        CheckConstraint(
            "json_valid(correlation_json) AND json_type(correlation_json) = 'object'",
            name="ck_osmosis_snapshots_correlation_json",
        ),
        CheckConstraint(
            "json_valid(official_metrics_json) AND json_type(official_metrics_json) = 'object'",
            name="ck_osmosis_snapshots_official_metrics_json",
        ),
        UniqueConstraint("account_id", "scope_key", "id", name="uq_osmosis_snapshots_account_scope_id"),
        UniqueConstraint(
            "account_id",
            "scope_key",
            "snapshot_hash",
            name="uq_osmosis_snapshots_account_scope_hash",
        ),
        Index(
            "ix_osmosis_snapshots_scope_status_as_of",
            "account_id",
            "scope_key",
            "status",
            text("as_of DESC"),
            text("created_at DESC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    scope_key: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    snapshot_hash: Mapped[str] = mapped_column(Text)
    scope_state_json: Mapped[str] = mapped_column(Text)
    eligibility_json: Mapped[str] = mapped_column(Text)
    rules_json: Mapped[str] = mapped_column(Text)
    coverage_json: Mapped[str] = mapped_column(Text)
    pnl_json: Mapped[str] = mapped_column(Text)
    correlation_json: Mapped[str] = mapped_column(Text)
    official_metrics_json: Mapped[str] = mapped_column(Text)


class OsmosisPolicyList(Base):
    __tablename__ = "osmosis_policy_lists"
    __table_args__ = (
        CheckConstraint("length(account_id) > 0", name="ck_osmosis_policy_lists_account_id"),
        CheckConstraint("length(scope_key) > 0", name="ck_osmosis_policy_lists_scope_key"),
        CheckConstraint(
            "policy_kind IN ('BLACKLIST', 'PROTECT')",
            name="ck_osmosis_policy_lists_policy_kind",
        ),
        CheckConstraint("length(alpha_id) > 0", name="ck_osmosis_policy_lists_alpha_id"),
        CheckConstraint("active IN (0, 1)", name="ck_osmosis_policy_lists_active"),
        UniqueConstraint(
            "account_id",
            "scope_key",
            "policy_kind",
            "alpha_id",
            name="uq_osmosis_policy_lists_entry",
        ),
        Index("ix_osmosis_policy_lists_scope_active", "account_id", "scope_key", "active", "policy_kind"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    scope_key: Mapped[str] = mapped_column(Text)
    policy_kind: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))


class OsmosisPlan(Base):
    __tablename__ = "osmosis_plans"
    __table_args__ = (
        CheckConstraint("length(account_id) > 0", name="ck_osmosis_plans_account_id"),
        CheckConstraint("length(scope_key) > 0", name="ck_osmosis_plans_scope_key"),
        CheckConstraint("action IN ('APPLY', 'CLEAR', 'RESUME', 'ROLLBACK')", name="ck_osmosis_plans_action"),
        CheckConstraint(
            "method IS NULL OR method IN ('equal_weight', 'shrinkage_max_sharpe', 'min_variance', "
            "'risk_parity', 'mixed_quality', 'mdc', 'inverse_vol', 'greedy_sharpe')",
            name="ck_osmosis_plans_method",
        ),
        CheckConstraint("status IN ('SEALED', 'BLOCKED')", name="ck_osmosis_plans_status"),
        CheckConstraint(
            "feasibility IN ('FEASIBLE', 'INFEASIBLE_POOL', 'BLOCKED')",
            name="ck_osmosis_plans_feasibility",
        ),
        CheckConstraint(
            "length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_plans_snapshot_hash",
        ),
        CheckConstraint(
            "length(config_hash) = 64 AND config_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_plans_config_hash",
        ),
        CheckConstraint(
            "length(plan_hash) = 64 AND plan_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_plans_plan_hash",
        ),
        CheckConstraint(
            "json_valid(config_json) AND json_type(config_json) = 'object'",
            name="ck_osmosis_plans_config_json",
        ),
        CheckConstraint(
            "json_valid(allocation_json) AND json_type(allocation_json) = 'object'",
            name="ck_osmosis_plans_allocation_json",
        ),
        CheckConstraint(
            "target_state_json IS NULL OR "
            "(json_valid(target_state_json) AND json_type(target_state_json) = 'object')",
            name="ck_osmosis_plans_target_state_json",
        ),
        CheckConstraint(
            "rollback_plan_json IS NULL OR "
            "(json_valid(rollback_plan_json) AND json_type(rollback_plan_json) = 'object')",
            name="ck_osmosis_plans_rollback_plan_json",
        ),
        CheckConstraint(
            "comparison_report_json IS NULL OR "
            "(json_valid(comparison_report_json) AND json_type(comparison_report_json) = 'object')",
            name="ck_osmosis_plans_comparison_report_json",
        ),
        CheckConstraint(
            "(action != 'APPLY' OR method IS NOT NULL) "
            "AND (action != 'CLEAR' OR method IS NULL)",
            name="ck_osmosis_plans_action_method",
        ),
        CheckConstraint(
            "(status = 'SEALED' AND feasibility = 'FEASIBLE' AND sealed_at IS NOT NULL "
            "AND target_state_json IS NOT NULL AND rollback_plan_json IS NOT NULL) "
            "OR (status = 'BLOCKED' AND feasibility IN ('INFEASIBLE_POOL', 'BLOCKED') "
            "AND sealed_at IS NULL AND target_state_json IS NULL AND rollback_plan_json IS NULL)",
            name="ck_osmosis_plans_seal_state",
        ),
        UniqueConstraint("account_id", "scope_key", "id", name="uq_osmosis_plans_account_scope_id"),
        ForeignKeyConstraint(
            ["account_id", "scope_key", "snapshot_id"],
            ["osmosis_snapshots.account_id", "osmosis_snapshots.scope_key", "osmosis_snapshots.id"],
            name="fk_osmosis_plans_snapshot",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "ix_osmosis_plans_scope_history",
            "account_id",
            "scope_key",
            text("created_at DESC"),
            text("id ASC"),
        ),
        Index(
            "ix_osmosis_plans_scope_method_status",
            "account_id",
            "scope_key",
            "method",
            "status",
            text("created_at DESC"),
        ),
        Index("ix_osmosis_plans_scope_snapshot", "account_id", "scope_key", "snapshot_id"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    scope_key: Mapped[str] = mapped_column(Text)
    snapshot_id: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    method: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    feasibility: Mapped[str] = mapped_column(Text)
    snapshot_hash: Mapped[str] = mapped_column(Text)
    config_hash: Mapped[str] = mapped_column(Text)
    plan_hash: Mapped[str] = mapped_column(Text)
    config_json: Mapped[str] = mapped_column(Text)
    allocation_json: Mapped[str] = mapped_column(Text)
    target_state_json: Mapped[str | None] = mapped_column(Text)
    rollback_plan_json: Mapped[str | None] = mapped_column(Text)
    comparison_report_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class OsmosisApplyJob(Base):
    __tablename__ = "osmosis_apply_jobs"
    __table_args__ = (
        CheckConstraint("length(account_id) > 0", name="ck_osmosis_apply_jobs_account_id"),
        CheckConstraint("length(scope_key) > 0", name="ck_osmosis_apply_jobs_scope_key"),
        CheckConstraint(
            "action IN ('APPLY', 'CLEAR', 'RESUME', 'ROLLBACK')",
            name="ck_osmosis_apply_jobs_action",
        ),
        CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'VERIFYING', 'APPLIED', "
            "'PARTIAL_APPLIED', 'NEEDS_RECONCILE', 'ABORTED')",
            name="ck_osmosis_apply_jobs_status",
        ),
        CheckConstraint("holds_scope_lock IN (0, 1)", name="ck_osmosis_apply_jobs_holds_scope_lock"),
        CheckConstraint(
            "length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_apply_jobs_snapshot_hash",
        ),
        CheckConstraint(
            "length(config_hash) = 64 AND config_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_apply_jobs_config_hash",
        ),
        CheckConstraint(
            "length(plan_hash) = 64 AND plan_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_apply_jobs_plan_hash",
        ),
        CheckConstraint(
            "json_valid(before_state_json) AND json_type(before_state_json) = 'object'",
            name="ck_osmosis_apply_jobs_before_state_json",
        ),
        CheckConstraint(
            "json_valid(target_state_json) AND json_type(target_state_json) = 'object'",
            name="ck_osmosis_apply_jobs_target_state_json",
        ),
        CheckConstraint(
            "readback_state_json IS NULL OR "
            "(json_valid(readback_state_json) AND json_type(readback_state_json) = 'object')",
            name="ck_osmosis_apply_jobs_readback_state_json",
        ),
        CheckConstraint(
            "json_valid(rollback_plan_json) AND json_type(rollback_plan_json) = 'object'",
            name="ck_osmosis_apply_jobs_rollback_plan_json",
        ),
        CheckConstraint(
            "(action IN ('RESUME', 'ROLLBACK') AND parent_job_id IS NOT NULL AND parent_job_id <> id) "
            "OR (action IN ('APPLY', 'CLEAR') AND parent_job_id IS NULL)",
            name="ck_osmosis_apply_jobs_parent_action",
        ),
        CheckConstraint(
            "(status IN ('QUEUED', 'RUNNING', 'VERIFYING', 'NEEDS_RECONCILE') AND holds_scope_lock = 1) "
            "OR (status IN ('APPLIED', 'ABORTED') AND holds_scope_lock = 0) "
            "OR (status = 'PARTIAL_APPLIED' AND (holds_scope_lock = 1 OR reconciled_at IS NOT NULL))",
            name="ck_osmosis_apply_jobs_scope_lock",
        ),
        CheckConstraint(
            "(status IN ('RUNNING', 'VERIFYING') AND owner_token IS NOT NULL) "
            "OR (status NOT IN ('RUNNING', 'VERIFYING') AND owner_token IS NULL)",
            name="ck_osmosis_apply_jobs_owner",
        ),
        CheckConstraint(
            "status NOT IN ('APPLIED', 'PARTIAL_APPLIED') "
            "OR (readback_state_json IS NOT NULL AND reconciled_at IS NOT NULL)",
            name="ck_osmosis_apply_jobs_readback",
        ),
        UniqueConstraint("account_id", "scope_key", "id", name="uq_osmosis_apply_jobs_account_scope_id"),
        UniqueConstraint(
            "account_id",
            "scope_key",
            "confirmation_id",
            name="uq_osmosis_apply_jobs_confirmation",
        ),
        ForeignKeyConstraint(
            ["account_id", "scope_key", "plan_id"],
            ["osmosis_plans.account_id", "osmosis_plans.scope_key", "osmosis_plans.id"],
            name="fk_osmosis_apply_jobs_plan",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "scope_key", "parent_job_id"],
            ["osmosis_apply_jobs.account_id", "osmosis_apply_jobs.scope_key", "osmosis_apply_jobs.id"],
            name="fk_osmosis_apply_jobs_parent",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "uq_osmosis_apply_jobs_scope_lock",
            "account_id",
            "scope_key",
            unique=True,
            sqlite_where=text("holds_scope_lock = 1"),
        ),
        Index(
            "ix_osmosis_apply_jobs_scope_history",
            "account_id",
            "scope_key",
            text("created_at DESC"),
            text("id ASC"),
        ),
        Index(
            "ix_osmosis_apply_jobs_scope_action_status",
            "account_id",
            "scope_key",
            "action",
            "status",
            text("created_at DESC"),
        ),
        Index("ix_osmosis_apply_jobs_scope_plan", "account_id", "scope_key", "plan_id"),
        Index("ix_osmosis_apply_jobs_scope_parent", "account_id", "scope_key", "parent_job_id"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    scope_key: Mapped[str] = mapped_column(Text)
    plan_id: Mapped[str] = mapped_column(Text)
    parent_job_id: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    holds_scope_lock: Mapped[bool] = mapped_column(Boolean)
    owner_token: Mapped[str | None] = mapped_column(Text)
    confirmation_id: Mapped[str] = mapped_column(Text)
    snapshot_hash: Mapped[str] = mapped_column(Text)
    config_hash: Mapped[str] = mapped_column(Text)
    plan_hash: Mapped[str] = mapped_column(Text)
    before_state_json: Mapped[str] = mapped_column(Text)
    target_state_json: Mapped[str] = mapped_column(Text)
    readback_state_json: Mapped[str | None] = mapped_column(Text)
    rollback_plan_json: Mapped[str] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(Text)
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class OsmosisWriteReceipt(Base):
    __tablename__ = "osmosis_write_receipts"
    __table_args__ = (
        CheckConstraint("length(account_id) > 0", name="ck_osmosis_write_receipts_account_id"),
        CheckConstraint("length(scope_key) > 0", name="ck_osmosis_write_receipts_scope_key"),
        CheckConstraint("length(alpha_id) > 0", name="ck_osmosis_write_receipts_alpha_id"),
        CheckConstraint(
            "status IN ('PENDING', 'SENT', 'CONFIRMED', 'FAILED', 'AMBIGUOUS')",
            name="ck_osmosis_write_receipts_status",
        ),
        CheckConstraint(
            "before_points IS NULL OR (typeof(before_points) = 'integer' AND before_points >= 0)",
            name="ck_osmosis_write_receipts_before_points",
        ),
        CheckConstraint(
            "target_points IS NULL OR (typeof(target_points) = 'integer' AND target_points >= 0)",
            name="ck_osmosis_write_receipts_target_points",
        ),
        CheckConstraint(
            "sent_points IS NULL OR (typeof(sent_points) = 'integer' AND sent_points >= 0)",
            name="ck_osmosis_write_receipts_sent_points",
        ),
        CheckConstraint(
            "readback_points IS NULL OR (typeof(readback_points) = 'integer' AND readback_points >= 0)",
            name="ck_osmosis_write_receipts_readback_points",
        ),
        CheckConstraint(
            "http_status IS NULL OR (typeof(http_status) = 'integer' AND http_status BETWEEN 100 AND 599)",
            name="ck_osmosis_write_receipts_http_status",
        ),
        CheckConstraint(
            "retry_after_seconds IS NULL OR (typeof(retry_after_seconds) = 'integer' AND retry_after_seconds >= 0)",
            name="ck_osmosis_write_receipts_retry_after_seconds",
        ),
        CheckConstraint("before_points IS NOT target_points", name="ck_osmosis_write_receipts_changed"),
        CheckConstraint(
            "(status = 'PENDING' AND sent_at IS NULL AND sent_points IS NULL) "
            "OR (status != 'PENDING' AND sent_at IS NOT NULL AND sent_points IS target_points)",
            name="ck_osmosis_write_receipts_send",
        ),
        CheckConstraint(
            "(readback_at IS NOT NULL OR readback_points IS NULL) "
            "AND (status != 'CONFIRMED' OR (readback_at IS NOT NULL AND readback_points IS target_points))",
            name="ck_osmosis_write_receipts_readback",
        ),
        CheckConstraint(
            "(http_status IS NULL AND response_at IS NULL) "
            "OR (http_status IS NOT NULL AND response_at IS NOT NULL AND sent_at IS NOT NULL)",
            name="ck_osmosis_write_receipts_response",
        ),
        CheckConstraint(
            "((status IN ('CONFIRMED', 'FAILED') AND resolved_at IS NOT NULL) "
            "OR (status NOT IN ('CONFIRMED', 'FAILED') AND resolved_at IS NULL)) "
            "AND (status NOT IN ('FAILED', 'AMBIGUOUS') OR error_code IS NOT NULL)",
            name="ck_osmosis_write_receipts_resolution",
        ),
        UniqueConstraint(
            "account_id",
            "scope_key",
            "job_id",
            "alpha_id",
            name="uq_osmosis_write_receipts_job_alpha",
        ),
        ForeignKeyConstraint(
            ["account_id", "scope_key", "job_id"],
            ["osmosis_apply_jobs.account_id", "osmosis_apply_jobs.scope_key", "osmosis_apply_jobs.id"],
            name="fk_osmosis_write_receipts_job",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "ix_osmosis_write_receipts_job_status",
            "account_id",
            "scope_key",
            "job_id",
            "status",
            "alpha_id",
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    scope_key: Mapped[str] = mapped_column(Text)
    job_id: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    before_points: Mapped[int | None] = mapped_column(Integer)
    target_points: Mapped[int | None] = mapped_column(Integer)
    sent_points: Mapped[int | None] = mapped_column(Integer)
    readback_points: Mapped[int | None] = mapped_column(Integer)
    http_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(Text)
    retry_after_seconds: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    response_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    readback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class SubmissionOsPoolSnapshot(Base):
    __tablename__ = "submission_os_pool_snapshots"
    __table_args__ = (
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("typeof(ttl_hours) = 'integer' AND ttl_hours > 0"),
        CheckConstraint("source IN ('LIVE', 'IMPORT')"),
        CheckConstraint("status IN ('COMPLETE', 'PARTIAL')"),
        CheckConstraint("length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("CASE WHEN json_valid(alphas_json) THEN json_type(alphas_json) = 'array' ELSE 0 END"),
        CheckConstraint("CASE WHEN json_valid(pnl_json) THEN json_type(pnl_json) = 'object' ELSE 0 END"),
        CheckConstraint(
            "CASE WHEN json_valid(coverage_json) THEN json_type(coverage_json) = 'object' ELSE 0 END",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_submission_os_pool_scope_id"),
        UniqueConstraint("account_id", "region", "snapshot_hash", name="uq_submission_os_pool_scope_hash"),
        Index(
            "ix_submission_os_pool_scope_as_of",
            "account_id",
            "region",
            text("as_of DESC"),
            text("created_at DESC"),
            text("id DESC"),
        ),
        Index(
            "ix_submission_os_pool_scope_status",
            "account_id",
            "region",
            "status",
            text("as_of DESC"),
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    ttl_hours: Mapped[int] = mapped_column(Integer, server_default=text("24"))
    source: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    snapshot_hash: Mapped[str] = mapped_column(Text)
    alphas_json: Mapped[str] = mapped_column(Text)
    pnl_json: Mapped[str] = mapped_column(Text)
    coverage_json: Mapped[str] = mapped_column(Text)


class SubmissionClassification(Base):
    __tablename__ = "submission_classifications"
    __table_args__ = (
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(trim(alpha_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("typeof(delay) = 'integer' AND delay >= 0"),
        CheckConstraint("length(evidence_hash) = 64 AND evidence_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("length(trim(language)) > 0"),
        CheckConstraint(
            "expression_hash IS NULL OR (length(expression_hash) = 64 AND expression_hash NOT GLOB "
            "'*[^0-9a-f]*')",
        ),
        CheckConstraint("operator_count_source IN ('BRAIN_GROSS', 'BRAIN_PP_NET', 'LOCAL', 'UNKNOWN')"),
        CheckConstraint("operators_pp IS NULL OR (typeof(operators_pp) = 'integer' AND operators_pp >= 0)"),
        CheckConstraint("n_fields IS NULL OR (typeof(n_fields) = 'integer' AND n_fields >= 0)"),
        CheckConstraint(
            "CASE WHEN json_valid(expression_budget_json) THEN json_type(expression_budget_json) = 'object' "
            "ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(free_operators_json) THEN json_type(free_operators_json) = 'object' ELSE "
            "0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(excluded_grouping_fields_json) THEN "
            "json_type(excluded_grouping_fields_json) = 'array' ELSE 0 END",
        ),
        CheckConstraint("CASE WHEN json_valid(fields_json) THEN json_type(fields_json) = 'array' ELSE 0 END"),
        CheckConstraint(
            "CASE WHEN json_valid(datasets_json) THEN json_type(datasets_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "single_dataset IS NULL OR (typeof(single_dataset) = 'integer' AND single_dataset IN (0, 1))",
        ),
        CheckConstraint(
            "combined_label IN ('PP+ATOM+REGULAR', 'PP+REGULAR', 'PP+ATOM', 'PURE_PP', 'ATOM+REGULAR', "
            "'ATOM', 'REGULAR', 'NONE')",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(track_results_json) THEN json_type(track_results_json) = 'object' ELSE 0 "
            "END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(native_checks_json) THEN json_type(native_checks_json) = 'object' ELSE 0 "
            "END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(local_corr_json) THEN json_type(local_corr_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint("typeof(ac10_submit_locked) = 'integer' AND ac10_submit_locked IN (0, 1)"),
        CheckConstraint(
            "CASE WHEN json_valid(regular_blockers_json) THEN json_type(regular_blockers_json) = 'array' "
            "ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(pp_blockers_json) THEN json_type(pp_blockers_json) = 'array' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(atom_blockers_json) THEN json_type(atom_blockers_json) = 'array' ELSE 0 "
            "END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(pp_themes_matched_json) THEN json_type(pp_themes_matched_json) = 'array' "
            "ELSE 0 END",
        ),
        CheckConstraint("typeof(description_missing) = 'integer' AND description_missing IN (0, 1)"),
        CheckConstraint(
            "CASE WHEN json_valid(description_check_json) THEN json_type(description_check_json) = 'object' "
            "ELSE 0 END",
        ),
        UniqueConstraint("account_id", "id", name="uq_submission_classification_account_id"),
        UniqueConstraint(
            "account_id",
            "region",
            "delay",
            "alpha_id",
            "id",
            name="uq_submission_classification_alpha_id",
        ),
        UniqueConstraint(
            "account_id",
            "region",
            "delay",
            "alpha_id",
            "evidence_hash",
            name="uq_submission_classification_evidence",
        ),
        ForeignKeyConstraint(
            ["account_id", "region", "os_pool_snapshot_id"],
            [
                "submission_os_pool_snapshots.account_id",
                "submission_os_pool_snapshots.region",
                "submission_os_pool_snapshots.id",
            ],
            name="fk_submission_classification_os_scope",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "ix_submission_classification_alpha_latest",
            "account_id",
            "alpha_id",
            text("evaluated_at DESC"),
            text("created_at DESC"),
            text("id DESC"),
        ),
        Index(
            "ix_submission_classification_scope_label",
            "account_id",
            "region",
            "combined_label",
            text("evaluated_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    delay: Mapped[int] = mapped_column(Integer)
    os_pool_snapshot_id: Mapped[str | None] = mapped_column(Text)
    evidence_hash: Mapped[str] = mapped_column(Text)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    language: Mapped[str] = mapped_column(Text)
    expression_hash: Mapped[str | None] = mapped_column(Text)
    operator_count_source: Mapped[str] = mapped_column(Text)
    operators_pp: Mapped[int | None] = mapped_column(Integer)
    n_fields: Mapped[int | None] = mapped_column(Integer)
    expression_budget_json: Mapped[str] = mapped_column(Text)
    free_operators_json: Mapped[str] = mapped_column(Text)
    excluded_grouping_fields_json: Mapped[str] = mapped_column(Text)
    fields_json: Mapped[str] = mapped_column(Text)
    datasets_json: Mapped[str] = mapped_column(Text)
    single_dataset: Mapped[bool | None] = mapped_column(Boolean(create_constraint=False))
    combined_label: Mapped[str] = mapped_column(Text)
    track_results_json: Mapped[str] = mapped_column(Text)
    native_checks_json: Mapped[str] = mapped_column(Text)
    local_corr_json: Mapped[str] = mapped_column(Text)
    ac10_submit_locked: Mapped[bool] = mapped_column(Boolean(create_constraint=False))
    regular_blockers_json: Mapped[str] = mapped_column(Text)
    pp_blockers_json: Mapped[str] = mapped_column(Text)
    atom_blockers_json: Mapped[str] = mapped_column(Text)
    pp_themes_matched_json: Mapped[str] = mapped_column(Text)
    description_missing: Mapped[bool] = mapped_column(Boolean(create_constraint=False))
    description_check_json: Mapped[str] = mapped_column(Text)


class SubmissionStagingItem(Base):
    __tablename__ = "submission_staging_items"
    __table_args__ = (
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(trim(alpha_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("typeof(delay) = 'integer' AND delay >= 0"),
        CheckConstraint("track IN ('REGULAR', 'POWER_POOL', 'ATOM')"),
        CheckConstraint("status IN ('STAGED', 'SUBMITTED', 'REMOVED')"),
        CheckConstraint(
            "pyramid IS NULL OR pyramid IN ('pv', 'risk', 'earnings', 'other', 'option', 'model', "
            "'fundamental', 'institutions', 'analyst', 'shortinterest', 'insiders', 'socialmedia', 'news', "
            "'sentiment', 'macro', 'imbalance', 'broker')",
        ),
        CheckConstraint(
            "pyramid_multiplier IS NULL OR (typeof(pyramid_multiplier) IN ('integer', 'real') AND "
            "pyramid_multiplier >= 0 AND pyramid_multiplier <= 1.7976931348623157e308)",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(metrics_json) THEN json_type(metrics_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(native_checks_json) THEN json_type(native_checks_json) = 'object' ELSE 0 "
            "END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(local_corr_json) THEN json_type(local_corr_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(mutual_corr_json) THEN json_type(mutual_corr_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint("typeof(diversity_override) = 'integer' AND diversity_override IN (0, 1)"),
        CheckConstraint("typeof(priority_order) = 'integer' AND priority_order >= 0"),
        CheckConstraint("typeof(revision) = 'integer' AND revision >= 1"),
        CheckConstraint(
            " (diversity_override = 0 AND diversity_override_reason IS NULL) OR (diversity_override = 1 AND "
            "diversity_override_reason IS NOT NULL AND length(trim(diversity_override_reason)) > 0)",
            name="ck_submission_staging_override",
        ),
        CheckConstraint(
            " (status = 'STAGED' AND removed_at IS NULL AND submitted_at IS NULL) OR (status = 'REMOVED' "
            "AND removed_at IS NOT NULL AND submitted_at IS NULL) OR (status = 'SUBMITTED' AND submitted_at "
            "IS NOT NULL AND removed_at IS NULL)",
            name="ck_submission_staging_status_dates",
        ),
        UniqueConstraint("account_id", "alpha_id", name="uq_submission_staging_account_alpha"),
        UniqueConstraint("account_id", "id", name="uq_submission_staging_account_id"),
        UniqueConstraint(
            "account_id",
            "region",
            "alpha_id",
            "id",
            name="uq_submission_staging_scope_alpha_id",
        ),
        ForeignKeyConstraint(
            ["account_id", "region", "delay", "alpha_id", "classification_id"],
            [
                "submission_classifications.account_id",
                "submission_classifications.region",
                "submission_classifications.delay",
                "submission_classifications.alpha_id",
                "submission_classifications.id",
            ],
            name="fk_submission_staging_classification",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index("ix_submission_staging_account_order", "account_id", "status", "priority_order", "id"),
        Index("ix_submission_staging_scope_pyramid", "account_id", "region", "status", "pyramid", "alpha_id"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    classification_id: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    delay: Mapped[int] = mapped_column(Integer)
    track: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    pyramid: Mapped[str | None] = mapped_column(Text)
    pyramid_multiplier: Mapped[float | None] = mapped_column(REAL)
    metrics_json: Mapped[str] = mapped_column(Text)
    native_checks_json: Mapped[str] = mapped_column(Text)
    local_corr_json: Mapped[str] = mapped_column(Text)
    mutual_corr_json: Mapped[str] = mapped_column(Text)
    diversity_override: Mapped[bool] = mapped_column(Boolean(create_constraint=False), server_default=text("0"))
    diversity_override_reason: Mapped[str | None] = mapped_column(Text)
    priority_order: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    staged_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class SubmissionReviewBatch(Base):
    __tablename__ = "submission_review_batches"
    __table_args__ = (
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("length(pool_hash) = 64 AND pool_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("length(batch_hash) = 64 AND batch_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("length(expected_pool_hash) = 64 AND expected_pool_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint(
            "daily_submit_cap IS NULL OR (typeof(daily_submit_cap) = 'integer' AND daily_submit_cap >= 0)",
        ),
        CheckConstraint("CASE WHEN json_valid(quota_json) THEN json_type(quota_json) = 'object' ELSE 0 END"),
        CheckConstraint(
            "CASE WHEN json_valid(selected_alpha_ids_json) THEN json_type(selected_alpha_ids_json) = "
            "'array' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(selection_json) THEN json_type(selection_json) = 'array' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(seal_basis_json) THEN json_type(seal_basis_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(projected_impact_json) THEN json_type(projected_impact_json) = 'object' "
            "ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(pyramid_after_json) THEN json_type(pyramid_after_json) = 'object' ELSE 0 "
            "END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(blockers_json) THEN json_type(blockers_json) = 'array' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(preflight_json) THEN json_type(preflight_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "status IN ('SEALED', 'BLOCKED', 'QUEUED', 'RUNNING', 'VERIFYING', 'SUBMITTED', "
            "'PARTIAL_SUBMITTED', 'NEEDS_RECONCILE', 'ABORTED')",
        ),
        CheckConstraint("length(trim(created_by)) > 0"),
        CheckConstraint("confirmation_id IS NULL OR length(trim(confirmation_id)) > 0"),
        CheckConstraint("confirmed_by IS NULL OR length(trim(confirmed_by)) > 0"),
        CheckConstraint(
            " (confirmation_id IS NULL AND confirmed_by IS NULL AND confirmed_at IS NULL) OR "
            "(confirmation_id IS NOT NULL AND confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)",
            name="ck_submission_review_confirmation",
        ),
        CheckConstraint(
            " status NOT IN ('QUEUED', 'RUNNING', 'VERIFYING', 'SUBMITTED', 'PARTIAL_SUBMITTED', "
            "'NEEDS_RECONCILE') OR (confirmation_id IS NOT NULL AND daily_submit_cap IS NOT NULL AND "
            "daily_submit_cap > 0 AND brain_day IS NOT NULL)",
            name="ck_submission_review_dispatch",
        ),
        CheckConstraint(
            "status <> 'SEALED' OR confirmation_id IS NULL",
            name="ck_submission_review_sealed_unconfirmed",
        ),
        CheckConstraint(
            " (status IN ('BLOCKED', 'SUBMITTED', 'PARTIAL_SUBMITTED', 'ABORTED') AND finished_at IS NOT "
            "NULL) OR (status IN ('SEALED', 'QUEUED', 'RUNNING', 'VERIFYING', 'NEEDS_RECONCILE') AND "
            "finished_at IS NULL)",
            name="ck_submission_review_finished",
        ),
        UniqueConstraint("account_id", "id", name="uq_submission_review_account_id"),
        UniqueConstraint("account_id", "region", "id", name="uq_submission_review_scope_id"),
        UniqueConstraint("account_id", "confirmation_id", name="uq_submission_review_confirmation"),
        ForeignKeyConstraint(
            ["account_id", "region", "os_pool_snapshot_id"],
            [
                "submission_os_pool_snapshots.account_id",
                "submission_os_pool_snapshots.region",
                "submission_os_pool_snapshots.id",
            ],
            name="fk_submission_review_os_scope",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "uq_submission_review_active_scope",
            "account_id",
            "region",
            unique=True,
            sqlite_where=text("status IN ('QUEUED', 'RUNNING', 'VERIFYING', 'NEEDS_RECONCILE')"),
        ),
        Index(
            "ix_submission_review_scope_recent",
            "account_id",
            "region",
            text("sealed_at DESC"),
            text("id DESC"),
        ),
        Index("ix_submission_review_quota", "account_id", "brain_day", "status"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    os_pool_snapshot_id: Mapped[str | None] = mapped_column(Text)
    pool_hash: Mapped[str] = mapped_column(Text)
    batch_hash: Mapped[str] = mapped_column(Text)
    expected_pool_hash: Mapped[str] = mapped_column(Text)
    daily_submit_cap: Mapped[int | None] = mapped_column(Integer)
    brain_day: Mapped[date | None] = mapped_column(Date)
    quota_json: Mapped[str] = mapped_column(Text)
    selected_alpha_ids_json: Mapped[str] = mapped_column(Text)
    selection_json: Mapped[str] = mapped_column(Text)
    seal_basis_json: Mapped[str] = mapped_column(Text)
    projected_impact_json: Mapped[str] = mapped_column(Text)
    pyramid_after_json: Mapped[str] = mapped_column(Text)
    blockers_json: Mapped[str] = mapped_column(Text)
    preflight_json: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(Text)
    confirmation_id: Mapped[str | None] = mapped_column(Text)
    confirmed_by: Mapped[str | None] = mapped_column(Text)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    sealed_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class SubmissionReceipt(Base):
    __tablename__ = "submission_receipts"
    __table_args__ = (
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("length(trim(alpha_id)) > 0"),
        CheckConstraint("typeof(delay) = 'integer' AND delay >= 0"),
        CheckConstraint("track IN ('REGULAR', 'POWER_POOL', 'ATOM')"),
        CheckConstraint("typeof(sequence_no) = 'integer' AND sequence_no >= 1"),
        CheckConstraint("typeof(staging_revision) = 'integer' AND staging_revision >= 1"),
        CheckConstraint("status IN ('PENDING', 'SENT', 'CONFIRMED', 'FAILED', 'AMBIGUOUS')"),
        CheckConstraint("typeof(send_attempts) = 'integer' AND send_attempts IN (0, 1)"),
        CheckConstraint("platform_receipt_id IS NULL OR length(trim(platform_receipt_id)) > 0"),
        CheckConstraint(
            "CASE WHEN json_valid(quota_bucket_keys_json) THEN json_type(quota_bucket_keys_json) = 'array' "
            "ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(request_json) THEN json_type(request_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(response_json) THEN json_type(response_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(readback_json) THEN json_type(readback_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            " (status = 'PENDING' AND send_attempts = 0 AND sent_at IS NULL AND resolved_at IS NULL) OR "
            "(status IN ('SENT', 'AMBIGUOUS') AND send_attempts = 1 AND sent_at IS NOT NULL AND resolved_at "
            "IS NULL) OR (status IN ('CONFIRMED', 'FAILED') AND send_attempts = 1 AND sent_at IS NOT NULL "
            "AND resolved_at IS NOT NULL)",
            name="ck_submission_receipt_attempt_state",
        ),
        UniqueConstraint("account_id", "id", name="uq_submission_receipt_account_id"),
        UniqueConstraint("account_id", "batch_id", "alpha_id", name="uq_submission_receipt_batch_alpha"),
        UniqueConstraint("account_id", "batch_id", "sequence_no", name="uq_submission_receipt_batch_order"),
        ForeignKeyConstraint(
            ["account_id", "region", "batch_id"],
            [
                "submission_review_batches.account_id",
                "submission_review_batches.region",
                "submission_review_batches.id",
            ],
            name="fk_submission_receipt_batch_scope",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "region", "alpha_id", "staging_item_id"],
            [
                "submission_staging_items.account_id",
                "submission_staging_items.region",
                "submission_staging_items.alpha_id",
                "submission_staging_items.id",
            ],
            name="fk_submission_receipt_staging_scope",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "ix_submission_receipt_account_alpha",
            "account_id",
            "alpha_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        Index("ix_submission_receipt_batch_status", "account_id", "batch_id", "status", "sequence_no"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    batch_id: Mapped[str] = mapped_column(Text)
    staging_item_id: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str] = mapped_column(Text)
    delay: Mapped[int] = mapped_column(Integer)
    track: Mapped[str] = mapped_column(Text)
    sequence_no: Mapped[int] = mapped_column(Integer)
    staging_revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    send_attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    platform_receipt_id: Mapped[str | None] = mapped_column(Text)
    quota_bucket_keys_json: Mapped[str] = mapped_column(Text)
    request_json: Mapped[str] = mapped_column(Text)
    response_json: Mapped[str] = mapped_column(Text)
    readback_json: Mapped[str] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class GeniusBoardSnapshot(Base):
    __tablename__ = "genius_board_snapshots"
    __table_args__ = (
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint(
            "length(quarter_date) = 10 AND substr(quarter_date, 6) IN ('01-01', '04-01', '07-01', '10-01')",
        ),
        CheckConstraint("source IN ('LIVE', 'IMPORT')"),
        CheckConstraint("length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("CASE WHEN json_valid(board_json) THEN json_type(board_json) = 'object' ELSE 0 END"),
        CheckConstraint(
            "CASE WHEN json_valid(analysis_json) THEN json_type(analysis_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(steering_json) THEN json_type(steering_json) = 'object' ELSE 0 END",
        ),
        UniqueConstraint("account_id", "id", name="uq_genius_board_account_id"),
        UniqueConstraint("account_id", "quarter_date", "snapshot_hash", name="uq_genius_board_quarter_hash"),
        Index(
            "ix_genius_board_quarter_latest",
            "account_id",
            text("quarter_date DESC"),
            text("as_of DESC"),
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    quarter_date: Mapped[date] = mapped_column(Date)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    source: Mapped[str] = mapped_column(Text)
    snapshot_hash: Mapped[str] = mapped_column(Text)
    board_json: Mapped[str] = mapped_column(Text)
    analysis_json: Mapped[str] = mapped_column(Text)
    steering_json: Mapped[str] = mapped_column(Text)


class SubmissionAuditEvent(Base):
    __tablename__ = "submission_audit_events"
    __table_args__ = (
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("region IS NULL OR (length(region) > 0 AND region = upper(region))"),
        CheckConstraint("alpha_id IS NULL OR length(trim(alpha_id)) > 0"),
        CheckConstraint("length(trim(actor_id)) > 0"),
        CheckConstraint(
            "event_type IN ('STAGING_ADD', 'STAGING_REMOVE', 'DIVERSITY_OVERRIDE', 'CLASSIFICATION', "
            "'OS_POOL_SYNC', 'GENIUS_SNAPSHOT', 'REVIEW_PREVIEW', 'REVIEW_CONFIRM', 'SUBMISSION_RECEIPT')",
        ),
        CheckConstraint("status IN ('OK', 'PARTIAL', 'BLOCKED', 'PENDING', 'FAILED', 'AMBIGUOUS')"),
        CheckConstraint(
            "CASE WHEN json_valid(evidence_json) THEN json_type(evidence_json) = 'object' ELSE 0 END",
        ),
        CheckConstraint(
            "os_pool_snapshot_id IS NULL OR region IS NOT NULL",
            name="ck_submission_audit_os_scope",
        ),
        ForeignKeyConstraint(
            ["account_id", "region", "os_pool_snapshot_id"],
            [
                "submission_os_pool_snapshots.account_id",
                "submission_os_pool_snapshots.region",
                "submission_os_pool_snapshots.id",
            ],
            name="fk_submission_audit_os_scope",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "classification_id"],
            ["submission_classifications.account_id", "submission_classifications.id"],
            name="fk_submission_audit_classification",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "staging_item_id"],
            ["submission_staging_items.account_id", "submission_staging_items.id"],
            name="fk_submission_audit_staging",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "batch_id"],
            ["submission_review_batches.account_id", "submission_review_batches.id"],
            name="fk_submission_audit_batch",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "receipt_id"],
            ["submission_receipts.account_id", "submission_receipts.id"],
            name="fk_submission_audit_receipt",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "genius_snapshot_id"],
            ["genius_board_snapshots.account_id", "genius_board_snapshots.id"],
            name="fk_submission_audit_genius",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index("ix_submission_audit_account_time", "account_id", text("occurred_at DESC"), text("id DESC")),
        Index(
            "ix_submission_audit_account_type_time",
            "account_id",
            "event_type",
            text("occurred_at DESC"),
            text("id DESC"),
        ),
        Index(
            "ix_submission_audit_account_status_time",
            "account_id",
            "status",
            text("occurred_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(Text)
    alpha_id: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    actor_id: Mapped[str] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    evidence_json: Mapped[str] = mapped_column(Text)
    os_pool_snapshot_id: Mapped[str | None] = mapped_column(Text)
    classification_id: Mapped[str | None] = mapped_column(Text)
    staging_item_id: Mapped[str | None] = mapped_column(Text)
    batch_id: Mapped[str | None] = mapped_column(Text)
    receipt_id: Mapped[str | None] = mapped_column(Text)
    genius_snapshot_id: Mapped[str | None] = mapped_column(Text)


class QualityGuardPolicy(Base):
    __tablename__ = "quality_guard_policies"
    __table_args__ = (
        CheckConstraint("length(trim(id)) > 0"),
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("typeof(strict_self_ratio) = 'integer' AND strict_self_ratio IN (0, 1)"),
        CheckConstraint(
            "typeof(dedup_similarity_threshold) IN ('integer', 'real') AND dedup_similarity_threshold BETWEEN 0 "
            "AND 1",
        ),
        CheckConstraint("typeof(dead_core_ttl_hours) = 'integer' AND dead_core_ttl_hours >= 1"),
        CheckConstraint("typeof(dead_core_exhaustion_threshold) = 'integer' AND dead_core_exhaustion_threshold >= 1"),
        CheckConstraint(
            "typeof(radar_sharpe_threshold) IN ('integer', 'real') AND abs(radar_sharpe_threshold) <= "
            "1.7976931348623157e308",
        ),
        CheckConstraint("typeof(revision) = 'integer' AND revision >= 1"),
        UniqueConstraint("account_id", "region", name="uq_quality_policy_scope"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    strict_self_ratio: Mapped[bool] = mapped_column(Boolean(create_constraint=False), server_default=text("0"))
    dedup_similarity_threshold: Mapped[float] = mapped_column(REAL, server_default=text("0.85"))
    dead_core_ttl_hours: Mapped[int] = mapped_column(Integer, server_default=text("48"))
    dead_core_exhaustion_threshold: Mapped[int] = mapped_column(Integer, server_default=text("12"))
    radar_sharpe_threshold: Mapped[float] = mapped_column(REAL, server_default=text("1.0"))
    revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))


class QualityDeadCore(Base):
    __tablename__ = "quality_dead_cores"
    __table_args__ = (
        CheckConstraint("length(trim(id)) > 0"),
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("length(core_hash) = 64 AND core_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("length(trim(core_preview)) > 0"),
        CheckConstraint("status IN ('ACTIVE', 'RELEASED', 'EXPIRED')"),
        CheckConstraint("typeof(attempt_count) = 'integer' AND attempt_count >= 0"),
        CheckConstraint("length(trim(reason)) > 0"),
        CheckConstraint("length(trim(source)) > 0"),
        CheckConstraint("typeof(revision) = 'integer' AND revision >= 1"),
        CheckConstraint(
            "(status = 'ACTIVE' AND activated_at IS NOT NULL AND expires_at > activated_at AND expires_at IS NOT "
            "NULL AND ended_at IS NULL) OR (status IN ('RELEASED', 'EXPIRED') AND ((activated_at IS NULL AND "
            "expires_at IS NULL AND ended_at IS NULL AND status = 'RELEASED') OR (activated_at IS NOT NULL AND "
            "expires_at IS NOT NULL AND expires_at > activated_at AND ended_at IS NOT NULL)))",
        ),
        UniqueConstraint("account_id", "region", "core_hash", name="uq_quality_dead_core_key"),
        UniqueConstraint("account_id", "region", "id", name="uq_quality_dead_core_scope_id"),
        ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_dead_core_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index("ix_quality_dead_core_scope_status", "account_id", "region", "status", "expires_at", "id"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    core_hash: Mapped[str] = mapped_column(Text)
    core_preview: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    reason: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))


class QualityFieldBlacklist(Base):
    __tablename__ = "quality_field_blacklist"
    __table_args__ = (
        CheckConstraint("length(trim(id)) > 0"),
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("length(trim(field_name)) > 0"),
        CheckConstraint("scope IN ('SESSION', 'PERSISTENT')"),
        CheckConstraint("session_generation IS NULL OR length(trim(session_generation)) > 0"),
        CheckConstraint("status IN ('ACTIVE', 'RELEASED')"),
        CheckConstraint("reason_code IN ('MISSING_DATA', 'LOW_COVERAGE', 'INACCESSIBLE', 'REPEATED_FIELD_FAILURE')"),
        CheckConstraint("length(trim(reason)) > 0"),
        CheckConstraint("length(trim(source)) > 0"),
        CheckConstraint("CASE WHEN json_valid(evidence_json) THEN json_type(evidence_json) = 'object' ELSE 0 END"),
        CheckConstraint("typeof(revision) = 'integer' AND revision >= 1"),
        CheckConstraint(
            "(scope = 'SESSION' AND session_generation IS NOT NULL) OR (scope = 'PERSISTENT' AND "
            "session_generation IS NULL)",
        ),
        CheckConstraint("expires_at IS NULL OR expires_at > blocked_at"),
        CheckConstraint(
            "(status = 'ACTIVE' AND released_at IS NULL) OR (status = 'RELEASED' AND released_at IS NOT NULL)",
        ),
        CheckConstraint(
            "(override_from IS NULL AND override_until IS NULL AND override_reason IS NULL AND override_source IS "
            "NULL) OR (status = 'ACTIVE' AND override_from IS NOT NULL AND override_until IS NOT NULL AND "
            "override_until > override_from AND override_reason IS NOT NULL AND length(trim(override_reason)) > 0 "
            "AND override_source IS NOT NULL AND length(trim(override_source)) > 0)",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_quality_field_scope_id"),
        ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_field_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "uq_quality_field_persistent",
            "account_id",
            "region",
            "field_name",
            "scope",
            unique=True,
            sqlite_where=text("scope = 'PERSISTENT'"),
        ),
        Index(
            "uq_quality_field_session",
            "account_id",
            "region",
            "field_name",
            "scope",
            "session_generation",
            unique=True,
            sqlite_where=text("scope = 'SESSION'"),
        ),
        Index("ix_quality_field_scope_status", "account_id", "region", "status", "field_name", "expires_at"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    field_name: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(Text)
    session_generation: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    reason_code: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    evidence_json: Mapped[str] = mapped_column(Text)
    blocked_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    override_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    override_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    override_reason: Mapped[str | None] = mapped_column(Text)
    override_source: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))


class QualityPreflightRun(Base):
    __tablename__ = "quality_preflight_runs"
    __table_args__ = (
        CheckConstraint("length(trim(id)) > 0"),
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("length(trim(request_id)) > 0"),
        CheckConstraint("length(request_hash) = 64 AND request_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("typeof(pass_count) = 'integer' AND pass_count >= 0"),
        CheckConstraint("typeof(warn_count) = 'integer' AND warn_count >= 0"),
        CheckConstraint("typeof(reject_count) = 'integer' AND reject_count >= 0"),
        CheckConstraint("typeof(quarantined_count) = 'integer' AND quarantined_count >= 0"),
        CheckConstraint("typeof(sim_slots_saved) = 'integer' AND sim_slots_saved >= 0"),
        CheckConstraint("CASE WHEN json_valid(results_json) THEN json_type(results_json) = 'object' ELSE 0 END"),
        CheckConstraint("pass_count + warn_count + reject_count + quarantined_count > 0"),
        UniqueConstraint("account_id", "region", "id", name="uq_quality_preflight_scope_id"),
        UniqueConstraint("account_id", "request_id", name="uq_quality_preflight_request"),
        ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_preflight_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index("ix_quality_preflight_scope_recent", "account_id", "region", text("created_at DESC"), text("id ASC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str] = mapped_column(Text)
    request_hash: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    pass_count: Mapped[int] = mapped_column(Integer)
    warn_count: Mapped[int] = mapped_column(Integer)
    reject_count: Mapped[int] = mapped_column(Integer)
    quarantined_count: Mapped[int] = mapped_column(Integer)
    sim_slots_saved: Mapped[int] = mapped_column(Integer)
    results_json: Mapped[str] = mapped_column(Text)


class QualityRadarSnapshot(Base):
    __tablename__ = "quality_radar_snapshots"
    __table_args__ = (
        CheckConstraint("length(trim(id)) > 0"),
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("length(region) > 0 AND region = upper(region)"),
        CheckConstraint("length(trim(direction_key)) > 0"),
        CheckConstraint("direction_kind IN ('BATCH', 'CAMPAIGN', 'DATASET', 'ALPHA_FAMILY')"),
        CheckConstraint("length(trim(request_id)) > 0"),
        CheckConstraint("length(request_hash) = 64 AND request_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("signal IN ('GREEN', 'YELLOW', 'RED', 'DEAD')"),
        CheckConstraint("dsi IS NULL OR (typeof(dsi) IN ('integer', 'real') AND dsi BETWEEN 0 AND 1)"),
        CheckConstraint("CASE WHEN json_valid(input_json) THEN json_type(input_json) = 'object' ELSE 0 END"),
        CheckConstraint("CASE WHEN json_valid(metrics_json) THEN json_type(metrics_json) = 'object' ELSE 0 END"),
        CheckConstraint("CASE WHEN json_valid(guards_json) THEN json_type(guards_json) = 'array' ELSE 0 END"),
        CheckConstraint("CASE WHEN json_valid(comparison_json) THEN json_type(comparison_json) = 'object' ELSE 0 END"),
        CheckConstraint("dsi IS NOT NULL OR signal = 'YELLOW'"),
        UniqueConstraint("account_id", "region", "id", name="uq_quality_radar_scope_id"),
        UniqueConstraint("account_id", "request_id", name="uq_quality_radar_request"),
        ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_radar_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "ix_quality_radar_direction_recent",
            "account_id",
            "region",
            "direction_kind",
            "direction_key",
            text("as_of DESC"),
            text("created_at DESC"),
            text("id ASC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    direction_key: Mapped[str] = mapped_column(Text)
    direction_kind: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str] = mapped_column(Text)
    request_hash: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    signal: Mapped[str] = mapped_column(Text)
    dsi: Mapped[float | None] = mapped_column(REAL)
    input_json: Mapped[str] = mapped_column(Text)
    metrics_json: Mapped[str] = mapped_column(Text)
    guards_json: Mapped[str] = mapped_column(Text)
    comparison_json: Mapped[str] = mapped_column(Text)


class QualityDiagnosticReport(Base):
    __tablename__ = "quality_diagnostic_reports"
    __table_args__ = (
        CheckConstraint("length(trim(id)) > 0"),
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("region IS NULL OR (length(region) > 0 AND region = upper(region))"),
        CheckConstraint("report_kind IN ('IS_LADDER', 'FAILURE_TAXONOMY')"),
        CheckConstraint("alpha_id IS NULL OR length(trim(alpha_id)) > 0"),
        CheckConstraint("length(trim(request_id)) > 0"),
        CheckConstraint("length(request_hash) = 64 AND request_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("length(evidence_hash) = 64 AND evidence_hash NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("CASE WHEN json_valid(summary_json) THEN json_type(summary_json) = 'object' ELSE 0 END"),
        CheckConstraint("CASE WHEN json_valid(payload_json) THEN json_type(payload_json) = 'object' ELSE 0 END"),
        CheckConstraint("report_kind <> 'IS_LADDER' OR region IS NOT NULL"),
        UniqueConstraint("account_id", "id", name="uq_quality_diagnostic_account_id"),
        UniqueConstraint("account_id", "report_kind", "request_id", name="uq_quality_diagnostic_request"),
        ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_diagnostic_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "ix_quality_diagnostic_scope_recent",
            "account_id",
            "report_kind",
            "region",
            text("created_at DESC"),
            text("id ASC"),
        ),
        Index("ix_quality_diagnostic_alpha_recent", "account_id", "alpha_id", text("created_at DESC"), text("id ASC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(Text)
    report_kind: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str] = mapped_column(Text)
    request_hash: Mapped[str] = mapped_column(Text)
    evidence_hash: Mapped[str] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    summary_json: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)


class QualityGuardAuditEvent(Base):
    __tablename__ = "quality_guard_audit_events"
    __table_args__ = (
        CheckConstraint("ingest_seq > 0"),
        CheckConstraint("length(trim(id)) > 0"),
        CheckConstraint("length(trim(account_id)) > 0"),
        CheckConstraint("region IS NULL OR (length(region) > 0 AND region = upper(region))"),
        CheckConstraint("alpha_id IS NULL OR length(trim(alpha_id)) > 0"),
        CheckConstraint("length(trim(actor_id)) > 0"),
        CheckConstraint("length(trim(source)) > 0"),
        CheckConstraint(
            "event_type IN ('POLICY_CHANGED', 'PREFLIGHT_RUN', 'EXPR_FINDING', 'DEAD_CORE_ATTEMPT', "
            "'DEAD_CORE_BANNED', 'DEAD_CORE_EXTENDED', 'DEAD_CORE_RELEASED', 'DEAD_CORE_EXPIRED', 'FIELD_ADDED', "
            "'FIELD_RELEASED', 'FIELD_EXPIRED', 'FIELD_OVERRIDDEN', 'FIELD_OVERRIDE_ENDED', 'RADAR_SNAPSHOT', "
            "'IS_LADDER', 'FAILURE_TAXONOMY', 'FAILURE_CLASSIFIED', 'CORRECTION')",
        ),
        CheckConstraint(
            "status IN ('OK', 'PASS', 'WARN', 'REJECT', 'QUARANTINED', 'STRICT_REJECT', 'ACTIVE', 'RELEASED', "
            "'EXPIRED', 'GREEN', 'YELLOW', 'RED', 'DEAD', 'FAIL', 'NOT_EVALUATED', 'RESEARCH_HYPOTHESIS', "
            "'PLATFORM_PERMISSION_RULE', 'TECHNICAL_NOISE', 'UNCLASSIFIED')",
        ),
        CheckConstraint("length(trim(reason)) > 0"),
        CheckConstraint("CASE WHEN json_valid(evidence_json) THEN json_type(evidence_json) = 'object' ELSE 0 END"),
        CheckConstraint("attempt_id IS NULL OR length(trim(attempt_id)) > 0"),
        CheckConstraint("attempt_hash IS NULL OR (length(attempt_hash) = 64 AND attempt_hash NOT GLOB '*[^0-9a-f]*')"),
        CheckConstraint(
            "(event_type = 'DEAD_CORE_ATTEMPT' AND attempt_id IS NOT NULL AND attempt_hash IS NOT NULL) OR "
            "(event_type <> 'DEAD_CORE_ATTEMPT' AND attempt_id IS NULL AND attempt_hash IS NULL)",
        ),
        CheckConstraint(
            "(event_type = 'CORRECTION' AND corrected_event_id IS NOT NULL AND corrected_event_id <> id) OR "
            "(event_type <> 'CORRECTION' AND corrected_event_id IS NULL)",
        ),
        CheckConstraint(
            "(dead_core_id IS NOT NULL) = (event_type GLOB 'DEAD_CORE_*') AND (field_entry_id IS NOT NULL) = "
            "(event_type GLOB 'FIELD_*') AND (preflight_run_id IS NOT NULL) = (event_type IN ('PREFLIGHT_RUN', "
            "'EXPR_FINDING')) AND (radar_snapshot_id IS NOT NULL) = (event_type = 'RADAR_SNAPSHOT') AND "
            "(diagnostic_report_id IS NOT NULL) = (event_type IN ('IS_LADDER', 'FAILURE_TAXONOMY', "
            "'FAILURE_CLASSIFIED'))",
        ),
        CheckConstraint(
            "region IS NOT NULL OR event_type IN ('FAILURE_TAXONOMY', 'FAILURE_CLASSIFIED', 'CORRECTION')",
        ),
        UniqueConstraint("account_id", "id", name="uq_quality_audit_account_id"),
        ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_audit_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "region", "dead_core_id"],
            ["quality_dead_cores.account_id", "quality_dead_cores.region", "quality_dead_cores.id"],
            name="fk_quality_audit_dead",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "region", "field_entry_id"],
            ["quality_field_blacklist.account_id", "quality_field_blacklist.region", "quality_field_blacklist.id"],
            name="fk_quality_audit_field",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "region", "preflight_run_id"],
            ["quality_preflight_runs.account_id", "quality_preflight_runs.region", "quality_preflight_runs.id"],
            name="fk_quality_audit_preflight",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "region", "radar_snapshot_id"],
            ["quality_radar_snapshots.account_id", "quality_radar_snapshots.region", "quality_radar_snapshots.id"],
            name="fk_quality_audit_radar",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "diagnostic_report_id"],
            ["quality_diagnostic_reports.account_id", "quality_diagnostic_reports.id"],
            name="fk_quality_audit_diagnostic",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_id", "corrected_event_id"],
            ["quality_guard_audit_events.account_id", "quality_guard_audit_events.id"],
            name="fk_quality_audit_correction",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        Index(
            "uq_quality_audit_attempt",
            "account_id",
            "attempt_id",
            unique=True,
            sqlite_where=text("event_type = 'DEAD_CORE_ATTEMPT'"),
        ),
        Index("ix_quality_audit_account_ingest", "account_id", text("ingest_seq DESC")),
        Index("ix_quality_audit_account_time", "account_id", text("occurred_at DESC"), text("id ASC")),
        Index("ix_quality_audit_region_time", "account_id", "region", text("occurred_at DESC"), text("id ASC")),
        Index("ix_quality_audit_type_time", "account_id", "event_type", text("occurred_at DESC"), text("id ASC")),
        Index("ix_quality_audit_status_time", "account_id", "status", text("occurred_at DESC"), text("id ASC")),
        {"sqlite_autoincrement": True},
    )

    ingest_seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[str] = mapped_column(Text, unique=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(Text)
    alpha_id: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    actor_id: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    evidence_json: Mapped[str] = mapped_column(Text)
    dead_core_id: Mapped[str | None] = mapped_column(Text)
    field_entry_id: Mapped[str | None] = mapped_column(Text)
    preflight_run_id: Mapped[str | None] = mapped_column(Text)
    radar_snapshot_id: Mapped[str | None] = mapped_column(Text)
    diagnostic_report_id: Mapped[str | None] = mapped_column(Text)
    corrected_event_id: Mapped[str | None] = mapped_column(Text)
    attempt_id: Mapped[str | None] = mapped_column(Text)
    attempt_hash: Mapped[str | None] = mapped_column(Text)


def _rescue_checks(table: str, **conditions: str) -> tuple[CheckConstraint, ...]:
    return tuple(CheckConstraint(sql, name=f"ck_{table}_{name}") for name, sql in conditions.items())


def _rescue_scope_fk(
    table: str, target: str = "rescue_tuner_policies", column: str | None = None,
) -> ForeignKeyConstraint:
    local = ["account_id", "region"]
    remote = [f"{target}.account_id", f"{target}.region"]
    if column is not None:
        local.append(column)
        remote.append(f"{target}.id")
    return ForeignKeyConstraint(
        local, remote, name=f"fk_{table}_{column or 'policy'}", ondelete="RESTRICT", onupdate="RESTRICT",
    )


class RescueTunerPolicy(Base):
    __tablename__ = "rescue_tuner_policies"
    __table_args__ = (
        *_rescue_checks(
            __tablename__,
            id="length(trim(id)) > 0",
            account_id="length(trim(account_id)) > 0",
            region="length(region) > 0 AND region = upper(region)",
            revision="typeof(revision) = 'integer' AND revision >= 0",
            near_miss_sharpe=(
                "typeof(near_miss_sharpe) IN ('integer', 'real') AND abs(near_miss_sharpe) <= "
                "1.7976931348623157e308"
            ),
            near_miss_fitness=(
                "typeof(near_miss_fitness) IN ('integer', 'real') AND abs(near_miss_fitness) <= "
                "1.7976931348623157e308"
            ),
            crowded_count="typeof(crowded_count) = 'integer' AND crowded_count >= 1",
            dead_zone_min_pairs="typeof(dead_zone_min_pairs) = 'integer' AND dead_zone_min_pairs >= 1",
            dead_zone_sharpe=(
                "typeof(dead_zone_sharpe) IN ('integer', 'real') AND abs(dead_zone_sharpe) <= "
                "1.7976931348623157e308"
            ),
            anti_monopoly_temperature=(
                "typeof(anti_monopoly_temperature) IN ('integer', 'real') AND abs(anti_monopoly_temperature) <= "
                "1.7976931348623157e308 AND anti_monopoly_temperature > 0"
            ),
            max_field_samples="typeof(max_field_samples) = 'integer' AND max_field_samples >= 0",
            hump_min=(
                "hump_min IS NULL OR (typeof(hump_min) IN ('integer', 'real') AND abs(hump_min) <= "
                "1.7976931348623157e308 AND hump_min > 0)"
            ),
            max_parent_rho=(
                "typeof(max_parent_rho) IN ('integer', 'real') AND abs(max_parent_rho) <= 1.7976931348623157e308 "
                "AND max_parent_rho BETWEEN -1 AND 1"
            ),
            max_lineages_per_companion=(
                "typeof(max_lineages_per_companion) = 'integer' AND max_lineages_per_companion >= 1"
            ),
            settings_send_cap=(
                "typeof(settings_send_cap) = 'integer' AND settings_send_cap >= 0 AND settings_send_cap <= 24"
            ),
            robustness_send_cap=(
                "typeof(robustness_send_cap) = 'integer' AND robustness_send_cap >= 0 AND robustness_send_cap <= 48"
            ),
            production_neighbours="typeof(production_neighbours) = 'integer' AND production_neighbours IN (0, 1)",
            updated_at="updated_at >= created_at",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_rescue_tuner_policies_scope_id"),
        UniqueConstraint("account_id", "region", name="uq_rescue_tuner_policies_scope"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    revision: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    near_miss_sharpe: Mapped[float] = mapped_column(Float, server_default=text("1.25"))
    near_miss_fitness: Mapped[float] = mapped_column(Float, server_default=text("1.0"))
    crowded_count: Mapped[int] = mapped_column(Integer, server_default=text("3"))
    dead_zone_min_pairs: Mapped[int] = mapped_column(Integer, server_default=text("3"))
    dead_zone_sharpe: Mapped[float] = mapped_column(Float, server_default=text("1.0"))
    anti_monopoly_temperature: Mapped[float] = mapped_column(Float, server_default=text("1.0"))
    max_field_samples: Mapped[int] = mapped_column(Integer, server_default=text("10"))
    hump_min: Mapped[float | None] = mapped_column(Float, server_default=text("NULL"))
    max_parent_rho: Mapped[float] = mapped_column(Float, server_default=text("0.30"))
    max_lineages_per_companion: Mapped[int] = mapped_column(Integer, server_default=text("3"))
    settings_send_cap: Mapped[int] = mapped_column(Integer, server_default=text("24"))
    robustness_send_cap: Mapped[int] = mapped_column(Integer, server_default=text("48"))
    production_neighbours: Mapped[bool] = mapped_column(Boolean(create_constraint=False), server_default=text("0"))


class RescueClinicScan(Base):
    __tablename__ = "rescue_clinic_scans"
    __table_args__ = (
        *_rescue_checks(
            __tablename__,
            id="length(trim(id)) > 0",
            account_id="length(trim(account_id)) > 0",
            region="length(region) > 0 AND region = upper(region)",
            kind="kind IN ('NEAR_MISS', 'NEGATION', 'FIELD_GAP')",
            input_hash="length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'",
            policy_revision="typeof(policy_revision) = 'integer' AND policy_revision >= 0",
            status="status IN ('COMPLETE', 'INCOMPLETE')",
            input_json="CASE WHEN json_valid(input_json) THEN json_type(input_json) = 'object' ELSE 0 END",
            results_json="CASE WHEN json_valid(results_json) THEN json_type(results_json) = 'object' ELSE 0 END",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_rescue_clinic_scans_scope_id"),
        _rescue_scope_fk(__tablename__),
        Index(
            "ix_rescue_clinic_scope_kind_recent",
            "account_id",
            "region",
            "kind",
            text("created_at DESC"),
            text("id ASC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    kind: Mapped[str] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    input_hash: Mapped[str] = mapped_column(Text)
    policy_revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    input_json: Mapped[str] = mapped_column(Text)
    results_json: Mapped[str] = mapped_column(Text)


class RescueComboCycle(Base):
    __tablename__ = "rescue_combo_cycles"
    __table_args__ = (
        *_rescue_checks(
            __tablename__,
            id="length(trim(id)) > 0",
            account_id="length(trim(account_id)) > 0",
            region="length(region) > 0 AND region = upper(region)",
            revision="typeof(revision) = 'integer' AND revision >= 1",
            policy_revision="typeof(policy_revision) = 'integer' AND policy_revision >= 0",
            limits_json="CASE WHEN json_valid(limits_json) THEN json_type(limits_json) = 'object' ELSE 0 END",
            selected_count="typeof(selected_count) = 'integer' AND selected_count >= 0 AND selected_count <= 10",
            updated_at="updated_at >= created_at",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_rescue_combo_cycles_scope_id"),
        _rescue_scope_fk(__tablename__),
        Index(
            "ix_rescue_combo_cycle_scope_recent",
            "account_id",
            "region",
            text("created_at DESC"),
            text("id ASC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    revision: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    policy_revision: Mapped[int] = mapped_column(Integer)
    limits_json: Mapped[str] = mapped_column(Text)
    selected_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))


class RescueComboPlan(Base):
    __tablename__ = "rescue_combo_plans"
    __table_args__ = (
        *_rescue_checks(
            __tablename__,
            id="length(trim(id)) > 0",
            account_id="length(trim(account_id)) > 0",
            region="length(region) > 0 AND region = upper(region)",
            cycle_id="length(trim(cycle_id)) > 0",
            cycle_revision="typeof(cycle_revision) = 'integer' AND cycle_revision >= 1",
            kind="kind IN ('COMPLEMENTARY', 'CROSS_LINEAGE')",
            policy_revision="typeof(policy_revision) = 'integer' AND policy_revision >= 0",
            input_hash="length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'",
            os_snapshot_id="os_snapshot_id IS NULL OR (length(trim(os_snapshot_id)) > 0)",
            status="status IN ('COMPLETE', 'INCOMPLETE')",
            selected_count="typeof(selected_count) = 'integer' AND selected_count >= 0 AND selected_count <= 10",
            input_json="CASE WHEN json_valid(input_json) THEN json_type(input_json) = 'object' ELSE 0 END",
            results_json="CASE WHEN json_valid(results_json) THEN json_type(results_json) = 'object' ELSE 0 END",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_rescue_combo_plans_scope_id"),
        UniqueConstraint(
            "account_id", "region", "cycle_id", "cycle_revision", name="uq_rescue_combo_plans_cycle_revision",
        ),
        _rescue_scope_fk(__tablename__),
        _rescue_scope_fk(__tablename__, "rescue_combo_cycles", "cycle_id"),
        _rescue_scope_fk(__tablename__, "submission_os_pool_snapshots", "os_snapshot_id"),
        Index(
            "ix_rescue_combo_plan_scope_recent",
            "account_id",
            "region",
            text("created_at DESC"),
            text("id ASC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    cycle_id: Mapped[str] = mapped_column(Text)
    cycle_revision: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    policy_revision: Mapped[int] = mapped_column(Integer)
    input_hash: Mapped[str] = mapped_column(Text)
    os_snapshot_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    selected_count: Mapped[int] = mapped_column(Integer)
    input_json: Mapped[str] = mapped_column(Text)
    results_json: Mapped[str] = mapped_column(Text)


class RescueSettingsStudy(Base):
    __tablename__ = "rescue_settings_studies"
    __table_args__ = (
        *_rescue_checks(
            __tablename__,
            id="length(trim(id)) > 0",
            account_id="length(trim(account_id)) > 0",
            region="length(region) > 0 AND region = upper(region)",
            preview_event_id="length(trim(preview_event_id)) > 0",
            preview_hash="length(preview_hash) = 64 AND preview_hash NOT GLOB '*[^0-9a-f]*'",
            fingerprint="length(fingerprint) = 64 AND fingerprint NOT GLOB '*[^0-9a-f]*'",
            policy_revision="typeof(policy_revision) = 'integer' AND policy_revision >= 0",
            expression="length(trim(expression)) > 0",
            base_settings_json=(
                "CASE WHEN json_valid(base_settings_json) THEN json_type(base_settings_json) = 'object' ELSE 0 END"
            ),
            manifest_json=(
                "CASE WHEN json_valid(manifest_json) THEN json_type(manifest_json) = 'object' ELSE 0 END"
            ),
            mode="mode IN ('TURNOVER_RESCUE_PRESET', 'BRUTE_FORCE', 'TPE')",
            objective="objective IN ('NET_CALMAR', 'FITNESS')",
            seed="typeof(seed) = 'integer' AND seed >= 0 AND seed <= 9007199254740991",
            trials_json="CASE WHEN json_valid(trials_json) THEN json_type(trials_json) = 'object' ELSE 0 END",
            checkpoint_json=(
                "CASE WHEN json_valid(checkpoint_json) THEN json_type(checkpoint_json) = 'object' ELSE 0 END"
            ),
            revision="typeof(revision) = 'integer' AND revision >= 1",
            status=(
                "status IN ('DRAFT', 'CONFIRMED', 'RUNNING', 'PAUSED', 'NEEDS_RECONCILE', 'SEALED', 'CANCELLED')"
            ),
            send_cap="typeof(send_cap) = 'integer' AND send_cap >= 0 AND send_cap <= 24",
            sends_used="typeof(sends_used) = 'integer' AND sends_used >= 0",
            confirmation_id="confirmation_id IS NULL OR (length(trim(confirmation_id)) > 0)",
            confirmation_hash=(
                "confirmation_hash IS NULL OR (length(confirmation_hash) = 64 AND confirmation_hash NOT GLOB "
                "'*[^0-9a-f]*')"
            ),
            confirmation_json=(
                "confirmation_json IS NULL OR (CASE WHEN json_valid(confirmation_json) THEN "
                "json_type(confirmation_json) = 'object' ELSE 0 END)"
            ),
            updated_at="updated_at >= created_at",
            send_budget="sends_used <= send_cap",
            confirmation=(
                "(confirmation_id IS NULL AND confirmation_hash IS NULL AND confirmation_json IS NULL AND "
                "confirmed_at IS NULL AND confirm_expires_at IS NULL) "
                "OR (confirmation_id IS NOT NULL AND confirmation_hash IS NOT NULL AND confirmation_json IS NOT "
                "NULL AND confirmed_at IS NOT NULL AND confirm_expires_at IS NOT NULL AND confirm_expires_at > "
                "confirmed_at)"
            ),
            seal=(
                "(status = 'SEALED') = (sealed_at IS NOT NULL) AND (sealed_at IS NULL OR sealed_at >= created_at)"
            ),
            periods=(
                "study_from < study_to AND holdout_from < holdout_to AND (study_to <= holdout_from OR holdout_to "
                "<= study_from)"
            ),
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_rescue_settings_studies_scope_id"),
        _rescue_scope_fk(__tablename__),
        Index("ix_rescue_settings_scope_recent", "account_id", "region", text("created_at DESC"), text("id ASC")),
        Index(
            "ix_rescue_settings_scope_status",
            "account_id",
            "region",
            "status",
            text("updated_at DESC"),
            text("id ASC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    preview_event_id: Mapped[str] = mapped_column(Text)
    preview_hash: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(Text)
    policy_revision: Mapped[int] = mapped_column(Integer)
    expression: Mapped[str] = mapped_column(Text)
    base_settings_json: Mapped[str] = mapped_column(Text)
    manifest_json: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text)
    objective: Mapped[str] = mapped_column(Text)
    seed: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    study_from: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    study_to: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    holdout_from: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    holdout_to: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    trials_json: Mapped[str] = mapped_column(Text)
    checkpoint_json: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    status: Mapped[str] = mapped_column(Text)
    send_cap: Mapped[int] = mapped_column(Integer)
    sends_used: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    confirmation_id: Mapped[str | None] = mapped_column(Text)
    confirmation_hash: Mapped[str | None] = mapped_column(Text)
    confirmation_json: Mapped[str | None] = mapped_column(Text)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    confirm_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class RescueRobustnessAudit(Base):
    __tablename__ = "rescue_robustness_audits"
    __table_args__ = (
        *_rescue_checks(
            __tablename__,
            id="length(trim(id)) > 0",
            account_id="length(trim(account_id)) > 0",
            region="length(region) > 0 AND region = upper(region)",
            preview_event_id="length(trim(preview_event_id)) > 0",
            preview_hash="length(preview_hash) = 64 AND preview_hash NOT GLOB '*[^0-9a-f]*'",
            fingerprint="length(fingerprint) = 64 AND fingerprint NOT GLOB '*[^0-9a-f]*'",
            policy_revision="typeof(policy_revision) = 'integer' AND policy_revision >= 0",
            expression="length(trim(expression)) > 0",
            base_settings_json=(
                "CASE WHEN json_valid(base_settings_json) THEN json_type(base_settings_json) = 'object' ELSE 0 END"
            ),
            manifest_json=(
                "CASE WHEN json_valid(manifest_json) THEN json_type(manifest_json) = 'object' ELSE 0 END"
            ),
            seed="typeof(seed) = 'integer' AND seed >= 0 AND seed <= 9007199254740991",
            rationales_json=(
                "CASE WHEN json_valid(rationales_json) THEN json_type(rationales_json) = 'object' ELSE 0 END"
            ),
            variants_json=(
                "CASE WHEN json_valid(variants_json) THEN json_type(variants_json) = 'object' ELSE 0 END"
            ),
            checkpoint_json=(
                "CASE WHEN json_valid(checkpoint_json) THEN json_type(checkpoint_json) = 'object' ELSE 0 END"
            ),
            rules_json=(
                "rules_json IS NULL OR (CASE WHEN json_valid(rules_json) THEN json_type(rules_json) = 'array' ELSE "
                "0 END)"
            ),
            verdict="verdict IS NULL OR (verdict IN ('PASS', 'FAIL', 'INCOMPLETE'))",
            revision="typeof(revision) = 'integer' AND revision >= 1",
            status=(
                "status IN ('DRAFT', 'CONFIRMED', 'RUNNING', 'PAUSED', 'NEEDS_RECONCILE', 'SEALED', 'CANCELLED')"
            ),
            send_cap="typeof(send_cap) = 'integer' AND send_cap >= 0 AND send_cap <= 48",
            sends_used="typeof(sends_used) = 'integer' AND sends_used >= 0",
            confirmation_id="confirmation_id IS NULL OR (length(trim(confirmation_id)) > 0)",
            confirmation_hash=(
                "confirmation_hash IS NULL OR (length(confirmation_hash) = 64 AND confirmation_hash NOT GLOB "
                "'*[^0-9a-f]*')"
            ),
            confirmation_json=(
                "confirmation_json IS NULL OR (CASE WHEN json_valid(confirmation_json) THEN "
                "json_type(confirmation_json) = 'object' ELSE 0 END)"
            ),
            updated_at="updated_at >= created_at",
            send_budget="sends_used <= send_cap",
            confirmation=(
                "(confirmation_id IS NULL AND confirmation_hash IS NULL AND confirmation_json IS NULL AND "
                "confirmed_at IS NULL AND confirm_expires_at IS NULL) "
                "OR (confirmation_id IS NOT NULL AND confirmation_hash IS NOT NULL AND confirmation_json IS NOT "
                "NULL AND confirmed_at IS NOT NULL AND confirm_expires_at IS NOT NULL AND confirm_expires_at > "
                "confirmed_at)"
            ),
            seal=(
                "(status = 'SEALED') = (sealed_at IS NOT NULL) AND (sealed_at IS NULL OR sealed_at >= created_at)"
            ),
            holdout_period="holdout_from < holdout_to",
            sealed_verdict=(
                "(status = 'SEALED') = (rules_json IS NOT NULL) AND (status = 'SEALED') = (verdict IS NOT NULL)"
            ),
            expiry=(
                "(expires_at IS NOT NULL) = (verdict IS NOT NULL AND verdict IN ('PASS', 'FAIL')) AND (expires_at "
                "IS NULL OR expires_at > sealed_at)"
            ),
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_rescue_robustness_audits_scope_id"),
        _rescue_scope_fk(__tablename__),
        Index(
            "ix_rescue_robustness_scope_recent",
            "account_id",
            "region",
            text("created_at DESC"),
            text("id ASC"),
        ),
        Index(
            "ix_rescue_robustness_fingerprint",
            "account_id",
            "region",
            "fingerprint",
            text("sealed_at DESC"),
            text("id ASC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    preview_event_id: Mapped[str] = mapped_column(Text)
    preview_hash: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(Text)
    policy_revision: Mapped[int] = mapped_column(Integer)
    expression: Mapped[str] = mapped_column(Text)
    base_settings_json: Mapped[str] = mapped_column(Text)
    manifest_json: Mapped[str] = mapped_column(Text)
    holdout_from: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    holdout_to: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    seed: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    rationales_json: Mapped[str] = mapped_column(Text)
    variants_json: Mapped[str] = mapped_column(Text)
    checkpoint_json: Mapped[str] = mapped_column(Text)
    rules_json: Mapped[str | None] = mapped_column(Text)
    verdict: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    status: Mapped[str] = mapped_column(Text)
    send_cap: Mapped[int] = mapped_column(Integer)
    sends_used: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    confirmation_id: Mapped[str | None] = mapped_column(Text)
    confirmation_hash: Mapped[str | None] = mapped_column(Text)
    confirmation_json: Mapped[str | None] = mapped_column(Text)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    confirm_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class RescueTunerAuditEvent(Base):
    __tablename__ = "rescue_tuner_audit_events"
    __table_args__ = (
        *_rescue_checks(
            __tablename__,
            ingest_seq="ingest_seq > 0",
            id="length(trim(id)) > 0",
            account_id="length(trim(account_id)) > 0",
            region="length(region) > 0 AND region = upper(region)",
            actor_id="length(trim(actor_id)) > 0",
            source="source IN ('UI', 'SERVICE', 'EXECUTOR')",
            event_type=(
                "event_type IN ('POLICY_CHANGED', 'CORRECTION', 'CLINIC_SCAN', 'COMBO_PLAN', 'SETTINGS_PREVIEW', "
                "'ROBUSTNESS_PREVIEW', 'SETTINGS_CREATED', 'ROBUSTNESS_CREATED', 'CONFIRMED', 'STEP_STARTED', "
                "'INTERRUPTED', 'RESUMED', 'RETRY_ADMITTED', 'CLOSED', 'ATTEMPT_RESERVED', 'ATTEMPT_SENT', "
                "'ATTEMPT_RESULT', 'HANDOFF_RECORDED')"
            ),
            status=(
                "status IN ('OK', 'COMPLETE', 'INCOMPLETE', 'DRAFT', 'CONFIRMED', 'RUNNING', 'PAUSED', "
                "'NEEDS_RECONCILE', 'SEALED', 'CANCELLED', 'RESERVED', 'SENT', 'COMPLETED', 'FAILED', 'ELIGIBLE', "
                "'NEEDS_SIMULATION')"
            ),
            reason="length(trim(reason)) > 0",
            alpha_id="alpha_id IS NULL OR (length(trim(alpha_id)) > 0)",
            clinic_scan_id="clinic_scan_id IS NULL OR (length(trim(clinic_scan_id)) > 0)",
            combo_plan_id="combo_plan_id IS NULL OR (length(trim(combo_plan_id)) > 0)",
            study_id="study_id IS NULL OR (length(trim(study_id)) > 0)",
            audit_id="audit_id IS NULL OR (length(trim(audit_id)) > 0)",
            corrected_event_id="corrected_event_id IS NULL OR (length(trim(corrected_event_id)) > 0)",
            operation_id="operation_id IS NULL OR (length(trim(operation_id)) > 0)",
            attempt_id="attempt_id IS NULL OR (length(trim(attempt_id)) > 0)",
            preflight_run_id="preflight_run_id IS NULL OR (length(trim(preflight_run_id)) > 0)",
            evidence_json=(
                "CASE WHEN json_valid(evidence_json) THEN json_type(evidence_json) = 'object' ELSE 0 END"
            ),
            request_id="request_id IS NULL OR (length(trim(request_id)) > 0)",
            request_hash=(
                "request_hash IS NULL OR (length(request_hash) = 64 AND request_hash NOT GLOB '*[^0-9a-f]*')"
            ),
            response_status=(
                "response_status IS NULL OR (typeof(response_status) = 'integer' AND response_status >= 200 AND "
                "response_status <= 202)"
            ),
            response_json=(
                "response_json IS NULL OR (CASE WHEN json_valid(response_json) THEN json_type(response_json) = "
                "'object' ELSE 0 END)"
            ),
            response_envelope=(
                "(request_id IS NULL AND request_hash IS NULL AND response_status IS NULL AND response_json IS "
                "NULL) OR (request_id IS NOT NULL AND request_hash IS NOT NULL AND response_status IS NOT NULL AND "
                "response_json IS NOT NULL)"
            ),
            event_status=(
                "CASE "
                "WHEN event_type IN ('POLICY_CHANGED', 'CORRECTION') THEN status IN ('OK') "
                "WHEN event_type IN ('CLINIC_SCAN', 'COMBO_PLAN', 'SETTINGS_PREVIEW', 'ROBUSTNESS_PREVIEW') THEN "
                "status IN ('COMPLETE', 'INCOMPLETE') "
                "WHEN event_type IN ('SETTINGS_CREATED', 'ROBUSTNESS_CREATED') THEN status IN ('DRAFT') "
                "WHEN event_type IN ('CONFIRMED', 'STEP_STARTED', 'INTERRUPTED', 'RESUMED', 'RETRY_ADMITTED', "
                "'CLOSED') THEN status IN ('CONFIRMED', 'RUNNING', 'PAUSED', 'NEEDS_RECONCILE', 'SEALED', "
                "'CANCELLED') "
                "WHEN event_type IN ('ATTEMPT_RESERVED', 'ATTEMPT_SENT', 'ATTEMPT_RESULT') THEN status IN "
                "('RESERVED', 'SENT', 'COMPLETED', 'FAILED', 'CANCELLED', 'NEEDS_RECONCILE') "
                "WHEN event_type IN ('HANDOFF_RECORDED') THEN status IN ('ELIGIBLE', 'NEEDS_SIMULATION') "
                "ELSE 0 END"
            ),
            exclusive_subject=(
                "(clinic_scan_id IS NOT NULL) + (combo_plan_id IS NOT NULL) + (study_id IS NOT NULL) + (audit_id "
                "IS NOT NULL) <= 1"
            ),
            event_subject=(
                "CASE "
                "WHEN event_type = 'CLINIC_SCAN' THEN (clinic_scan_id IS NOT NULL) "
                "WHEN event_type = 'COMBO_PLAN' THEN (combo_plan_id IS NOT NULL) "
                "WHEN event_type = 'SETTINGS_CREATED' THEN (study_id IS NOT NULL) "
                "WHEN event_type = 'ROBUSTNESS_CREATED' THEN (audit_id IS NOT NULL) "
                "WHEN event_type = 'SETTINGS_PREVIEW' THEN (clinic_scan_id IS NULL AND combo_plan_id IS NULL AND "
                "audit_id IS NULL) "
                "WHEN event_type = 'ROBUSTNESS_PREVIEW' THEN (clinic_scan_id IS NULL AND combo_plan_id IS NULL AND "
                "study_id IS NULL) "
                "WHEN event_type IN ('CONFIRMED', 'STEP_STARTED', 'INTERRUPTED', 'RESUMED', 'RETRY_ADMITTED', "
                "'CLOSED', 'ATTEMPT_RESERVED', 'ATTEMPT_SENT', 'ATTEMPT_RESULT') THEN (study_id IS NOT NULL OR "
                "audit_id IS NOT NULL) "
                "WHEN event_type = 'HANDOFF_RECORDED' THEN (1) "
                "ELSE clinic_scan_id IS NULL AND combo_plan_id IS NULL AND study_id IS NULL AND audit_id IS NULL "
                "END"
            ),
            correction=(
                "(event_type = 'CORRECTION' AND corrected_event_id IS NOT NULL AND corrected_event_id <> id AND "
                "preflight_run_id IS NULL AND operation_id IS NULL) OR (event_type <> 'CORRECTION' AND "
                "corrected_event_id IS NULL)"
            ),
            attempt_identity=(
                "(attempt_id IS NOT NULL) = (event_type IN ('ATTEMPT_RESERVED', 'ATTEMPT_SENT', 'ATTEMPT_RESULT')) "
                "AND (NOT (event_type IN ('ATTEMPT_RESERVED', 'ATTEMPT_SENT', 'ATTEMPT_RESULT')) OR operation_id "
                "IS NOT NULL)"
            ),
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_rescue_tuner_audit_events_scope_id"),
        _rescue_scope_fk(__tablename__),
        _rescue_scope_fk(__tablename__, "rescue_clinic_scans", "clinic_scan_id"),
        _rescue_scope_fk(__tablename__, "rescue_combo_plans", "combo_plan_id"),
        _rescue_scope_fk(__tablename__, "rescue_settings_studies", "study_id"),
        _rescue_scope_fk(__tablename__, "rescue_robustness_audits", "audit_id"),
        _rescue_scope_fk(__tablename__, "rescue_tuner_audit_events", "corrected_event_id"),
        _rescue_scope_fk(__tablename__, "rescue_tuner_audit_events", "operation_id"),
        _rescue_scope_fk(__tablename__, "quality_preflight_runs", "preflight_run_id"),
        Index(
            "uq_rescue_audit_request",
            "account_id",
            "region",
            "request_id",
            unique=True,
            sqlite_where=text("request_id IS NOT NULL"),
        ),
        Index(
            "uq_rescue_audit_reserved_attempt",
            "account_id",
            "region",
            "attempt_id",
            unique=True,
            sqlite_where=text("event_type = 'ATTEMPT_RESERVED'"),
        ),
        Index("ix_rescue_audit_ingest", "account_id", "region", text("ingest_seq DESC")),
        Index("ix_rescue_audit_time", "account_id", "region", text("occurred_at DESC"), text("id ASC")),
        Index(
            "ix_rescue_audit_type_time",
            "account_id",
            "region",
            "event_type",
            text("occurred_at DESC"),
            text("id ASC"),
        ),
        Index(
            "ix_rescue_audit_status_time",
            "account_id",
            "region",
            "status",
            text("occurred_at DESC"),
            text("id ASC"),
        ),
        {"sqlite_autoincrement": True},
    )

    ingest_seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[str] = mapped_column(Text, unique=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    actor_id: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str | None] = mapped_column(Text)
    clinic_scan_id: Mapped[str | None] = mapped_column(Text)
    combo_plan_id: Mapped[str | None] = mapped_column(Text)
    study_id: Mapped[str | None] = mapped_column(Text)
    audit_id: Mapped[str | None] = mapped_column(Text)
    corrected_event_id: Mapped[str | None] = mapped_column(Text)
    operation_id: Mapped[str | None] = mapped_column(Text)
    attempt_id: Mapped[str | None] = mapped_column(Text)
    preflight_run_id: Mapped[str | None] = mapped_column(Text)
    evidence_json: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    request_hash: Mapped[str | None] = mapped_column(Text)
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_json: Mapped[str | None] = mapped_column(Text)


# Spec 027 Ops Center persistence. Lifecycle triggers are installed by Alembic.
_OPS_TEXT = "typeof({x}) = 'text' AND length(trim({x})) > 0"
_OPS_ACCOUNT = _OPS_TEXT + " AND {x} <> '@UNVERIFIED'"
_OPS_REGION = _OPS_TEXT + " AND {x} = upper({x}) AND {x} NOT GLOB '*[^A-Z0-9_]*'"
_OPS_SCOPE = "{x} = '@ACCOUNT' OR (" + _OPS_REGION + ")"
_OPS_HASH = "length({x}) = 64 AND {x} NOT GLOB '*[^0-9a-f]*'"
_OPS_BOOL = "typeof({x}) = 'integer' AND {x} IN (0, 1)"
_OPS_FINITE = "typeof({x}) IN ('integer', 'real') AND abs({x}) <= 1.7976931348623157e308"
_OPS_UTC = (
    "typeof({x}) = 'text' AND length({x}) = 26 AND {x} GLOB "
    "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]."
    "[0-9][0-9][0-9][0-9][0-9][0-9]'"
)
_OPS_OBJECT = "CASE WHEN json_valid({x}) THEN json_type({x}) = 'object' ELSE 0 END"
_OPS_ARRAY = "CASE WHEN json_valid({x}) THEN json_type({x}) = 'array' ELSE 0 END"


def _ops_domain(table: str, template: str, *columns: str, nullable: bool = False):
    for column in columns:
        condition = template.format(x=column)
        if nullable:
            condition = f"{column} IS NULL OR ({condition})"
        yield CheckConstraint(condition, name=f"ck_{table}_{column}")


def _ops_checks(table: str, **conditions: str):
    return tuple(CheckConstraint(sql, name=f"ck_{table}_{name}") for name, sql in conditions.items())


def _ops_fk(name: str, columns: tuple[str, ...], target: str, remote: tuple[str, ...] | None = None):
    return ForeignKeyConstraint(
        columns, [f"{target}.{column}" for column in remote or columns],
        name=name, ondelete="RESTRICT", onupdate="RESTRICT",
    )


def _ops_scope_fk(table: str, column: str, target: str):
    return _ops_fk(
        f"fk_{table}_{column}", ("account_id", "region", column), target, ("account_id", "region", "id"),
    )


class OpsCenterPolicy(Base):
    __tablename__ = "ops_center_policies"
    __table_args__ = (
        *_ops_domain(__tablename__, _OPS_TEXT, "id"),
        *_ops_domain(__tablename__, _OPS_ACCOUNT, "account_id"),
        *_ops_domain(__tablename__, _OPS_UTC, "created_at", "updated_at"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0", "revision"),
        *_ops_domain(__tablename__, _OPS_FINITE + " AND {x} >= 0 AND {x} <= 1", "dsr_threshold", "pbo_threshold"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 2 AND {x} <= 32", "cscv_blocks"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 2 AND {x} <= 100", "n_splits"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0 AND {x} <= 100000", "purge", "embargo"),
        *_ops_domain(__tablename__, _OPS_BOOL, "mcp_osmosis_preview", "mcp_queue_enqueue"),
        *_ops_checks(
            __tablename__,
            cscv_even="cscv_blocks % 2 = 0",
            time_order="updated_at >= created_at",
        ),
        UniqueConstraint("account_id", name="uq_ops_center_policies_account"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    revision: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    dsr_threshold: Mapped[float] = mapped_column(Float, server_default=text("0.95"))
    pbo_threshold: Mapped[float] = mapped_column(Float, server_default=text("0.30"))
    cscv_blocks: Mapped[int] = mapped_column(Integer, server_default=text("8"))
    n_splits: Mapped[int] = mapped_column(Integer, server_default=text("5"))
    purge: Mapped[int] = mapped_column(Integer, server_default=text("10"))
    embargo: Mapped[int] = mapped_column(Integer, server_default=text("5"))
    mcp_osmosis_preview: Mapped[bool] = mapped_column(Boolean(create_constraint=False), server_default=text("0"))
    mcp_queue_enqueue: Mapped[bool] = mapped_column(Boolean(create_constraint=False), server_default=text("0"))


class OpsDurableJob(Base):
    __tablename__ = "ops_durable_jobs"
    __table_args__ = (
        *_ops_domain(__tablename__, _OPS_TEXT, "id", "source_ref", "source_attempt_key", "action", "target_ref"),
        *_ops_domain(__tablename__, _OPS_ACCOUNT, "account_id"),
        *_ops_domain(__tablename__, _OPS_SCOPE, "region"),
        *_ops_domain(__tablename__, _OPS_UTC, "created_at", "updated_at", "state_changed_at"),
        *_ops_domain(
            __tablename__, "{x} IN ('MEMETIC', 'EVOLUTION', 'HEURISTICS', 'OSMOSIS', 'SUBMISSION_HUB', 'RESCUE_TUNER', 'STAGED_SIMULATION')",
            "source_branch",
        ),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 1", "attempt_no", "revision"),
        *_ops_domain(
            __tablename__, _OPS_TEXT,
            "retry_of_job_id",
            "confirmation_id",
            "owner_token",
            "receipt_ref",
            "scope_key",
            "osmosis_job_id",
            "stop_reason",
            nullable=True,
        ),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0", "plan_revision"),
        *_ops_domain(__tablename__, _OPS_HASH, "plan_hash"),
        *_ops_domain(__tablename__, _OPS_OBJECT, "manifest_json", "checkpoint_json", "evidence_json"),
        *_ops_domain(__tablename__, "{x} IN ('LOCAL', 'BRAIN')", "operation_kind"),
        *_ops_domain(
            __tablename__, (
                "{x} IN ('QUEUED', 'RESERVED', 'POSTING', 'RECEIPT_KNOWN', 'RECONCILE_REQUIRED', 'POLLING', "
                "'EVIDENCE_PENDING', 'COMPLETED', 'FAILED', 'CANCELLED')"
            ),
            "status",
        ),
        *_ops_domain(__tablename__, _OPS_HASH, "confirmation_hash", "receipt_hash", nullable=True),
        *_ops_domain(__tablename__, _OPS_OBJECT, "confirmation_json", nullable=True),
        *_ops_domain(
            __tablename__, _OPS_UTC,
            "confirmed_at",
            "confirm_expires_at",
            "reserved_at",
            "lease_expires_at",
            "post_intent_at",
            "receipt_at",
            "terminal_at",
            nullable=True,
        ),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0 AND {x} <= 1", "send_cap", "sends_used"),
        *_ops_checks(
            __tablename__,
            time_order="created_at <= state_changed_at AND state_changed_at <= updated_at",
            retry=(
                "(retry_of_job_id IS NOT NULL) = (attempt_no > 1) AND (retry_of_job_id IS NULL OR "
                "retry_of_job_id <> id)"
            ),
            confirmation=(
                "(confirmation_id IS NULL AND confirmation_hash IS NULL AND confirmation_json IS NULL AND "
                "confirmed_at IS NULL AND confirm_expires_at IS NULL) OR (confirmation_id IS NOT NULL AND "
                "confirmation_hash IS NOT NULL AND confirmation_json IS NOT NULL AND confirmed_at IS NOT NULL "
                "AND confirm_expires_at IS NOT NULL AND confirm_expires_at > confirmed_at)"
            ),
            reservation=(
                "(owner_token IS NULL AND lease_expires_at IS NULL) OR (owner_token IS NOT NULL AND "
                "lease_expires_at IS NOT NULL AND reserved_at IS NOT NULL AND lease_expires_at > reserved_at)"
            ),
            reservation_time="reserved_at IS NULL OR reserved_at >= created_at",
            local_send="operation_kind <> 'LOCAL' OR (send_cap = 0 AND post_intent_at IS NULL)",
            send_budget="sends_used <= send_cap AND sends_used = (post_intent_at IS NOT NULL)",
            post_intent=(
                "post_intent_at IS NULL OR (reserved_at IS NOT NULL AND post_intent_at >= reserved_at AND "
                "confirmation_id IS NOT NULL)"
            ),
            posting=(
                "status <> 'POSTING' OR (post_intent_at IS NOT NULL AND owner_token IS NOT NULL AND "
                "receipt_ref IS NULL)"
            ),
            receipt=(
                "(receipt_ref IS NULL AND receipt_hash IS NULL AND receipt_at IS NULL) OR (receipt_ref IS NOT "
                "NULL AND receipt_hash IS NOT NULL AND receipt_at IS NOT NULL AND operation_kind = 'BRAIN' "
                "AND (post_intent_at IS NULL OR receipt_at >= post_intent_at))"
            ),
            receipt_state=(
                "(status NOT IN ('RECEIPT_KNOWN', 'POLLING') AND (operation_kind <> 'BRAIN' OR status NOT IN "
                "('EVIDENCE_PENDING', 'COMPLETED'))) OR receipt_ref IS NOT NULL"
            ),
            reconcile=(
                "status <> 'RECONCILE_REQUIRED' OR ((receipt_ref IS NULL AND post_intent_at IS NOT NULL) OR "
                "(receipt_ref IS NOT NULL AND stop_reason IS NOT NULL))"
            ),
            terminal=(
                "(terminal_at IS NOT NULL) = (status IN ('COMPLETED', 'FAILED', 'CANCELLED')) AND "
                "(terminal_at IS NULL OR (terminal_at >= state_changed_at AND owner_token IS NULL AND "
                "lease_expires_at IS NULL))"
            ),
            osmosis_scope=(
                "(scope_key IS NOT NULL) = (source_branch = 'OSMOSIS') AND (scope_key IS NULL OR "
                "(substr(scope_key, 1, length(region) + 2) = region || '/D' AND substr(scope_key, "
                "length(region) + 3) GLOB '[0-9]*' AND substr(scope_key, length(region) + 3) NOT GLOB "
                "'*[^0-9]*' AND (substr(scope_key, length(region) + 3) = '0' OR substr(scope_key, "
                "length(region) + 3) NOT GLOB '0*'))) AND (osmosis_job_id IS NULL OR scope_key IS NOT NULL)"
            ),
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_ops_durable_jobs_scope_id"),
        _ops_fk("fk_ops_durable_jobs_policy", ("account_id",), "ops_center_policies"),
        _ops_scope_fk(__tablename__, "retry_of_job_id", "ops_durable_jobs"),
        _ops_fk(
            "fk_ops_durable_jobs_osmosis_job",
            ("account_id", "scope_key", "osmosis_job_id"),
            "osmosis_apply_jobs",
            ("account_id", "scope_key", "id"),
        ),
        Index(
            "uq_ops_jobs_source_attempt",
            "account_id",
            "region",
            "source_branch",
            "source_attempt_key",
            unique=True,
        ),
        Index(
            "uq_ops_jobs_attempt",
            "account_id",
            "region",
            "source_branch",
            "source_ref",
            "attempt_no",
            unique=True,
        ),
        Index(
            "uq_ops_jobs_receipt",
            "account_id",
            "source_branch",
            "receipt_hash",
            unique=True,
            sqlite_where=text("receipt_hash IS NOT NULL"),
        ),
        Index(
            "uq_ops_jobs_osmosis",
            "account_id",
            "scope_key",
            "osmosis_job_id",
            unique=True,
            sqlite_where=text("osmosis_job_id IS NOT NULL"),
        ),
        Index(
            "ix_ops_jobs_scope_state",
            "account_id",
            "region",
            "status",
            text("state_changed_at DESC"),
            text("id ASC"),
        ),
        Index("ix_ops_jobs_scope_created", "account_id", "region", text("created_at DESC"), text("id ASC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    source_branch: Mapped[str] = mapped_column(Text)
    source_ref: Mapped[str] = mapped_column(Text)
    source_attempt_key: Mapped[str] = mapped_column(Text)
    attempt_no: Mapped[int] = mapped_column(Integer)
    retry_of_job_id: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    target_ref: Mapped[str] = mapped_column(Text)
    plan_revision: Mapped[int] = mapped_column(Integer)
    plan_hash: Mapped[str] = mapped_column(Text)
    manifest_json: Mapped[str] = mapped_column(Text)
    operation_kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    state_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    confirmation_id: Mapped[str | None] = mapped_column(Text)
    confirmation_hash: Mapped[str | None] = mapped_column(Text)
    confirmation_json: Mapped[str | None] = mapped_column(Text)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    confirm_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    send_cap: Mapped[int] = mapped_column(Integer)
    sends_used: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    owner_token: Mapped[str | None] = mapped_column(Text)
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    post_intent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    receipt_ref: Mapped[str | None] = mapped_column(Text)
    receipt_hash: Mapped[str | None] = mapped_column(Text)
    receipt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    scope_key: Mapped[str | None] = mapped_column(Text)
    osmosis_job_id: Mapped[str | None] = mapped_column(Text)
    checkpoint_json: Mapped[str] = mapped_column(Text)
    evidence_json: Mapped[str] = mapped_column(Text)
    stop_reason: Mapped[str | None] = mapped_column(Text)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class OpsCorrelationQueueItem(Base):
    __tablename__ = "ops_correlation_queue"
    __table_args__ = (
        *_ops_domain(__tablename__, "{x} > 0", "enqueue_seq"),
        *_ops_domain(__tablename__, _OPS_TEXT, "id", "alpha_id"),
        *_ops_domain(__tablename__, _OPS_ACCOUNT, "account_id"),
        *_ops_domain(__tablename__, _OPS_REGION, "region"),
        *_ops_domain(__tablename__, _OPS_UTC, "created_at", "updated_at"),
        *_ops_domain(__tablename__, "{x} IN ('PRODUCTION', 'SELF', 'PP')", "check_kind"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0 AND {x} <= 2", "priority"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 1", "revision"),
        *_ops_domain(
            __tablename__, (
                "{x} IN ('QUEUED', 'RESERVED', 'PROCESSING', 'RECONCILE_REQUIRED', 'COMPLETED', 'FAILED', "
                "'CANCELLED')"
            ),
            "status",
        ),
        *_ops_domain(__tablename__, _OPS_BOOL, "holds_slot"),
        *_ops_domain(__tablename__, _OPS_TEXT, "job_id", nullable=True),
        *_ops_domain(__tablename__, _OPS_UTC, "retry_not_before", "closed_at", nullable=True),
        *_ops_domain(__tablename__, _OPS_OBJECT, "subject_json"),
        *_ops_domain(__tablename__, _OPS_OBJECT, "settlement_json", nullable=True),
        *_ops_checks(
            __tablename__,
            time_order="updated_at >= created_at",
            slot=(
                "holds_slot = (status IN ('RESERVED', 'PROCESSING', 'RECONCILE_REQUIRED')) AND (holds_slot = "
                "0 OR job_id IS NOT NULL)"
            ),
            terminal=(
                "(closed_at IS NOT NULL) = (status IN ('COMPLETED', 'FAILED', 'CANCELLED')) AND "
                "(settlement_json IS NOT NULL) = (closed_at IS NOT NULL) AND (closed_at IS NULL OR closed_at "
                ">= created_at)"
            ),
            retry_deadline="retry_not_before IS NULL OR retry_not_before >= created_at",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_ops_correlation_queue_scope_id"),
        UniqueConstraint("id", name="uq_ops_correlation_queue_id"),
        _ops_fk("fk_ops_correlation_queue_policy", ("account_id",), "ops_center_policies"),
        _ops_scope_fk(__tablename__, "job_id", "ops_durable_jobs"),
        Index(
            "uq_ops_correlation_active",
            "account_id",
            "alpha_id",
            "check_kind",
            unique=True,
            sqlite_where=text("status IN ('QUEUED', 'RESERVED', 'PROCESSING', 'RECONCILE_REQUIRED')"),
        ),
        Index("uq_ops_correlation_account_slot", "account_id", unique=True, sqlite_where=text("holds_slot = 1")),
        Index(
            "uq_ops_correlation_job",
            "account_id",
            "region",
            "job_id",
            unique=True,
            sqlite_where=text("job_id IS NOT NULL"),
        ),
        Index(
            "ix_ops_correlation_pick",
            "account_id",
            text("priority DESC"),
            text("enqueue_seq ASC"),
            sqlite_where=text("status = 'QUEUED'"),
        ),
        Index(
            "ix_ops_correlation_retry",
            "account_id",
            text("retry_not_before DESC"),
            sqlite_where=text("retry_not_before IS NOT NULL"),
        ),
        Index("ix_ops_correlation_scope_created", "account_id", "region", text("created_at DESC"), text("id ASC")),
        {"sqlite_autoincrement": True},
    )

    enqueue_seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[str] = mapped_column(Text)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    alpha_id: Mapped[str] = mapped_column(Text)
    check_kind: Mapped[str] = mapped_column(Text)
    priority: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    status: Mapped[str] = mapped_column(Text)
    holds_slot: Mapped[bool] = mapped_column(Boolean(create_constraint=False), server_default=text("0"))
    job_id: Mapped[str | None] = mapped_column(Text)
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    subject_json: Mapped[str] = mapped_column(Text)
    settlement_json: Mapped[str | None] = mapped_column(Text)


class OpsOverfitReport(Base):
    __tablename__ = "ops_overfit_reports"
    __table_args__ = (
        *_ops_domain(__tablename__, _OPS_TEXT, "id", "campaign_ref", "method_version"),
        *_ops_domain(__tablename__, _OPS_ACCOUNT, "account_id"),
        *_ops_domain(__tablename__, _OPS_REGION, "region"),
        *_ops_domain(__tablename__, _OPS_UTC, "created_at", "as_of", "period_from", "period_to"),
        *_ops_domain(__tablename__, _OPS_TEXT, "alpha_id", nullable=True),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0", "policy_revision"),
        *_ops_domain(__tablename__, _OPS_HASH, "input_hash"),
        *_ops_domain(__tablename__, "{x} IN ('COMPLETE', 'INCOMPLETE')", "status"),
        *_ops_domain(__tablename__, _OPS_OBJECT, "input_json", "results_json"),
        *_ops_checks(
            __tablename__,
            period="period_from < period_to AND period_to <= as_of",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_ops_overfit_reports_scope_id"),
        _ops_fk("fk_ops_overfit_reports_policy", ("account_id",), "ops_center_policies"),
        Index("ix_ops_overfit_recent", "account_id", "region", text("created_at DESC"), text("id ASC")),
        Index(
            "ix_ops_overfit_campaign",
            "account_id",
            "region",
            "campaign_ref",
            text("created_at DESC"),
            text("id ASC"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    campaign_ref: Mapped[str] = mapped_column(Text)
    alpha_id: Mapped[str | None] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    period_from: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    period_to: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    policy_revision: Mapped[int] = mapped_column(Integer)
    method_version: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    input_json: Mapped[str] = mapped_column(Text)
    results_json: Mapped[str] = mapped_column(Text)


class OpsPlaybookSnapshot(Base):
    __tablename__ = "ops_playbook_snapshots"
    __table_args__ = (
        *_ops_domain(__tablename__, _OPS_TEXT, "id", "rules_version"),
        *_ops_domain(__tablename__, _OPS_ACCOUNT, "account_id"),
        *_ops_domain(__tablename__, _OPS_SCOPE, "region"),
        *_ops_domain(__tablename__, _OPS_UTC, "created_at", "as_of"),
        *_ops_domain(__tablename__, "{x} IN ('DISTILL', 'PLAYBOOK', 'COST_ROI')", "kind"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0", "policy_revision"),
        *_ops_domain(__tablename__, _OPS_HASH, "input_hash"),
        *_ops_domain(
            __tablename__, "typeof({x}) = 'integer' AND {x} >= 1",
            "version", "previous_version", nullable=True,
        ),
        *_ops_domain(__tablename__, _OPS_TEXT, "previous_id", nullable=True),
        *_ops_domain(__tablename__, _OPS_UTC, "period_from", "period_to", nullable=True),
        *_ops_domain(__tablename__, "{x} IN ('COMPLETE', 'INCOMPLETE')", "status"),
        *_ops_domain(__tablename__, _OPS_OBJECT, "input_json", "results_json"),
        *_ops_checks(
            __tablename__,
            kind_scope="(region = '@ACCOUNT') = (kind IN ('PLAYBOOK', 'COST_ROI'))",
            playbook_version="(version IS NOT NULL) = (kind = 'PLAYBOOK')",
            predecessor=(
                "(previous_id IS NOT NULL) = coalesce(version > 1, 0) AND (previous_version IS NOT NULL) = "
                "(previous_id IS NOT NULL) AND (previous_id IS NULL OR (previous_id <> id AND "
                "previous_version = version - 1))"
            ),
            period=(
                "(period_from IS NOT NULL) = (kind = 'COST_ROI') AND (period_to IS NOT NULL) = (period_from "
                "IS NOT NULL) AND (period_from IS NULL OR (period_from < period_to AND period_to <= as_of))"
            ),
            publication="kind <> 'PLAYBOOK' OR status = 'COMPLETE'",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_ops_playbook_snapshots_scope_id"),
        UniqueConstraint("account_id", "region", "id", "version", name="uq_ops_playbook_scope_id_version"),
        _ops_fk("fk_ops_playbook_snapshots_policy", ("account_id",), "ops_center_policies"),
        _ops_fk(
            "fk_ops_playbook_previous",
            ("account_id", "region", "previous_id", "previous_version"),
            "ops_playbook_snapshots",
            ("account_id", "region", "id", "version"),
        ),
        Index(
            "uq_ops_playbook_version",
            "account_id",
            "version",
            unique=True,
            sqlite_where=text("kind = 'PLAYBOOK'"),
        ),
        Index("uq_ops_knowledge_input", "account_id", "region", "kind", "input_hash", unique=True),
        Index("ix_ops_knowledge_recent", "account_id", "region", "kind", text("created_at DESC"), text("id ASC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    kind: Mapped[str] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    policy_revision: Mapped[int] = mapped_column(Integer)
    rules_version: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(Text)
    version: Mapped[int | None] = mapped_column(Integer)
    previous_id: Mapped[str | None] = mapped_column(Text)
    previous_version: Mapped[int | None] = mapped_column(Integer)
    period_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    period_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    status: Mapped[str] = mapped_column(Text)
    input_json: Mapped[str] = mapped_column(Text)
    results_json: Mapped[str] = mapped_column(Text)


class OpsSpcPreview(Base):
    __tablename__ = "ops_spc_previews"
    __table_args__ = (
        *_ops_domain(__tablename__, _OPS_TEXT, "id", "entry_id"),
        *_ops_domain(__tablename__, _OPS_ACCOUNT, "account_id"),
        *_ops_domain(__tablename__, _OPS_REGION, "region"),
        *_ops_domain(__tablename__, _OPS_UTC, "created_at", "as_of"),
        *_ops_domain(__tablename__, _OPS_HASH, "input_hash"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0", "policy_revision"),
        *_ops_domain(__tablename__, _OPS_OBJECT, "source_json"),
        *_ops_domain(
            __tablename__, _OPS_FINITE,
            "before_weight", "target_weight", "minimum_weight", "maximum_weight", nullable=True,
        ),
        *_ops_domain(__tablename__, _OPS_TEXT, "unit", nullable=True),
        *_ops_domain(__tablename__, _OPS_BOOL, "withdrawal_intent"),
        *_ops_domain(__tablename__, "{x} IN ('VALID', 'INVALID', 'INCOMPLETE')", "status"),
        *_ops_domain(__tablename__, _OPS_ARRAY, "reasons_json"),
        *_ops_checks(
            __tablename__,
            valid_weights=(
                "status <> 'VALID' OR (before_weight IS NOT NULL AND target_weight IS NOT NULL AND "
                "minimum_weight IS NOT NULL AND maximum_weight IS NOT NULL AND unit IS NOT NULL AND "
                "minimum_weight <= maximum_weight AND before_weight BETWEEN minimum_weight AND maximum_weight "
                "AND target_weight BETWEEN minimum_weight AND maximum_weight)"
            ),
            reasons=(
                "CASE WHEN json_valid(reasons_json) THEN (status = 'VALID') = "
                "(json_array_length(reasons_json) = 0) ELSE 0 END"
            ),
            withdrawal="withdrawal_intent = (status = 'VALID' AND target_weight IS 0)",
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_ops_spc_previews_scope_id"),
        _ops_fk("fk_ops_spc_previews_policy", ("account_id",), "ops_center_policies"),
        Index("ix_ops_spc_recent", "account_id", "region", text("created_at DESC"), text("id ASC")),
        Index("ix_ops_spc_entry", "account_id", "region", "entry_id", text("created_at DESC"), text("id ASC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    entry_id: Mapped[str] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    input_hash: Mapped[str] = mapped_column(Text)
    policy_revision: Mapped[int] = mapped_column(Integer)
    source_json: Mapped[str] = mapped_column(Text)
    before_weight: Mapped[float | None] = mapped_column(Float)
    target_weight: Mapped[float | None] = mapped_column(Float)
    minimum_weight: Mapped[float | None] = mapped_column(Float)
    maximum_weight: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(Text)
    withdrawal_intent: Mapped[bool] = mapped_column(Boolean(create_constraint=False))
    status: Mapped[str] = mapped_column(Text)
    reasons_json: Mapped[str] = mapped_column(Text)


class OpsCenterAuditEvent(Base):
    __tablename__ = "ops_center_audit_events"
    __table_args__ = (
        *_ops_domain(__tablename__, "{x} > 0", "ingest_seq"),
        *_ops_domain(__tablename__, _OPS_TEXT, "id", "actor_id", "reason"),
        *_ops_domain(__tablename__, _OPS_ACCOUNT, "account_id", nullable=True),
        *_ops_domain(__tablename__, _OPS_SCOPE, "region", nullable=True),
        *_ops_domain(__tablename__, _OPS_UTC, "occurred_at"),
        *_ops_domain(__tablename__, "{x} IN ('UI', 'HTTP_MCP', 'STDIO_MCP', 'SERVICE', 'WORKER')", "channel"),
        *_ops_domain(
            __tablename__, (
                "{x} IN ('POLICY_CHANGED', 'JOB_TRANSITION', 'CORRELATION_REQUESTED', 'CORRELATION_STATE', "
                "'CORRELATION_THROTTLE', 'OVERFIT_EVALUATED', 'DISTILLED', 'PLAYBOOK_PUBLISHED', "
                "'COST_ROI_RECORDED', 'OSMOSIS_ORDER_PREVIEW', 'SPC_PREVIEW', 'MCP_CALL', 'COMMAND_CALL', "
                "'CORRECTION')"
            ),
            "event_type",
        ),
        *_ops_domain(
            __tablename__, (
                "{x} IN ('OK', 'QUEUED', 'RESERVED', 'POSTING', 'RECEIPT_KNOWN', 'RECONCILE_REQUIRED', "
                "'POLLING', 'EVIDENCE_PENDING', 'COMPLETED', 'FAILED', 'CANCELLED', 'PROCESSING', 'WAITING', "
                "'HOLD', 'CLEARED', 'COMPLETE', 'INCOMPLETE', 'VALID', 'INVALID', 'DENIED', 'ERROR', "
                "'REPLAY', 'CONFLICT')"
            ),
            "status",
        ),
        *_ops_domain(
            __tablename__, _OPS_TEXT,
            "job_id",
            "queue_id",
            "overfit_id",
            "knowledge_id",
            "spc_id",
            "corrected_event_id",
            "alpha_id",
            "osmosis_scope_key",
            "osmosis_plan_ref",
            "tool_name",
            "request_id",
            nullable=True,
        ),
        *_ops_domain(__tablename__, _OPS_OBJECT, "evidence_json"),
        *_ops_domain(__tablename__, "typeof({x}) = 'integer' AND {x} >= 0", "latency_ms", nullable=True),
        *_ops_domain(__tablename__, _OPS_HASH, "request_hash", nullable=True),
        *_ops_domain(
            __tablename__, "typeof({x}) = 'integer' AND {x} >= 200 AND {x} <= 299",
            "response_status", nullable=True,
        ),
        *_ops_domain(__tablename__, _OPS_OBJECT, "response_json", nullable=True),
        *_ops_checks(
            __tablename__,
            scope_pair="(account_id IS NULL) = (region IS NULL)",
            unscoped=(
                "account_id IS NOT NULL OR (event_type IN ('MCP_CALL', 'COMMAND_CALL') AND status IN "
                "('DENIED', 'ERROR') AND job_id IS NULL AND queue_id IS NULL AND overfit_id IS NULL AND "
                "knowledge_id IS NULL AND spc_id IS NULL AND corrected_event_id IS NULL AND alpha_id IS NULL "
                "AND osmosis_scope_key IS NULL AND osmosis_plan_ref IS NULL AND request_id IS NULL AND "
                "request_hash IS NULL AND response_status IS NULL AND response_json IS NULL)"
            ),
            correction="corrected_event_id IS NULL OR corrected_event_id <> id",
            link_scope=(
                "(alpha_id IS NULL AND osmosis_scope_key IS NULL AND osmosis_plan_ref IS NULL) OR (region IS "
                "NOT NULL AND region <> '@ACCOUNT')"
            ),
            osmosis_link=(
                "(osmosis_scope_key IS NULL) = (osmosis_plan_ref IS NULL) AND (osmosis_scope_key IS NULL OR "
                "(substr(osmosis_scope_key, 1, length(region) + 2) = region || '/D' AND "
                "substr(osmosis_scope_key, length(region) + 3) GLOB '[0-9]*' AND substr(osmosis_scope_key, "
                "length(region) + 3) NOT GLOB '*[^0-9]*' AND (substr(osmosis_scope_key, length(region) + 3) = "
                "'0' OR substr(osmosis_scope_key, length(region) + 3) NOT GLOB '0*')))"
            ),
            mcp_fields=(
                "(tool_name IS NOT NULL) = (event_type = 'MCP_CALL') AND (latency_ms IS NOT NULL) = "
                "(event_type = 'MCP_CALL')"
            ),
            response_envelope=(
                "(request_id IS NULL AND request_hash IS NULL AND response_status IS NULL AND response_json "
                "IS NULL) OR (request_id IS NOT NULL AND request_hash IS NOT NULL AND response_status IS NOT "
                "NULL AND response_json IS NOT NULL)"
            ),
            replay_event=(
                "request_id IS NULL OR (account_id IS NOT NULL AND event_type NOT IN ('MCP_CALL', "
                "'COMMAND_CALL'))"
            ),
            event_status=(
                "CASE "
                "WHEN event_type IN ('POLICY_CHANGED', 'CORRECTION') THEN status IN ('OK') "
                "WHEN event_type = 'JOB_TRANSITION' THEN status IN ('QUEUED', 'RESERVED', 'POSTING', "
                "'RECEIPT_KNOWN', 'RECONCILE_REQUIRED', 'POLLING', 'EVIDENCE_PENDING', 'COMPLETED', "
                "'FAILED', 'CANCELLED') "
                "WHEN event_type IN ('CORRELATION_REQUESTED', 'CORRELATION_STATE') THEN status IN "
                "('QUEUED', 'RESERVED', 'PROCESSING', 'RECONCILE_REQUIRED', 'COMPLETED', 'FAILED', "
                "'CANCELLED') "
                "WHEN event_type = 'CORRELATION_THROTTLE' THEN status IN ('WAITING', 'HOLD', 'CLEARED') "
                "WHEN event_type IN ('OVERFIT_EVALUATED', 'DISTILLED', 'PLAYBOOK_PUBLISHED', "
                "'COST_ROI_RECORDED') THEN status IN ('COMPLETE', 'INCOMPLETE') "
                "WHEN event_type IN ('OSMOSIS_ORDER_PREVIEW', 'SPC_PREVIEW') THEN status IN ('VALID', "
                "'INVALID', 'INCOMPLETE') "
                "WHEN event_type = 'MCP_CALL' THEN status IN ('OK', 'DENIED', 'ERROR', 'REPLAY', "
                "'CONFLICT') "
                "WHEN event_type = 'COMMAND_CALL' THEN status IN ('DENIED', 'ERROR', 'REPLAY', 'CONFLICT') "
                "ELSE 0 END"
            ),
            event_subject=(
                "CASE "
                "WHEN event_type IN ('POLICY_CHANGED', 'CORRELATION_THROTTLE') THEN job_id IS NULL AND "
                "queue_id IS NULL AND overfit_id IS NULL AND knowledge_id IS NULL AND spc_id IS NULL AND "
                "corrected_event_id IS NULL AND region IS '@ACCOUNT' "
                "WHEN event_type = 'JOB_TRANSITION' THEN job_id IS NOT NULL AND queue_id IS NULL AND "
                "overfit_id IS NULL AND knowledge_id IS NULL AND spc_id IS NULL AND corrected_event_id IS "
                "NULL "
                "WHEN event_type IN ('CORRELATION_REQUESTED', 'CORRELATION_STATE') THEN job_id IS NULL AND "
                "queue_id IS NOT NULL AND overfit_id IS NULL AND knowledge_id IS NULL AND spc_id IS NULL "
                "AND corrected_event_id IS NULL "
                "WHEN event_type = 'OVERFIT_EVALUATED' THEN job_id IS NULL AND queue_id IS NULL AND "
                "overfit_id IS NOT NULL AND knowledge_id IS NULL AND spc_id IS NULL AND corrected_event_id "
                "IS NULL "
                "WHEN event_type IN ('DISTILLED', 'PLAYBOOK_PUBLISHED', 'COST_ROI_RECORDED') THEN job_id "
                "IS NULL AND queue_id IS NULL AND overfit_id IS NULL AND knowledge_id IS NOT NULL AND "
                "spc_id IS NULL AND corrected_event_id IS NULL "
                "WHEN event_type = 'OSMOSIS_ORDER_PREVIEW' THEN job_id IS NULL AND queue_id IS NULL AND "
                "overfit_id IS NULL AND knowledge_id IS NULL AND spc_id IS NULL AND corrected_event_id IS "
                "NULL AND region IS NOT NULL AND region <> '@ACCOUNT' "
                "WHEN event_type = 'SPC_PREVIEW' THEN job_id IS NULL AND queue_id IS NULL AND overfit_id "
                "IS NULL AND knowledge_id IS NULL AND spc_id IS NOT NULL AND corrected_event_id IS NULL "
                "WHEN event_type = 'MCP_CALL' THEN job_id IS NULL AND queue_id IS NULL AND overfit_id IS "
                "NULL AND knowledge_id IS NULL AND spc_id IS NULL AND corrected_event_id IS NULL AND "
                "channel IN ('HTTP_MCP','STDIO_MCP') "
                "WHEN event_type = 'COMMAND_CALL' THEN job_id IS NULL AND queue_id IS NULL AND overfit_id "
                "IS NULL AND knowledge_id IS NULL AND spc_id IS NULL AND corrected_event_id IS NULL "
                "WHEN event_type = 'CORRECTION' THEN job_id IS NULL AND queue_id IS NULL AND overfit_id IS "
                "NULL AND knowledge_id IS NULL AND spc_id IS NULL AND corrected_event_id IS NOT NULL "
                "ELSE 0 END"
            ),
        ),
        UniqueConstraint("account_id", "region", "id", name="uq_ops_center_audit_events_scope_id"),
        UniqueConstraint("id", name="uq_ops_center_audit_events_id"),
        _ops_fk("fk_ops_center_audit_events_policy", ("account_id",), "ops_center_policies"),
        _ops_scope_fk(__tablename__, "job_id", "ops_durable_jobs"),
        _ops_scope_fk(__tablename__, "queue_id", "ops_correlation_queue"),
        _ops_scope_fk(__tablename__, "overfit_id", "ops_overfit_reports"),
        _ops_scope_fk(__tablename__, "knowledge_id", "ops_playbook_snapshots"),
        _ops_scope_fk(__tablename__, "spc_id", "ops_spc_previews"),
        _ops_scope_fk(__tablename__, "corrected_event_id", "ops_center_audit_events"),
        Index(
            "uq_ops_audit_request",
            "account_id",
            "region",
            "request_id",
            unique=True,
            sqlite_where=text("request_id IS NOT NULL"),
        ),
        Index("ix_ops_audit_ingest", "account_id", "region", text("ingest_seq DESC")),
        Index("ix_ops_audit_type_ingest", "account_id", "region", "event_type", text("ingest_seq DESC")),
        Index("ix_ops_audit_status_ingest", "account_id", "region", "status", text("ingest_seq DESC")),
        Index("ix_ops_audit_time", "account_id", "region", "occurred_at", text("ingest_seq DESC")),
        {"sqlite_autoincrement": True},
    )

    ingest_seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[str] = mapped_column(Text)
    account_id: Mapped[str | None] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    actor_id: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    job_id: Mapped[str | None] = mapped_column(Text)
    queue_id: Mapped[str | None] = mapped_column(Text)
    overfit_id: Mapped[str | None] = mapped_column(Text)
    knowledge_id: Mapped[str | None] = mapped_column(Text)
    spc_id: Mapped[str | None] = mapped_column(Text)
    corrected_event_id: Mapped[str | None] = mapped_column(Text)
    alpha_id: Mapped[str | None] = mapped_column(Text)
    osmosis_scope_key: Mapped[str | None] = mapped_column(Text)
    osmosis_plan_ref: Mapped[str | None] = mapped_column(Text)
    evidence_json: Mapped[str] = mapped_column(Text)
    tool_name: Mapped[str | None] = mapped_column(Text)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    request_id: Mapped[str | None] = mapped_column(Text)
    request_hash: Mapped[str | None] = mapped_column(Text)
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_json: Mapped[str | None] = mapped_column(Text)
