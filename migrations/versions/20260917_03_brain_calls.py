"""Add privacy-preserving BRAIN call observability."""
from alembic import op
import sqlalchemy as sa

revision="20260917_03"
down_revision="20260917_02"
branch_labels=None
depends_on=None


def upgrade():
    bind=op.get_bind(); insp=sa.inspect(bind)
    if "brain_calls" in set(insp.get_table_names()):
        return
    op.create_table(
        "brain_calls",
        sa.Column("id",sa.Integer(),primary_key=True),
        sa.Column("call_id",sa.String(),nullable=False),
        sa.Column("trace_id",sa.String(),server_default="",nullable=False),
        sa.Column("operation",sa.String(),server_default="",nullable=False),
        sa.Column("status",sa.String(),server_default="running",nullable=False),
        sa.Column("attempts",sa.Integer(),server_default=sa.text("0"),nullable=False),
        sa.Column("duration_ms",sa.Float(),server_default=sa.text("0"),nullable=False),
        sa.Column("error_class",sa.String(),server_default="",nullable=False),
        sa.Column("error_summary",sa.Text(),server_default="",nullable=False),
        sa.Column("created_at",sa.Float(),nullable=False),
        sa.UniqueConstraint("call_id",name="uq_brain_calls_call_id"),
    )
    for name,col in [
        ("ix_brain_calls_call_id","call_id"),("ix_brain_calls_trace_id","trace_id"),
        ("ix_brain_calls_operation","operation"),("ix_brain_calls_status","status"),
        ("ix_brain_calls_error_class","error_class"),("ix_brain_calls_created_at","created_at")]:
        op.create_index(name,"brain_calls",[col],unique=False)


def downgrade():
    op.drop_table("brain_calls")
