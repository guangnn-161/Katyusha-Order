"""Compatibility marker for the removed experimental Osmosis branch.

Some v2.3.6 local databases were already stamped with this revision before that feature was removed.
The marker intentionally changes no tables; v2.3.7 migration 20260922_08 replaces any legacy Osmosis-owned tables.
"""
from alembic import op

revision = "20260920_07"
down_revision = "20260919_06"
branch_labels = None
depends_on = None

def upgrade():
    pass

def downgrade():
    pass
