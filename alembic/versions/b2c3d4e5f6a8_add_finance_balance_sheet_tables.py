"""add finance balance sheet tables (obligations, adjustments, snapshots)

Revision ID: b2c3d4e5f6a8
Revises: a1b2c3d4e5f7
Create Date: 2026-12-26
"""

from alembic import op
import sqlalchemy as sa


revision = "b2c3d4e5f6a8"
down_revision = "a1b2c3d4e5f7"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "finance_obligations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column("side", sa.String(length=16), nullable=False),
        sa.Column("person_name", sa.String(length=120), nullable=False),
        sa.Column("currency", sa.String(length=16), nullable=False, server_default="USDT"),
        sa.Column("amount", sa.Float(), nullable=False, server_default="0"),
        sa.Column("pocket", sa.String(length=16), nullable=False, server_default="USDT"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index("ix_finance_obligations_uuid", "finance_obligations", ["uuid"], unique=True)
    op.create_index("ix_finance_obligations_side", "finance_obligations", ["side"])

    op.create_table(
        "finance_obligation_adjustments",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column(
            "obligation_id",
            sa.Integer(),
            sa.ForeignKey("finance_obligations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("delta", sa.Float(), nullable=False),
        sa.Column("previous_amount", sa.Float(), nullable=False),
        sa.Column("new_amount", sa.Float(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index("ix_finance_obligation_adjustments_uuid", "finance_obligation_adjustments", ["uuid"], unique=True)
    op.create_index("ix_finance_obligation_adjustments_ob_id", "finance_obligation_adjustments", ["obligation_id"])

    op.create_table(
        "finance_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("snapshot_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("liquid_usdt", sa.Float(), nullable=False, server_default="0"),
        sa.Column("receivables_usdt", sa.Float(), nullable=False, server_default="0"),
        sa.Column("liabilities_usdt", sa.Float(), nullable=False, server_default="0"),
        sa.Column("net_worth_usdt", sa.Float(), nullable=False, server_default="0"),
        sa.Column("ves_rate", sa.Float(), nullable=True),
        sa.Column("cop_rate", sa.Float(), nullable=True),
        sa.Column("bcv_rate", sa.Float(), nullable=True),
        sa.Column("breakdown_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index("ix_finance_snapshots_uuid", "finance_snapshots", ["uuid"], unique=True)
    op.create_index("ix_finance_snapshots_at", "finance_snapshots", ["snapshot_at"])


def downgrade():
    op.drop_index("ix_finance_snapshots_at", table_name="finance_snapshots")
    op.drop_index("ix_finance_snapshots_uuid", table_name="finance_snapshots")
    op.drop_table("finance_snapshots")

    op.drop_index("ix_finance_obligation_adjustments_ob_id", table_name="finance_obligation_adjustments")
    op.drop_index("ix_finance_obligation_adjustments_uuid", table_name="finance_obligation_adjustments")
    op.drop_table("finance_obligation_adjustments")

    op.drop_index("ix_finance_obligations_side", table_name="finance_obligations")
    op.drop_index("ix_finance_obligations_uuid", table_name="finance_obligations")
    op.drop_table("finance_obligations")
