"""Add the Spec 027 Ops Center persistence schema."""

from alembic import op
import sqlalchemy as sa

revision = "027_jobcenter_overfit_mcp"
down_revision = "026_rescue_combo_tuner"
branch_labels = None
depends_on = None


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
        yield sa.CheckConstraint(condition, name=f"ck_{table}_{column}")


def _ops_checks(table: str, **conditions: str):
    return tuple(sa.CheckConstraint(sql, name=f"ck_{table}_{name}") for name, sql in conditions.items())


def _ops_fk(name: str, columns: tuple[str, ...], target: str, remote: tuple[str, ...] | None = None):
    return sa.ForeignKeyConstraint(
        columns, [f"{target}.{column}" for column in remote or columns],
        name=name, ondelete="RESTRICT", onupdate="RESTRICT",
    )


def _ops_scope_fk(table: str, column: str, target: str):
    return _ops_fk(
        f"fk_{table}_{column}", ("account_id", "region", column), target, ("account_id", "region", "id"),
    )


_INDEXES = {
    "ops_center_policies": (),
    "ops_durable_jobs": (
        ("uq_ops_jobs_source_attempt", ("account_id", "region", "source_branch", "source_attempt_key")),
        ("uq_ops_jobs_attempt", ("account_id", "region", "source_branch", "source_ref", "attempt_no")),
        ("uq_ops_jobs_receipt", ("account_id", "source_branch", "receipt_hash"), "receipt_hash IS NOT NULL"),
        ("uq_ops_jobs_osmosis", ("account_id", "scope_key", "osmosis_job_id"), "osmosis_job_id IS NOT NULL"),
        ("ix_ops_jobs_scope_state", ("account_id", "region", "status", "state_changed_at DESC", "id ASC")),
        ("ix_ops_jobs_scope_created", ("account_id", "region", "created_at DESC", "id ASC")),
    ),
    "ops_correlation_queue": (
        (
            "uq_ops_correlation_active",
            ("account_id", "alpha_id", "check_kind"),
            "status IN ('QUEUED', 'RESERVED', 'PROCESSING', 'RECONCILE_REQUIRED')",
        ),
        ("uq_ops_correlation_account_slot", ("account_id",), "holds_slot = 1"),
        ("uq_ops_correlation_job", ("account_id", "region", "job_id"), "job_id IS NOT NULL"),
        ("ix_ops_correlation_pick", ("account_id", "priority DESC", "enqueue_seq ASC"), "status = 'QUEUED'"),
        ("ix_ops_correlation_retry", ("account_id", "retry_not_before DESC"), "retry_not_before IS NOT NULL"),
        ("ix_ops_correlation_scope_created", ("account_id", "region", "created_at DESC", "id ASC")),
    ),
    "ops_overfit_reports": (
        ("ix_ops_overfit_recent", ("account_id", "region", "created_at DESC", "id ASC")),
        ("ix_ops_overfit_campaign", ("account_id", "region", "campaign_ref", "created_at DESC", "id ASC")),
    ),
    "ops_playbook_snapshots": (
        ("uq_ops_playbook_version", ("account_id", "version"), "kind = 'PLAYBOOK'"),
        ("uq_ops_knowledge_input", ("account_id", "region", "kind", "input_hash")),
        ("ix_ops_knowledge_recent", ("account_id", "region", "kind", "created_at DESC", "id ASC")),
    ),
    "ops_spc_previews": (
        ("ix_ops_spc_recent", ("account_id", "region", "created_at DESC", "id ASC")),
        ("ix_ops_spc_entry", ("account_id", "region", "entry_id", "created_at DESC", "id ASC")),
    ),
    "ops_center_audit_events": (
        ("uq_ops_audit_request", ("account_id", "region", "request_id"), "request_id IS NOT NULL"),
        ("ix_ops_audit_ingest", ("account_id", "region", "ingest_seq DESC")),
        ("ix_ops_audit_type_ingest", ("account_id", "region", "event_type", "ingest_seq DESC")),
        ("ix_ops_audit_status_ingest", ("account_id", "region", "status", "ingest_seq DESC")),
        ("ix_ops_audit_time", ("account_id", "region", "occurred_at", "ingest_seq DESC")),
    ),
}

