"""Record the BRAIN owner and origin of new native simulation results."""

from alembic import op
import sqlalchemy as sa

revision = "021_alpha_library"
down_revision = "020_evolution_trials"
branch_labels = depends_on = None

_COLUMNS = (
    ("alpha_owner", sa.String(), ""),
    ("alpha_source", sa.String(), ""),
    ("configuration_json", sa.Text(), "{}"),
)


def upgrade():
    inspector = sa.inspect(op.get_bind())
    # On a fresh install Base.metadata creates sim_results after Alembic.
    if not inspector.has_table("sim_results"):
        return
    columns = {item["name"] for item in inspector.get_columns("sim_results")}
    for name, sqltype, default in _COLUMNS:
        if name not in columns:
            op.add_column("sim_results", sa.Column(name, sqltype, nullable=False, server_default=default))
    indexes = {item["name"] for item in inspector.get_indexes("sim_results")}
    if "ix_sim_results_alpha_owner" not in indexes:
        op.create_index("ix_sim_results_alpha_owner", "sim_results", ["alpha_owner"])


def downgrade():
    raise RuntimeError("Owner evidence must be retained")
