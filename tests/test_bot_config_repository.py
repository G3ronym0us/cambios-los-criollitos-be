import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(_type, _compiler, **_kw):
    return "CHAR(36)"

from app.database.connection import Base
from app.models.bot_config import UserWhatsAppPhone, WhatsAppBotConfig
from app.models.fund import FundGroup, FundGroupMember
from app.models.user import User
from app.repositories.bot_config_repository import BotConfigRepository, normalize_phone


@pytest.fixture
def mem_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            FundGroup.__table__,
            FundGroupMember.__table__,
            WhatsAppBotConfig.__table__,
            UserWhatsAppPhone.__table__,
        ],
    )
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_normalize_phone_strips_formatting_and_jids():
    assert normalize_phone("+57 300-123 4567") == "573001234567"
    assert normalize_phone("584121234567@c.us") == "584121234567"
    with pytest.raises(ValueError):
        normalize_phone("123")


def test_get_or_create_config_returns_safe_defaults(mem_db: Session):
    repo = BotConfigRepository(mem_db)
    cfg = repo.get_or_create_config()
    assert cfg.id == 1
    assert cfg.monitor_mode == "allowlist"
    assert cfg.allowed_phones == []
    assert cfg.monitor_groups is False
    assert cfg.is_paused is False
    assert cfg.connection_status == "OFFLINE"


def test_update_config_normalizes_and_deduplicates_allowed_phones(mem_db: Session):
    repo = BotConfigRepository(mem_db)
    cfg = repo.update_config(
        monitor_mode="allowlist",
        allowed_phones=[
            {"phone": "+57 300-123 4567", "label": "Dionis"},
            {"phone": "573001234567", "label": "Dup"},
        ],
        monitor_groups=False,
        is_paused=False,
    )
    assert cfg.allowed_phones == [{"phone": "573001234567", "label": "Dionis"}]


def test_report_status_clears_qr_on_connected_and_acks_command(mem_db: Session):
    repo = BotConfigRepository(mem_db)
    repo.enqueue_command("reset_session")
    cfg = repo.get_or_create_config()
    assert cfg.pending_command == "reset_session"

    cfg = repo.report_status(
        connection_status="QR_READY",
        qr_code="raw-qr-string",
        connected_phone=None,
        ack_command="reset_session",
    )
    assert cfg.pending_command is None
    assert cfg.qr_code == "raw-qr-string"
    assert cfg.qr_updated_at is not None
    assert cfg.last_heartbeat_at is not None

    cfg = repo.report_status(
        connection_status="CONNECTED",
        qr_code=None,
        connected_phone="584121234567",
        ack_command=None,
    )
    assert cfg.qr_code is None
    assert cfg.connected_phone == "584121234567"


def test_add_partner_phone_rejects_conflict_with_existing_user_or_alias(mem_db: Session):
    u1 = User(
        username="dionis",
        email="dionis@test.local",
        hashed_password="x",
        phone_number="+57 300 111 1111",
    )
    u2 = User(
        username="jean",
        email="jean@test.local",
        hashed_password="x",
        phone_number="584122222222",
    )
    mem_db.add_all([u1, u2])
    mem_db.commit()

    repo = BotConfigRepository(mem_db)
    alias = repo.add_partner_phone(u1.id, "+57 300 999 9999", "Dionis nuevo")
    assert alias.phone == "573009999999"
    assert alias.label == "Dionis nuevo"

    # Conflict with another user's primary phone_number
    with pytest.raises(ValueError):
        repo.add_partner_phone(u1.id, "584122222222", "Jean")

    # Conflict with existing alias
    with pytest.raises(ValueError):
        repo.add_partner_phone(u2.id, "573009999999", "Dup")

    # Delete works
    assert repo.delete_partner_phone(u1.id, alias.uuid) is True
    assert repo.delete_partner_phone(u1.id, alias.uuid) is False
