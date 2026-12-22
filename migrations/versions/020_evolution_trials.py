"""Add the owner-scoped Evolution ledger without claiming legacy anonymous history."""

from alembic import op
import sqlalchemy as sa

revision = "020_evolution_trials"
down_revision = "020_memetic_draft"
branch_labels = depends_on = None


def upgrade():
    conn = op.get_bind()
    if not sa.inspect(conn).has_table("search_runs"):
        op.create_table(
            "search_runs",
            sa.Column("run_id", sa.Integer, primary_key=True),
            sa.Column("preview_id", sa.String, nullable=False, unique=True),
            *(
                sa.Column(k, sa.String, nullable=False, index=k in ("owner", "job_id"))
                for k in ("owner", "kind", "digest", "status", "command", "job_id")
            ),
            *(
                sa.Column(k, sa.Text, nullable=False)
                for k in ("protocol_json", "checkpoint_json")
            ),
            *(sa.Column(k, sa.Integer, nullable=False) for k in ("seed", "budget")),
            *(
                sa.Column(k, sa.Float, nullable=False)
                for k in ("created_at", "updated_at")
            ),
        )
    if not sa.inspect(conn).has_table("search_trials"):
        op.create_table(
            "search_trials",
            sa.Column("id", sa.Integer, primary_key=True),
            *(
                sa.Column(
                    k, sa.String, nullable=False, index=k in ("owner", "fingerprint")
                )
                for k in (
                    "owner",
                    "fingerprint",
                    "phase",
                    "source",
                    "receipt",
                    "status",
                )
            ),
            *(
                sa.Column(k, sa.Integer, nullable=False, index=k == "run_id")
                for k in ("run_id", "ordinal", "generation", "group_id")
            ),
            sa.Column("data_json", sa.Text, nullable=False),
            sa.UniqueConstraint("owner", "run_id", "ordinal"),
            sa.UniqueConstraint("owner", "run_id", "fingerprint"),
        )


def downgrade():
    # Never discard receipts on a binary rollback.
    pass
