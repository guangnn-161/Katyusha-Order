"""Fence older workers and protect 029 evidence before any downgrade step."""
from alembic import op

revision = "029_campaign_release"
down_revision = "029_campaign_audit"
branch_labels = None
depends_on = None


def upgrade():
    # The new revision makes earlier workers' exact schema check fail closed.
    pass


def downgrade():
    db = op.get_bind()
    # Run before SQLite can drop tables in any earlier downgrade step.
    if (db.exec_driver_sql("SELECT 1 FROM regular_campaigns LIMIT 1").first()
            or db.exec_driver_sql("SELECT 1 FROM ops_durable_jobs WHERE source_branch='STAGED_SIMULATION' LIMIT 1").first()):
        raise RuntimeError("029 downgrade blocked to preserve campaign and job evidence.")
