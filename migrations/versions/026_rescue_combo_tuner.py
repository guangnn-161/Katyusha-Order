"""Add the Rescue Combo Tuner persistence schema."""

from alembic import op
import sqlalchemy as sa

revision = "026_rescue_combo_tuner"
down_revision = "025_quality_guards_radar"
branch_labels = None
depends_on = None


_IMMUTABLE_TABLES = (
    "rescue_clinic_scans",
    "rescue_combo_plans",
    "rescue_tuner_audit_events",
)

_FROZEN_EXECUTION_COLUMNS = (
    "id", "account_id", "region", "created_at", "preview_event_id", "preview_hash", "fingerprint",
    "policy_revision", "expression", "base_settings_json", "manifest_json", "holdout_from", "holdout_to", "seed",
)

_EXECUTIONS = (
    ("rescue_settings_studies", "SETTINGS_PREVIEW", ("mode", "objective", "study_from", "study_to")),
    ("rescue_robustness_audits", "ROBUSTNESS_PREVIEW", ("rationales_json",)),
)


def _create_trigger(
    table: str, suffix: str, action: str, message: str, *, when: str = "",
) -> None:
    condition = f"WHEN {when}" if when else ""
    op.execute(
        f"""
        CREATE TRIGGER tr_{table}_{suffix}
        BEFORE {action} ON {table}
        {condition}
        BEGIN
            SELECT RAISE(ABORT, '{message}');
        END;
        """
    )


def _create_triggers() -> None:
    for table in _IMMUTABLE_TABLES:
        for action in ("UPDATE", "DELETE"):
            _create_trigger(table, f"no_{action.lower()}", action, f"{table} is immutable")

    for table, event_type, extra_columns in _EXECUTIONS:
        _create_trigger(table, "no_delete", "DELETE", f"{table} cannot be deleted")
        _create_trigger(
            table, "no_update", "UPDATE", f"{table} is closed", when="OLD.status IN ('SEALED', 'CANCELLED')",
        )
        changed = " OR ".join(
            f"OLD.{column} IS NOT NEW.{column}" for column in (*_FROZEN_EXECUTION_COLUMNS, *extra_columns)
        )
        _create_trigger(table, "freeze_plan", "UPDATE", f"{table} has an immutable plan", when=changed)

        # A creation preview has no lifecycle subject. The audit table owns the
        # foreign keys for refresh events, keeping the physical schema acyclic.
        _create_trigger(
            table,
            "validate_preview",
            "INSERT",
            f"{table} requires a matching creation preview and DRAFT status",
            when=f"""
                NEW.status <> 'DRAFT' OR NOT EXISTS (
                    SELECT 1 FROM rescue_tuner_audit_events AS preview
                    WHERE preview.account_id = NEW.account_id AND preview.region = NEW.region
                      AND preview.id = NEW.preview_event_id AND preview.event_type = '{event_type}'
                      AND preview.study_id IS NULL AND preview.audit_id IS NULL
                      AND json_extract(preview.evidence_json, '$.preview_hash') = NEW.preview_hash
                )
            """,
        )


def _checks(table: str, **conditions: str) -> tuple[sa.CheckConstraint, ...]:
    return tuple(sa.CheckConstraint(sql, name=f"ck_{table}_{name}") for name, sql in conditions.items())


def _scope_fk(
    table: str, target: str = "rescue_tuner_policies", column: str | None = None,
) -> sa.ForeignKeyConstraint:
    local = ["account_id", "region"]
    remote = [f"{target}.account_id", f"{target}.region"]
    if column is not None:
        local.append(column)
        remote.append(f"{target}.id")
    return sa.ForeignKeyConstraint(
        local, remote, name=f"fk_{table}_{column or 'policy'}", ondelete="RESTRICT", onupdate="RESTRICT",
    )


