"""Router de Finanzas Personales: Banesco, BDV, Binance y Balance Semanal en USDT."""

import uuid as _uuid
from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.core.bot_auth import BotPrincipal, get_bot_principal
from app.core.dependencies import get_moderator_user
from app.core.timezones import day_bounds
from app.database.connection import get_db
from app.models.finance import FinanceMovement
from app.models.user import User
from app.repositories.finance_repository import FinanceRepository
from app.schemas.finance import (
    FinanceAccountCreateRequest,
    FinanceAccountResponse,
    FinanceAccountUpdateRequest,
    FinanceCsvImportRequest,
    FinanceIngestRequest,
    FinanceIngestResponse,
    FinanceMovementCreateRequest,
    FinanceMovementListResponse,
    FinanceMovementResponse,
    FinanceMovementUpdateRequest,
    FinanceRuleCreateRequest,
    FinanceRuleResponse,
    FinanceSyncRunResponse,
    WeeklyFinanceSummaryResponse,
)
from app.services.binance_account_service import BinanceConfigError
from app.services.finance_service import FinanceService

router = APIRouter(tags=["Finance"])


def _serialize_movement(m: FinanceMovement) -> FinanceMovementResponse:
    acc = m.account
    return FinanceMovementResponse(
        uuid=m.uuid,
        account_uuid=acc.uuid if acc else "",
        account_label=acc.label if acc else "",
        provider=acc.provider if acc else "",
        external_id=m.external_id,
        occurred_at=m.occurred_at,
        direction=m.direction,
        amount=m.amount,
        currency=m.currency,
        amount_usdt=m.amount_usdt,
        usdt_rate_used=m.usdt_rate_used,
        channel=m.channel,
        classification=m.classification,
        category=m.category,
        description=m.description,
        counterparty=m.counterparty,
        reference=m.reference,
        matched_operation_uuid=m.matched_operation_uuid,
        is_manual=bool(m.is_manual),
        classification_locked=bool(m.classification_locked),
    )


# ---------- Weekly Summary ----------

