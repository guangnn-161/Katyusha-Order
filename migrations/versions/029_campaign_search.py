"""Persist immutable Regular development rounds and RNG checkpoints."""
from alembic import op

revision = "029_campaign_search"
down_revision = "029_campaign_comparison"
branch_labels = None
depends_on = None


def upgrade():
    from app.regular_campaigns.models import SearchRound

    db = op.get_bind()
    SearchRound.__table__.create(db)
    for action in ("UPDATE", "DELETE"):
        db.exec_driver_sql(f"""
            CREATE TRIGGER trg_regular_search_rounds_{action.lower()}
            BEFORE {action} ON regular_search_rounds
            BEGIN SELECT RAISE(ABORT, 'Campaign search rounds are immutable'); END
        """)


def downgrade():
    from app.regular_campaigns.models import SearchRound

    db = op.get_bind()
    if db.exec_driver_sql("SELECT 1 FROM regular_search_rounds LIMIT 1").first():
        raise RuntimeError("029 downgrade blocked to preserve campaign search evidence.")
    SearchRound.__table__.drop(db)
