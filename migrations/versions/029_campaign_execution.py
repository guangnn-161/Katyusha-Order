
"""Add durable campaign execution state without rewriting prior evidence."""
from alembic import op

revision = "029_campaign_execution"
down_revision = "029_campaign_dossiers"
branch_labels = None
depends_on = None


def _tables():
    from app.regular_campaigns.models import CampaignRun, GroupWork, SimulationBackoff

    return [CampaignRun.__table__, GroupWork.__table__, SimulationBackoff.__table__]


def upgrade():
    for table in _tables():
        table.create(op.get_bind(), checkfirst=True)


def downgrade():
    db = op.get_bind()
    if any(db.exec_driver_sql(f"SELECT 1 FROM {table.name} LIMIT 1").first() for table in _tables()):
        raise RuntimeError("029 downgrade blocked to preserve campaign execution state.")
    for table in reversed(_tables()):
        table.drop(db)
