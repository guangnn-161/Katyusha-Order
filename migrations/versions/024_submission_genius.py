"""Add the Submission Genius persistence schema."""

from alembic import op
import sqlalchemy as sa

revision = "024_submission_genius"
down_revision = "023_osmosis_allocator"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "submission_os_pool_snapshots",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("ttl_hours", sa.Integer(), nullable=False, server_default=sa.text("24")),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("snapshot_hash", sa.Text(), nullable=False),
        sa.Column("alphas_json", sa.Text(), nullable=False),
        sa.Column("pnl_json", sa.Text(), nullable=False),
        sa.Column("coverage_json", sa.Text(), nullable=False),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("typeof(ttl_hours) = 'integer' AND ttl_hours > 0"),
        sa.CheckConstraint("source IN ('LIVE', 'IMPORT')"),
        sa.CheckConstraint("status IN ('COMPLETE', 'PARTIAL')"),
        sa.CheckConstraint("length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(alphas_json) THEN json_type(alphas_json) = 'array' ELSE 0 END",
        ),
        sa.CheckConstraint("CASE WHEN json_valid(pnl_json) THEN json_type(pnl_json) = 'object' ELSE 0 END"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(coverage_json) THEN json_type(coverage_json) = 'object' ELSE 0 END",
        ),
        sa.UniqueConstraint("account_id", "region", "id", name="uq_submission_os_pool_scope_id"),
        sa.UniqueConstraint("account_id", "region", "snapshot_hash", name="uq_submission_os_pool_scope_hash"),
    )
    op.create_index(
        "ix_submission_os_pool_scope_as_of",
        "submission_os_pool_snapshots",
        ["account_id", "region", sa.text("as_of DESC"), sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_submission_os_pool_scope_status",
        "submission_os_pool_snapshots",
        [
            "account_id",
            "region",
            "status",
            sa.text("as_of DESC"),
            sa.text("created_at DESC"),
            sa.text("id DESC"),
        ],
    )

    op.create_table(
        "submission_classifications",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("delay", sa.Integer(), nullable=False),
        sa.Column("os_pool_snapshot_id", sa.Text(), nullable=True),
        sa.Column("evidence_hash", sa.Text(), nullable=False),
        sa.Column("evaluated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("expression_hash", sa.Text(), nullable=True),
        sa.Column("operator_count_source", sa.Text(), nullable=False),
        sa.Column("operators_pp", sa.Integer(), nullable=True),
        sa.Column("n_fields", sa.Integer(), nullable=True),
        sa.Column("expression_budget_json", sa.Text(), nullable=False),
        sa.Column("free_operators_json", sa.Text(), nullable=False),
        sa.Column("excluded_grouping_fields_json", sa.Text(), nullable=False),
        sa.Column("fields_json", sa.Text(), nullable=False),
        sa.Column("datasets_json", sa.Text(), nullable=False),
        sa.Column("single_dataset", sa.Boolean(create_constraint=False), nullable=True),
        sa.Column("combined_label", sa.Text(), nullable=False),
        sa.Column("track_results_json", sa.Text(), nullable=False),
        sa.Column("native_checks_json", sa.Text(), nullable=False),
        sa.Column("local_corr_json", sa.Text(), nullable=False),
        sa.Column("ac10_submit_locked", sa.Boolean(create_constraint=False), nullable=False),
        sa.Column("regular_blockers_json", sa.Text(), nullable=False),
        sa.Column("pp_blockers_json", sa.Text(), nullable=False),
        sa.Column("atom_blockers_json", sa.Text(), nullable=False),
        sa.Column("pp_themes_matched_json", sa.Text(), nullable=False),
        sa.Column("description_missing", sa.Boolean(create_constraint=False), nullable=False),
        sa.Column("description_check_json", sa.Text(), nullable=False),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(trim(alpha_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("typeof(delay) = 'integer' AND delay >= 0"),
        sa.CheckConstraint("length(evidence_hash) = 64 AND evidence_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("length(trim(language)) > 0"),
        sa.CheckConstraint(
            "expression_hash IS NULL OR (length(expression_hash) = 64 AND expression_hash NOT GLOB "
            "'*[^0-9a-f]*')",
        ),
        sa.CheckConstraint("operator_count_source IN ('BRAIN_GROSS', 'BRAIN_PP_NET', 'LOCAL', 'UNKNOWN')"),
        sa.CheckConstraint(
            "operators_pp IS NULL OR (typeof(operators_pp) = 'integer' AND operators_pp >= 0)",
        ),
        sa.CheckConstraint("n_fields IS NULL OR (typeof(n_fields) = 'integer' AND n_fields >= 0)"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(expression_budget_json) THEN json_type(expression_budget_json) = 'object' "
            "ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(free_operators_json) THEN json_type(free_operators_json) = 'object' ELSE "
            "0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(excluded_grouping_fields_json) THEN "
            "json_type(excluded_grouping_fields_json) = 'array' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(fields_json) THEN json_type(fields_json) = 'array' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(datasets_json) THEN json_type(datasets_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "single_dataset IS NULL OR (typeof(single_dataset) = 'integer' AND single_dataset IN (0, 1))",
        ),
        sa.CheckConstraint(
            "combined_label IN ('PP+ATOM+REGULAR', 'PP+REGULAR', 'PP+ATOM', 'PURE_PP', 'ATOM+REGULAR', "
            "'ATOM', 'REGULAR', 'NONE')",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(track_results_json) THEN json_type(track_results_json) = 'object' ELSE 0 "
            "END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(native_checks_json) THEN json_type(native_checks_json) = 'object' ELSE 0 "
            "END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(local_corr_json) THEN json_type(local_corr_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint("typeof(ac10_submit_locked) = 'integer' AND ac10_submit_locked IN (0, 1)"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(regular_blockers_json) THEN json_type(regular_blockers_json) = 'array' "
            "ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(pp_blockers_json) THEN json_type(pp_blockers_json) = 'array' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(atom_blockers_json) THEN json_type(atom_blockers_json) = 'array' ELSE 0 "
            "END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(pp_themes_matched_json) THEN json_type(pp_themes_matched_json) = 'array' "
            "ELSE 0 END",
        ),
        sa.CheckConstraint("typeof(description_missing) = 'integer' AND description_missing IN (0, 1)"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(description_check_json) THEN json_type(description_check_json) = 'object' "
            "ELSE 0 END",
        ),
        sa.UniqueConstraint("account_id", "id", name="uq_submission_classification_account_id"),
        sa.UniqueConstraint(
            "account_id",
            "region",
            "delay",
            "alpha_id",
            "id",
            name="uq_submission_classification_alpha_id",
        ),
        sa.UniqueConstraint(
            "account_id",
            "region",
            "delay",
            "alpha_id",
            "evidence_hash",
            name="uq_submission_classification_evidence",
        ),
        sa.ForeignKeyConstraint(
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
    )
    op.create_index(
        "ix_submission_classification_alpha_latest",
        "submission_classifications",
        [
            "account_id",
            "alpha_id",
            sa.text("evaluated_at DESC"),
            sa.text("created_at DESC"),
            sa.text("id DESC"),
        ],
    )
    op.create_index(
        "ix_submission_classification_scope_label",
        "submission_classifications",
        ["account_id", "region", "combined_label", sa.text("evaluated_at DESC"), sa.text("id DESC")],
    )

    op.create_table(
        "submission_staging_items",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("classification_id", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("delay", sa.Integer(), nullable=False),
        sa.Column("track", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("pyramid", sa.Text(), nullable=True),
        sa.Column("pyramid_multiplier", sa.REAL(), nullable=True),
        sa.Column("metrics_json", sa.Text(), nullable=False),
        sa.Column("native_checks_json", sa.Text(), nullable=False),
        sa.Column("local_corr_json", sa.Text(), nullable=False),
        sa.Column("mutual_corr_json", sa.Text(), nullable=False),
        sa.Column(
            "diversity_override",
            sa.Boolean(create_constraint=False),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("diversity_override_reason", sa.Text(), nullable=True),
        sa.Column("priority_order", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("staged_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("removed_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=False), nullable=True),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(trim(alpha_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("typeof(delay) = 'integer' AND delay >= 0"),
        sa.CheckConstraint("track IN ('REGULAR', 'POWER_POOL', 'ATOM')"),
        sa.CheckConstraint("status IN ('STAGED', 'SUBMITTED', 'REMOVED')"),
        sa.CheckConstraint(
            "pyramid IS NULL OR pyramid IN ('pv', 'risk', 'earnings', 'other', 'option', 'model', "
            "'fundamental', 'institutions', 'analyst', 'shortinterest', 'insiders', 'socialmedia', 'news', "
            "'sentiment', 'macro', 'imbalance', 'broker')",
        ),
        sa.CheckConstraint(
            "pyramid_multiplier IS NULL OR (typeof(pyramid_multiplier) IN ('integer', 'real') AND "
            "pyramid_multiplier >= 0 AND pyramid_multiplier <= 1.7976931348623157e308)",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(metrics_json) THEN json_type(metrics_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(native_checks_json) THEN json_type(native_checks_json) = 'object' ELSE 0 "
            "END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(local_corr_json) THEN json_type(local_corr_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(mutual_corr_json) THEN json_type(mutual_corr_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint("typeof(diversity_override) = 'integer' AND diversity_override IN (0, 1)"),
        sa.CheckConstraint("typeof(priority_order) = 'integer' AND priority_order >= 0"),
        sa.CheckConstraint("typeof(revision) = 'integer' AND revision >= 1"),
        sa.CheckConstraint(
            " (diversity_override = 0 AND diversity_override_reason IS NULL) OR (diversity_override = 1 AND "
            "diversity_override_reason IS NOT NULL AND length(trim(diversity_override_reason)) > 0)",
            name="ck_submission_staging_override",
        ),
        sa.CheckConstraint(
            " (status = 'STAGED' AND removed_at IS NULL AND submitted_at IS NULL) OR (status = 'REMOVED' "
            "AND removed_at IS NOT NULL AND submitted_at IS NULL) OR (status = 'SUBMITTED' AND submitted_at "
            "IS NOT NULL AND removed_at IS NULL)",
            name="ck_submission_staging_status_dates",
        ),
        sa.UniqueConstraint("account_id", "alpha_id", name="uq_submission_staging_account_alpha"),
        sa.UniqueConstraint("account_id", "id", name="uq_submission_staging_account_id"),
        sa.UniqueConstraint(
            "account_id",
            "region",
            "alpha_id",
            "id",
            name="uq_submission_staging_scope_alpha_id",
        ),
        sa.ForeignKeyConstraint(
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
    )
    op.create_index(
        "ix_submission_staging_account_order",
        "submission_staging_items",
        ["account_id", "status", "priority_order", "id"],
    )
    op.create_index(
        "ix_submission_staging_scope_pyramid",
        "submission_staging_items",
        ["account_id", "region", "status", "pyramid", "alpha_id"],
    )

    op.create_table(
        "submission_review_batches",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("os_pool_snapshot_id", sa.Text(), nullable=True),
        sa.Column("pool_hash", sa.Text(), nullable=False),
        sa.Column("batch_hash", sa.Text(), nullable=False),
        sa.Column("expected_pool_hash", sa.Text(), nullable=False),
        sa.Column("daily_submit_cap", sa.Integer(), nullable=True),
        sa.Column("brain_day", sa.Date(), nullable=True),
        sa.Column("quota_json", sa.Text(), nullable=False),
        sa.Column("selected_alpha_ids_json", sa.Text(), nullable=False),
        sa.Column("selection_json", sa.Text(), nullable=False),
        sa.Column("seal_basis_json", sa.Text(), nullable=False),
        sa.Column("projected_impact_json", sa.Text(), nullable=False),
        sa.Column("pyramid_after_json", sa.Text(), nullable=False),
        sa.Column("blockers_json", sa.Text(), nullable=False),
        sa.Column("preflight_json", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("confirmation_id", sa.Text(), nullable=True),
        sa.Column("confirmed_by", sa.Text(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("sealed_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=False), nullable=True),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("length(pool_hash) = 64 AND pool_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("length(batch_hash) = 64 AND batch_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint("length(expected_pool_hash) = 64 AND expected_pool_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint(
            "daily_submit_cap IS NULL OR (typeof(daily_submit_cap) = 'integer' AND daily_submit_cap >= 0)",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(quota_json) THEN json_type(quota_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(selected_alpha_ids_json) THEN json_type(selected_alpha_ids_json) = "
            "'array' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(selection_json) THEN json_type(selection_json) = 'array' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(seal_basis_json) THEN json_type(seal_basis_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(projected_impact_json) THEN json_type(projected_impact_json) = 'object' "
            "ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(pyramid_after_json) THEN json_type(pyramid_after_json) = 'object' ELSE 0 "
            "END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(blockers_json) THEN json_type(blockers_json) = 'array' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(preflight_json) THEN json_type(preflight_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "status IN ('SEALED', 'BLOCKED', 'QUEUED', 'RUNNING', 'VERIFYING', 'SUBMITTED', "
            "'PARTIAL_SUBMITTED', 'NEEDS_RECONCILE', 'ABORTED')",
        ),
        sa.CheckConstraint("length(trim(created_by)) > 0"),
        sa.CheckConstraint("confirmation_id IS NULL OR length(trim(confirmation_id)) > 0"),
        sa.CheckConstraint("confirmed_by IS NULL OR length(trim(confirmed_by)) > 0"),
        sa.CheckConstraint(
            " (confirmation_id IS NULL AND confirmed_by IS NULL AND confirmed_at IS NULL) OR "
            "(confirmation_id IS NOT NULL AND confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)",
            name="ck_submission_review_confirmation",
        ),
        sa.CheckConstraint(
            " status NOT IN ('QUEUED', 'RUNNING', 'VERIFYING', 'SUBMITTED', 'PARTIAL_SUBMITTED', "
            "'NEEDS_RECONCILE') OR (confirmation_id IS NOT NULL AND daily_submit_cap IS NOT NULL AND "
            "daily_submit_cap > 0 AND brain_day IS NOT NULL)",
            name="ck_submission_review_dispatch",
        ),
        sa.CheckConstraint(
            "status <> 'SEALED' OR confirmation_id IS NULL",
            name="ck_submission_review_sealed_unconfirmed",
        ),
        sa.CheckConstraint(
            " (status IN ('BLOCKED', 'SUBMITTED', 'PARTIAL_SUBMITTED', 'ABORTED') AND finished_at IS NOT "
            "NULL) OR (status IN ('SEALED', 'QUEUED', 'RUNNING', 'VERIFYING', 'NEEDS_RECONCILE') AND "
            "finished_at IS NULL)",
            name="ck_submission_review_finished",
        ),
        sa.UniqueConstraint("account_id", "id", name="uq_submission_review_account_id"),
        sa.UniqueConstraint("account_id", "region", "id", name="uq_submission_review_scope_id"),
        sa.UniqueConstraint("account_id", "confirmation_id", name="uq_submission_review_confirmation"),
        sa.ForeignKeyConstraint(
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
    )
    op.create_index(
        "uq_submission_review_active_scope",
        "submission_review_batches",
        ["account_id", "region"],
        unique=True,
        sqlite_where=sa.text("status IN ('QUEUED', 'RUNNING', 'VERIFYING', 'NEEDS_RECONCILE')"),
    )
    op.create_index(
        "ix_submission_review_scope_recent",
        "submission_review_batches",
        ["account_id", "region", sa.text("sealed_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_submission_review_quota",
        "submission_review_batches",
        ["account_id", "brain_day", "status"],
    )

    op.create_table(
        "submission_receipts",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("batch_id", sa.Text(), nullable=False),
        sa.Column("staging_item_id", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=False),
        sa.Column("delay", sa.Integer(), nullable=False),
        sa.Column("track", sa.Text(), nullable=False),
        sa.Column("sequence_no", sa.Integer(), nullable=False),
        sa.Column("staging_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("send_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("platform_receipt_id", sa.Text(), nullable=True),
        sa.Column("quota_bucket_keys_json", sa.Text(), nullable=False),
        sa.Column("request_json", sa.Text(), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("readback_json", sa.Text(), nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=False), nullable=True),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("length(region) > 0 AND region = upper(region)"),
        sa.CheckConstraint("length(trim(alpha_id)) > 0"),
        sa.CheckConstraint("typeof(delay) = 'integer' AND delay >= 0"),
        sa.CheckConstraint("track IN ('REGULAR', 'POWER_POOL', 'ATOM')"),
        sa.CheckConstraint("typeof(sequence_no) = 'integer' AND sequence_no >= 1"),
        sa.CheckConstraint("typeof(staging_revision) = 'integer' AND staging_revision >= 1"),
        sa.CheckConstraint("status IN ('PENDING', 'SENT', 'CONFIRMED', 'FAILED', 'AMBIGUOUS')"),
        sa.CheckConstraint("typeof(send_attempts) = 'integer' AND send_attempts IN (0, 1)"),
        sa.CheckConstraint("platform_receipt_id IS NULL OR length(trim(platform_receipt_id)) > 0"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(quota_bucket_keys_json) THEN json_type(quota_bucket_keys_json) = 'array' "
            "ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(request_json) THEN json_type(request_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(response_json) THEN json_type(response_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(readback_json) THEN json_type(readback_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            " (status = 'PENDING' AND send_attempts = 0 AND sent_at IS NULL AND resolved_at IS NULL) OR "
            "(status IN ('SENT', 'AMBIGUOUS') AND send_attempts = 1 AND sent_at IS NOT NULL AND resolved_at "
            "IS NULL) OR (status IN ('CONFIRMED', 'FAILED') AND send_attempts = 1 AND sent_at IS NOT NULL "
            "AND resolved_at IS NOT NULL)",
            name="ck_submission_receipt_attempt_state",
        ),
        sa.UniqueConstraint("account_id", "id", name="uq_submission_receipt_account_id"),
        sa.UniqueConstraint("account_id", "batch_id", "alpha_id", name="uq_submission_receipt_batch_alpha"),
        sa.UniqueConstraint(
            "account_id",
            "batch_id",
            "sequence_no",
            name="uq_submission_receipt_batch_order",
        ),
        sa.ForeignKeyConstraint(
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
        sa.ForeignKeyConstraint(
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
    )
    op.create_index(
        "ix_submission_receipt_account_alpha",
        "submission_receipts",
        ["account_id", "alpha_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_submission_receipt_batch_status",
        "submission_receipts",
        ["account_id", "batch_id", "status", "sequence_no"],
    )

    op.create_table(
        "genius_board_snapshots",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("quarter_date", sa.Date(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("snapshot_hash", sa.Text(), nullable=False),
        sa.Column("board_json", sa.Text(), nullable=False),
        sa.Column("analysis_json", sa.Text(), nullable=False),
        sa.Column("steering_json", sa.Text(), nullable=False),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint(
            "length(quarter_date) = 10 AND substr(quarter_date, 6) IN ('01-01', '04-01', '07-01', '10-01')",
        ),
        sa.CheckConstraint("source IN ('LIVE', 'IMPORT')"),
        sa.CheckConstraint("length(snapshot_hash) = 64 AND snapshot_hash NOT GLOB '*[^0-9a-f]*'"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(board_json) THEN json_type(board_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(analysis_json) THEN json_type(analysis_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(steering_json) THEN json_type(steering_json) = 'object' ELSE 0 END",
        ),
        sa.UniqueConstraint("account_id", "id", name="uq_genius_board_account_id"),
        sa.UniqueConstraint(
            "account_id",
            "quarter_date",
            "snapshot_hash",
            name="uq_genius_board_quarter_hash",
        ),
    )
    op.create_index(
        "ix_genius_board_quarter_latest",
        "genius_board_snapshots",
        [
            "account_id",
            sa.text("quarter_date DESC"),
            sa.text("as_of DESC"),
            sa.text("created_at DESC"),
            sa.text("id DESC"),
        ],
    )

    op.create_table(
        "submission_audit_events",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=True),
        sa.Column("alpha_id", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("os_pool_snapshot_id", sa.Text(), nullable=True),
        sa.Column("classification_id", sa.Text(), nullable=True),
        sa.Column("staging_item_id", sa.Text(), nullable=True),
        sa.Column("batch_id", sa.Text(), nullable=True),
        sa.Column("receipt_id", sa.Text(), nullable=True),
        sa.Column("genius_snapshot_id", sa.Text(), nullable=True),
        sa.CheckConstraint("length(trim(account_id)) > 0"),
        sa.CheckConstraint("region IS NULL OR (length(region) > 0 AND region = upper(region))"),
        sa.CheckConstraint("alpha_id IS NULL OR length(trim(alpha_id)) > 0"),
        sa.CheckConstraint("length(trim(actor_id)) > 0"),
        sa.CheckConstraint(
            "event_type IN ('STAGING_ADD', 'STAGING_REMOVE', 'DIVERSITY_OVERRIDE', 'CLASSIFICATION', "
            "'OS_POOL_SYNC', 'GENIUS_SNAPSHOT', 'REVIEW_PREVIEW', 'REVIEW_CONFIRM', 'SUBMISSION_RECEIPT')",
        ),
        sa.CheckConstraint("status IN ('OK', 'PARTIAL', 'BLOCKED', 'PENDING', 'FAILED', 'AMBIGUOUS')"),
        sa.CheckConstraint(
            "CASE WHEN json_valid(evidence_json) THEN json_type(evidence_json) = 'object' ELSE 0 END",
        ),
        sa.CheckConstraint(
            "os_pool_snapshot_id IS NULL OR region IS NOT NULL",
            name="ck_submission_audit_os_scope",
        ),
        sa.ForeignKeyConstraint(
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
        sa.ForeignKeyConstraint(
            ["account_id", "classification_id"],
            ["submission_classifications.account_id", "submission_classifications.id"],
            name="fk_submission_audit_classification",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "staging_item_id"],
            ["submission_staging_items.account_id", "submission_staging_items.id"],
            name="fk_submission_audit_staging",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "batch_id"],
            ["submission_review_batches.account_id", "submission_review_batches.id"],
            name="fk_submission_audit_batch",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "receipt_id"],
            ["submission_receipts.account_id", "submission_receipts.id"],
            name="fk_submission_audit_receipt",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "genius_snapshot_id"],
            ["genius_board_snapshots.account_id", "genius_board_snapshots.id"],
            name="fk_submission_audit_genius",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    op.create_index(
        "ix_submission_audit_account_time",
        "submission_audit_events",
        ["account_id", sa.text("occurred_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_submission_audit_account_type_time",
        "submission_audit_events",
        ["account_id", "event_type", sa.text("occurred_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_submission_audit_account_status_time",
        "submission_audit_events",
        ["account_id", "status", sa.text("occurred_at DESC"), sa.text("id DESC")],
    )

    op.execute(
        """
        CREATE TRIGGER tr_submission_audit_no_update
        BEFORE UPDATE ON submission_audit_events
        BEGIN
            SELECT RAISE(ABORT, 'submission_audit_events is append-only');
        END;
        """
    )
    op.execute(
        """
        CREATE TRIGGER tr_submission_audit_no_delete
        BEFORE DELETE ON submission_audit_events
        BEGIN
            SELECT RAISE(ABORT, 'submission_audit_events is append-only');
        END;
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER tr_submission_audit_no_update")
    op.execute("DROP TRIGGER tr_submission_audit_no_delete")
    op.drop_index("ix_submission_audit_account_status_time", table_name="submission_audit_events")
    op.drop_index("ix_submission_audit_account_type_time", table_name="submission_audit_events")
    op.drop_index("ix_submission_audit_account_time", table_name="submission_audit_events")
    op.drop_table("submission_audit_events")
    op.drop_index("ix_genius_board_quarter_latest", table_name="genius_board_snapshots")
    op.drop_table("genius_board_snapshots")
    op.drop_index("ix_submission_receipt_batch_status", table_name="submission_receipts")
    op.drop_index("ix_submission_receipt_account_alpha", table_name="submission_receipts")
    op.drop_table("submission_receipts")
    op.drop_index("ix_submission_review_quota", table_name="submission_review_batches")
    op.drop_index("ix_submission_review_scope_recent", table_name="submission_review_batches")
    op.drop_index("uq_submission_review_active_scope", table_name="submission_review_batches")
    op.drop_table("submission_review_batches")
    op.drop_index("ix_submission_staging_scope_pyramid", table_name="submission_staging_items")
    op.drop_index("ix_submission_staging_account_order", table_name="submission_staging_items")
    op.drop_table("submission_staging_items")
    op.drop_index("ix_submission_classification_scope_label", table_name="submission_classifications")
    op.drop_index("ix_submission_classification_alpha_latest", table_name="submission_classifications")
    op.drop_table("submission_classifications")
    op.drop_index("ix_submission_os_pool_scope_status", table_name="submission_os_pool_snapshots")
    op.drop_index("ix_submission_os_pool_scope_as_of", table_name="submission_os_pool_snapshots")
    op.drop_table("submission_os_pool_snapshots")
