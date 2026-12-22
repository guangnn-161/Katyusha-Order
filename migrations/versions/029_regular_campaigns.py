"""Persist 029 campaigns and add a scoped Staged source to Ops Center."""
import re

from alembic import op

revision = "029_regular_campaigns"
down_revision = "027_jobcenter_overfit_mcp"
branch_labels = None
depends_on = None


def upgrade():
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError("029 requires a SQLite connection to preserve 027 metadata.")
    from app.regular_campaigns.models import TABLES

    with context.autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
        bind.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        try:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                rebuild_ops_jobs(bind)
                for table in TABLES:
                    table.create(bind, checkfirst=True)
                for operation in ("UPDATE", "DELETE"):
                    bind.exec_driver_sql(f"""
                        CREATE TRIGGER IF NOT EXISTS trg_campaign_events_no_{operation.lower()}
                        BEFORE {operation} ON regular_campaign_events
                        BEGIN SELECT RAISE(ABORT, 'campaign events are append only'); END
                    """)
                if bind.exec_driver_sql("PRAGMA foreign_key_check").all():
                    raise RuntimeError("029 migration produced invalid foreign keys")
                bind.exec_driver_sql("COMMIT")
            except BaseException:
                bind.exec_driver_sql("ROLLBACK")
                raise
        finally:
            bind.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
            bind.exec_driver_sql("PRAGMA foreign_keys=ON")


def rebuild_ops_jobs(bind, *, remove=False):
    ddl = bind.exec_driver_sql("""
        SELECT sql FROM sqlite_master WHERE type='table' AND name='ops_durable_jobs'
    """).scalar_one()
    old = "'SUBMISSION_HUB', 'RESCUE_TUNER')"
    new = "'SUBMISSION_HUB', 'RESCUE_TUNER', 'STAGED_SIMULATION')"
    if (new in ddl) == (not remove):
        return
    match, replacement = (new, old) if remove else (old, new)
    if ddl.count(match) != 1:
        raise RuntimeError("Unexpected 027 source constraint")
    schema_objects = bind.exec_driver_sql("""
        SELECT sql FROM sqlite_master WHERE tbl_name='ops_durable_jobs'
        AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY type, name
    """).scalars().all()
    temp_ddl, replaced = re.subn(
        r'^CREATE TABLE\s+"?ops_durable_jobs"?\s*\(',
        "CREATE TABLE ops_durable_jobs_029 (", ddl, count=1, flags=re.I,
    )
    if replaced != 1:
        raise RuntimeError("Unexpected 027 table schema")
    bind.exec_driver_sql(temp_ddl.replace(match, replacement))
    columns = ", ".join('"' + row[1].replace('"', '""') + '"' for row in
                        bind.exec_driver_sql("PRAGMA table_info('ops_durable_jobs')"))
    bind.exec_driver_sql(f"INSERT INTO ops_durable_jobs_029 ({columns}) SELECT {columns} FROM ops_durable_jobs")
    for select_from, difference_from in (
        ("ops_durable_jobs", "ops_durable_jobs_029"), ("ops_durable_jobs_029", "ops_durable_jobs")
    ):
        if bind.exec_driver_sql(f"SELECT {columns} FROM {select_from} EXCEPT SELECT {columns} FROM {difference_from} LIMIT 1").first():
            raise RuntimeError("027 job row changed during upgrade")
    bind.exec_driver_sql("DROP TABLE ops_durable_jobs")
    bind.exec_driver_sql("ALTER TABLE ops_durable_jobs_029 RENAME TO ops_durable_jobs")
    for statement in schema_objects:
        bind.exec_driver_sql(statement)


def downgrade():
    from app.regular_campaigns.models import TABLES

    context = op.get_context()
    if context.as_sql:
        raise RuntimeError("029 downgrade requires a connection to preserve campaign evidence.")
    with context.autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
        bind.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        try:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                if any(bind.exec_driver_sql(f"SELECT 1 FROM {table.name} LIMIT 1").first() for table in TABLES):
                    raise RuntimeError("029 downgrade blocked to preserve campaign evidence.")
                if bind.exec_driver_sql(
                    "SELECT 1 FROM ops_durable_jobs WHERE source_branch='STAGED_SIMULATION' LIMIT 1"
                ).first():
                    raise RuntimeError("029 downgrade blocked to preserve Staged Simulation jobs.")
                for table in reversed(TABLES):
                    table.drop(bind)
                rebuild_ops_jobs(bind, remove=True)
                if bind.exec_driver_sql("PRAGMA foreign_key_check").all():
                    raise RuntimeError("029 downgrade produced invalid foreign keys.")
                bind.exec_driver_sql("COMMIT")
            except BaseException:
                bind.exec_driver_sql("ROLLBACK")
                raise
        finally:
            bind.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
            bind.exec_driver_sql("PRAGMA foreign_keys=ON")
