"""Keep explicit campaign audit archives immutable."""
from alembic import op

revision = "029_campaign_audit"
down_revision = "029_campaign_allocation"
branch_labels = None
depends_on = None


def upgrade():
    from app.regular_campaigns.models import AuditSnapshot

    db = op.get_bind()
    AuditSnapshot.__table__.create(db)
    for action in ("UPDATE", "DELETE"):
        db.exec_driver_sql(f"""
            CREATE TRIGGER trg_regular_audit_{action.lower()}
            BEFORE {action} ON regular_campaign_audit
            BEGIN SELECT RAISE(ABORT, 'Campaign audit snapshots are immutable'); END
        """)


def downgrade():
    from app.regular_campaigns.models import AuditSnapshot

    db = op.get_bind()
    if db.exec_driver_sql("SELECT 1 FROM regular_campaign_audit LIMIT 1").first():
        raise RuntimeError("029 downgrade blocked to preserve campaign audit archives.")
    AuditSnapshot.__table__.drop(db)
