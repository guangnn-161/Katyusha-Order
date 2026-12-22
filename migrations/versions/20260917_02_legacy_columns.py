"""Adopt legacy ACE columns into Alembic-managed schema history.

Older local databases may already have the legacy tables but lack columns added after their
initial creation.  This revision is intentionally idempotent so it safely upgrades both those
files and databases already patched by the pre-Alembic startup code.
"""
from alembic import op
import sqlalchemy as sa

revision="20260917_02"
down_revision="20260917_01"
branch_labels=None
depends_on=None

COLUMNS={
    "sim_results":[
        sa.Column("margin",sa.Float(),nullable=True),
        sa.Column("drawdown",sa.Float(),nullable=True),
        sa.Column("test_period",sa.String(),server_default="P0Y0M0D",nullable=False),
        sa.Column("inversion_candidate",sa.Boolean(),server_default=sa.text("0"),nullable=False),
        sa.Column("evidence_json",sa.Text(),server_default="{}",nullable=False),
        sa.Column("metrics_json",sa.Text(),server_default="{}",nullable=False),
        sa.Column("transfer_study_id",sa.Integer(),server_default=sa.text("0"),nullable=False),
    ],
    "catalog_field_availability":[sa.Column("date_coverage",sa.Float(),server_default=sa.text("0"),nullable=False)],
}

def upgrade():
    bind=op.get_bind();insp=sa.inspect(bind)
    tables=set(insp.get_table_names())
    for table,cols in COLUMNS.items():
        if table not in tables:continue
        have={c["name"] for c in insp.get_columns(table)}
        with op.batch_alter_table(table) as batch:
            for col in cols:
                if col.name not in have:batch.add_column(col)

def downgrade():
    # Local research databases are deliberately forward-safe. Removing these compatibility
    # columns would destroy evidence, so downgrade is non-destructive.
    pass
