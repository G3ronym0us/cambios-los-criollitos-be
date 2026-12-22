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
from app.models.currency import Currency
from app.models.currency_pair import CurrencyPair
from app.models.fund import FundGroup, FundGroupMember
from app.models.user import User
from app.models.whatsapp_client import WhatsAppClient
from app.models.whatsapp_client_account import WhatsAppClientAccount
from app.models.whatsapp_client_phone import WhatsAppClientPhone
from app.repositories.whatsapp_client_repository import WhatsAppClientRepository
from app.routers import clients, whatsapp


@pytest.fixture
def env():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            Currency.__table__,
            CurrencyPair.__table__,
            FundGroup.__table__,
            FundGroupMember.__table__,
            WhatsAppBotConfig.__table__,
            UserWhatsAppPhone.__table__,
            WhatsAppClient.__table__,
            WhatsAppClientPhone.__table__,
            WhatsAppClientAccount.__table__,
        ],
    )
    session = Session(engine)
    mod = User(
        username="mod",
        email="mod@test.local",
        hashed_password="x",
        role=UserRole.MODERATOR,
        is_active=True,
        is_verified=True,
    )
    cop = Currency(symbol="COP", name="Peso Colombiano")
    ves = Currency(symbol="VES", name="Bolívar")
    session.add_all([mod, cop, ves])
    session.flush()
    pair = CurrencyPair(
        from_currency_id=cop.id,
        to_currency_id=ves.id,
        pair_symbol="COP-VES",
        is_active=True,
    )
    session.add(pair)
    session.commit()

    app = FastAPI()
    app.include_router(clients.router)
    app.include_router(whatsapp.router)

    def _get_db():
        yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_moderator_user] = lambda: mod
    app.dependency_overrides[get_bot_principal] = lambda: BotPrincipal(service_user=mod)

    yield TestClient(app), session, pair

    session.close()
    engine.dispose()


def test_create_phone_client_and_manage_additional_phones(env):
    api, db, pair = env

    # Create a real WhatsApp client via POST /clients
    res = api.post(
        "/clients",
        json={
            "phone": "+57 300 111 2233",
            "display_name": "Dionis",
            "preferred_pair_uuid": str(pair.uuid),
            "is_tracked": True,
        },
    )
    assert res.status_code == 201
    created = res.json()
    assert created["phone"] == "573001112233"
    assert created["preferred_pair_symbol"] == "COP-VES"
    assert created["is_tracked"] is True
    assert len(created["phones"]) == 1
    assert created["phones"][0]["is_primary"] is True

    client_uuid = created["uuid"]
    primary_phone_uuid = created["phones"][0]["uuid"]

    # Add second phone
    add = api.post(
        f"/clients/{client_uuid}/phones",
        json={"phone": "573159998877@c.us", "label": "Número nuevo"},
    )
    assert add.status_code == 201
    second_uuid = add.json()["uuid"]
    assert add.json()["phone"] == "573159998877"
    assert add.json()["label"] == "Número nuevo"
    assert add.json()["is_primary"] is False

    # Duplicate phone rejected with 409
    dup = api.post(f"/clients/{client_uuid}/phones", json={"phone": "+573159998877"})
    assert dup.status_code == 409

    # Bot lookup by second phone (even with formatting) returns SAME client + COP-VES
    for variant in ("573159998877", "+573159998877", "573159998877@c.us"):
        bot_get = api.get(f"/whatsapp/clients/{variant}")
        assert bot_get.status_code == 200
        assert bot_get.json()["uuid"] == client_uuid
        assert bot_get.json()["preferred_pair_symbol"] == "COP-VES"

    # Cannot delete primary phone
    del_primary = api.delete(f"/clients/{client_uuid}/phones/{primary_phone_uuid}")
    assert del_primary.status_code == 400

    # Promote second phone to primary
    promote = api.patch(
        f"/clients/{client_uuid}/phones/{second_uuid}",
        json={"is_primary": True, "label": "Principal actual"},
    )
    assert promote.status_code == 200
    assert promote.json()["is_primary"] is True
    assert promote.json()["label"] == "Principal actual"

    # Now old primary can be deleted
    del_old = api.delete(f"/clients/{client_uuid}/phones/{primary_phone_uuid}")
    assert del_old.status_code == 204

    # Repository search by phone matches remaining phone
    repo = WhatsAppClientRepository(db)
    found, total = repo.list(search="315999")
    assert total == 1
    assert str(found[0].uuid) == client_uuid