_JOB_EDGES = {
    "QUEUED": ("RESERVED", "FAILED", "CANCELLED"),
    "RESERVED": ("QUEUED", "POSTING", "RECEIPT_KNOWN", "EVIDENCE_PENDING", "FAILED", "CANCELLED"),
    "POSTING": ("RECEIPT_KNOWN", "RECONCILE_REQUIRED", "FAILED"),
    "RECONCILE_REQUIRED": ("RECEIPT_KNOWN", "FAILED", "CANCELLED"),
    "RECEIPT_KNOWN": ("POLLING", "RECONCILE_REQUIRED", "FAILED", "CANCELLED"),
    "POLLING": ("EVIDENCE_PENDING", "RECONCILE_REQUIRED", "FAILED", "CANCELLED"),
    "EVIDENCE_PENDING": ("COMPLETED", "RECONCILE_REQUIRED", "FAILED", "CANCELLED"),
}
_QUEUE_EDGES = {
    "QUEUED": ("RESERVED", "CANCELLED"),
    "RESERVED": ("QUEUED", "PROCESSING", "RECONCILE_REQUIRED", "FAILED", "CANCELLED"),
    "PROCESSING": ("RECONCILE_REQUIRED", "COMPLETED", "FAILED", "CANCELLED"),
    "RECONCILE_REQUIRED": ("PROCESSING", "QUEUED", "COMPLETED", "FAILED", "CANCELLED"),
}
_POLICY = "ops_center_policies"
_JOBS = "ops_durable_jobs"
_QUEUE = "ops_correlation_queue"
_MUTABLE = (_POLICY, _JOBS, _QUEUE)
_INITIAL = (_JOBS, _QUEUE)
_TERMINAL = "OLD.status IN ('COMPLETED', 'FAILED', 'CANCELLED')"
_FROZEN_JOB = (
    "source_branch", "source_ref", "source_attempt_key", "attempt_no", "retry_of_job_id",
    "action", "operation_kind", "target_ref", "plan_revision", "plan_hash", "manifest_json",
    "send_cap", "scope_key",
)


def _trigger(table: str, suffix: str, action: str, *, reject: tuple[str, ...] = ()) -> None:
    when = "WHEN " + " OR ".join(f"({condition})" for condition in reject) if reject else ""
    op.execute(f"""
        CREATE TRIGGER tr_{table}_{suffix}
        BEFORE {action} ON {table}
        {when}
        BEGIN
            SELECT RAISE(ABORT, '{table}: {suffix}');
        END
    """)


def _changed(*columns: str) -> str:
    return " OR ".join(f"OLD.{column} IS NOT NEW.{column}" for column in columns)


def _invalid_edge(edges: dict[str, tuple[str, ...]]) -> str:
    allowed = " OR ".join(
        f"(OLD.status = '{source}' AND NEW.status IN ({', '.join(repr(state) for state in targets)}))"
        for source, targets in edges.items()
    )
    return f"NEW.status <> OLD.status AND NOT ({allowed})"


