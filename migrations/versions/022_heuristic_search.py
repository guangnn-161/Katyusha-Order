"""Add account-scoped heuristic studies and alpha dossiers."""

from alembic import op
import sqlalchemy as sa

revision = "022_heuristic_search"
down_revision = "021_alpha_library"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "research_studies",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("design", sa.Text(), nullable=False),
        sa.Column("execution_mode", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("is_phase", sa.Text(), nullable=False),
        sa.Column("profile", sa.Text(), nullable=False),
        sa.Column("profile_key", sa.Text(), nullable=False),
        sa.Column("catalog_version", sa.Text(), nullable=False),
        sa.Column("catalog_hash", sa.Text(), nullable=False),
        sa.Column("probe_terms", sa.Text(), nullable=False),
        sa.Column("train_dates", sa.Text(), nullable=False),
        sa.Column("validation_dates", sa.Text(), nullable=False),
        sa.Column("final_dates", sa.Text(), nullable=False),
        sa.Column("seed", sa.BigInteger(), nullable=False),
        sa.Column("comparison_factor", sa.Text(), nullable=True),
        sa.Column("protocol", sa.Text(), nullable=False),
        sa.Column("budget", sa.Text(), nullable=False),
        sa.Column("exploratory", sa.Boolean(), nullable=False),
        sa.Column("exploratory_reasons", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("config_locked_at", sa.DateTime(), nullable=True),
        sa.Column("live_confirmed_at", sa.DateTime(), nullable=True),
        sa.Column("shortlist_locked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("account_id", "id", name="uq_research_studies_account_id"),
    )
    op.create_index("ix_research_studies_account_created", "research_studies", ["account_id", "created_at"])
    op.create_index("ix_research_studies_account_status", "research_studies", ["account_id", "status"])

    op.create_table(
        "research_arms",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("study_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("allocation_policy", sa.Text(), nullable=True),
        sa.Column("config", sa.Text(), nullable=False),
        sa.Column("checkpoint", sa.Text(), nullable=False),
        sa.Column("shortlist", sa.Text(), nullable=True),
        sa.Column("shortlist_hash", sa.Text(), nullable=True),
        sa.UniqueConstraint("account_id", "id", name="uq_research_arms_account_id"),
        sa.UniqueConstraint("account_id", "study_id", "role", name="uq_research_arms_account_study_role"),
        sa.ForeignKeyConstraint(
            ["account_id", "study_id"],
            ["research_studies.account_id", "research_studies.id"],
        ),
    )

    op.create_table(
        "research_candidates",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("study_id", sa.Text(), nullable=False),
        sa.Column("arm_id", sa.Text(), nullable=False),
        sa.Column("candidate_key", sa.Text(), nullable=False),
        sa.Column("evaluation_key", sa.Text(), nullable=True),
        sa.Column("dossier_key", sa.Text(), nullable=False),
        sa.Column("expression", sa.Text(), nullable=True),
        sa.Column("selection", sa.Text(), nullable=True),
        sa.Column("combo", sa.Text(), nullable=True),
        sa.Column("settings", sa.Text(), nullable=False),
        sa.Column("lineage", sa.Text(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("simulation_use", sa.Text(), nullable=False),
        sa.Column("simulation_state", sa.Text(), nullable=False),
        sa.Column("simulation_owner_id", sa.Text(), nullable=True),
        sa.Column("reused_observation_id", sa.Text(), nullable=True),
        sa.Column("attempt_no", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("group_key", sa.Text(), nullable=True),
        sa.Column("child_index", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("account_id", "id", name="uq_research_candidates_account_id"),
        sa.UniqueConstraint("account_id", "arm_id", "candidate_key", name="uq_research_candidates_account_arm_key"),
        sa.ForeignKeyConstraint(
            ["account_id", "study_id"],
            ["research_studies.account_id", "research_studies.id"],
        ),
        sa.ForeignKeyConstraint(["account_id", "arm_id"], ["research_arms.account_id", "research_arms.id"]),
        sa.ForeignKeyConstraint(
            ["account_id", "simulation_owner_id"],
            ["research_candidates.account_id", "research_candidates.id"],
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "reused_observation_id"],
            ["alpha_observations.account_id", "alpha_observations.id"],
        ),
    )
    op.create_index("ix_research_candidates_account_study", "research_candidates", ["account_id", "study_id"])
    op.create_index(
        "ix_research_candidates_account_dossier", "research_candidates", ["account_id", "dossier_key"],
    )
    op.create_index(
        "uq_rc_active_eval",
        "research_candidates",
        ["account_id", "evaluation_key"],
        unique=True,
        sqlite_where=sa.text(
            "evaluation_key IS NOT NULL AND simulation_use = 'NEW' "
            "AND simulation_state IN ('RESERVED','SENDING','RECONCILING','ACCEPTED','COMPLETE')"
        ),
    )

    op.create_table(
        "alpha_observations",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("event_key", sa.Text(), nullable=False),
        sa.Column("dossier_key", sa.Text(), nullable=False),
        sa.Column("canonical_dossier_key", sa.Text(), nullable=True),
        sa.Column("alpha_id", sa.Text(), nullable=True),
        sa.Column("study_id", sa.Text(), nullable=True),
        sa.Column("arm_id", sa.Text(), nullable=True),
        sa.Column("candidate_id", sa.Text(), nullable=True),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("is_slice", sa.Text(), nullable=False),
        sa.Column("provider_group_id", sa.Text(), nullable=True),
        sa.Column("provider_child_id", sa.Text(), nullable=True),
        sa.Column("attempt_no", sa.Integer(), nullable=True),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("account_id", "id", name="uq_alpha_observations_account_id"),
        sa.UniqueConstraint("account_id", "event_key", name="uq_alpha_observations_account_event_key"),
        sa.ForeignKeyConstraint(
            ["account_id", "study_id"],
            ["research_studies.account_id", "research_studies.id"],
        ),
        sa.ForeignKeyConstraint(["account_id", "arm_id"], ["research_arms.account_id", "research_arms.id"]),
        sa.ForeignKeyConstraint(
            ["account_id", "candidate_id"],
            ["research_candidates.account_id", "research_candidates.id"],
        ),
    )
    op.create_index(
        "ix_alpha_observations_account_dossier", "alpha_observations", ["account_id", "dossier_key", "recorded_at"],
    )
    op.create_index("ix_alpha_observations_account_study", "alpha_observations", ["account_id", "study_id"])
    op.create_index("ix_alpha_observations_account_arm", "alpha_observations", ["account_id", "arm_id"])
    op.create_index(
        "ix_alpha_observations_account_candidate", "alpha_observations", ["account_id", "candidate_id"],
    )
    op.create_index(
        "uq_ao_dossier_opened",
        "alpha_observations",
        ["account_id", "dossier_key"],
        unique=True,
        sqlite_where=sa.text("event = 'DOSSIER_OPENED'"),
    )
    op.create_index(
        "uq_ao_dossier_linked",
        "alpha_observations",
        ["account_id", "dossier_key"],
        unique=True,
        sqlite_where=sa.text("event = 'DOSSIER_LINKED'"),
    )
    op.create_index(
        "uq_ao_alpha_bound_id",
        "alpha_observations",
        ["account_id", "alpha_id"],
        unique=True,
        sqlite_where=sa.text("event = 'ALPHA_BOUND' AND alpha_id IS NOT NULL"),
    )
    op.create_index(
        "uq_ao_alpha_bound_key",
        "alpha_observations",
        ["account_id", "dossier_key"],
        unique=True,
        sqlite_where=sa.text("event = 'ALPHA_BOUND'"),
    )
    op.create_index(
        "uq_ao_sim_accepted_cand",
        "alpha_observations",
        ["account_id", "candidate_id"],
        unique=True,
        sqlite_where=sa.text("event = 'SIM_ACCEPTED' AND candidate_id IS NOT NULL"),
    )

    op.create_table(
        "alpha_watchlist",
        sa.Column("account_id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("dossier_key", sa.Text(), nullable=False, primary_key=True),
        sa.Column("is_watched", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("pinned_at", sa.DateTime(), nullable=True),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_alpha_watchlist_account_watched", "alpha_watchlist", ["account_id", "is_watched", "changed_at"],
    )

    op.create_table(
        "correlation_recheck_jobs",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("dossier_key", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=False),
        sa.Column("check_type", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("retry_at", sa.DateTime(), nullable=True),
        sa.Column("lease_until", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_correlation_recheck_jobs_account_due", "correlation_recheck_jobs", ["account_id", "status", "retry_at"],
    )
    op.create_index(
        "ix_correlation_recheck_jobs_account_dossier", "correlation_recheck_jobs", ["account_id", "dossier_key"],
    )
    op.create_index(
        "uq_crj_open",
        "correlation_recheck_jobs",
        ["account_id", "alpha_id", "check_type"],
        unique=True,
        sqlite_where=sa.text("status IN ('QUEUED','RUNNING','WAITING_AUTH','RETRY_WAIT')"),
    )


def downgrade():
    op.drop_table("correlation_recheck_jobs")
    op.drop_table("alpha_watchlist")
    # Clear the reverse reference before dropping observations with SQLite foreign keys enabled.
    op.execute(
        sa.text(
            "UPDATE research_candidates SET reused_observation_id = NULL "
            "WHERE reused_observation_id IS NOT NULL"
        )
    )
    op.drop_table("alpha_observations")
    op.drop_table("research_candidates")
    op.drop_table("research_arms")
    op.drop_table("research_studies")
