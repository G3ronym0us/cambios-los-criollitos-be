from datetime import datetime, timezone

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
from app.models.bcv_rate import BcvRate
from app.models.currency import Currency
from app.models.currency_pair import CurrencyPair
from app.models.exchange_rate import ExchangeRate
from app.models.finance import (
    FinanceAccount,
    FinanceClassificationRule,
    FinanceMovement,
    FinanceObligation,
    FinanceObligationAdjustment,
    FinanceSnapshot,
    FinanceSyncRun,
)
from app.models.transaction import Transaction, TransactionProfitSplit, TransactionStatus
from app.models.user import User
from app.routers import finance
from app.services.bank_statement_parsers import parse_bank_statement


@pytest.fixture
def finance_client():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            BcvRate.__table__,
            Currency.__table__,
            CurrencyPair.__table__,
            ExchangeRate.__table__,
            Transaction.__table__,
            TransactionProfitSplit.__table__,
            FinanceAccount.__table__,
            FinanceMovement.__table__,
            FinanceClassificationRule.__table__,
            FinanceObligation.__table__,
            FinanceObligationAdjustment.__table__,
            FinanceSnapshot.__table__,
            FinanceSyncRun.__table__,
        ],
    )
    session = Session(engine)

    user = User(
        username="diohandres",
        email="dio@test.local",
        hashed_password="x",
        role=UserRole.ROOT,
        is_active=True,
        is_verified=True,
    )
    session.add(user)
    session.flush()

    # VES -> USDT rate: 1000 Bs = 1 USDT (inverse_percentage=True -> USDT = VES / 1000)
    rate = ExchangeRate(
        currency_pair_id=1,
        from_currency="VES",
        to_currency="USDT",
        rate=1000.0,
        inverse_percentage=True,
        is_active=True,
    )
    cop_rate = ExchangeRate(
        currency_pair_id=2,
        from_currency="COP",
        to_currency="USDT",
        rate=4000.0,
        inverse_percentage=True,
        is_active=True,
    )
    bcv = BcvRate(rate=800.0, source="test", currency="USD")
    session.add_all([rate, cop_rate, bcv])

    banesco = FinanceAccount(
        provider="BANESCO",
        account_type="BANK",
        label="Banesco (Bs)",
        currency="VES",
        is_active=True,
    )
    bdv = FinanceAccount(
        provider="BDV",
        account_type="BANK",
        label="Banco de Venezuela (Bs)",
        currency="VES",
        is_active=True,
    )
    binance_acc = FinanceAccount(
        provider="BINANCE",
        account_type="CRYPTO",
        label="Binance (USDT)",
        currency="USDT",
        is_active=True,
    )
    session.add_all([banesco, bdv, binance_acc])
    session.commit()

    app = FastAPI()
    app.include_router(finance.router)

    def _get_db():
        yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_bot_principal] = lambda: BotPrincipal(service_user=user)
    app.dependency_overrides[get_moderator_user] = lambda: user

    yield TestClient(app), session, user, banesco, bdv, binance_acc

    session.close()
    engine.dispose()


def test_parse_banesco_and_bdv_csv_statements():
    banesco_csv = (
        "Fecha;Referencia;Descripcion;Debito;Credito\n"
        "22/12/2026;00112233;COMPRA POS FARMATODO;15.000,00;\n"
        "22/12/2026;00112234;PAGO MOVIL RECIBIDO JUAN;;50.000,00\n"
    )
    rows = parse_bank_statement("BANESCO", banesco_csv)
    assert len(rows) == 2
    assert rows[0].direction == "OUT"
    assert rows[0].amount == 15000.0
    assert rows[0].channel == "CARD_POS"
    assert rows[1].direction == "IN"
    assert rows[1].amount == 50000.0
    assert rows[1].channel == "PAGO_MOVIL"

    bdv_csv = (
        "Fecha,Referencia,Concepto,Monto\n"
        '22/12/2026,998877,PAGO MOVIL ENVIADO,"-25.500,50"\n'
    )
    bdv_rows = parse_bank_statement("BDV", bdv_csv)
    assert len(bdv_rows) == 1
    assert bdv_rows[0].direction == "OUT"
    assert bdv_rows[0].amount == 25500.50
    assert bdv_rows[0].channel == "PAGO_MOVIL"


