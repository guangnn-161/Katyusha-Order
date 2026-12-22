"""Independent benchmark-defined market regime intelligence."""
from alembic import op
import sqlalchemy as sa

revision="20260919_06"
down_revision="20260919_05"
branch_labels=None
depends_on=None


def upgrade():
    tables=set(sa.inspect(op.get_bind()).get_table_names())
    if "market_regime_series" not in tables:
        op.create_table("market_regime_series",
            sa.Column("id",sa.Integer(),primary_key=True),sa.Column("public_id",sa.String(),nullable=False),
            sa.Column("instrument",sa.String(),server_default="EQUITY",nullable=False),sa.Column("region",sa.String(),nullable=False),
            sa.Column("benchmark_id",sa.String(),nullable=False),sa.Column("source_name",sa.String(),server_default="",nullable=False),
            sa.Column("source_type",sa.String(),server_default="user_import",nullable=False),sa.Column("status",sa.String(),server_default="ready",nullable=False),
            sa.Column("methodology_version",sa.String(),server_default="independent-benchmark-v1",nullable=False),
            sa.Column("methodology_json",sa.Text(),server_default="{}",nullable=False),sa.Column("metadata_json",sa.Text(),server_default="{}",nullable=False),
            sa.Column("fingerprint",sa.String(),nullable=False),sa.Column("active",sa.Boolean(),server_default=sa.text("0"),nullable=False),
            sa.Column("point_count",sa.Integer(),server_default=sa.text("0"),nullable=False),sa.Column("start_date",sa.String(),server_default="",nullable=False),
            sa.Column("end_date",sa.String(),server_default="",nullable=False),sa.Column("regime_counts_json",sa.Text(),server_default="{}",nullable=False),
            sa.Column("created_at",sa.Float(),nullable=False),sa.Column("updated_at",sa.Float(),nullable=False),
            sa.UniqueConstraint("public_id",name="uq_market_regime_public_id"),sa.UniqueConstraint("fingerprint",name="uq_market_regime_fingerprint"))
        for name,col in [("ix_market_regime_series_public_id","public_id"),("ix_market_regime_series_instrument","instrument"),("ix_market_regime_series_region","region"),("ix_market_regime_series_benchmark_id","benchmark_id"),("ix_market_regime_series_source_type","source_type"),("ix_market_regime_series_status","status"),("ix_market_regime_series_methodology_version","methodology_version"),("ix_market_regime_series_fingerprint","fingerprint"),("ix_market_regime_series_active","active"),("ix_market_regime_series_created_at","created_at")]:op.create_index(name,"market_regime_series",[col])
    if "market_regime_points" not in tables:
        op.create_table("market_regime_points",
            sa.Column("id",sa.Integer(),primary_key=True),sa.Column("series_id",sa.Integer(),nullable=False),sa.Column("date",sa.String(),nullable=False),
            sa.Column("benchmark_return",sa.Float(),nullable=True),sa.Column("benchmark_level",sa.Float(),nullable=True),sa.Column("realized_volatility",sa.Float(),nullable=True),
            sa.Column("trend_return",sa.Float(),nullable=True),sa.Column("drawdown",sa.Float(),nullable=True),sa.Column("liquidity_stress",sa.Float(),nullable=True),
            sa.Column("trend_state",sa.String(),server_default="unclassified",nullable=False),sa.Column("vol_state",sa.String(),server_default="unclassified",nullable=False),
            sa.Column("liquidity_state",sa.String(),server_default="unclassified",nullable=False),sa.Column("regime_label",sa.String(),server_default="unclassified",nullable=False),
            sa.Column("raw_json",sa.Text(),server_default="{}",nullable=False),sa.UniqueConstraint("series_id","date",name="uq_market_regime_series_date"))
        for name,col in [("ix_market_regime_points_series_id","series_id"),("ix_market_regime_points_date","date"),("ix_market_regime_points_trend_state","trend_state"),("ix_market_regime_points_vol_state","vol_state"),("ix_market_regime_points_liquidity_state","liquidity_state"),("ix_market_regime_points_regime_label","regime_label")]:op.create_index(name,"market_regime_points",[col])


def downgrade():
    tables=set(sa.inspect(op.get_bind()).get_table_names())
    if "market_regime_points" in tables:op.drop_table("market_regime_points")
    if "market_regime_series" in tables:op.drop_table("market_regime_series")
