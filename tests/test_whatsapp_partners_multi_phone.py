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
from app.models.currency import Currency
from app.models.currency_pair import CurrencyPair
from app.models.fund import FundGroup, FundGroupMember
from app.models.user import User
from app.models.whatsapp_client import WhatsAppClient
from app.models.whatsapp_client_account import WhatsAppClientAccount
from app.models.whatsapp_client_phone import WhatsAppClientPhone
from app.repositories.bot_config_repository import BotConfigRepository
from app.repositories.whatsapp_client_repository import WhatsAppClientRepository
from app.services.whatsapp_quote_service import WhatsAppQuoteService


@pytest.fixture
def mem_db():
    engine = create_engine("sqlite:///:memory:")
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
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_list_partners_emits_primary_and_extra_phones(mem_db: Session):
    dionis = User(
        username="dionis",
        email="dionis@test.local",
        hashed_password="x",
        phone_number="573001111111",
    )
    group = FundGroup(name="Cambios Colombia", currency="COP")
    mem_db.add_all([dionis, group])
    mem_db.flush()

    member = FundGroupMember(
        group_id=group.id,
        user_id=dionis.id,
        whatsapp_phone="573001111111",
        is_fund_manager=True,
    )
    mem_db.add(member)
    mem_db.commit()

    BotConfigRepository(mem_db).add_partner_phone(dionis.id, "+57 300 222 2222", "Nuevo")

    partners = WhatsAppQuoteService(mem_db).list_partners()
    phones = [p["whatsapp_phone"] for p in partners]
    assert phones == ["573001111111", "573002222222"]
    assert all(p["username"] == "dionis" for p in partners)
    assert all(p["group_name"] == "Cambios Colombia" for p in partners)
    assert all(p["is_fund_manager"] is True for p in partners)


def test_list_partners_includes_whatsapp_client_phones(mem_db: Session):
    dionis = User(
        username="dionis",
        email="dionis@test.local",
        hashed_password="x",
        phone_number="573001111111",
    )
    group = FundGroup(name="Cambios Colombia", currency="COP")
    mem_db.add_all([dionis, group])
    mem_db.flush()

    mem_db.add(
        FundGroupMember(
            group_id=group.id,
            user_id=dionis.id,
            whatsapp_phone="573001111111",
            is_fund_manager=True,
        )
    )
    mem_db.commit()

    repo = WhatsAppClientRepository(mem_db)
    client = repo.create_phone_client(phone="573001111111", display_name="Dionis", is_tracked=True)
    repo.add_phone(client, "+57 315 999 8877", label="Número nuevo Colombia")

    partners = WhatsAppQuoteService(mem_db).list_partners()
    phones = [p["whatsapp_phone"] for p in partners]
    assert phones == ["573001111111", "573159998877"]
    assert all(p["username"] == "dionis" for p in partners)
