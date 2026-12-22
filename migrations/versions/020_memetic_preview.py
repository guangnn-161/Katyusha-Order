"""One reserved run per Memetic Regular preview."""
from alembic import op
import sqlalchemy as sa

revision = "020_memetic_preview"
down_revision = "20260924_09"
branch_labels = depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("memetic_previews"):
        op.create_table("memetic_previews",
                        sa.Column("preview_id", sa.String, primary_key=True),
                        sa.Column("owner", sa.String, nullable=False),
                        sa.Column("session_epoch", sa.Integer, nullable=False),
                        sa.Column("engine", sa.String, nullable=False),
                        sa.Column("draft_revision", sa.Integer, nullable=False),
                        sa.Column("digest", sa.String, nullable=False),
                        sa.Column("catalog_revision", sa.String, nullable=False),
                        sa.Column("budget", sa.Text, nullable=False),
                        sa.Column("plan", sa.Text, nullable=False),
                        sa.Column("expires_at", sa.Float, nullable=False),
                        sa.Column("reserved_run_id", sa.String, unique=True),
                        sa.Column("state", sa.String, nullable=False))


def downgrade():
    if sa.inspect(op.get_bind()).has_table("memetic_previews"):
        op.drop_table("memetic_previews")
