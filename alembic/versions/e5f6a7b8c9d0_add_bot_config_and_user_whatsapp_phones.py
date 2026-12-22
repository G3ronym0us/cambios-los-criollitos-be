"""add whatsapp_bot_config and user_whatsapp_phones

Revision ID: e5f6a7b8c9d0
Revises: d4a5b6c7d8e9
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa


revision = "e5f6a7b8c9d0"
down_revision = "d4a5b6c7d8e9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "whatsapp_bot_config",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("is_paused", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("monitor_mode", sa.String(length=20), nullable=False, server_default="allowlist"),
        sa.Column("allowed_phones", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("monitor_groups", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("connection_status", sa.String(length=20), nullable=False, server_default="OFFLINE"),
        sa.Column("qr_code", sa.Text(), nullable=True),
        sa.Column("qr_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("connected_phone", sa.String(length=32), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pending_command", sa.String(length=32), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
    )

    op.execute(
        """
        INSERT INTO whatsapp_bot_config (id, is_paused, monitor_mode, allowed_phones, monitor_groups, connection_status)
        VALUES (1, false, 'allowlist', '[]', false, 'OFFLINE')
        ON CONFLICT (id) DO NOTHING
        """
    )

    op.create_table(
        "user_whatsapp_phones",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("phone", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
    )
    op.create_index("ix_user_whatsapp_phones_uuid", "user_whatsapp_phones", ["uuid"], unique=True)
    op.create_index("ix_user_whatsapp_phones_user_id", "user_whatsapp_phones", ["user_id"], unique=False)
    op.create_index("ix_user_whatsapp_phones_phone", "user_whatsapp_phones", ["phone"], unique=True)


def downgrade():
    op.drop_index("ix_user_whatsapp_phones_phone", table_name="user_whatsapp_phones")
    op.drop_index("ix_user_whatsapp_phones_user_id", table_name="user_whatsapp_phones")
    op.drop_index("ix_user_whatsapp_phones_uuid", table_name="user_whatsapp_phones")
    op.drop_table("user_whatsapp_phones")
    op.drop_table("whatsapp_bot_config")
