"""Preserve immutable Regular allocation decisions at their evidence cutoff."""
from alembic import op

revision = "029_campaign_allocation"
down_revision = "029_campaign_search"
branch_labels = None
depends_on = None


def upgrade():
    from app.regular_campaigns.models import AllocationRound

    db = op.get_bind()
    AllocationRound.__table__.create(db)
    for action in ("UPDATE", "DELETE"):
        db.exec_driver_sql(f"""
            CREATE TRIGGER trg_regular_allocation_rounds_{action.lower()}
            BEFORE {action} ON regular_allocation_rounds
            BEGIN SELECT RAISE(ABORT, 'Campaign allocations are immutable'); END
        """)


def downgrade():
    from app.regular_campaigns.models import AllocationRound

    db = op.get_bind()
    if db.exec_driver_sql("SELECT 1 FROM regular_allocation_rounds LIMIT 1").first():
        raise RuntimeError("029 downgrade blocked to preserve campaign allocation evidence.")
    AllocationRound.__table__.drop(db)
