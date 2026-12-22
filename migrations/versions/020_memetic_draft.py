"""Account-scoped, immutable drafts for Regular handoff."""
from alembic import op
import sqlalchemy as sa

revision = "020_memetic_draft"
down_revision = "020_memetic_preview"
branch_labels = depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("memetic_drafts"):
        op.create_table("memetic_drafts",
                        sa.Column("draft_id", sa.String, primary_key=True),
                        sa.Column("previous", sa.String, unique=True),
                        sa.Column("owner", sa.String, nullable=False),
                        sa.Column("revision", sa.Integer, nullable=False),
                        sa.Column("source", sa.String, nullable=False),
                        sa.Column("target", sa.String, nullable=False),
                        *(sa.Column(name, sa.Text, nullable=False) for name in
                          ("parent_ids","market","datasets","fields","expressions","settings","conflicts")))


def downgrade():
    if sa.inspect(op.get_bind()).has_table("memetic_drafts"):
        op.drop_table("memetic_drafts")
