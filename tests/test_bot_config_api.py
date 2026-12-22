from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(_type, _compiler, **_kw):
    return "CHAR(36)"

from app.core.bot_auth import BotPrincipal, get_bot_principal
from app.core.dependencies import get_moderator_user
from app.database.connection import Base, get_db
from app.enums.user_roles import UserRole
from app.models.bot_config import UserWhatsAppPhone, WhatsAppBotConfig
from app.models.fund import FundGroup, FundGroupMember
from app.models.user import User
from app.routers import bot_admin, whatsapp


@pytest.fixture
def client_and_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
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
    session = Session(engine)

    mod_user = User(
        username="mod",
        email="mod@test.local",
        hashed_password="x",
        role=UserRole.MODERATOR,
        is_active=True,
        is_verified=True,
    )
    dionis = User(
        username="dionis",
        email="dionis@test.local",
        hashed_password="x",
        role=UserRole.USER,
        phone_number="573001111111",
        is_active=True,
        is_verified=True,
    )
    group = FundGroup(name="Cambios Colombia", currency="COP", is_active=True)
    session.add_all([mod_user, dionis, group])
    session.flush()
    session.add(
        FundGroupMember(
            group_id=group.id,
            user_id=dionis.id,
            whatsapp_phone="573001111111",
            is_fund_manager=True,
        )
    )
    session.commit()

    app = FastAPI()
    app.include_router(whatsapp.router)
    app.include_router(bot_admin.router)

    def _get_db():
        yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_bot_principal] = lambda: BotPrincipal(service_user=mod_user)
    app.dependency_overrides[get_moderator_user] = lambda: mod_user

    yield TestClient(app), session, dionis

    session.close()
    engine.dispose()


def test_admin_update_config_and_bot_reads_it(client_and_db):
    client, _db, _dionis = client_and_db

    res = client.patch(
        "/admin/bot/config",
        json={
            "monitor_mode": "allowlist",
            "allowed_phones": [{"phone": "+57 300 555 1234", "label": "Dionis"}],
            "monitor_groups": False,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["allowed_phones"] == [{"phone": "573005551234", "label": "Dionis"}]

    bot_res = client.get("/whatsapp/bot/config")
    assert bot_res.status_code == 200
    assert bot_res.json()["allowed_phones"] == ["573005551234"]
    assert bot_res.json()["monitor_mode"] == "allowlist"


def test_stale_heartbeat_reports_offline_and_hides_qr(client_and_db):
    client, db, _dionis = client_and_db

    res = client.post(
        "/whatsapp/bot/status",
        json={"connection_status": "QR_READY", "qr_code": "qr-payload-123"},
    )
    assert res.status_code == 200

    fresh = client.get("/admin/bot/config").json()
    assert fresh["effective_status"] == "QR_READY"
    assert fresh["qr_code"] == "qr-payload-123"

    cfg = db.query(WhatsAppBotConfig).filter(WhatsAppBotConfig.id == 1).first()
    cfg.last_heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=120)
    db.commit()

    stale = client.get("/admin/bot/config").json()
    assert stale["effective_status"] == "OFFLINE"
    assert stale["qr_code"] is None


def test_admin_action_enqueue_and_bot_ack(client_and_db):
    client, _db, _dionis = client_and_db

    act = client.post("/admin/bot/actions", json={"action": "reset_session"})
    assert act.status_code == 200
    assert act.json()["pending_command"] == "reset_session"

    bot_cfg = client.get("/whatsapp/bot/config").json()
    assert bot_cfg["pending_command"] == "reset_session"

    ack = client.post(
        "/whatsapp/bot/status",
        json={"connection_status": "CONNECTING", "ack_command": "reset_session"},
    )
    assert ack.status_code == 200
    assert client.get("/whatsapp/bot/config").json()["pending_command"] is None


def test_partner_extra_phone_crud_and_conflict(client_and_db):
    client, _db, dionis = client_and_db

    created = client.post(
        f"/admin/bot/partners/{dionis.uuid}/phones",
        json={"phone": "+57 300 999 8888", "label": "Número nuevo"},
    )
    assert created.status_code == 201
    phone_uuid = created.json()["uuid"]
    assert created.json()["phone"] == "573009998888"

    dup = client.post(
        f"/admin/bot/partners/{dionis.uuid}/phones",
        json={"phone": "573009998888"},
    )
    assert dup.status_code == 409

    deleted = client.delete(f"/admin/bot/partners/{dionis.uuid}/phones/{phone_uuid}")
    assert deleted.status_code == 204