def _create_triggers() -> None:
    for table in _INDEXES:
        _trigger(table, "no_delete", "DELETE")
        if table not in _MUTABLE:
            _trigger(table, "no_update", "UPDATE")

    _trigger(_JOBS, "initial", "INSERT", reject=(
        "NEW.revision <> 1 OR NEW.status <> 'QUEUED'",
        "NEW.owner_token IS NOT NULL OR NEW.reserved_at IS NOT NULL OR NEW.lease_expires_at IS NOT NULL",
        "NEW.post_intent_at IS NOT NULL OR NEW.sends_used <> 0 OR NEW.receipt_ref IS NOT NULL",
        "NEW.terminal_at IS NOT NULL",
    ))
    _trigger(_QUEUE, "initial", "INSERT", reject=(
        "NEW.revision <> 1 OR NEW.status <> 'QUEUED' OR NEW.holds_slot <> 0 OR NEW.job_id IS NOT NULL",
        "NEW.settlement_json IS NOT NULL OR NEW.closed_at IS NOT NULL",
    ))

    common = ("NEW.revision <> OLD.revision + 1", "NEW.updated_at < OLD.updated_at")
    _trigger(_POLICY, "update_guard", "UPDATE", reject=(
        _changed("id", "account_id", "created_at"), *common,
    ))
    _trigger(_JOBS, "update_guard", "UPDATE", reject=(
        _changed("id", "account_id", "region", "created_at", *_FROZEN_JOB),
        *common, _TERMINAL, _invalid_edge(_JOB_EDGES),
        "OLD.osmosis_job_id IS NOT NULL AND OLD.osmosis_job_id IS NOT NEW.osmosis_job_id",
        "OLD.post_intent_at IS NOT NULL AND (" + _changed("post_intent_at", "reserved_at") + ")",
        "OLD.post_intent_at IS NULL AND NEW.post_intent_at IS NOT NULL AND NEW.status <> 'POSTING'",
        "OLD.receipt_ref IS NOT NULL AND (" + _changed("receipt_ref", "receipt_hash", "receipt_at") + ")",
        "NEW.sends_used < OLD.sends_used",
        # The service verifies reauthorization and records the previous binding in audit.
        "OLD.confirmation_id IS NOT NULL AND NEW.confirmation_id IS NULL",
        "NEW.status = OLD.status AND NEW.state_changed_at IS NOT OLD.state_changed_at",
        "NEW.state_changed_at < OLD.state_changed_at",
        "OLD.status = 'RESERVED' AND NEW.status = 'EVIDENCE_PENDING' AND OLD.operation_kind <> 'LOCAL'",
        "NEW.status = 'QUEUED' AND NEW.owner_token IS NOT NULL",
    ))
    _trigger(_QUEUE, "update_guard", "UPDATE", reject=(
        _changed("id", "account_id", "region", "created_at", "enqueue_seq",
                 "alpha_id", "check_kind", "priority", "subject_json"),
        *common, _TERMINAL, _invalid_edge(_QUEUE_EDGES),
        "OLD.retry_not_before IS NOT NULL AND "
        "(NEW.retry_not_before IS NULL OR NEW.retry_not_before < OLD.retry_not_before)",
    ))


def _check_foreign_keys(bind) -> None:
    violations = bind.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"Spec 027 foreign key check failed: {violations!r}")