def test_ingest_idempotent_usdt_conversion_rules_and_weekly_summary(finance_client):
    client, db, user, banesco, _bdv, _binance = finance_client

    # Add a custom rule: FARMATODO -> EXPENSE_PERSONAL / Salud
    rule_res = client.post(
        "/admin/finance/rules",
        json={
            "name": "Farmatodo salud",
            "provider": "BANESCO",
            "keyword": "farmatodo",
            "classification": "EXPENSE_PERSONAL",
            "category": "Salud",
        },
    )
    assert rule_res.status_code == 201

    # Seed a completed exchange transaction with 20 USDT profit for the user on Monday 2026-12-21
    tx = Transaction(
        user_id=user.id,
        from_amount=500.0,
        to_amount=500000.0,
        exchange_rate=1000.0,
        status=TransactionStatus.COMPLETED,
        completed_at=datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc),
    )
    db.add(tx)
    db.flush()
    db.add(
        TransactionProfitSplit(
            transaction_id=tx.id,
            user_id=user.id,
            profit_percentage=4.0,
            profit_amount=20.0,
            profit_amount_usdt=20.0,
        )
    )
    db.commit()

    # Ingest 2 Banesco movements via companion scraper endpoint:
    # 1) 30,000 Bs (= 30 USDT) at Farmatodo -> EXPENSE_PERSONAL / Salud (exceeds 20 USDT profit!)
    # 2) 100,000 Bs (= 100 USDT) P2P -> BUSINESS_FLOW (must NOT count as personal expense)
    payload = {
        "provider": "BANESCO",
        "source": "PLAYWRIGHT_LOCAL",
        "current_balance": 250000.0,
        "items": [
            {
                "external_id": "banesco:ref1",
                "occurred_at": "2026-12-22T15:00:00Z",
                "direction": "OUT",
                "amount": 30000.0,
                "currency": "VES",
                "channel": "CARD_POS",
                "description": "COMPRA POS FARMATODO CARACAS",
                "reference": "ref1",
            },
            {
                "external_id": "banesco:ref2",
                "occurred_at": "2026-12-22T16:00:00Z",
                "direction": "OUT",
                "amount": 100000.0,
                "currency": "VES",
                "channel": "BINANCE_P2P",
                "description": "PAGO CAMBIO CLIENTE",
                "reference": "ref2",
            },
        ],
    }
    res1 = client.post("/finance/ingest", json=payload)
    assert res1.status_code == 200
    assert res1.json()["inserted_count"] == 2

    # Re-ingesting the same items is idempotent (0 new inserts)
    res2 = client.post("/finance/ingest", json=payload)
    assert res2.status_code == 200
    assert res2.json()["inserted_count"] == 0

    # Weekly summary for week of 2026-12-21
    summary = client.get("/admin/finance/summary?week_start=2026-12-21").json()
    assert summary["exchange_profits_usdt"] == 20.0
    assert summary["total_income_usdt"] == 20.0
    assert summary["total_expenses_usdt"] == 30.0
    assert summary["net_usdt"] == -10.0
    assert summary["health_status"] == "OVERSPENDING"
    assert summary["business_flow_out_usdt"] == 100.0
    assert summary["expenses_by_category"] == [{"category": "Salud", "amount_usdt": 30.0}]


