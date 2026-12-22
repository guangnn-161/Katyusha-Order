"""Add the Osmosis allocator persistence schema."""

from alembic import op
import sqlalchemy as sa

revision = "023_osmosis_allocator"
down_revision = "022_heuristic_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "osmosis_snapshots",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("snapshot_hash", sa.Text(), nullable=False),
        sa.Column("scope_state_json", sa.Text(), nullable=False),
        sa.Column("eligibility_json", sa.Text(), nullable=False),
        sa.Column("rules_json", sa.Text(), nullable=False),
        sa.Column("coverage_json", sa.Text(), nullable=False),
        sa.Column("pnl_json", sa.Text(), nullable=False),
        sa.Column("correlation_json", sa.Text(), nullable=False),
        sa.Column("official_metrics_json", sa.Text(), nullable=False),
        sa.CheckConstraint("length(account_id) > 0", name="ck_osmosis_snapshots_account_id"),
        sa.CheckConstraint("length(scope_key) > 0", name="ck_osmosis_snapshots_scope_key"),
        sa.CheckConstraint("source IN ('LIVE', 'IMPORT')", name="ck_osmosis_snapshots_source"),
        sa.CheckConstraint("status IN ('COMPLETE', 'PARTIAL')", name="ck_osmosis_snapshots_status"),
        sa.CheckConstraint(
            "length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_snapshots_snapshot_hash",
        ),
        sa.CheckConstraint(
            "json_valid(scope_state_json) AND json_type(scope_state_json) = 'object'",
            name="ck_osmosis_snapshots_scope_state_json",
        ),
        sa.CheckConstraint(
            "json_valid(eligibility_json) AND json_type(eligibility_json) = 'object'",
            name="ck_osmosis_snapshots_eligibility_json",
        ),
        sa.CheckConstraint(
            "json_valid(rules_json) AND json_type(rules_json) = 'object'",
            name="ck_osmosis_snapshots_rules_json",
        ),
        sa.CheckConstraint(
            "json_valid(coverage_json) AND json_type(coverage_json) = 'object'",
            name="ck_osmosis_snapshots_coverage_json",
        ),
        sa.CheckConstraint(
            "json_valid(pnl_json) AND json_type(pnl_json) = 'object'",
            name="ck_osmosis_snapshots_pnl_json",
        ),
        sa.CheckConstraint(
            "json_valid(correlation_json) AND json_type(correlation_json) = 'object'",
            name="ck_osmosis_snapshots_correlation_json",
        ),
        sa.CheckConstraint(
            "json_valid(official_metrics_json) AND json_type(official_metrics_json) = 'object'",
            name="ck_osmosis_snapshots_official_metrics_json",
        ),
        sa.UniqueConstraint("account_id", "scope_key", "id", name="uq_osmosis_snapshots_account_scope_id"),
        sa.UniqueConstraint(
            "account_id",
            "scope_key",
            "snapshot_hash",
            name="uq_osmosis_snapshots_account_scope_hash",
        ),
    )
    op.create_index(
        "ix_osmosis_snapshots_scope_status_as_of",
        "osmosis_snapshots",
        ["account_id", "scope_key", "status", sa.text("as_of DESC"), sa.text("created_at DESC")],
    )

    op.create_table(
        "osmosis_policy_lists",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("policy_kind", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.CheckConstraint("length(account_id) > 0", name="ck_osmosis_policy_lists_account_id"),
        sa.CheckConstraint("length(scope_key) > 0", name="ck_osmosis_policy_lists_scope_key"),
        sa.CheckConstraint(
            "policy_kind IN ('BLACKLIST', 'PROTECT')",
            name="ck_osmosis_policy_lists_policy_kind",
        ),
        sa.CheckConstraint("length(alpha_id) > 0", name="ck_osmosis_policy_lists_alpha_id"),
        sa.CheckConstraint("active IN (0, 1)", name="ck_osmosis_policy_lists_active"),
        sa.UniqueConstraint(
            "account_id",
            "scope_key",
            "policy_kind",
            "alpha_id",
            name="uq_osmosis_policy_lists_entry",
        ),
    )
    op.create_index(
        "ix_osmosis_policy_lists_scope_active",
        "osmosis_policy_lists",
        ["account_id", "scope_key", "active", "policy_kind"],
    )

    op.create_table(
        "osmosis_plans",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("feasibility", sa.Text(), nullable=False),
        sa.Column("snapshot_hash", sa.Text(), nullable=False),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("plan_hash", sa.Text(), nullable=False),
        sa.Column("config_json", sa.Text(), nullable=False),
        sa.Column("allocation_json", sa.Text(), nullable=False),
        sa.Column("target_state_json", sa.Text(), nullable=True),
        sa.Column("rollback_plan_json", sa.Text(), nullable=True),
        sa.Column("comparison_report_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("sealed_at", sa.DateTime(timezone=False), nullable=True),
        sa.CheckConstraint("length(account_id) > 0", name="ck_osmosis_plans_account_id"),
        sa.CheckConstraint("length(scope_key) > 0", name="ck_osmosis_plans_scope_key"),
        sa.CheckConstraint(
            "action IN ('APPLY', 'CLEAR', 'RESUME', 'ROLLBACK')",
            name="ck_osmosis_plans_action",
        ),
        sa.CheckConstraint(
            "method IS NULL OR method IN ('equal_weight', 'shrinkage_max_sharpe', 'min_variance', "
            "'risk_parity', 'mixed_quality', 'mdc', 'inverse_vol', 'greedy_sharpe')",
            name="ck_osmosis_plans_method",
        ),
        sa.CheckConstraint("status IN ('SEALED', 'BLOCKED')", name="ck_osmosis_plans_status"),
        sa.CheckConstraint(
            "feasibility IN ('FEASIBLE', 'INFEASIBLE_POOL', 'BLOCKED')",
            name="ck_osmosis_plans_feasibility",
        ),
        sa.CheckConstraint(
            "length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_plans_snapshot_hash",
        ),
        sa.CheckConstraint(
            "length(config_hash) = 64 AND config_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_plans_config_hash",
        ),
        sa.CheckConstraint(
            "length(plan_hash) = 64 AND plan_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_plans_plan_hash",
        ),
        sa.CheckConstraint(
            "json_valid(config_json) AND json_type(config_json) = 'object'",
            name="ck_osmosis_plans_config_json",
        ),
        sa.CheckConstraint(
            "json_valid(allocation_json) AND json_type(allocation_json) = 'object'",
            name="ck_osmosis_plans_allocation_json",
        ),
        sa.CheckConstraint(
            "target_state_json IS NULL OR "
            "(json_valid(target_state_json) AND json_type(target_state_json) = 'object')",
            name="ck_osmosis_plans_target_state_json",
        ),
        sa.CheckConstraint(
            "rollback_plan_json IS NULL OR "
            "(json_valid(rollback_plan_json) AND json_type(rollback_plan_json) = 'object')",
            name="ck_osmosis_plans_rollback_plan_json",
        ),
        sa.CheckConstraint(
            "comparison_report_json IS NULL OR "
            "(json_valid(comparison_report_json) AND json_type(comparison_report_json) = 'object')",
            name="ck_osmosis_plans_comparison_report_json",
        ),
        sa.CheckConstraint(
            "(action != 'APPLY' OR method IS NOT NULL) "
            "AND (action != 'CLEAR' OR method IS NULL)",
            name="ck_osmosis_plans_action_method",
        ),
        sa.CheckConstraint(
            "(status = 'SEALED' AND feasibility = 'FEASIBLE' AND sealed_at IS NOT NULL "
            "AND target_state_json IS NOT NULL AND rollback_plan_json IS NOT NULL) "
            "OR (status = 'BLOCKED' AND feasibility IN ('INFEASIBLE_POOL', 'BLOCKED') "
            "AND sealed_at IS NULL AND target_state_json IS NULL AND rollback_plan_json IS NULL)",
            name="ck_osmosis_plans_seal_state",
        ),
        sa.UniqueConstraint("account_id", "scope_key", "id", name="uq_osmosis_plans_account_scope_id"),
        sa.ForeignKeyConstraint(
            ["account_id", "scope_key", "snapshot_id"],
            ["osmosis_snapshots.account_id", "osmosis_snapshots.scope_key", "osmosis_snapshots.id"],
            name="fk_osmosis_plans_snapshot",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "ix_osmosis_plans_scope_history",
        "osmosis_plans",
        ["account_id", "scope_key", sa.text("created_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_osmosis_plans_scope_method_status",
        "osmosis_plans",
        ["account_id", "scope_key", "method", "status", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_osmosis_plans_scope_snapshot",
        "osmosis_plans",
        ["account_id", "scope_key", "snapshot_id"],
    )

    op.create_table(
        "osmosis_apply_jobs",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("plan_id", sa.Text(), nullable=False),
        sa.Column("parent_job_id", sa.Text(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("holds_scope_lock", sa.Boolean(), nullable=False),
        sa.Column("owner_token", sa.Text(), nullable=True),
        sa.Column("confirmation_id", sa.Text(), nullable=False),
        sa.Column("snapshot_hash", sa.Text(), nullable=False),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("plan_hash", sa.Text(), nullable=False),
        sa.Column("before_state_json", sa.Text(), nullable=False),
        sa.Column("target_state_json", sa.Text(), nullable=False),
        sa.Column("readback_state_json", sa.Text(), nullable=True),
        sa.Column("rollback_plan_json", sa.Text(), nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("retry_not_before", sa.DateTime(timezone=False), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("reconciled_at", sa.DateTime(timezone=False), nullable=True),
        sa.CheckConstraint("length(account_id) > 0", name="ck_osmosis_apply_jobs_account_id"),
        sa.CheckConstraint("length(scope_key) > 0", name="ck_osmosis_apply_jobs_scope_key"),
        sa.CheckConstraint(
            "action IN ('APPLY', 'CLEAR', 'RESUME', 'ROLLBACK')",
            name="ck_osmosis_apply_jobs_action",
        ),
        sa.CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'VERIFYING', 'APPLIED', "
            "'PARTIAL_APPLIED', 'NEEDS_RECONCILE', 'ABORTED')",
            name="ck_osmosis_apply_jobs_status",
        ),
        sa.CheckConstraint("holds_scope_lock IN (0, 1)", name="ck_osmosis_apply_jobs_holds_scope_lock"),
        sa.CheckConstraint(
            "length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_apply_jobs_snapshot_hash",
        ),
        sa.CheckConstraint(
            "length(config_hash) = 64 AND config_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_apply_jobs_config_hash",
        ),
        sa.CheckConstraint(
            "length(plan_hash) = 64 AND plan_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_osmosis_apply_jobs_plan_hash",
        ),
        sa.CheckConstraint(
            "json_valid(before_state_json) AND json_type(before_state_json) = 'object'",
            name="ck_osmosis_apply_jobs_before_state_json",
        ),
        sa.CheckConstraint(
            "json_valid(target_state_json) AND json_type(target_state_json) = 'object'",
            name="ck_osmosis_apply_jobs_target_state_json",
        ),
        sa.CheckConstraint(
            "readback_state_json IS NULL OR "
            "(json_valid(readback_state_json) AND json_type(readback_state_json) = 'object')",
            name="ck_osmosis_apply_jobs_readback_state_json",
        ),
        sa.CheckConstraint(
            "json_valid(rollback_plan_json) AND json_type(rollback_plan_json) = 'object'",
            name="ck_osmosis_apply_jobs_rollback_plan_json",
        ),
        sa.CheckConstraint(
            "(action IN ('RESUME', 'ROLLBACK') AND parent_job_id IS NOT NULL AND parent_job_id <> id) "
            "OR (action IN ('APPLY', 'CLEAR') AND parent_job_id IS NULL)",
            name="ck_osmosis_apply_jobs_parent_action",
        ),
        sa.CheckConstraint(
            "(status IN ('QUEUED', 'RUNNING', 'VERIFYING', 'NEEDS_RECONCILE') AND holds_scope_lock = 1) "
            "OR (status IN ('APPLIED', 'ABORTED') AND holds_scope_lock = 0) "
            "OR (status = 'PARTIAL_APPLIED' AND (holds_scope_lock = 1 OR reconciled_at IS NOT NULL))",
            name="ck_osmosis_apply_jobs_scope_lock",
        ),
        sa.CheckConstraint(
            "(status IN ('RUNNING', 'VERIFYING') AND owner_token IS NOT NULL) "
            "OR (status NOT IN ('RUNNING', 'VERIFYING') AND owner_token IS NULL)",
            name="ck_osmosis_apply_jobs_owner",
        ),
        sa.CheckConstraint(
            "status NOT IN ('APPLIED', 'PARTIAL_APPLIED') "
            "OR (readback_state_json IS NOT NULL AND reconciled_at IS NOT NULL)",
            name="ck_osmosis_apply_jobs_readback",
        ),
        sa.UniqueConstraint("account_id", "scope_key", "id", name="uq_osmosis_apply_jobs_account_scope_id"),
        sa.UniqueConstraint(
            "account_id",
            "scope_key",
            "confirmation_id",
            name="uq_osmosis_apply_jobs_confirmation",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "scope_key", "plan_id"],
            ["osmosis_plans.account_id", "osmosis_plans.scope_key", "osmosis_plans.id"],
            name="fk_osmosis_apply_jobs_plan",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "scope_key", "parent_job_id"],
            ["osmosis_apply_jobs.account_id", "osmosis_apply_jobs.scope_key", "osmosis_apply_jobs.id"],
            name="fk_osmosis_apply_jobs_parent",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "uq_osmosis_apply_jobs_scope_lock",
        "osmosis_apply_jobs",
        ["account_id", "scope_key"],
        unique=True,
        sqlite_where=sa.text("holds_scope_lock = 1"),
    )
    op.create_index(
        "ix_osmosis_apply_jobs_scope_history",
        "osmosis_apply_jobs",
        ["account_id", "scope_key", sa.text("created_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_osmosis_apply_jobs_scope_action_status",
        "osmosis_apply_jobs",
        ["account_id", "scope_key", "action", "status", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_osmosis_apply_jobs_scope_plan",
        "osmosis_apply_jobs",
        ["account_id", "scope_key", "plan_id"],
    )
    op.create_index(
        "ix_osmosis_apply_jobs_scope_parent",
        "osmosis_apply_jobs",
        ["account_id", "scope_key", "parent_job_id"],
    )

    op.create_table(
        "osmosis_write_receipts",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("before_points", sa.Integer(), nullable=True),
        sa.Column("target_points", sa.Integer(), nullable=True),
        sa.Column("sent_points", sa.Integer(), nullable=True),
        sa.Column("readback_points", sa.Integer(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("retry_after_seconds", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("response_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("readback_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=False), nullable=True),
        sa.CheckConstraint("length(account_id) > 0", name="ck_osmosis_write_receipts_account_id"),
        sa.CheckConstraint("length(scope_key) > 0", name="ck_osmosis_write_receipts_scope_key"),
        sa.CheckConstraint("length(alpha_id) > 0", name="ck_osmosis_write_receipts_alpha_id"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'SENT', 'CONFIRMED', 'FAILED', 'AMBIGUOUS')",
            name="ck_osmosis_write_receipts_status",
        ),
        sa.CheckConstraint(
            "before_points IS NULL OR (typeof(before_points) = 'integer' AND before_points >= 0)",
            name="ck_osmosis_write_receipts_before_points",
        ),
        sa.CheckConstraint(
            "target_points IS NULL OR (typeof(target_points) = 'integer' AND target_points >= 0)",
            name="ck_osmosis_write_receipts_target_points",
        ),
        sa.CheckConstraint(
            "sent_points IS NULL OR (typeof(sent_points) = 'integer' AND sent_points >= 0)",
            name="ck_osmosis_write_receipts_sent_points",
        ),
        sa.CheckConstraint(
            "readback_points IS NULL OR (typeof(readback_points) = 'integer' AND readback_points >= 0)",
            name="ck_osmosis_write_receipts_readback_points",
        ),
        sa.CheckConstraint(
            "http_status IS NULL OR (typeof(http_status) = 'integer' AND http_status BETWEEN 100 AND 599)",
            name="ck_osmosis_write_receipts_http_status",
        ),
        sa.CheckConstraint(
            "retry_after_seconds IS NULL OR (typeof(retry_after_seconds) = 'integer' AND retry_after_seconds >= 0)",
            name="ck_osmosis_write_receipts_retry_after_seconds",
        ),
        sa.CheckConstraint("before_points IS NOT target_points", name="ck_osmosis_write_receipts_changed"),
        sa.CheckConstraint(
            "(status = 'PENDING' AND sent_at IS NULL AND sent_points IS NULL) "
            "OR (status != 'PENDING' AND sent_at IS NOT NULL AND sent_points IS target_points)",
            name="ck_osmosis_write_receipts_send",
        ),
        sa.CheckConstraint(
            "(readback_at IS NOT NULL OR readback_points IS NULL) "
            "AND (status != 'CONFIRMED' OR (readback_at IS NOT NULL AND readback_points IS target_points))",
            name="ck_osmosis_write_receipts_readback",
        ),
        sa.CheckConstraint(
            "(http_status IS NULL AND response_at IS NULL) "
            "OR (http_status IS NOT NULL AND response_at IS NOT NULL AND sent_at IS NOT NULL)",
            name="ck_osmosis_write_receipts_response",
        ),
        sa.CheckConstraint(
            "((status IN ('CONFIRMED', 'FAILED') AND resolved_at IS NOT NULL) "
            "OR (status NOT IN ('CONFIRMED', 'FAILED') AND resolved_at IS NULL)) "
            "AND (status NOT IN ('FAILED', 'AMBIGUOUS') OR error_code IS NOT NULL)",
            name="ck_osmosis_write_receipts_resolution",
        ),
        sa.UniqueConstraint(
            "account_id",
            "scope_key",
            "job_id",
            "alpha_id",
            name="uq_osmosis_write_receipts_job_alpha",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "scope_key", "job_id"],
            ["osmosis_apply_jobs.account_id", "osmosis_apply_jobs.scope_key", "osmosis_apply_jobs.id"],
            name="fk_osmosis_write_receipts_job",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "ix_osmosis_write_receipts_job_status",
        "osmosis_write_receipts",
        ["account_id", "scope_key", "job_id", "status", "alpha_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_osmosis_write_receipts_job_status", table_name="osmosis_write_receipts")
    op.drop_table("osmosis_write_receipts")

    op.drop_index("ix_osmosis_apply_jobs_scope_parent", table_name="osmosis_apply_jobs")
    op.drop_index("ix_osmosis_apply_jobs_scope_plan", table_name="osmosis_apply_jobs")
    op.drop_index("ix_osmosis_apply_jobs_scope_action_status", table_name="osmosis_apply_jobs")
    op.drop_index("ix_osmosis_apply_jobs_scope_history", table_name="osmosis_apply_jobs")
    op.drop_index("uq_osmosis_apply_jobs_scope_lock", table_name="osmosis_apply_jobs")
    # Detach child jobs before SQLite enforces the self-FK during DROP TABLE.
    op.execute(
        sa.text(
            "UPDATE osmosis_apply_jobs SET parent_job_id = NULL, action = 'APPLY' "
            "WHERE parent_job_id IS NOT NULL"
        )
    )
    op.drop_table("osmosis_apply_jobs")

    op.drop_index("ix_osmosis_plans_scope_snapshot", table_name="osmosis_plans")
    op.drop_index("ix_osmosis_plans_scope_method_status", table_name="osmosis_plans")
    op.drop_index("ix_osmosis_plans_scope_history", table_name="osmosis_plans")
    op.drop_table("osmosis_plans")

    op.drop_index("ix_osmosis_policy_lists_scope_active", table_name="osmosis_policy_lists")
    op.drop_table("osmosis_policy_lists")

    op.drop_index("ix_osmosis_snapshots_scope_status_as_of", table_name="osmosis_snapshots")
    op.drop_table("osmosis_snapshots")
