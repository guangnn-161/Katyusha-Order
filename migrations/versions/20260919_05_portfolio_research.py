"""Research OS P9: portfolio genomes and explicit meta-alpha proposals."""
from alembic import op
import sqlalchemy as sa

revision="20260919_05"
down_revision="20260919_04"
branch_labels=None
depends_on=None


def upgrade():
    tables=set(sa.inspect(op.get_bind()).get_table_names())
    if "portfolio_runs" not in tables:
        op.create_table("portfolio_runs",
            sa.Column("id",sa.Integer(),primary_key=True),sa.Column("public_id",sa.String(),nullable=False),
            sa.Column("kind",sa.String(),server_default="builder",nullable=False),sa.Column("status",sa.String(),server_default="done",nullable=False),
            sa.Column("settings_json",sa.Text(),server_default="{}",nullable=False),sa.Column("source_alpha_ids_json",sa.Text(),server_default="[]",nullable=False),
            sa.Column("correlation_json",sa.Text(),server_default="{}",nullable=False),sa.Column("result_json",sa.Text(),server_default="{}",nullable=False),
            sa.Column("created_at",sa.Float(),nullable=False),sa.Column("updated_at",sa.Float(),nullable=False),sa.UniqueConstraint("public_id",name="uq_portfolio_run_public_id"))
        for name,col in [("ix_portfolio_runs_public_id","public_id"),("ix_portfolio_runs_kind","kind"),("ix_portfolio_runs_status","status"),("ix_portfolio_runs_created_at","created_at")]:op.create_index(name,"portfolio_runs",[col])
    if "portfolio_genomes" not in tables:
        op.create_table("portfolio_genomes",
            sa.Column("id",sa.Integer(),primary_key=True),sa.Column("run_id",sa.Integer(),nullable=False),sa.Column("generation",sa.Integer(),server_default=sa.text("0"),nullable=False),
            sa.Column("genome_hash",sa.String(),nullable=False),sa.Column("parent_genome_hash",sa.String(),server_default="",nullable=False),sa.Column("operation",sa.String(),server_default="seed",nullable=False),
            sa.Column("members_json",sa.Text(),server_default="[]",nullable=False),sa.Column("weights_json",sa.Text(),server_default="[]",nullable=False),
            sa.Column("objectives_json",sa.Text(),server_default="{}",nullable=False),sa.Column("pareto_rank",sa.Integer(),server_default=sa.text("999"),nullable=False),
            sa.Column("survived",sa.Boolean(),server_default=sa.text("0"),nullable=False),sa.Column("created_at",sa.Float(),nullable=False),
            sa.UniqueConstraint("run_id","genome_hash",name="uq_portfolio_run_genome"))
        for name,col in [("ix_portfolio_genomes_run_id","run_id"),("ix_portfolio_genomes_generation","generation"),("ix_portfolio_genomes_genome_hash","genome_hash"),("ix_portfolio_genomes_parent_genome_hash","parent_genome_hash"),("ix_portfolio_genomes_operation","operation"),("ix_portfolio_genomes_pareto_rank","pareto_rank"),("ix_portfolio_genomes_survived","survived"),("ix_portfolio_genomes_created_at","created_at")]:op.create_index(name,"portfolio_genomes",[col])
    if "meta_alpha_proposals" not in tables:
        op.create_table("meta_alpha_proposals",
            sa.Column("id",sa.Integer(),primary_key=True),sa.Column("public_id",sa.String(),nullable=False),sa.Column("mode",sa.String(),server_default="rank_blend",nullable=False),
            sa.Column("status",sa.String(),server_default="proposal",nullable=False),sa.Column("expression",sa.Text(),server_default="",nullable=False),
            sa.Column("source_alpha_ids_json",sa.Text(),server_default="[]",nullable=False),sa.Column("dependencies_json",sa.Text(),server_default="[]",nullable=False),
            sa.Column("type_contract_json",sa.Text(),server_default="{}",nullable=False),sa.Column("created_at",sa.Float(),nullable=False),sa.Column("updated_at",sa.Float(),nullable=False),
            sa.UniqueConstraint("public_id",name="uq_meta_alpha_public_id"))
        for name,col in [("ix_meta_alpha_proposals_public_id","public_id"),("ix_meta_alpha_proposals_mode","mode"),("ix_meta_alpha_proposals_status","status"),("ix_meta_alpha_proposals_created_at","created_at")]:op.create_index(name,"meta_alpha_proposals",[col])


def downgrade():
    tables=set(sa.inspect(op.get_bind()).get_table_names())
    if "meta_alpha_proposals" in tables:op.drop_table("meta_alpha_proposals")
    if "portfolio_genomes" in tables:op.drop_table("portfolio_genomes")
    if "portfolio_runs" in tables:op.drop_table("portfolio_runs")
