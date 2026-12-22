
"""Add immutable two-arm plans, barriers and versioned comparison reports."""
from alembic import op

revision = "029_campaign_comparison"
down_revision = "029_campaign_execution"
branch_labels = None
depends_on = None


def _tables():
    from app.regular_campaigns.models import ComparisonArm, ComparisonLock, ComparisonReport, ComparisonRound

    return [model.__table__ for model in (ComparisonArm, ComparisonRound, ComparisonLock, ComparisonReport)]


def upgrade():
    db = op.get_bind()
    for table in _tables():
        table.create(db)
        for action in ("UPDATE", "DELETE"):
            db.exec_driver_sql(f"""
                CREATE TRIGGER trg_{table.name}_{action.lower()}
                BEFORE {action} ON {table.name}
                BEGIN SELECT RAISE(ABORT, 'Comparison evidence is immutable'); END
            """)


def downgrade():
    db = op.get_bind()
    if any(db.exec_driver_sql(f"SELECT 1 FROM {table.name} LIMIT 1").first() for table in _tables()):
        raise RuntimeError("029 downgrade blocked to preserve comparison evidence.")
    for table in reversed(_tables()):
        table.drop(db)
