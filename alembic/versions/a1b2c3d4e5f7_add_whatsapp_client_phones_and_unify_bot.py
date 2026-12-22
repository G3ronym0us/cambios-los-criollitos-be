"""add whatsapp_client_phones (many-to-one with whatsapp_clients) and unify bot tracking

Revision ID: a1b2c3d4e5f7
Revises: f6a7b8c9d0e1
Create Date: 2026-12-22
"""

import json
import re
import uuid as _uuid

from alembic import op
import sqlalchemy as sa


revision = "a1b2c3d4e5f7"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def _norm_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("entity:") or s.startswith("anon:") or s.endswith("@g.us"):
        return None
    cleaned = re.sub(r"@(?:c\.us|lid|g\.us)$", "", s, flags=re.IGNORECASE)
    digits = re.sub(r"\D+", "", cleaned)
    if 6 <= len(digits) <= 20:
        return digits
    return None


def upgrade():
    op.create_table(
        "whatsapp_client_phones",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.Column(
            "client_id",
            sa.Integer(),
            sa.ForeignKey("whatsapp_clients.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("phone", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=True),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
    )
    op.create_index("ix_whatsapp_client_phones_uuid", "whatsapp_client_phones", ["uuid"], unique=True)
    op.create_index("ix_whatsapp_client_phones_client_id", "whatsapp_client_phones", ["client_id"], unique=False)
    op.create_index("ix_whatsapp_client_phones_phone", "whatsapp_client_phones", ["phone"], unique=True)

    bind = op.get_bind()

    # 1. Backfill primary phones for every existing real-phone WhatsAppClient.
    clients_rows = bind.execute(
        sa.text("SELECT id, phone, display_name, preferred_pair_id FROM whatsapp_clients ORDER BY id ASC")
    ).fetchall()

    phone_to_client_id: dict[str, int] = {}
    client_info: dict[int, tuple[str, str | None, int | None]] = {}

    for row in clients_rows:
        cid, raw_phone, display_name, pref_pair_id = row[0], row[1], row[2], row[3]
        client_info[cid] = (raw_phone, display_name, pref_pair_id)
        digits = _norm_phone(raw_phone)
        if not digits or digits in phone_to_client_id:
            continue
        phone_to_client_id[digits] = cid
        bind.execute(
            sa.text(
                """
                INSERT INTO whatsapp_client_phones (uuid, client_id, phone, label, is_primary)
                VALUES (:uuid, :client_id, :phone, NULL, true)
                ON CONFLICT (phone) DO NOTHING
                """
            ),
            {"uuid": str(_uuid.uuid4()), "client_id": cid, "phone": digits},
        )

    # Helper to detect if a client row is an empty auto-created stub (safe to merge into partner client).
    def _is_empty_stub(cid: int) -> bool:
        _, _, pref_pair_id = client_info.get(cid, ("", None, None))
        if pref_pair_id is not None:
            return False
        for tbl, col in (
            ("whatsapp_operations", "client_id"),
            ("whatsapp_balance_entries", "client_id"),
            ("whatsapp_client_accounts", "client_id"),
            ("client_loans", "client_id"),
            ("operation_profit_allocations", "whatsapp_client_id"),
            ("whatsapp_pending_deliveries", "client_id"),
            ("whatsapp_payment_transfers", "from_client_id"),
            ("whatsapp_payment_transfers", "to_client_id"),
            ("whatsapp_incoming_payments", "owner_client_id"),
            ("whatsapp_outgoing_payments", "owner_client_id"),
        ):
            cnt = bind.execute(sa.text(f"SELECT COUNT(1) FROM {tbl} WHERE {col} = :cid"), {"cid": cid}).scalar()
            if cnt and cnt > 0:
                return False
        return True

    # 2. Migrate partner extra phones from user_whatsapp_phones into whatsapp_client_phones.
    user_rows = bind.execute(
        sa.text("SELECT id, username, phone_number FROM users")
    ).fetchall()
    users_by_id = {r[0]: (r[1], r[2]) for r in user_rows}

    fgm_rows = bind.execute(
        sa.text("SELECT user_id, whatsapp_phone FROM fund_group_members WHERE whatsapp_phone IS NOT NULL")
    ).fetchall()
    fgm_phones_by_user: dict[int, list[str]] = {}
    for uid, wp in fgm_rows:
        d = _norm_phone(wp)
        if d:
            fgm_phones_by_user.setdefault(uid, []).append(d)

    extra_rows = bind.execute(
        sa.text("SELECT user_id, phone, label FROM user_whatsapp_phones ORDER BY id ASC")
    ).fetchall()

    # Map each partner user to their canonical WhatsAppClient (by primary phone or fgm phone).
    user_to_client_id: dict[int, int] = {}
    for uid, (username, u_phone) in users_by_id.items():
        candidate_phones: list[str] = []
        d_primary = _norm_phone(u_phone)
        if d_primary:
            candidate_phones.append(d_primary)
        for d in fgm_phones_by_user.get(uid, []):
            if d not in candidate_phones:
                candidate_phones.append(d)
        for p in candidate_phones:
            if p in phone_to_client_id:
                user_to_client_id[uid] = phone_to_client_id[p]
                break

    for uid, extra_phone, label in extra_rows:
        digits = _norm_phone(extra_phone)
        if not digits:
            continue
        target_cid = user_to_client_id.get(uid)
        if target_cid is None:
            # Create a client for this partner if they didn't have one yet.
            username, u_phone = users_by_id.get(uid, (None, None))
            primary_digits = _norm_phone(u_phone) or (fgm_phones_by_user.get(uid, [None])[0]) or digits
            if primary_digits in phone_to_client_id:
                target_cid = phone_to_client_id[primary_digits]
            else:
                new_uuid = str(_uuid.uuid4())
                res = bind.execute(
                    sa.text(
                        """
                        INSERT INTO whatsapp_clients (uuid, phone, display_name, is_tracked, is_blocked, is_usdt_authorized, is_rate_setter)
                        VALUES (:uuid, :phone, :display_name, false, false, false, false)
                        RETURNING id
                        """
                    ),
                    {"uuid": new_uuid, "phone": primary_digits, "display_name": username},
                )
                target_cid = res.scalar_one()
                phone_to_client_id[primary_digits] = target_cid
                client_info[target_cid] = (primary_digits, username, None)
                bind.execute(
                    sa.text(
                        """
                        INSERT INTO whatsapp_client_phones (uuid, client_id, phone, label, is_primary)
                        VALUES (:uuid, :client_id, :phone, NULL, true)
                        ON CONFLICT (phone) DO NOTHING
                        """
                    ),
                    {"uuid": str(_uuid.uuid4()), "client_id": target_cid, "phone": primary_digits},
                )
            user_to_client_id[uid] = target_cid

        existing_cid = phone_to_client_id.get(digits)
        if existing_cid == target_cid:
            continue
        if existing_cid is not None and _is_empty_stub(existing_cid):
            bind.execute(sa.text("DELETE FROM whatsapp_client_phones WHERE client_id = :cid"), {"cid": existing_cid})
            bind.execute(sa.text("DELETE FROM whatsapp_clients WHERE id = :cid"), {"cid": existing_cid})
            phone_to_client_id.pop(digits, None)
            client_info.pop(existing_cid, None)
            existing_cid = None

        if existing_cid is None:
            bind.execute(
                sa.text(
                    """
                    INSERT INTO whatsapp_client_phones (uuid, client_id, phone, label, is_primary)
                    VALUES (:uuid, :client_id, :phone, :label, false)
                    ON CONFLICT (phone) DO NOTHING
                    """
                ),
                {"uuid": str(_uuid.uuid4()), "client_id": target_cid, "phone": digits, "label": label},
            )
            phone_to_client_id[digits] = target_cid

    # 3. Determine which clients should stay active (`is_tracked = true`):
    #    ONLY Dionis (and any phone already explicitly present in whatsapp_bot_config.allowed_phones).
    active_client_ids: set[int] = set()

    # 3a. From existing whatsapp_bot_config.allowed_phones
    cfg_row = bind.execute(sa.text("SELECT allowed_phones FROM whatsapp_bot_config WHERE id = 1")).fetchone()
    if cfg_row and cfg_row[0]:
        raw_allowed = cfg_row[0]
        if isinstance(raw_allowed, str):
            try:
                raw_allowed = json.loads(raw_allowed)
            except Exception:
                raw_allowed = []
        if isinstance(raw_allowed, list):
            for entry in raw_allowed:
                if not isinstance(entry, dict):
                    continue
                digits = _norm_phone(entry.get("phone"))
                if not digits:
                    continue
                cid = phone_to_client_id.get(digits)
                if cid is None:
                    label = (entry.get("label") or "").strip() or None
                    res = bind.execute(
                        sa.text(
                            """
                            INSERT INTO whatsapp_clients (uuid, phone, display_name, is_tracked, is_blocked, is_usdt_authorized, is_rate_setter)
                            VALUES (:uuid, :phone, :display_name, true, false, false, false)
                            RETURNING id
                            """
                        ),
                        {"uuid": str(_uuid.uuid4()), "phone": digits, "display_name": label},
                    )
                    cid = res.scalar_one()
                    phone_to_client_id[digits] = cid
                    bind.execute(
                        sa.text(
                            """
                            INSERT INTO whatsapp_client_phones (uuid, client_id, phone, label, is_primary)
                            VALUES (:uuid, :client_id, :phone, NULL, true)
                            ON CONFLICT (phone) DO NOTHING
                            """
                        ),
                        {"uuid": str(_uuid.uuid4()), "client_id": cid, "phone": digits},
                    )
                active_client_ids.add(cid)

    # 3b. Explicitly include Dionis (partner user or client named Dionis)
    for uid, (username, _u_phone) in users_by_id.items():
        if username and "dionis" in username.lower():
            cid = user_to_client_id.get(uid)
            if cid is not None:
                active_client_ids.add(cid)
    for cid, (_raw_phone, display_name, _pref) in client_info.items():
        if _norm_phone(_raw_phone) and display_name and "dionis" in display_name.lower():
            active_client_ids.add(cid)

    # 4. Deactivate all clients first, then activate only the selected client(s) (Dionis).
    bind.execute(sa.text("UPDATE whatsapp_clients SET is_tracked = false"))
    if active_client_ids:
        for cid in active_client_ids:
            bind.execute(
                sa.text("UPDATE whatsapp_clients SET is_tracked = true, is_blocked = false WHERE id = :cid"),
                {"cid": cid},
            )


def downgrade():
    op.drop_index("ix_whatsapp_client_phones_phone", table_name="whatsapp_client_phones")
    op.drop_index("ix_whatsapp_client_phones_client_id", table_name="whatsapp_client_phones")
    op.drop_index("ix_whatsapp_client_phones_uuid", table_name="whatsapp_client_phones")
    op.drop_table("whatsapp_client_phones")
