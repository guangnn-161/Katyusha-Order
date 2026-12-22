"""Research OS P5: revisioned hypotheses and notebook timeline."""
from alembic import op
import sqlalchemy as sa

revision="20260919_04"
down_revision="20260917_03"
branch_labels=None
depends_on=None


def upgrade():
    bind=op.get_bind(); tables=set(sa.inspect(bind).get_table_names())
    if "hypothesis_revisions" not in tables:
        op.create_table(
            "hypothesis_revisions",
            sa.Column("id",sa.Integer(),primary_key=True),
            sa.Column("hypothesis_id",sa.Integer(),nullable=False),
            sa.Column("revision",sa.Integer(),server_default=sa.text("1"),nullable=False),
            sa.Column("created_at",sa.Float(),nullable=False),
            sa.Column("status",sa.String(),server_default="draft",nullable=False),
            sa.Column("payload_json",sa.Text(),server_default="{}",nullable=False),
            sa.Column("statement",sa.Text(),server_default="",nullable=False),
            sa.Column("rationale",sa.Text(),server_default="",nullable=False),
            sa.Column("falsification",sa.Text(),server_default="",nullable=False),
            sa.Column("assumptions_json",sa.Text(),server_default="[]",nullable=False),
            sa.Column("source_fields_json",sa.Text(),server_default="[]",nullable=False),
            sa.Column("source_datasets_json",sa.Text(),server_default="[]",nullable=False),
            sa.Column("context_json",sa.Text(),server_default="{}",nullable=False),
            sa.Column("implementation_families_json",sa.Text(),server_default="[]",nullable=False),
            sa.Column("evidence_json",sa.Text(),server_default="{}",nullable=False),
            sa.Column("note",sa.Text(),server_default="",nullable=False),
            sa.UniqueConstraint("hypothesis_id","revision",name="uq_hypothesis_revision"),
        )
        op.create_index("ix_hypothesis_revisions_hypothesis_id","hypothesis_revisions",["hypothesis_id"])
        op.create_index("ix_hypothesis_revisions_created_at","hypothesis_revisions",["created_at"])
        op.create_index("ix_hypothesis_revisions_status","hypothesis_revisions",["status"])
        op.create_index("ix_hypothesis_revisions_revision","hypothesis_revisions",["revision"])
    if "notebook_entries" not in tables:
        op.create_table(
            "notebook_entries",
            sa.Column("id",sa.Integer(),primary_key=True),
            sa.Column("created_at",sa.Float(),nullable=False),
            sa.Column("updated_at",sa.Float(),nullable=False),
            sa.Column("kind",sa.String(),server_default="note",nullable=False),
            sa.Column("title",sa.Text(),server_default="",nullable=False),
            sa.Column("body",sa.Text(),server_default="",nullable=False),
            sa.Column("hypothesis_id",sa.Integer(),server_default=sa.text("0"),nullable=False),
            sa.Column("hypothesis_revision_id",sa.Integer(),server_default=sa.text("0"),nullable=False),
            sa.Column("experiment_id",sa.String(),server_default="",nullable=False),
            sa.Column("candidate_fingerprint",sa.String(),server_default="",nullable=False),
            sa.Column("evolution_run_id",sa.Integer(),server_default=sa.text("0"),nullable=False),
            sa.Column("tags_json",sa.Text(),server_default="[]",nullable=False),
            sa.Column("context_json",sa.Text(),server_default="{}",nullable=False),
        )
        for name,col in [("ix_notebook_entries_created_at","created_at"),("ix_notebook_entries_kind","kind"),
                         ("ix_notebook_entries_hypothesis_id","hypothesis_id"),("ix_notebook_entries_hypothesis_revision_id","hypothesis_revision_id"),
                         ("ix_notebook_entries_experiment_id","experiment_id"),("ix_notebook_entries_candidate_fingerprint","candidate_fingerprint"),
                         ("ix_notebook_entries_evolution_run_id","evolution_run_id")]:
            op.create_index(name,"notebook_entries",[col])


def downgrade():
    tables=set(sa.inspect(op.get_bind()).get_table_names())
    if "notebook_entries" in tables: op.drop_table("notebook_entries")
    if "hypothesis_revisions" in tables: op.drop_table("hypothesis_revisions")
