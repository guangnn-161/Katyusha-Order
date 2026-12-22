"""Add ACE experimental intelligence kernel tables.

This first migration deliberately uses the application's SQLAlchemy table definitions with
`checkfirst=True`: ACE is a local application that already shipped pre-Alembic databases, so the
migration must safely adopt both old databases and fresh installs without trying to recreate the
legacy tables.
"""
from alembic import op
from app.db.base import Base
from app.db import models  # noqa: F401

revision="20260917_01"
down_revision=None
branch_labels=None
depends_on=None

TABLES=[
    "experiments","candidates","candidate_lineage","configurations","trials","trial_metrics","evidence",
    "optimizer_runs","proposal_events","candidate_features","model_runs","audit_events","job_runs","job_events","evaluation_leases",
]

def upgrade():
    bind=op.get_bind()
    for name in TABLES:
        Base.metadata.tables[name].create(bind=bind,checkfirst=True)

def downgrade():
    bind=op.get_bind()
    for name in reversed(TABLES):
        Base.metadata.tables[name].drop(bind=bind,checkfirst=True)
