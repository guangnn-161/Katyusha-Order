"""No-Osmosis compatibility marker.

This build intentionally ships no Osmosis allocator service/UI/schema model.  The revision id is
retained so existing ACE databases at 20260920_07/20260922_08 can advance through the common
migration chain without destructive schema operations.  Existing Osmosis-owned tables, if any,
are left inert and untouched.
"""

revision = "20260922_08"
down_revision = "20260920_07"
branch_labels = None
depends_on = None

def upgrade():
    pass

def downgrade():
    pass