def upgrade() -> None:
    op.create_table(
        "rescue_tuner_policies",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("near_miss_sharpe", sa.Float(), nullable=False, server_default=sa.text("1.25")),
        sa.Column("near_miss_fitness", sa.Float(), nullable=False, server_default=sa.text("1.0")),
        sa.Column("crowded_count", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("dead_zone_min_pairs", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("dead_zone_sharpe", sa.Float(), nullable=False, server_default=sa.text("1.0")),
        sa.Column("anti_monopoly_temperature", sa.Float(), nullable=False, server_default=sa.text("1.0")),
        sa.Column("max_field_samples", sa.Integer(), nullable=False, server_default=sa.text("10")),
        sa.Column("hump_min", sa.Float(), nullable=True, server_default=sa.text("NULL")),
        sa.Column("max_parent_rho", sa.Float(), nullable=False, server_default=sa.text("0.30")),
        sa.Column("max_lineages_per_companion", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("settings_send_cap", sa.Integer(), nullable=False, server_default=sa.text("24")),
        sa.Column("robustness_send_cap", sa.Integer(), nullable=False, server_default=sa.text("48")),
        sa.Column("production_neighbours", sa.Boolean(create_constraint=False), nullable=False, server_default=sa.text("0")),
        *_checks(
            "rescue_tuner_policies",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_rescue_tuner_policies_scope_id"),
        sa.UniqueConstraint("account_id", "region", name="uq_rescue_tuner_policies_scope"),
    )

    op.create_table(
        "rescue_clinic_scans",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("input_json", sa.Text(), nullable=False),
        sa.Column("results_json", sa.Text(), nullable=False),
        *_checks(
            "rescue_clinic_scans",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_rescue_clinic_scans_scope_id"),
        _scope_fk("rescue_clinic_scans"),
    )
    op.create_index(
        "ix_rescue_clinic_scope_kind_recent",
        "rescue_clinic_scans",
        ["account_id", "region", "kind", sa.text("created_at DESC"), sa.text("id ASC")],
    )

    op.create_table(
        "rescue_combo_cycles",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("limits_json", sa.Text(), nullable=False),
        sa.Column("selected_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        *_checks(
            "rescue_combo_cycles",
            id="length(trim(id)) > 0",
            account_id="length(trim(account_id)) > 0",
            region="length(region) > 0 AND region = upper(region)",
            revision="typeof(revision) = 'integer' AND revision >= 1",
            policy_revision="typeof(policy_revision) = 'integer' AND policy_revision >= 0",
            limits_json="CASE WHEN json_valid(limits_json) THEN json_type(limits_json) = 'object' ELSE 0 END",
            selected_count="typeof(selected_count) = 'integer' AND selected_count >= 0 AND selected_count <= 10",
            updated_at="updated_at >= created_at",
        ),
        sa.UniqueConstraint("account_id", "region", "id", name="uq_rescue_combo_cycles_scope_id"),
        _scope_fk("rescue_combo_cycles"),
    )
    op.create_index(
        "ix_rescue_combo_cycle_scope_recent",
        "rescue_combo_cycles",
        ["account_id", "region", sa.text("created_at DESC"), sa.text("id ASC")],
    )

    op.create_table(
        "rescue_combo_plans",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("cycle_id", sa.Text(), nullable=False),
        sa.Column("cycle_revision", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("os_snapshot_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("selected_count", sa.Integer(), nullable=False),
        sa.Column("input_json", sa.Text(), nullable=False),
        sa.Column("results_json", sa.Text(), nullable=False),
        *_checks(
            "rescue_combo_plans",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_rescue_combo_plans_scope_id"),
        sa.UniqueConstraint(
            "account_id", "region", "cycle_id", "cycle_revision", name="uq_rescue_combo_plans_cycle_revision",
        ),
        _scope_fk("rescue_combo_plans"),
        _scope_fk("rescue_combo_plans", "rescue_combo_cycles", "cycle_id"),
        _scope_fk("rescue_combo_plans", "submission_os_pool_snapshots", "os_snapshot_id"),
    )
    op.create_index(
        "ix_rescue_combo_plan_scope_recent",
        "rescue_combo_plans",
        ["account_id", "region", sa.text("created_at DESC"), sa.text("id ASC")],
    )

    op.create_table(
        "rescue_settings_studies",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("preview_event_id", sa.Text(), nullable=False),
        sa.Column("preview_hash", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("expression", sa.Text(), nullable=False),
        sa.Column("base_settings_json", sa.Text(), nullable=False),
        sa.Column("manifest_json", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column("seed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("study_from", sa.DateTime(timezone=False), nullable=False),
        sa.Column("study_to", sa.DateTime(timezone=False), nullable=False),
        sa.Column("holdout_from", sa.DateTime(timezone=False), nullable=False),
        sa.Column("holdout_to", sa.DateTime(timezone=False), nullable=False),
        sa.Column("trials_json", sa.Text(), nullable=False),
        sa.Column("checkpoint_json", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("send_cap", sa.Integer(), nullable=False),
        sa.Column("sends_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("confirmation_id", sa.Text(), nullable=True),
        sa.Column("confirmation_hash", sa.Text(), nullable=True),
        sa.Column("confirmation_json", sa.Text(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("confirm_expires_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("sealed_at", sa.DateTime(timezone=False), nullable=True),
        *_checks(
            "rescue_settings_studies",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_rescue_settings_studies_scope_id"),
        _scope_fk("rescue_settings_studies"),
    )
    op.create_index(
        "ix_rescue_settings_scope_recent",
        "rescue_settings_studies",
        ["account_id", "region", sa.text("created_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_rescue_settings_scope_status",
        "rescue_settings_studies",
        ["account_id", "region", "status", sa.text("updated_at DESC"), sa.text("id ASC")],
    )

    op.create_table(
        "rescue_robustness_audits",
        sa.Column("id", sa.Text(), nullable=False, primary_key=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("preview_event_id", sa.Text(), nullable=False),
        sa.Column("preview_hash", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("expression", sa.Text(), nullable=False),
        sa.Column("base_settings_json", sa.Text(), nullable=False),
        sa.Column("manifest_json", sa.Text(), nullable=False),
        sa.Column("holdout_from", sa.DateTime(timezone=False), nullable=False),
        sa.Column("holdout_to", sa.DateTime(timezone=False), nullable=False),
        sa.Column("seed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("rationales_json", sa.Text(), nullable=False),
        sa.Column("variants_json", sa.Text(), nullable=False),
        sa.Column("checkpoint_json", sa.Text(), nullable=False),
        sa.Column("rules_json", sa.Text(), nullable=True),
        sa.Column("verdict", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("send_cap", sa.Integer(), nullable=False),
        sa.Column("sends_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("confirmation_id", sa.Text(), nullable=True),
        sa.Column("confirmation_hash", sa.Text(), nullable=True),
        sa.Column("confirmation_json", sa.Text(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("confirm_expires_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("sealed_at", sa.DateTime(timezone=False), nullable=True),
        *_checks(
            "rescue_robustness_audits",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_rescue_robustness_audits_scope_id"),
        _scope_fk("rescue_robustness_audits"),
    )
    op.create_index(
        "ix_rescue_robustness_scope_recent",
        "rescue_robustness_audits",
        ["account_id", "region", sa.text("created_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_rescue_robustness_fingerprint",
        "rescue_robustness_audits",
        ["account_id", "region", "fingerprint", sa.text("sealed_at DESC"), sa.text("id ASC")],
    )

    op.create_table(
        "rescue_tuner_audit_events",
        sa.Column("ingest_seq", sa.Integer(), nullable=False, primary_key=True),
        sa.Column("id", sa.Text(), nullable=False, unique=True),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=True),
        sa.Column("clinic_scan_id", sa.Text(), nullable=True),
        sa.Column("combo_plan_id", sa.Text(), nullable=True),
        sa.Column("study_id", sa.Text(), nullable=True),
        sa.Column("audit_id", sa.Text(), nullable=True),
        sa.Column("corrected_event_id", sa.Text(), nullable=True),
        sa.Column("operation_id", sa.Text(), nullable=True),
        sa.Column("attempt_id", sa.Text(), nullable=True),
        sa.Column("preflight_run_id", sa.Text(), nullable=True),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("request_hash", sa.Text(), nullable=True),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_json", sa.Text(), nullable=True),
        *_checks(
            "rescue_tuner_audit_events",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_rescue_tuner_audit_events_scope_id"),
        _scope_fk("rescue_tuner_audit_events"),
        _scope_fk("rescue_tuner_audit_events", "rescue_clinic_scans", "clinic_scan_id"),
        _scope_fk("rescue_tuner_audit_events", "rescue_combo_plans", "combo_plan_id"),
        _scope_fk("rescue_tuner_audit_events", "rescue_settings_studies", "study_id"),
        _scope_fk("rescue_tuner_audit_events", "rescue_robustness_audits", "audit_id"),
        _scope_fk("rescue_tuner_audit_events", "rescue_tuner_audit_events", "corrected_event_id"),
        _scope_fk("rescue_tuner_audit_events", "rescue_tuner_audit_events", "operation_id"),
        _scope_fk("rescue_tuner_audit_events", "quality_preflight_runs", "preflight_run_id"),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "uq_rescue_audit_request",
        "rescue_tuner_audit_events",
        ["account_id", "region", "request_id"],
        unique=True,
        sqlite_where=sa.text("request_id IS NOT NULL"),
    )
    op.create_index(
        "uq_rescue_audit_reserved_attempt",
        "rescue_tuner_audit_events",
        ["account_id", "region", "attempt_id"],
        unique=True,
        sqlite_where=sa.text("event_type = 'ATTEMPT_RESERVED'"),
    )
    op.create_index(
        "ix_rescue_audit_ingest",
        "rescue_tuner_audit_events",
        ["account_id", "region", sa.text("ingest_seq DESC")],
    )
    op.create_index(
        "ix_rescue_audit_time",
        "rescue_tuner_audit_events",
        ["account_id", "region", sa.text("occurred_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_rescue_audit_type_time",
        "rescue_tuner_audit_events",
        ["account_id", "region", "event_type", sa.text("occurred_at DESC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_rescue_audit_status_time",
        "rescue_tuner_audit_events",
        ["account_id", "region", "status", sa.text("occurred_at DESC"), sa.text("id ASC")],
    )

    _create_triggers()
    if op.get_context().as_sql:
        op.execute("PRAGMA foreign_key_check")
    else:
        violations = op.get_bind().exec_driver_sql("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"Spec 026 foreign key check failed: {violations!r}")


def downgrade() -> None:
    for table, _, _ in reversed(_EXECUTIONS):
        for suffix in ("validate_preview", "freeze_plan", "no_update", "no_delete"):
            op.execute(f"DROP TRIGGER tr_{table}_{suffix}")
    for table in reversed(_IMMUTABLE_TABLES):
        for suffix in ("no_delete", "no_update"):
            op.execute(f"DROP TRIGGER tr_{table}_{suffix}")

    op.drop_index("ix_rescue_audit_status_time", table_name="rescue_tuner_audit_events")
    op.drop_index("ix_rescue_audit_type_time", table_name="rescue_tuner_audit_events")
    op.drop_index("ix_rescue_audit_time", table_name="rescue_tuner_audit_events")
    op.drop_index("ix_rescue_audit_ingest", table_name="rescue_tuner_audit_events")
    op.drop_index("uq_rescue_audit_reserved_attempt", table_name="rescue_tuner_audit_events")
    op.drop_index("uq_rescue_audit_request", table_name="rescue_tuner_audit_events")
    op.drop_index("ix_rescue_robustness_fingerprint", table_name="rescue_robustness_audits")
    op.drop_index("ix_rescue_robustness_scope_recent", table_name="rescue_robustness_audits")
    op.drop_index("ix_rescue_settings_scope_status", table_name="rescue_settings_studies")
    op.drop_index("ix_rescue_settings_scope_recent", table_name="rescue_settings_studies")
    op.drop_index("ix_rescue_combo_plan_scope_recent", table_name="rescue_combo_plans")
    op.drop_index("ix_rescue_combo_cycle_scope_recent", table_name="rescue_combo_cycles")
    op.drop_index("ix_rescue_clinic_scope_kind_recent", table_name="rescue_clinic_scans")

    # Audit operations and corrections reference earlier rows in this same table.
    # Defer FK enforcement for its drop so populated histories are reversible.
    op.execute("PRAGMA defer_foreign_keys=ON")
    op.drop_table("rescue_tuner_audit_events")
    op.drop_table("rescue_robustness_audits")
    op.drop_table("rescue_settings_studies")
    op.drop_table("rescue_combo_plans")
    op.drop_table("rescue_combo_cycles")
    op.drop_table("rescue_clinic_scans")
    op.drop_table("rescue_tuner_policies")
