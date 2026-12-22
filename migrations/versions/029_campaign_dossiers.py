"""Add the Regular campaign dossier, native ID bindings and Lab handoffs."""
from alembic import op
from sqlalchemy import inspect

revision = "029_campaign_dossiers"
down_revision = "029_regular_campaigns"
branch_labels = None
depends_on = None


def upgrade():
    from app.regular_campaigns.models import US2_TABLES

    db = op.get_bind()
    if inspect(db).get_table_names() and db.exec_driver_sql("PRAGMA foreign_key_check").all():
        raise RuntimeError("Foreign-key errors must be resolved before upgrading campaign dossiers.")
    for table in US2_TABLES:
        table.create(db, checkfirst=True)
    for action in ("UPDATE", "DELETE"):
        db.exec_driver_sql(f"""
            CREATE TRIGGER IF NOT EXISTS trg_regular_observation_no_{action.lower()}
            BEFORE {action} ON regular_campaign_observations
            BEGIN SELECT RAISE(ABORT, 'Observations are append only'); END
        """)


def downgrade():
    from app.regular_campaigns.models import US2_TABLES

    db = op.get_bind()
    if any(db.exec_driver_sql(f"SELECT 1 FROM {table.name} LIMIT 1").first() for table in US2_TABLES):
        raise RuntimeError("029 downgrade blocked to preserve dossiers and handoffs.")
    for table in reversed(US2_TABLES):
        table.drop(db)