def test_balance_sheet_usd_bcv_pocket_deficit_and_snapshots(finance_client):
    client, _db, _user, banesco, _bdv, binance_acc = finance_client

    # Update Banesco (100,000 Bs = 100 USDT) and Binance (92.62 USDT)
    assert client.patch(f"/admin/finance/accounts/{banesco.uuid}", json={"current_balance": 100000.0}).status_code == 200
    assert client.patch(f"/admin/finance/accounts/{binance_acc.uuid}", json={"current_balance": 92.62}).status_code == 200

    # Create manual USD Cash account ($380)
    cash_res = client.post(
        "/admin/finance/accounts",
        json={
            "provider": "CASH_USD",
            "account_type": "CASH",
            "label": "Efectivo USD Físico",
            "currency": "USD",
            "current_balance": 380.0,
        },
    )
    assert cash_res.status_code == 201
    assert cash_res.json()["current_balance_usdt"] == 380.0

    # Add Dionis receivable (4,000,000 COP / 4000 = 1000 USDT)
    r_dionis = client.post(
        "/admin/finance/obligations",
        json={"side": "RECEIVABLE", "person_name": "Dionis", "currency": "COP", "amount": 4000000.0},
    )
    assert r_dionis.status_code == 201
    assert r_dionis.json()["amount_usdt"] == 1000.0

    # Add Brayan cash custody ($480 USD -> causes -$100 CASH pocket deficit!)
    r_brayan = client.post(
        "/admin/finance/obligations",
        json={"side": "LIABILITY", "person_name": "Brayan", "currency": "USD", "amount": 480.0},
    )
    assert r_brayan.status_code == 201

    # Add Fabiola liability ($509 USD_BCV -> 509 * 800 BCV = 407,200 Bs / 1000 = 407.20 USDT!)
    r_fabiola = client.post(
        "/admin/finance/obligations",
        json={"side": "LIABILITY", "person_name": "Fabiola", "currency": "USD_BCV", "amount": 509.0},
    )
    assert r_fabiola.status_code == 201
    assert r_fabiola.json()["ves_equivalent"] == 407200.0
    assert r_fabiola.json()["amount_usdt"] == 407.2

    bs = client.get("/admin/finance/balance-sheet").json()
    # Liquid = 100 + 92.62 + 380 = 572.62
    assert bs["liquid_usdt"] == 572.62
    assert bs["receivables_usdt"] == 1000.0
    assert bs["liabilities_usdt"] == 887.2
    assert bs["net_worth_usdt"] == 685.42
    cash_pocket = next(p for p in bs["pockets"] if p["pocket"] == "CASH")
    assert cash_pocket["net_usdt"] == -100.0
    assert cash_pocket["status"] == "DEFICIT"
    assert any(a["tone"] == "error" and "100.00" in a["title"] for a in bs["alerts"])

    # Adjust Brayan custody (-$100 paid back) -> cash pocket becomes 0 OK
    adj_res = client.post(
        f"/admin/finance/obligations/{r_brayan.json()['uuid']}/adjust",
        json={"delta": -100.0, "note": "Entregado en efectivo"},
    )
    assert adj_res.status_code == 200
    assert adj_res.json()["amount"] == 380.0
    assert len(adj_res.json()["recent_adjustments"]) == 1

    # Save snapshot
    snap_res = client.post("/admin/finance/snapshots", json={"label": "Corte inicial"})
    assert snap_res.status_code == 201
    assert snap_res.json()["net_worth_usdt"] == 785.42
    snaps = client.get("/admin/finance/snapshots").json()
    assert len(snaps) == 1


def test_quick_entry_colombia_auto_calculates_4pct_profit(finance_client):
    client, _db, _user, _banesco, _bdv, _binance = finance_client

    res = client.post(
        "/admin/finance/quick-entry",
        json={
            "kind": "EXCHANGE_COL",
            "currency": "COP",
            "amount": 400000.0,  # 100 USDT at 4000 COP/USDT
            "my_profit_pct": 4.0,
            "partner_profit_pct": 4.0,
            "description": "Cambio cliente Dionis",
            "occurred_at": "2026-12-26T15:00:00Z",
        },
    )
    assert res.status_code == 201
    data = res.json()
    assert data["volume_usdt"] == 100.0
    assert data["my_profit_usdt"] == 4.0
    assert data["partner_profit_usdt"] == 4.0
    assert len(data["created_movement_uuids"]) == 2

    # Verify it flows directly into weekly summary exchange_profits_usdt!
    summary = client.get("/admin/finance/summary?week_start=2026-12-26").json()
    assert summary["exchange_profits_usdt"] == 4.0
    assert summary["business_flow_in_usdt"] == 100.0
