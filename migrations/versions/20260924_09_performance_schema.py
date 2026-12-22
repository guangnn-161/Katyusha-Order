"""v2.3.20 database performance/index and legacy-schema reliability pass.

The revision is intentionally idempotent because ACE users often carry one SQLite file through
many source releases.  It repairs known missing legacy columns and adds composite indexes matching
actual hot query shapes used by simulation, catalog, jobs and My Alphas.
"""
from alembic import op
import sqlalchemy as sa

revision = "20260924_09"
down_revision = "20260922_08"
branch_labels = None
depends_on = None

LEGACY_SIM_COLUMNS = [
    sa.Column("margin", sa.Float(), nullable=True),
    sa.Column("drawdown", sa.Float(), nullable=True),
    sa.Column("test_period", sa.String(), server_default="P0Y0M0D", nullable=False),
    sa.Column("inversion_candidate", sa.Boolean(), server_default=sa.text("0"), nullable=False),
    sa.Column("evidence_json", sa.Text(), server_default="{}", nullable=False),
    sa.Column("metrics_json", sa.Text(), server_default="{}", nullable=False),
    sa.Column("transfer_study_id", sa.Integer(), server_default=sa.text("0"), nullable=False),
]

INDEXES = [
    ("ix_sim_results_alpha_created", "sim_results", ["alpha_id", "created_at"]),
    ("ix_sim_results_region_delay_created", "sim_results", ["region", "delay", "created_at"]),
    ("ix_sim_results_passed_fitness_created", "sim_results", ["passed_gate", "fitness", "created_at"]),
    ("ix_account_alpha_scope_status", "account_alpha_snapshots", ["region", "delay", "status", "created_at"]),
    ("ix_account_alpha_fetched", "account_alpha_snapshots", ["fetched_at"]),
    ("ix_trials_candidate_status_updated", "trials", ["candidate_fingerprint", "status", "updated_at"]),
    ("ix_trials_status_updated", "trials", ["status", "updated_at"]),
    ("ix_trials_alpha_status_updated", "trials", ["alpha_id", "status", "updated_at"]),
    ("ix_fields_dataset_scope", "fields", ["dataset_id", "region", "delay"]),
    ("ix_dataset_availability_scope", "catalog_dataset_availability", ["instrument", "region", "delay", "universe", "available", "dataset_id"]),
    ("ix_field_availability_scope", "catalog_field_availability", ["instrument", "region", "delay", "universe", "available", "field_id"]),
    ("ix_catalog_sync_task_run_status_kind", "catalog_sync_tasks", ["run_id", "status", "kind"]),
    ("ix_job_runs_status_kind_updated", "job_runs", ["status", "kind", "updated_at"]),
    ("ix_job_events_job_seq", "job_events", ["job_id", "seq"]),
]


def _existing_indexes(insp, table):
    return {str(x.get("name") or "") for x in insp.get_indexes(table)}


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "sim_results" in tables:
        have = {c["name"] for c in insp.get_columns("sim_results")}
        with op.batch_alter_table("sim_results") as batch:
            for col in LEGACY_SIM_COLUMNS:
                if col.name not in have:
                    batch.add_column(col)
        # batch_alter_table can recreate SQLite tables; refresh inspector afterwards.
        insp = sa.inspect(bind)
        tables = set(insp.get_table_names())

    for name, table, columns in INDEXES:
        if table not in tables:
            continue
        # Old ACE databases can contain a partial legacy table whose Alembic stamp advanced
        # before every modern column existed.  Never let a performance-only index prevent schema
        # migration: create it only when all indexed columns are actually present.
        have_columns={str(c.get("name") or "") for c in insp.get_columns(table)}
        if not set(columns).issubset(have_columns):
            continue
        existing = _existing_indexes(insp, table)
        if name not in existing:
            op.create_index(name, table, columns, unique=False)
            insp = sa.inspect(bind)

    # SQLite 3.46+ uses a bounded temporary analysis limit automatically. Older SQLite versions
    # simply ignore unsupported optimize details safely.
    try:
        bind.exec_driver_sql("PRAGMA optimize")
    except Exception:
        pass


def downgrade():
    # Keep compatibility columns. Only performance indexes are safe to remove.
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    for name, table, _columns in reversed(INDEXES):
        if table in tables and name in _existing_indexes(insp, table):
            op.drop_index(name, table_name=table)
