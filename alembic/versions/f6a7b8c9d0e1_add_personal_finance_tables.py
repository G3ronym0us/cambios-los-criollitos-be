"""add personal finance tracker tables

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-22
"""

from alembic import op
import sqlalchemy as sa


revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "finance_accounts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("account_type", sa.String(length=16), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=False),
        sa.Column("currency", sa.String(length=10), nullable=False),
        sa.Column("account_number_last4", sa.String(length=8), nullable=True),
        sa.Column("current_balance", sa.Float(), nullable=True),
        sa.Column("current_balance_usdt", sa.Float(), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sync_config", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
    )
    op.create_index("ix_finance_accounts_uuid", "finance_accounts", ["uuid"], unique=True)
    op.create_index("ix_finance_accounts_provider", "finance_accounts", ["provider"], unique=False)

    op.create_table(
        "finance_movements",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("finance_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("amount", sa.Float(), nullable=False),
        sa.Column("currency", sa.String(length=10), nullable=False),
        sa.Column("amount_usdt", sa.Float(), nullable=False, server_default="0"),
        sa.Column("usdt_rate_used", sa.Float(), nullable=True),
        sa.Column("channel", sa.String(length=32), nullable=False, server_default="OTHER"),
        sa.Column("classification", sa.String(length=32), nullable=False, server_default="UNCLASSIFIED"),
        sa.Column("category", sa.String(length=64), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("counterparty", sa.String(length=160), nullable=True),
        sa.Column("reference", sa.String(length=128), nullable=True),
        sa.Column("matched_operation_uuid", sa.String(length=36), nullable=True),
        sa.Column("is_manual", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("classification_locked", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("raw_payload", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.UniqueConstraint("account_id", "external_id", name="uq_finance_movements_account_external"),
    )
    op.create_index("ix_finance_movements_uuid", "finance_movements", ["uuid"], unique=True)
    op.create_index("ix_finance_movements_account_id", "finance_movements", ["account_id"], unique=False)
    op.create_index("ix_finance_movements_occurred_at", "finance_movements", ["occurred_at"], unique=False)
    op.create_index("ix_finance_movements_classification", "finance_movements", ["classification"], unique=False)
    op.create_index("ix_finance_movements_reference", "finance_movements", ["reference"], unique=False)
    op.create_index("ix_finance_movements_matched_op", "finance_movements", ["matched_operation_uuid"], unique=False)

    op.create_table(
        "finance_classification_rules",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("channel", sa.String(length=32), nullable=True),
        sa.Column("direction", sa.String(length=8), nullable=True),
        sa.Column("keyword", sa.String(length=120), nullable=True),
        sa.Column("classification", sa.String(length=32), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
    )
    op.create_index("ix_finance_rules_uuid", "finance_classification_rules", ["uuid"], unique=True)

    op.create_table(
        "finance_sync_runs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("finance_accounts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("fetched_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("inserted_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_finance_sync_runs_uuid", "finance_sync_runs", ["uuid"], unique=True)
    op.create_index("ix_finance_sync_runs_account_id", "finance_sync_runs", ["account_id"], unique=False)

    # Seed the 3 default accounts requested by the user: Banesco, Banco de Venezuela, Binance
    op.execute(
        """
        INSERT INTO finance_accounts (uuid, provider, account_type, label, currency, is_active)
        VALUES
          ('00000000-0000-4000-8000-00000000b001', 'BANESCO', 'BANK', 'Banesco (Bs)', 'VES', true),
          ('00000000-0000-4000-8000-00000000b002', 'BDV', 'BANK', 'Banco de Venezuela (Bs)', 'VES', true),
          ('00000000-0000-4000-8000-00000000b003', 'BINANCE', 'CRYPTO', 'Binance (USDT)', 'USDT', true)
        ON CONFLICT (uuid) DO NOTHING
        """
    )


def downgrade():
    op.drop_table("finance_sync_runs")
    op.drop_table("finance_classification_rules")
    op.drop_table("finance_movements")
    op.drop_table("finance_accounts")
