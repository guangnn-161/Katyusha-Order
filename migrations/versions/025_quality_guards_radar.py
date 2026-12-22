"""Add the Quality Guards and Radar persistence schema."""

from alembic import op
import sqlalchemy as sa

revision = "025_quality_guards_radar"
down_revision = "024_submission_genius"
branch_labels = None
depends_on = None

_IMMUTABLE_TABLES = (
    ("quality_preflight_runs", "tr_quality_preflight_runs"),
    ("quality_radar_snapshots", "tr_quality_radar_snapshots"),
    ("quality_diagnostic_reports", "tr_quality_diagnostic_reports"),
    ("quality_guard_audit_events", "tr_quality_guard_audit"),
)


def upgrade() -> None:
    op.create_table(
        "quality_guard_policies",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column(
            "strict_self_ratio",
            sa.Boolean(create_constraint=False),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("dedup_similarity_threshold", sa.REAL(), nullable=False, server_default=sa.text("0.85")),
        sa.Column("dead_core_ttl_hours", sa.Integer(), nullable=False, server_default=sa.text("48")),
        sa.Column("dead_core_exhaustion_threshold", sa.Integer(), nullable=False, server_default=sa.text("12")),
        sa.Column("radar_sharpe_threshold", sa.REAL(), nullable=False, server_default=sa.text("1.0")),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.CheckConstraint("length(trim(id)) > 0"),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("typeof(strict_self_ratio) = 'integer' AND strict_self_ratio IN (0, 1)"),
        sa.CheckConstraint(
            "typeof(dedup_similarity_threshold) IN ('integer', 'real') AND dedup_similarity_threshold BETWEEN 0 "
            "AND 1",
        ),
        sa.CheckConstraint("typeof(dead_core_ttl_hours) = 'integer' AND dead_core_ttl_hours >= 1"),
        sa.CheckConstraint(
            "typeof(dead_core_exhaustion_threshold) = 'integer' AND dead_core_exhaustion_threshold >= 1",
        ),
        sa.CheckConstraint(
            "typeof(radar_sharpe_threshold) IN ('integer', 'real') AND abs(radar_sharpe_threshold) <= "
            "1.7976931348623157e308",
        ),
        sa.CheckConstraint("typeof(revision) = 'integer' AND revision >= 1"),
        sa.UniqueConstraint("account_id", "region", name="uq_quality_policy_scope"),
    )

    op.create_table(
        "quality_dead_cores",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("core_hash", sa.Text(), nullable=False),
        sa.Column("core_preview", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.CheckConstraint("length(trim(id)) > 0"),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("length(core_hash) = 64 AND core_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("length(trim(core_preview)) > 0"),
        sa.CheckConstraint("status IN ('ACTIVE', 'RELEASED', 'EXPIRED')"),
        sa.CheckConstraint("typeof(attempt_count) = 'integer' AND attempt_count >= 0"),
        sa.CheckConstraint("length(trim(reason)) > 0"),
        sa.CheckConstraint("length(trim(source)) > 0"),
        sa.CheckConstraint("typeof(revision) = 'integer' AND revision >= 1"),
        sa.CheckConstraint(
            "(status = 'ACTIVE' AND activated_at IS NOT NULL AND expires_at > activated_at AND expires_at IS NOT "
            "NULL AND ended_at IS NULL) OR (status IN ('RELEASED', 'EXPIRED') AND ((activated_at IS NULL AND "
            "expires_at IS NULL AND ended_at IS NULL AND status = 'RELEASED') OR (activated_at IS NOT NULL AND "
            "expires_at IS NOT NULL AND expires_at > activated_at AND ended_at IS NOT NULL)))",
        ),
        sa.UniqueConstraint("account_id", "region", "core_hash", name="uq_quality_dead_core_key"),
        sa.UniqueConstraint("account_id", "region", "id", name="uq_quality_dead_core_scope_id"),
        sa.ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_dead_core_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "ix_quality_dead_core_scope_status",
        "quality_dead_cores",
        ["account_id", "region", "status", "expires_at", "id"],
    )

    op.create_table(
        "quality_field_blacklist",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("field_name", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("session_generation", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason_code", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("blocked_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("override_from", sa.DateTime(timezone=False), nullable=True),
        sa.Column("override_until", sa.DateTime(timezone=False), nullable=True),
        sa.Column("override_reason", sa.Text(), nullable=True),
        sa.Column("override_source", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.CheckConstraint("length(trim(id)) > 0"),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("length(trim(field_name)) > 0"),
        sa.CheckConstraint("scope IN ('SESSION', 'PERSISTENT')"),
        sa.CheckConstraint("session_generation IS NULL OR length(trim(session_generation)) > 0"),
        sa.CheckConstraint("status IN ('ACTIVE', 'RELEASED')"),
        sa.CheckConstraint(
            "reason_code IN ('MISSING_DATA', 'LOW_COVERAGE', 'INACCESSIBLE', 'REPEATED_FIELD_FAILURE')",
        ),
        sa.CheckConstraint("length(trim(reason)) > 0"),
        sa.CheckConstraint("length(trim(source)) > 0"),
        sa.CheckConstraint("CASE WHEN json_valid(evidence_json) THEN json_type(evidence_json) = 'object' ELSE 0 END"),
        sa.CheckConstraint("typeof(revision) = 'integer' AND revision >= 1"),
        sa.CheckConstraint(
            "(scope = 'SESSION' AND session_generation IS NOT NULL) OR (scope = 'PERSISTENT' AND "
            "session_generation IS NULL)",
        ),
        sa.CheckConstraint("expires_at IS NULL OR expires_at > blocked_at"),
        sa.CheckConstraint(
            "(status = 'ACTIVE' AND released_at IS NULL) OR (status = 'RELEASED' AND released_at IS NOT NULL)",
        ),
        sa.CheckConstraint(
            "(override_from IS NULL AND override_until IS NULL AND override_reason IS NULL AND override_source IS "
            "NULL) OR (status = 'ACTIVE' AND override_from IS NOT NULL AND override_until IS NOT NULL AND "
            "override_until > override_from AND override_reason IS NOT NULL AND length(trim(override_reason)) > 0 "
            "AND override_source IS NOT NULL AND length(trim(override_source)) > 0)",
        ),
        sa.UniqueConstraint("account_id", "region", "id", name="uq_quality_field_scope_id"),
        sa.ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_field_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "uq_quality_field_persistent",
        "quality_field_blacklist",
        ["account_id", "region", "field_name", "scope"],
        unique=True,
        sqlite_where=sa.text("scope = 'PERSISTENT'"),
    )
    op.create_index(
        "uq_quality_field_session",
        "quality_field_blacklist",
        ["account_id", "region", "field_name", "scope", "session_generation"],
        unique=True,
        sqlite_where=sa.text("scope = 'SESSION'"),
    )
    op.create_index(
        "ix_quality_field_scope_status",
        "quality_field_blacklist",
        ["account_id", "region", "status", "field_name", "expires_at"],
    )

    op.create_table(
        "quality_preflight_runs",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("pass_count", sa.Integer(), nullable=False),
        sa.Column("warn_count", sa.Integer(), nullable=False),
        sa.Column("reject_count", sa.Integer(), nullable=False),
        sa.Column("quarantined_count", sa.Integer(), nullable=False),
        sa.Column("sim_slots_saved", sa.Integer(), nullable=False),
        sa.Column("results_json", sa.Text(), nullable=False),
        sa.CheckConstraint("length(trim(id)) > 0"),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("length(trim(request_id)) > 0"),
        sa.CheckConstraint("length(request_hash) = 64 AND request_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("typeof(pass_count) = 'integer' AND pass_count >= 0"),
        sa.CheckConstraint("typeof(warn_count) = 'integer' AND warn_count >= 0"),
        sa.CheckConstraint("typeof(reject_count) = 'integer' AND reject_count >= 0"),
        sa.CheckConstraint("typeof(quarantined_count) = 'integer' AND quarantined_count >= 0"),
        sa.CheckConstraint("typeof(sim_slots_saved) = 'integer' AND sim_slots_saved >= 0"),
        sa.CheckConstraint("CASE WHEN json_valid(results_json) THEN json_type(results_json) = 'object' ELSE 0 END"),
        sa.CheckConstraint("pass_count + warn_count + reject_count + quarantined_count > 0"),
        sa.UniqueConstraint("account_id", "region", "id", name="uq_quality_preflight_scope_id"),
        sa.UniqueConstraint("account_id", "request_id", name="uq_quality_preflight_request"),
        sa.ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_preflight_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "ix_quality_preflight_scope_recent",
        "quality_preflight_runs",
        ["account_id", "region", sa.text("created_at DESC"), sa.text("id ASC")],
    )

    op.create_table(
        "quality_radar_snapshots",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("direction_key", sa.Text(), nullable=False),
        sa.Column("direction_kind", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("signal", sa.Text(), nullable=False),
        sa.Column("dsi", sa.REAL(), nullable=True),
        sa.Column("input_json", sa.Text(), nullable=False),
        sa.Column("metrics_json", sa.Text(), nullable=False),
        sa.Column("guards_json", sa.Text(), nullable=False),
        sa.Column("comparison_json", sa.Text(), nullable=False),
        sa.CheckConstraint("length(trim(id)) > 0"),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("length(trim(direction_key)) > 0"),
        sa.CheckConstraint("direction_kind IN ('BATCH', 'CAMPAIGN', 'DATASET', 'ALPHA_FAMILY')"),
        sa.CheckConstraint("length(trim(request_id)) > 0"),
        sa.CheckConstraint("length(request_hash) = 64 AND request_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("signal IN ('GREEN', 'YELLOW', 'RED', 'DEAD')"),
        sa.CheckConstraint("dsi IS NULL OR (typeof(dsi) IN ('integer', 'real') AND dsi BETWEEN 0 AND 1)"),
        sa.CheckConstraint("CASE WHEN json_valid(input_json) THEN json_type(input_json) = 'object' ELSE 0 END"),
        sa.CheckConstraint("CASE WHEN json_valid(metrics_json) THEN json_type(metrics_json) = 'object' ELSE 0 END"),
        sa.CheckConstraint("CASE WHEN json_valid(guards_json) THEN json_type(guards_json) = 'array' ELSE 0 END"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(comparison_json) THEN json_type(comparison_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint("dsi IS NOT NULL OR signal = 'YELLOW'"),
        sa.UniqueConstraint("account_id", "region", "id", name="uq_quality_radar_scope_id"),
        sa.UniqueConstraint("account_id", "request_id", name="uq_quality_radar_request"),
        sa.ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_radar_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "ix_quality_radar_direction_recent",
        "quality_radar_snapshots",
        [
            "account_id",
            "region",
            "direction_kind",
            "direction_key",
            sa.text("as_of DESC"),
            sa.text("created_at DESC"),
            sa.text("id ASC"),
        ],
    )

    op.create_table(
        "quality_diagnostic_reports",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=True),
        sa.Column("report_kind", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.Column("evidence_hash", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("summary_json", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.CheckConstraint("length(trim(id)) > 0"),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("region IS NULL OR (length(region) > 0 AND region = upper(region))"),
        sa.CheckConstraint("report_kind IN ('IS_LADDER', 'FAILURE_TAXONOMY')"),
        sa.CheckConstraint("alpha_id IS NULL OR length(trim(alpha_id)) > 0"),
        sa.CheckConstraint("length(trim(request_id)) > 0"),
        sa.CheckConstraint("length(request_hash) = 64 AND request_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("length(evidence_hash) = 64 AND evidence_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("CASE WHEN json_valid(summary_json) THEN json_type(summary_json) = 'object' ELSE 0 END"),
        sa.CheckConstraint("CASE WHEN json_valid(payload_json) THEN json_type(payload_json) = 'object' ELSE 0 END"),
        sa.CheckConstraint("report_kind <> 'IS_LADDER' OR region IS NOT NULL"),
        sa.UniqueConstraint("account_id", "id", name="uq_quality_diagnostic_account_id"),
        sa.UniqueConstraint("account_id", "report_kind", "request_id", name="uq_quality_diagnostic_request"),
        sa.ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_diagnostic_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "ix_quality_diagnostic_scope_recent",
        "quality_diagnostic_reports",
        ["account_id", "report_kind", "region", sa.text("created_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_quality_diagnostic_alpha_recent",
        "quality_diagnostic_reports",
        ["account_id", "alpha_id", sa.text("created_at DESC"), sa.text("id ASC")],
    )

    op.create_table(
        "quality_guard_audit_events",
        sa.Column("ingest_seq", sa.Integer(), nullable=True, primary_key=True),
        sa.Column("id", sa.Text(), nullable=False, unique=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=True),
        sa.Column("alpha_id", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("dead_core_id", sa.Text(), nullable=True),
        sa.Column("field_entry_id", sa.Text(), nullable=True),
        sa.Column("preflight_run_id", sa.Text(), nullable=True),
        sa.Column("radar_snapshot_id", sa.Text(), nullable=True),
        sa.Column("diagnostic_report_id", sa.Text(), nullable=True),
        sa.Column("corrected_event_id", sa.Text(), nullable=True),
        sa.Column("attempt_id", sa.Text(), nullable=True),
        sa.Column("attempt_hash", sa.Text(), nullable=True),
        sa.CheckConstraint("ingest_seq > 0"),
        sa.CheckConstraint("length(trim(id)) > 0"),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("region IS NULL OR (length(region) > 0 AND region = upper(region))"),
        sa.CheckConstraint("alpha_id IS NULL OR length(trim(alpha_id)) > 0"),
        sa.CheckConstraint("length(trim(actor_id)) > 0"),
        sa.CheckConstraint("length(trim(source)) > 0"),
        sa.CheckConstraint(
            "event_type IN ('POLICY_CHANGED', 'PREFLIGHT_RUN', 'EXPR_FINDING', 'DEAD_CORE_ATTEMPT', "
            "'DEAD_CORE_BANNED', 'DEAD_CORE_EXTENDED', 'DEAD_CORE_RELEASED', 'DEAD_CORE_EXPIRED', 'FIELD_ADDED', "
            "'FIELD_RELEASED', 'FIELD_EXPIRED', 'FIELD_OVERRIDDEN', 'FIELD_OVERRIDE_ENDED', 'RADAR_SNAPSHOT', "
            "'IS_LADDER', 'FAILURE_TAXONOMY', 'FAILURE_CLASSIFIED', 'CORRECTION')",
        ),
        sa.CheckConstraint(
            "status IN ('OK', 'PASS', 'WARN', 'REJECT', 'QUARANTINED', 'STRICT_REJECT', 'ACTIVE', 'RELEASED', "
            "'EXPIRED', 'GREEN', 'YELLOW', 'RED', 'DEAD', 'FAIL', 'NOT_EVALUATED', 'RESEARCH_HYPOTHESIS', "
            "'PLATFORM_PERMISSION_RULE', 'TECHNICAL_NOISE', 'UNCLASSIFIED')",
        ),
        sa.CheckConstraint("length(trim(reason)) > 0"),
        sa.CheckConstraint("CASE WHEN json_valid(evidence_json) THEN json_type(evidence_json) = 'object' ELSE 0 END"),
        sa.CheckConstraint("attempt_id IS NULL OR length(trim(attempt_id)) > 0"),
        sa.CheckConstraint(
            "attempt_hash IS NULL OR (length(attempt_hash) = 64 AND attempt_hash NOT GLOB '*[^0-9a-f]*')",
        ),
        sa.CheckConstraint(
            "(event_type = 'DEAD_CORE_ATTEMPT' AND attempt_id IS NOT NULL AND attempt_hash IS NOT NULL) OR "
            "(event_type <> 'DEAD_CORE_ATTEMPT' AND attempt_id IS NULL AND attempt_hash IS NULL)",
        ),
        sa.CheckConstraint(
            "(event_type = 'CORRECTION' AND corrected_event_id IS NOT NULL AND corrected_event_id <> id) OR "
            "(event_type <> 'CORRECTION' AND corrected_event_id IS NULL)",
        ),
        sa.CheckConstraint(
            "(dead_core_id IS NOT NULL) = (event_type GLOB 'DEAD_CORE_*') AND (field_entry_id IS NOT NULL) = "
            "(event_type GLOB 'FIELD_*') AND (preflight_run_id IS NOT NULL) = (event_type IN ('PREFLIGHT_RUN', "
            "'EXPR_FINDING')) AND (radar_snapshot_id IS NOT NULL) = (event_type = 'RADAR_SNAPSHOT') AND "
            "(diagnostic_report_id IS NOT NULL) = (event_type IN ('IS_LADDER', 'FAILURE_TAXONOMY', "
            "'FAILURE_CLASSIFIED'))",
        ),
        sa.CheckConstraint(
            "region IS NOT NULL OR event_type IN ('FAILURE_TAXONOMY', 'FAILURE_CLASSIFIED', 'CORRECTION')",
        ),
        sa.UniqueConstraint("account_id", "id", name="uq_quality_audit_account_id"),
        sa.ForeignKeyConstraint(
            ["account_id", "region"],
            ["quality_guard_policies.account_id", "quality_guard_policies.region"],
            name="fk_quality_audit_policy",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "region", "dead_core_id"],
            ["quality_dead_cores.account_id", "quality_dead_cores.region", "quality_dead_cores.id"],
            name="fk_quality_audit_dead",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "region", "field_entry_id"],
            ["quality_field_blacklist.account_id", "quality_field_blacklist.region", "quality_field_blacklist.id"],
            name="fk_quality_audit_field",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "region", "preflight_run_id"],
            ["quality_preflight_runs.account_id", "quality_preflight_runs.region", "quality_preflight_runs.id"],
            name="fk_quality_audit_preflight",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "region", "radar_snapshot_id"],
            ["quality_radar_snapshots.account_id", "quality_radar_snapshots.region", "quality_radar_snapshots.id"],
            name="fk_quality_audit_radar",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "diagnostic_report_id"],
            ["quality_diagnostic_reports.account_id", "quality_diagnostic_reports.id"],
            name="fk_quality_audit_diagnostic",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "corrected_event_id"],
            ["quality_guard_audit_events.account_id", "quality_guard_audit_events.id"],
            name="fk_quality_audit_correction",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "uq_quality_audit_attempt",
        "quality_guard_audit_events",
        ["account_id", "attempt_id"],
        unique=True,
        sqlite_where=sa.text("event_type = 'DEAD_CORE_ATTEMPT'"),
    )
    op.create_index(
        "ix_quality_audit_account_ingest",
        "quality_guard_audit_events",
        ["account_id", sa.text("ingest_seq DESC")],
    )
    op.create_index(
        "ix_quality_audit_account_time",
        "quality_guard_audit_events",
        ["account_id", sa.text("occurred_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_quality_audit_region_time",
        "quality_guard_audit_events",
        ["account_id", "region", sa.text("occurred_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_quality_audit_type_time",
        "quality_guard_audit_events",
        ["account_id", "event_type", sa.text("occurred_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_quality_audit_status_time",
        "quality_guard_audit_events",
        ["account_id", "status", sa.text("occurred_at DESC"), sa.text("id ASC")],
    )

    for table_name, trigger_prefix in _IMMUTABLE_TABLES:
        for action in ("UPDATE", "DELETE"):
            op.execute(
                f"""
                CREATE TRIGGER {trigger_prefix}_no_{action.lower()}
                BEFORE {action} ON {table_name}
                BEGIN
                    SELECT RAISE(ABORT, '{table_name} is append-only');
                END;
                """
            )


def downgrade() -> None:
    for _, trigger_prefix in reversed(_IMMUTABLE_TABLES):
        for action in ("update", "delete"):
            op.execute(f"DROP TRIGGER {trigger_prefix}_no_{action}")
    op.drop_index("ix_quality_audit_status_time", table_name="quality_guard_audit_events")
    op.drop_index("ix_quality_audit_type_time", table_name="quality_guard_audit_events")
    op.drop_index("ix_quality_audit_region_time", table_name="quality_guard_audit_events")
    op.drop_index("ix_quality_audit_account_time", table_name="quality_guard_audit_events")
    op.drop_index("ix_quality_audit_account_ingest", table_name="quality_guard_audit_events")
    op.drop_index("uq_quality_audit_attempt", table_name="quality_guard_audit_events")
    op.drop_table("quality_guard_audit_events")
    op.drop_index("ix_quality_diagnostic_alpha_recent", table_name="quality_diagnostic_reports")
    op.drop_index("ix_quality_diagnostic_scope_recent", table_name="quality_diagnostic_reports")
    op.drop_table("quality_diagnostic_reports")
    op.drop_index("ix_quality_radar_direction_recent", table_name="quality_radar_snapshots")
    op.drop_table("quality_radar_snapshots")
    op.drop_index("ix_quality_preflight_scope_recent", table_name="quality_preflight_runs")
    op.drop_table("quality_preflight_runs")
    op.drop_index("ix_quality_field_scope_status", table_name="quality_field_blacklist")
    op.drop_index("uq_quality_field_session", table_name="quality_field_blacklist")
    op.drop_index("uq_quality_field_persistent", table_name="quality_field_blacklist")
    op.drop_table("quality_field_blacklist")
    op.drop_index("ix_quality_dead_core_scope_status", table_name="quality_dead_cores")
    op.drop_table("quality_dead_cores")
    op.drop_table("quality_guard_policies")