@router.get("/admin/finance/summary", response_model=WeeklyFinanceSummaryResponse)
def get_weekly_summary(
    week_start: Optional[date] = Query(None, description="Fecha de cualquier día de la semana (yyyy-mm-dd)"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    svc = FinanceService(db)
    summary = svc.get_weekly_summary(user_id=current_user.id, week_start=week_start)
    summary["accounts"] = [FinanceAccountResponse.model_validate(a) for a in summary["accounts"]]
    return WeeklyFinanceSummaryResponse(**summary)


# ---------- Accounts ----------

@router.get("/admin/finance/accounts", response_model=list[FinanceAccountResponse])
def list_accounts(
    active_only: bool = Query(True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = FinanceRepository(db)
    return [FinanceAccountResponse.model_validate(a) for a in repo.list_accounts(active_only=active_only)]


@router.post("/admin/finance/accounts", response_model=FinanceAccountResponse, status_code=status.HTTP_201_CREATED)
def create_account(
    payload: FinanceAccountCreateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = FinanceRepository(db)
    acc = repo.create_account(
        provider=payload.provider,
        account_type=payload.account_type,
        label=payload.label,
        currency=payload.currency,
        account_number_last4=payload.account_number_last4,
        current_balance=payload.current_balance,
    )
    return FinanceAccountResponse.model_validate(acc)


@router.patch("/admin/finance/accounts/{account_uuid}", response_model=FinanceAccountResponse)
def update_account(
    account_uuid: str,
    payload: FinanceAccountUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = FinanceRepository(db)
    acc = repo.get_account_by_uuid(account_uuid)
    if acc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cuenta no encontrada")
    bal_usdt = None
    if payload.current_balance is not None:
        bal_usdt, _ = FinanceService(db).convert_to_usdt(payload.current_balance, acc.currency)
    updated = repo.update_account(
        acc,
        label=payload.label,
        account_number_last4=payload.account_number_last4,
        current_balance=payload.current_balance,
        current_balance_usdt=bal_usdt,
        is_active=payload.is_active,
    )
    return FinanceAccountResponse.model_validate(updated)


# ---------- Movements ----------

@router.get("/admin/finance/movements", response_model=FinanceMovementListResponse)
def list_movements(
    account_uuid: Optional[str] = Query(None),
    classification: Optional[str] = Query(None),
    channel: Optional[str] = Query(None),
    direction: Optional[str] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = FinanceRepository(db)
    account_id = None
    if account_uuid:
        acc = repo.get_account_by_uuid(account_uuid)
        if acc is None:
            return FinanceMovementListResponse(items=[], total=0)
        account_id = acc.id
    start, end = day_bounds(date_from, date_to)
    items, total = repo.list_movements(
        account_id=account_id,
        classification=classification,
        channel=channel,
        direction=direction,
        date_from=start,
        date_to=end,
        search=search,
        limit=limit,
        offset=(page - 1) * limit,
    )
    return FinanceMovementListResponse(
        items=[_serialize_movement(m) for m in items],
        total=total,
    )


@router.post("/admin/finance/movements", response_model=FinanceMovementResponse, status_code=status.HTTP_201_CREATED)
def create_manual_movement(
    payload: FinanceMovementCreateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = FinanceRepository(db)
    acc = repo.get_account_by_uuid(payload.account_uuid)
    if acc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cuenta no encontrada")
    svc = FinanceService(db)
    ext_id = f"manual:{_uuid.uuid4()}"
    svc.ingest_items(
        account=acc,
        source="MANUAL",
        items=[
            {
                "external_id": ext_id,
                "occurred_at": payload.occurred_at or datetime.now(timezone.utc),
                "direction": payload.direction,
                "amount": payload.amount,
                "currency": payload.currency or acc.currency,
                "channel": payload.channel,
                "classification": payload.classification,
                "category": payload.category,
                "description": payload.description,
                "counterparty": payload.counterparty,
                "reference": payload.reference,
                "is_manual": True,
                "classification_locked": True,
            }
        ],
    )
    created = repo.get_movement_by_external_id(acc.id, ext_id)
    return _serialize_movement(created)


@router.patch("/admin/finance/movements/{movement_uuid}", response_model=FinanceMovementResponse)
def update_movement(
    movement_uuid: str,
    payload: FinanceMovementUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = FinanceRepository(db)
    mov = repo.get_movement_by_uuid(movement_uuid)
    if mov is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movimiento no encontrado")
    updated = repo.update_movement(
        mov,
        classification=payload.classification,
        category=payload.category,
        description=payload.description,
        classification_locked=True if payload.classification is not None else None,
    )
    return _serialize_movement(updated)


@router.post("/admin/finance/movements/import", response_model=FinanceIngestResponse)
def import_bank_csv(
    payload: FinanceCsvImportRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = FinanceRepository(db)
    acc = repo.get_account_by_uuid(payload.account_uuid)
    if acc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cuenta no encontrada")
    fetched, inserted = FinanceService(db).import_bank_csv(acc, payload.csv_content)
    return FinanceIngestResponse(
        account_uuid=acc.uuid,
        fetched_count=fetched,
        inserted_count=inserted,
    )


# ---------- Sync (Binance + Companion Scraper Ingest) ----------

@router.post("/admin/finance/sync/binance", response_model=FinanceIngestResponse)
async def sync_binance_now(
    days: int = Query(14, ge=1, le=90),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    svc = FinanceService(db)
    try:
        fetched, inserted, _bal = await svc.sync_binance(days=days)
    except BinanceConfigError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Error Binance: {exc}")
    acc = FinanceRepository(db).get_account_by_provider("BINANCE")
    return FinanceIngestResponse(
        account_uuid=acc.uuid if acc else "",
        fetched_count=fetched,
        inserted_count=inserted,
    )


@router.post("/admin/finance/reconcile")
def reconcile_binance_and_banks(
    days: int = Query(30, ge=1, le=180),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    """Cruza movimientos de Binance P2P (VES) con Banesco/BDV y marca los pares como TRANSFER_INTERNAL."""
    return FinanceService(db).reconcile_binance_and_banks(days=days)


@router.post("/finance/ingest", response_model=FinanceIngestResponse)
def ingest_from_companion_scraper(
    payload: FinanceIngestRequest,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Endpoint autenticado con X-Bot-Token para el script local Playwright de Banesco/BDV."""
    repo = FinanceRepository(db)
    acc = (
        repo.get_account_by_uuid(payload.account_uuid)
        if payload.account_uuid
        else repo.get_account_by_provider(payload.provider)
    )
    if acc is None:
        acc = repo.create_account(
            provider=payload.provider.upper(),
            account_type="BANK",
            label=f"{payload.provider.upper()} (Bs)",
            currency="VES",
        )
    fetched, inserted = FinanceService(db).ingest_items(
        account=acc,
        source=payload.source,
        reported_balance=payload.current_balance,
        items=[item.model_dump() for item in payload.items],
    )
    return FinanceIngestResponse(
        account_uuid=acc.uuid,
        fetched_count=fetched,
        inserted_count=inserted,
    )


# ---------- Rules & Sync Runs ----------

@router.get("/admin/finance/rules", response_model=list[FinanceRuleResponse])
def list_rules(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    return [FinanceRuleResponse.model_validate(r) for r in FinanceRepository(db).list_rules(active_only=False)]


@router.post("/admin/finance/rules", response_model=FinanceRuleResponse, status_code=status.HTTP_201_CREATED)
def create_rule(
    payload: FinanceRuleCreateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    rule = FinanceRepository(db).create_rule(
        name=payload.name,
        provider=payload.provider,
        channel=payload.channel,
        direction=payload.direction,
        keyword=payload.keyword,
        classification=payload.classification,
        category=payload.category,
        priority=payload.priority,
    )
    return FinanceRuleResponse.model_validate(rule)


@router.delete("/admin/finance/rules/{rule_uuid}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(
    rule_uuid: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    if not FinanceRepository(db).delete_rule(rule_uuid):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Regla no encontrada")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/admin/finance/sync-runs", response_model=list[FinanceSyncRunResponse])
def list_sync_runs(
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    return [FinanceSyncRunResponse.model_validate(r) for r in FinanceRepository(db).list_sync_runs(limit=limit)]