def upgrade() -> None:
    op.create_table(
        "ops_center_policies",
        sa.Column("id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("dsr_threshold", sa.Float(), nullable=False, server_default=sa.text("0.95")),
        sa.Column("pbo_threshold", sa.Float(), nullable=False, server_default=sa.text("0.30")),
        sa.Column("cscv_blocks", sa.Integer(), nullable=False, server_default=sa.text("8")),
        sa.Column("n_splits", sa.Integer(), nullable=False, server_default=sa.text("5")),
        sa.Column("purge", sa.Integer(), nullable=False, server_default=sa.text("10")),
        sa.Column("embargo", sa.Integer(), nullable=False, server_default=sa.text("5")),
        sa.Column("mcp_osmosis_preview", sa.Boolean(create_constraint=False), nullable=False, server_default=sa.text("0")),
        sa.Column("mcp_queue_enqueue", sa.Boolean(create_constraint=False), nullable=False, server_default=sa.text("0")),
        *_ops_domain("ops_center_policies", _OPS_TEXT, "id"),
        *_ops_domain("ops_center_policies", _OPS_ACCOUNT, "account_id"),
        *_ops_domain("ops_center_policies", _OPS_UTC, "created_at", "updated_at"),
        *_ops_domain("ops_center_policies", "typeof({x}) = 'integer' AND {x} >= 0", "revision"),
        *_ops_domain(
            "ops_center_policies", _OPS_FINITE + " AND {x} >= 0 AND {x} <= 1",
            "dsr_threshold", "pbo_threshold",
        ),
        *_ops_domain("ops_center_policies", "typeof({x}) = 'integer' AND {x} >= 2 AND {x} <= 32", "cscv_blocks"),
        *_ops_domain("ops_center_policies", "typeof({x}) = 'integer' AND {x} >= 2 AND {x} <= 100", "n_splits"),
        *_ops_domain(
            "ops_center_policies", "typeof({x}) = 'integer' AND {x} >= 0 AND {x} <= 100000",
            "purge", "embargo",
        ),
        *_ops_domain("ops_center_policies", _OPS_BOOL, "mcp_osmosis_preview", "mcp_queue_enqueue"),
        *_ops_checks(
            "ops_center_policies",
            cscv_even="cscv_blocks % 2 = 0",
            time_order="updated_at >= created_at",
        ),
        sa.UniqueConstraint("account_id", name="uq_ops_center_policies_account"),
    )

    op.create_table(
        "ops_durable_jobs",
        sa.Column("id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("source_branch", sa.Text(), nullable=False),
        sa.Column("source_ref", sa.Text(), nullable=False),
        sa.Column("source_attempt_key", sa.Text(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("retry_of_job_id", sa.Text(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target_ref", sa.Text(), nullable=False),
        sa.Column("plan_revision", sa.Integer(), nullable=False),
        sa.Column("plan_hash", sa.Text(), nullable=False),
        sa.Column("manifest_json", sa.Text(), nullable=False),
        sa.Column("operation_kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("state_changed_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("confirmation_id", sa.Text(), nullable=True),
        sa.Column("confirmation_hash", sa.Text(), nullable=True),
        sa.Column("confirmation_json", sa.Text(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("confirm_expires_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("send_cap", sa.Integer(), nullable=False),
        sa.Column("sends_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("owner_token", sa.Text(), nullable=True),
        sa.Column("reserved_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("post_intent_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("receipt_ref", sa.Text(), nullable=True),
        sa.Column("receipt_hash", sa.Text(), nullable=True),
        sa.Column("receipt_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("scope_key", sa.Text(), nullable=True),
        sa.Column("osmosis_job_id", sa.Text(), nullable=True),
        sa.Column("checkpoint_json", sa.Text(), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("stop_reason", sa.Text(), nullable=True),
        sa.Column("terminal_at", sa.DateTime(timezone=False), nullable=True),
        *_ops_domain(
            "ops_durable_jobs", _OPS_TEXT,
            "id", "source_ref", "source_attempt_key", "action", "target_ref",
        ),
        *_ops_domain("ops_durable_jobs", _OPS_ACCOUNT, "account_id"),
        *_ops_domain("ops_durable_jobs", _OPS_SCOPE, "region"),
        *_ops_domain("ops_durable_jobs", _OPS_UTC, "created_at", "updated_at", "state_changed_at"),
        *_ops_domain(
            "ops_durable_jobs", "{x} IN ('MEMETIC', 'EVOLUTION', 'HEURISTICS', 'OSMOSIS', 'SUBMISSION_HUB', 'RESCUE_TUNER')",
            "source_branch",
        ),
        *_ops_domain("ops_durable_jobs", "typeof({x}) = 'integer' AND {x} >= 1", "attempt_no", "revision"),
        *_ops_domain(
            "ops_durable_jobs", _OPS_TEXT,
            "retry_of_job_id",
            "confirmation_id",
            "owner_token",
            "receipt_ref",
            "scope_key",
            "osmosis_job_id",
            "stop_reason",
            nullable=True,
        ),
        *_ops_domain("ops_durable_jobs", "typeof({x}) = 'integer' AND {x} >= 0", "plan_revision"),
        *_ops_domain("ops_durable_jobs", _OPS_HASH, "plan_hash"),
        *_ops_domain("ops_durable_jobs", _OPS_OBJECT, "manifest_json", "checkpoint_json", "evidence_json"),
        *_ops_domain("ops_durable_jobs", "{x} IN ('LOCAL', 'BRAIN')", "operation_kind"),
        *_ops_domain(
            "ops_durable_jobs", (
                "{x} IN ('QUEUED', 'RESERVED', 'POSTING', 'RECEIPT_KNOWN', 'RECONCILE_REQUIRED', 'POLLING', "
                "'EVIDENCE_PENDING', 'COMPLETED', 'FAILED', 'CANCELLED')"
            ),
            "status",
        ),
        *_ops_domain("ops_durable_jobs", _OPS_HASH, "confirmation_hash", "receipt_hash", nullable=True),
        *_ops_domain("ops_durable_jobs", _OPS_OBJECT, "confirmation_json", nullable=True),
        *_ops_domain(
            "ops_durable_jobs", _OPS_UTC,
            "confirmed_at",
            "confirm_expires_at",
            "reserved_at",
            "lease_expires_at",
            "post_intent_at",
            "receipt_at",
            "terminal_at",
            nullable=True,
        ),
        *_ops_domain(
            "ops_durable_jobs", "typeof({x}) = 'integer' AND {x} >= 0 AND {x} <= 1",
            "send_cap", "sends_used",
        ),
        *_ops_checks(
            "ops_durable_jobs",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_ops_durable_jobs_scope_id"),
        _ops_fk("fk_ops_durable_jobs_policy", ("account_id",), "ops_center_policies"),
        _ops_scope_fk("ops_durable_jobs", "retry_of_job_id", "ops_durable_jobs"),
        _ops_fk(
            "fk_ops_durable_jobs_osmosis_job",
            ("account_id", "scope_key", "osmosis_job_id"),
            "osmosis_apply_jobs",
            ("account_id", "scope_key", "id"),
        ),
    )

    op.create_table(
        "ops_correlation_queue",
        sa.Column("enqueue_seq", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=False),
        sa.Column("check_kind", sa.Text(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("holds_slot", sa.Boolean(create_constraint=False), nullable=False, server_default=sa.text("0")),
        sa.Column("job_id", sa.Text(), nullable=True),
        sa.Column("retry_not_before", sa.DateTime(timezone=False), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("subject_json", sa.Text(), nullable=False),
        sa.Column("settlement_json", sa.Text(), nullable=True),
        *_ops_domain("ops_correlation_queue", "{x} > 0", "enqueue_seq"),
        *_ops_domain("ops_correlation_queue", _OPS_TEXT, "id", "alpha_id"),
        *_ops_domain("ops_correlation_queue", _OPS_ACCOUNT, "account_id"),
        *_ops_domain("ops_correlation_queue", _OPS_REGION, "region"),
        *_ops_domain("ops_correlation_queue", _OPS_UTC, "created_at", "updated_at"),
        *_ops_domain("ops_correlation_queue", "{x} IN ('PRODUCTION', 'SELF', 'PP')", "check_kind"),
        *_ops_domain("ops_correlation_queue", "typeof({x}) = 'integer' AND {x} >= 0 AND {x} <= 2", "priority"),
        *_ops_domain("ops_correlation_queue", "typeof({x}) = 'integer' AND {x} >= 1", "revision"),
        *_ops_domain(
            "ops_correlation_queue", (
                "{x} IN ('QUEUED', 'RESERVED', 'PROCESSING', 'RECONCILE_REQUIRED', 'COMPLETED', 'FAILED', "
                "'CANCELLED')"
            ),
            "status",
        ),
        *_ops_domain("ops_correlation_queue", _OPS_BOOL, "holds_slot"),
        *_ops_domain("ops_correlation_queue", _OPS_TEXT, "job_id", nullable=True),
        *_ops_domain("ops_correlation_queue", _OPS_UTC, "retry_not_before", "closed_at", nullable=True),
        *_ops_domain("ops_correlation_queue", _OPS_OBJECT, "subject_json"),
        *_ops_domain("ops_correlation_queue", _OPS_OBJECT, "settlement_json", nullable=True),
        *_ops_checks(
            "ops_correlation_queue",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_ops_correlation_queue_scope_id"),
        sa.UniqueConstraint("id", name="uq_ops_correlation_queue_id"),
        _ops_fk("fk_ops_correlation_queue_policy", ("account_id",), "ops_center_policies"),
        _ops_scope_fk("ops_correlation_queue", "job_id", "ops_durable_jobs"),
        sqlite_autoincrement=True,
    )

    op.create_table(
        "ops_overfit_reports",
        sa.Column("id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("campaign_ref", sa.Text(), nullable=False),
        sa.Column("alpha_id", sa.Text(), nullable=True),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("period_from", sa.DateTime(timezone=False), nullable=False),
        sa.Column("period_to", sa.DateTime(timezone=False), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("method_version", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("input_json", sa.Text(), nullable=False),
        sa.Column("results_json", sa.Text(), nullable=False),
        *_ops_domain("ops_overfit_reports", _OPS_TEXT, "id", "campaign_ref", "method_version"),
        *_ops_domain("ops_overfit_reports", _OPS_ACCOUNT, "account_id"),
        *_ops_domain("ops_overfit_reports", _OPS_REGION, "region"),
        *_ops_domain("ops_overfit_reports", _OPS_UTC, "created_at", "as_of", "period_from", "period_to"),
        *_ops_domain("ops_overfit_reports", _OPS_TEXT, "alpha_id", nullable=True),
        *_ops_domain("ops_overfit_reports", "typeof({x}) = 'integer' AND {x} >= 0", "policy_revision"),
        *_ops_domain("ops_overfit_reports", _OPS_HASH, "input_hash"),
        *_ops_domain("ops_overfit_reports", "{x} IN ('COMPLETE', 'INCOMPLETE')", "status"),
        *_ops_domain("ops_overfit_reports", _OPS_OBJECT, "input_json", "results_json"),
        *_ops_checks(
            "ops_overfit_reports",
            period="period_from < period_to AND period_to <= as_of",
        ),
        sa.UniqueConstraint("account_id", "region", "id", name="uq_ops_overfit_reports_scope_id"),
        _ops_fk("fk_ops_overfit_reports_policy", ("account_id",), "ops_center_policies"),
    )

    op.create_table(
        "ops_playbook_snapshots",
        sa.Column("id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("rules_version", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=True),
        sa.Column("previous_id", sa.Text(), nullable=True),
        sa.Column("previous_version", sa.Integer(), nullable=True),
        sa.Column("period_from", sa.DateTime(timezone=False), nullable=True),
        sa.Column("period_to", sa.DateTime(timezone=False), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("input_json", sa.Text(), nullable=False),
        sa.Column("results_json", sa.Text(), nullable=False),
        *_ops_domain("ops_playbook_snapshots", _OPS_TEXT, "id", "rules_version"),
        *_ops_domain("ops_playbook_snapshots", _OPS_ACCOUNT, "account_id"),
        *_ops_domain("ops_playbook_snapshots", _OPS_SCOPE, "region"),
        *_ops_domain("ops_playbook_snapshots", _OPS_UTC, "created_at", "as_of"),
        *_ops_domain("ops_playbook_snapshots", "{x} IN ('DISTILL', 'PLAYBOOK', 'COST_ROI')", "kind"),
        *_ops_domain("ops_playbook_snapshots", "typeof({x}) = 'integer' AND {x} >= 0", "policy_revision"),
        *_ops_domain("ops_playbook_snapshots", _OPS_HASH, "input_hash"),
        *_ops_domain(
            "ops_playbook_snapshots", "typeof({x}) = 'integer' AND {x} >= 1",
            "version", "previous_version", nullable=True,
        ),
        *_ops_domain("ops_playbook_snapshots", _OPS_TEXT, "previous_id", nullable=True),
        *_ops_domain("ops_playbook_snapshots", _OPS_UTC, "period_from", "period_to", nullable=True),
        *_ops_domain("ops_playbook_snapshots", "{x} IN ('COMPLETE', 'INCOMPLETE')", "status"),
        *_ops_domain("ops_playbook_snapshots", _OPS_OBJECT, "input_json", "results_json"),
        *_ops_checks(
            "ops_playbook_snapshots",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_ops_playbook_snapshots_scope_id"),
        sa.UniqueConstraint("account_id", "region", "id", "version", name="uq_ops_playbook_scope_id_version"),
        _ops_fk("fk_ops_playbook_snapshots_policy", ("account_id",), "ops_center_policies"),
        _ops_fk(
            "fk_ops_playbook_previous",
            ("account_id", "region", "previous_id", "previous_version"),
            "ops_playbook_snapshots",
            ("account_id", "region", "id", "version"),
        ),
    )

    op.create_table(
        "ops_spc_previews",
        sa.Column("id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("entry_id", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=False), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("source_json", sa.Text(), nullable=False),
        sa.Column("before_weight", sa.Float(), nullable=True),
        sa.Column("target_weight", sa.Float(), nullable=True),
        sa.Column("minimum_weight", sa.Float(), nullable=True),
        sa.Column("maximum_weight", sa.Float(), nullable=True),
        sa.Column("unit", sa.Text(), nullable=True),
        sa.Column("withdrawal_intent", sa.Boolean(create_constraint=False), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reasons_json", sa.Text(), nullable=False),
        *_ops_domain("ops_spc_previews", _OPS_TEXT, "id", "entry_id"),
        *_ops_domain("ops_spc_previews", _OPS_ACCOUNT, "account_id"),
        *_ops_domain("ops_spc_previews", _OPS_REGION, "region"),
        *_ops_domain("ops_spc_previews", _OPS_UTC, "created_at", "as_of"),
        *_ops_domain("ops_spc_previews", _OPS_HASH, "input_hash"),
        *_ops_domain("ops_spc_previews", "typeof({x}) = 'integer' AND {x} >= 0", "policy_revision"),
        *_ops_domain("ops_spc_previews", _OPS_OBJECT, "source_json"),
        *_ops_domain(
            "ops_spc_previews", _OPS_FINITE,
            "before_weight", "target_weight", "minimum_weight", "maximum_weight", nullable=True,
        ),
        *_ops_domain("ops_spc_previews", _OPS_TEXT, "unit", nullable=True),
        *_ops_domain("ops_spc_previews", _OPS_BOOL, "withdrawal_intent"),
        *_ops_domain("ops_spc_previews", "{x} IN ('VALID', 'INVALID', 'INCOMPLETE')", "status"),
        *_ops_domain("ops_spc_previews", _OPS_ARRAY, "reasons_json"),
        *_ops_checks(
            "ops_spc_previews",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_ops_spc_previews_scope_id"),
        _ops_fk("fk_ops_spc_previews_policy", ("account_id",), "ops_center_policies"),
    )

    op.create_table(
        "ops_center_audit_events",
        sa.Column("ingest_seq", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Text(), nullable=True),
        sa.Column("region", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=True),
        sa.Column("queue_id", sa.Text(), nullable=True),
        sa.Column("overfit_id", sa.Text(), nullable=True),
        sa.Column("knowledge_id", sa.Text(), nullable=True),
        sa.Column("spc_id", sa.Text(), nullable=True),
        sa.Column("corrected_event_id", sa.Text(), nullable=True),
        sa.Column("alpha_id", sa.Text(), nullable=True),
        sa.Column("osmosis_scope_key", sa.Text(), nullable=True),
        sa.Column("osmosis_plan_ref", sa.Text(), nullable=True),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("request_hash", sa.Text(), nullable=True),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_json", sa.Text(), nullable=True),
        *_ops_domain("ops_center_audit_events", "{x} > 0", "ingest_seq"),
        *_ops_domain("ops_center_audit_events", _OPS_TEXT, "id", "actor_id", "reason"),
        *_ops_domain("ops_center_audit_events", _OPS_ACCOUNT, "account_id", nullable=True),
        *_ops_domain("ops_center_audit_events", _OPS_SCOPE, "region", nullable=True),
        *_ops_domain("ops_center_audit_events", _OPS_UTC, "occurred_at"),
        *_ops_domain(
            "ops_center_audit_events", "{x} IN ('UI', 'HTTP_MCP', 'STDIO_MCP', 'SERVICE', 'WORKER')",
            "channel",
        ),
        *_ops_domain(
            "ops_center_audit_events", (
                "{x} IN ('POLICY_CHANGED', 'JOB_TRANSITION', 'CORRELATION_REQUESTED', 'CORRELATION_STATE', "
                "'CORRELATION_THROTTLE', 'OVERFIT_EVALUATED', 'DISTILLED', 'PLAYBOOK_PUBLISHED', "
                "'COST_ROI_RECORDED', 'OSMOSIS_ORDER_PREVIEW', 'SPC_PREVIEW', 'MCP_CALL', 'COMMAND_CALL', "
                "'CORRECTION')"
            ),
            "event_type",
        ),
        *_ops_domain(
            "ops_center_audit_events", (
                "{x} IN ('OK', 'QUEUED', 'RESERVED', 'POSTING', 'RECEIPT_KNOWN', 'RECONCILE_REQUIRED', "
                "'POLLING', 'EVIDENCE_PENDING', 'COMPLETED', 'FAILED', 'CANCELLED', 'PROCESSING', 'WAITING', "
                "'HOLD', 'CLEARED', 'COMPLETE', 'INCOMPLETE', 'VALID', 'INVALID', 'DENIED', 'ERROR', "
                "'REPLAY', 'CONFLICT')"
            ),
            "status",
        ),
        *_ops_domain(
            "ops_center_audit_events", _OPS_TEXT,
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
        *_ops_domain("ops_center_audit_events", _OPS_OBJECT, "evidence_json"),
        *_ops_domain(
            "ops_center_audit_events", "typeof({x}) = 'integer' AND {x} >= 0",
            "latency_ms", nullable=True,
        ),
        *_ops_domain("ops_center_audit_events", _OPS_HASH, "request_hash", nullable=True),
        *_ops_domain(
            "ops_center_audit_events", "typeof({x}) = 'integer' AND {x} >= 200 AND {x} <= 299",
            "response_status", nullable=True,
        ),
        *_ops_domain("ops_center_audit_events", _OPS_OBJECT, "response_json", nullable=True),
        *_ops_checks(
            "ops_center_audit_events",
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
        sa.UniqueConstraint("account_id", "region", "id", name="uq_ops_center_audit_events_scope_id"),
        sa.UniqueConstraint("id", name="uq_ops_center_audit_events_id"),
        _ops_fk("fk_ops_center_audit_events_policy", ("account_id",), "ops_center_policies"),
        _ops_scope_fk("ops_center_audit_events", "job_id", "ops_durable_jobs"),
        _ops_scope_fk("ops_center_audit_events", "queue_id", "ops_correlation_queue"),
        _ops_scope_fk("ops_center_audit_events", "overfit_id", "ops_overfit_reports"),
        _ops_scope_fk("ops_center_audit_events", "knowledge_id", "ops_playbook_snapshots"),
        _ops_scope_fk("ops_center_audit_events", "spc_id", "ops_spc_previews"),
        _ops_scope_fk("ops_center_audit_events", "corrected_event_id", "ops_center_audit_events"),
        sqlite_autoincrement=True,
    )

    for table, indexes in _INDEXES.items():
        for name, columns, *predicate in indexes:
            options = {"sqlite_where": sa.text(predicate[0])} if predicate else {}
            op.create_index(
                name, table, [sa.text(column) if " " in column else column for column in columns],
                unique=name.startswith("uq_"), **options,
            )

    _create_triggers()
    if op.get_context().as_sql:
        op.execute("PRAGMA foreign_key_check")
    else:
        _check_foreign_keys(op.get_bind())


def _drop_schema() -> None:
    for table, indexes in reversed(_INDEXES.items()):
        if table in _MUTABLE:
            op.execute(f"DROP TRIGGER tr_{table}_update_guard")
            if table in _INITIAL:
                op.execute(f"DROP TRIGGER tr_{table}_initial")
        else:
            op.execute(f"DROP TRIGGER tr_{table}_no_update")
        op.execute(f"DROP TRIGGER tr_{table}_no_delete")
        for name, *_ in reversed(indexes):
            op.drop_index(name, table_name=table)
        op.drop_table(table)


def downgrade() -> None:
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError("Spec 027 downgrade requires a live SQLite connection to verify its guards.")

    # Disable FKs outside a transaction so populated self-references can be removed.
    # Take the write lock before inspecting state and roll back all DDL on failure.
    with context.autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                _check_foreign_keys(bind)
                blocked = bind.exec_driver_sql("""
                    SELECT EXISTS (
                        SELECT 1 FROM ops_durable_jobs
                        WHERE owner_token IS NOT NULL OR (
                            operation_kind = 'BRAIN' AND status IN (
                                'RESERVED', 'POSTING', 'RECEIPT_KNOWN', 'POLLING',
                                'RECONCILE_REQUIRED', 'EVIDENCE_PENDING'
                            )
                        )
                    ) OR EXISTS (
                        SELECT 1 FROM ops_correlation_queue WHERE holds_slot = 1
                    )
                """).scalar_one()
                if blocked:
                    raise RuntimeError("Spec 027 downgrade blocked by active dispatch or unresolved correlation slot.")
                _drop_schema()
                _check_foreign_keys(bind)
                bind.exec_driver_sql("COMMIT")
            except BaseException:
                bind.exec_driver_sql("ROLLBACK")
                raise
        finally:
            bind.exec_driver_sql("PRAGMA foreign_keys=ON")
