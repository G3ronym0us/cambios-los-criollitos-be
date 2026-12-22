"""
Router para el bot de WhatsApp. Todos los endpoints requieren X-Bot-Token
(o JWT humano para inspección desde el frontend, si aplica más adelante).
"""

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.orm import Session

from app.core.bot_auth import BotPrincipal, get_bot_principal
from app.database.connection import get_db
from app.models.whatsapp_client import WhatsAppClient
from app.models.whatsapp_operation import WhatsAppOperationScenario
from app.models.whatsapp_payment import WhatsAppIncomingPayment, WhatsAppOutgoingPayment
from app.schemas.bot_config import (
    BotRuntimeConfigResponse,
    BotStatusReportRequest,
    BotStatusReportResponse,
)
from app.repositories.bot_config_repository import BotConfigRepository
from app.repositories.currency_pair_repository import CurrencyPairRepository
from app.repositories.whatsapp_client_repository import WhatsAppClientRepository
from app.schemas.whatsapp import (
    WhatsAppAnalysisLog,
    WhatsAppAnalysisLogResponse,
    WhatsAppSourceMessage,
    WhatsAppSourceMessageLookup,
    WhatsAppSourceMessageResponse,
    BcvRateResponse,
    WhatsAppBalanceCredit,
    WhatsAppBalanceDebit,
    WhatsAppClientResponse,
    WhatsAppClientUpsert,
    WhatsAppCreateOpFromPayment,
    WhatsAppForwardToGroup,
    WhatsAppIrrelevant,
    WhatsAppOperationApprove,
    WhatsAppOperationCancel,
    WhatsAppOperationComplete,
    WhatsAppOperationCreate,
    WhatsAppOperationList,
    WhatsAppOperationNotes,
    WhatsAppOperationResponse,
    WhatsAppOperationScenarioUpdate,
    WhatsAppPartnerList,
    WhatsAppPartnerResponse,
    WhatsAppPaymentCreate,
    WhatsAppPendingDepositCreate,
    WhatsAppPaymentLink,
    WhatsAppPaymentUpdate,
    WhatsAppPersonalExpense,
    WhatsAppStatsResponse,
    EmailVerificationResponse,
)
from app.schemas.operation_match import (
    ForwardedMatchRequest,
    ForwardedMatchResponse,
    OutgoingMatchRequest,
    OutgoingMatchResponse,
)
from app.services.analysis_log_service import AnalysisLogService
from app.services.bank_email_service import BankEmailService
from app.services.bcv_service import fetch_bcv_rate, get_cached_bcv_rate, latest_bcv_rate
from app.services.operation_match_service import (
    ForwardedCriteria,
    OperationMatchService,
    OutgoingCriteria,
)
from app.schemas.client_account import AccountResolveResponse
from app.services.whatsapp_balance_service import WhatsAppBalanceService
from app.services.fund_pending_deposit_service import FundPendingDepositService
from app.services.whatsapp_client_account_service import WhatsAppClientAccountService
from app.services.whatsapp_payment_service import WhatsAppPaymentService
from app.services.whatsapp_quote_service import QuoteServiceError, WhatsAppQuoteService


_TABLE = Path(..., pattern="^(incoming|outgoing)$")


router = APIRouter(prefix="/whatsapp", tags=["WhatsApp"])


def _handle_service_error(exc: QuoteServiceError):
    raise HTTPException(status_code=exc.http_status, detail={"code": exc.code, "message": exc.message})


# ---------- Operations ----------

@router.post(
    "/operations",
    response_model=WhatsAppOperationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_operation(
    payload: WhatsAppOperationCreate,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Crea una cotización normal o BCV en el backend."""
    service = WhatsAppQuoteService(db)
    try:
        op = service.create_quote(payload)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.patch("/operations/{op_uuid}/approve", response_model=WhatsAppOperationResponse)
def approve_operation(
    op_uuid: UUID,
    payload: WhatsAppOperationApprove,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppQuoteService(db)
    try:
        op = service.approve_quote(op_uuid, payload)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.patch("/operations/{op_uuid}/cancel", response_model=WhatsAppOperationResponse)
def cancel_operation(
    op_uuid: UUID,
    payload: WhatsAppOperationCancel,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppQuoteService(db)
    try:
        op = service.cancel_operation(op_uuid, payload)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.patch("/operations/{op_uuid}/restore", response_model=WhatsAppOperationResponse)
def restore_operation(
    op_uuid: UUID,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Revierte una cancelación reciente (CANCELLED → QUOTED). Lo usa el bot al
    detectar que una 'corrección de monto' era en realidad una operación aparte."""
    service = WhatsAppQuoteService(db)
    try:
        op = service.restore_quote(op_uuid)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.patch("/operations/{op_uuid}/complete", response_model=WhatsAppOperationResponse)
def complete_operation(
    op_uuid: UUID,
    payload: WhatsAppOperationComplete,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppQuoteService(db)
    try:
        op = service.complete_operation(op_uuid, payload, principal.service_user)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.patch("/operations/{op_uuid}/notes", response_model=WhatsAppOperationResponse)
def attach_notes(
    op_uuid: UUID,
    payload: WhatsAppOperationNotes,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Adjunta/actualiza notas (datos de pago) en una op activa; opcionalmente QUOTED→PENDING."""
    service = WhatsAppQuoteService(db)
    try:
        op = service.attach_notes(op_uuid, payload.notes, payload.set_pending)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.patch("/operations/{op_uuid}/delivered", response_model=WhatsAppOperationResponse)
def mark_delivered(
    op_uuid: UUID,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Recibe los USD, completa la operación y asegura su transacción."""
    service = WhatsAppQuoteService(db)
    try:
        op = service.mark_delivered(op_uuid, principal.service_user)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.patch("/operations/{op_uuid}/scenario", response_model=WhatsAppOperationResponse)
def set_operation_scenario(
    op_uuid: UUID,
    payload: WhatsAppOperationScenarioUpdate,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Clasifica/edita el escenario, grupo (por uuid o group_jid) y receptor del entrante."""
    service = WhatsAppQuoteService(db)
    try:
        op = service.set_scenario(op_uuid, payload, principal.service_user)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.get("/partners", response_model=WhatsAppPartnerList)
def list_partners(
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Socios (FundGroupMember con whatsapp_phone) que reportan entrantes desde su número."""
    service = WhatsAppQuoteService(db)
    partners = [WhatsAppPartnerResponse.model_validate(p) for p in service.list_partners()]
    return WhatsAppPartnerList(partners=partners, total=len(partners))


@router.get("/operations/stats", response_model=WhatsAppStatsResponse)
def get_stats(
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Conteos por estado + completados hoy, para el dashboard."""
    service = WhatsAppQuoteService(db)
    return WhatsAppStatsResponse(**service.get_stats())


@router.get("/operations/active", response_model=Optional[WhatsAppOperationResponse])
def get_active_operation(
    phone: str = Query(..., min_length=4, max_length=32),
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppQuoteService(db)
    op = service.get_active_for_phone(phone)
    if op is None:
        return None
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.get("/operations/{op_uuid}", response_model=WhatsAppOperationResponse)
def get_operation(
    op_uuid: UUID,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppQuoteService(db)
    op = service.get_by_uuid(op_uuid)
    if op is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Operation no encontrada"})
    return WhatsAppOperationResponse.model_validate(op.dict())


@router.post("/operations/{op_uuid}/message", response_model=WhatsAppSourceMessageResponse, status_code=status.HTTP_201_CREATED)
def record_source_message(
    op_uuid: UUID,
    payload: WhatsAppSourceMessage,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """
    Deja constancia de qué mensaje del cliente originó esta cotización. Sostiene tres cosas:
    informar el revoke de ese mensaje, decidir si una corrección reemplaza a la cotización
    anterior, y etiquetar VIA_PARTNER la op de ESE mensaje (y no «la activa del teléfono»,
    que se desalinea cuando un socio dispara varias en el mismo segundo).
    """
    service = WhatsAppQuoteService(db)
    try:
        row = service.record_source_message(op_uuid, payload.wa_message_id, payload.client_phone)
    except QuoteServiceError as exc:
        _handle_service_error(exc)
    return WhatsAppSourceMessageResponse(
        operation_uuid=row.operation.uuid, client_phone=row.client_phone,
        wa_message_id=row.wa_message_id,
    )


@router.post("/operations/by-message", response_model=WhatsAppSourceMessageResponse)
def find_operation_by_source_message(
    payload: WhatsAppSourceMessageLookup,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Qué operación nació de alguno de estos ids de mensaje. Sin coincidencia, todo null."""
    row = WhatsAppQuoteService(db).find_by_source_messages(payload.wa_message_ids)
    if row is None:
        return WhatsAppSourceMessageResponse()
    return WhatsAppSourceMessageResponse(
        operation_uuid=row.operation.uuid, client_phone=row.client_phone,
        wa_message_id=row.wa_message_id,
    )


@router.post(
    "/analyses",
    response_model=WhatsAppAnalysisLogResponse,
    status_code=status.HTTP_201_CREATED,
)
def log_message_analysis(
    payload: WhatsAppAnalysisLog,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """
    Registra qué leyó el analizador y qué dedujo. Es corpus, no decisión.

    El bot llama sin esperar la respuesta, así que este endpoint no puede tener efectos
    sobre nada más: escribe una fila en una tabla que nadie lee en caliente y devuelve el
    uuid por si algún día hace falta enganchar la etiqueta desde el front.
    """
    row = AnalysisLogService(db).record(
        client_phone=payload.client_phone,
        messages=payload.messages,
        output=payload.output,
        wa_message_id=payload.wa_message_id,
        analyzer=payload.analyzer,
        context=payload.context,
    )
    return WhatsAppAnalysisLogResponse(uuid=row.uuid)


@router.get("/operations", response_model=WhatsAppOperationList)
def list_operations(
    phone: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    since: Optional[datetime] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    delivery_status: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppQuoteService(db)
    try:
        # El bot no pagina: se queda con la página que pide y descarta el total.
        ops, _total = service.list_operations(
            phone=phone, status=status_filter, since=since, limit=limit, delivery_status=delivery_status
        )
    except QuoteServiceError as exc:
        _handle_service_error(exc)

    # Flags de pagos ya vinculados (mismo criterio que el endpoint del operador):
    # el matcher del bot los usa para NO volver a matchear una op que ya tiene su
    # saliente (evita que dos comprobantes del mismo monto caigan en la misma op).
    op_ids = [op.id for op in ops]
    inc_taken: set[int] = set()
    out_taken: set[int] = set()
    if op_ids:
        inc_taken = {
            r[0] for r in db.query(WhatsAppIncomingPayment.whatsapp_operation_id)
            .filter(WhatsAppIncomingPayment.whatsapp_operation_id.in_(op_ids)).distinct().all()
        }
        out_taken = {
            r[0] for r in db.query(WhatsAppOutgoingPayment.whatsapp_operation_id)
            .filter(WhatsAppOutgoingPayment.whatsapp_operation_id.in_(op_ids)).distinct().all()
        }

    items = []
    for op in ops:
        d = op.dict()
        d["has_incoming_payment"] = op.id in inc_taken
        d["has_outgoing_payment"] = op.id in out_taken
        items.append(WhatsAppOperationResponse.model_validate(d))
    return WhatsAppOperationList(operations=items, total=len(items))


# ---------- Matching ----------

@router.post("/operations/match", response_model=OutgoingMatchResponse)
def match_operation_for_payment(
    payload: OutgoingMatchRequest,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """
    Qué operación corresponde a un comprobante recién leído, de cualquiera de los dos lados.
    El bot vincula sola la que devuelva este endpoint, así que la política es conservadora:
    ante cualquier ambigüedad responde null y el comprobante queda suelto para que lo vincule
    el operador desde el front.

    Antes esta lógica vivía en el bot (`selectOperationForOutgoing`) y del lado entrante no
    existía —se usaba la op abierta más reciente del cliente, sin comparar monto ni mirar si
    ya tenía comprobante—. Ver `app/services/operation_match_service.py`.
    """
    scenario = None
    if payload.scenario:
        try:
            scenario = WhatsAppOperationScenario(payload.scenario.upper())
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "validation", "message": f"scenario inválido: {payload.scenario}"},
            )

    criteria = OutgoingCriteria(
        amount=payload.amount,
        currency=payload.currency,
        identification=payload.identification,
        phone_to=payload.phone_to,
        bank_to=payload.bank_to,
        account_number=payload.account_number,
        window_hours=payload.window_hours,
    )
    op = OperationMatchService(db).auto_match(
        criteria,
        table=payload.table,
        phone=payload.client_phone,
        group_jid=payload.group_jid,
        scenario=scenario,
        limit=payload.limit,
    )
    if op is None:
        return OutgoingMatchResponse()
    return OutgoingMatchResponse(operation_uuid=str(op.uuid), operation=op.dict())


@router.post("/payments/incoming/match-forwarded", response_model=ForwardedMatchResponse)
def match_forwarded_incoming(
    payload: ForwardedMatchRequest,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """
    Qué pago entrante es el comprobante que el operador acaba de reenviar a un grupo — el mismo
    comprobante saliendo como asiento contable. Tolerancia ±0,1% y ventana de 60 min, y nunca
    un entrante ya reenviado a otro grupo. Fuera de Zelle exige además referencia o huella de
    OCR coincidente.
    """
    criteria = ForwardedCriteria(
        provider=payload.provider,
        amount=payload.amount,
        currency=payload.currency,
        reference=payload.reference,
        identification=payload.identification,
        phone_to=payload.phone_to,
        raw_text=payload.raw_text,
        window_minutes=payload.window_minutes,
    )
    match = OperationMatchService(db).auto_match_forwarded_incoming(criteria)
    if match is None:
        return ForwardedMatchResponse()
    return ForwardedMatchResponse(payment_id=match.id, payment=match.dict())


@router.post(
    "/payments/incoming/{payment_id}/verify-by-email",
    response_model=EmailVerificationResponse,
)
def verify_incoming_by_email(
    payment_id: int,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """
    ¿Llegó al correo del banco un pago del mismo monto que este comprobante?

    Lo llama el bot cuando el operador reenvía una captura de Zelle al grupo. Si el correo
    ya estaba, responde `confirmed` con el texto para el operador; si no, deja la
    verificación pendiente y el poller avisa cuando aparezca (o cuando venza).
    """
    result = BankEmailService(db).request_verification(
        payment_id, now=datetime.now(timezone.utc)
    )
    return EmailVerificationResponse(**result)


# ---------- Clients ----------

@router.get("/clients/{phone}", response_model=WhatsAppClientResponse)
def get_client(
    phone: str,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    client = WhatsAppClientRepository(db).get_by_phone(phone)
    if client is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Cliente no encontrado"})
    return WhatsAppClientResponse.model_validate(client.dict())


@router.get("/clients/{phone}/accounts/resolve", response_model=AccountResolveResponse)
def resolve_client_account(
    phone: str,
    alias: str,
    currency: str,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """
    Resuelve el nombre que el cliente escribió ("a yelitza") contra su libreta.

    MATCH sólo si empareja exactamente una cuenta de esa moneda: pagarle a la persona
    equivocada es caro, así que ante dos candidatas el bot no inyecta nada.
    """
    service = WhatsAppClientAccountService(db)
    return service.resolve(phone, alias, currency)


@router.put("/clients/{phone}", response_model=WhatsAppClientResponse)
def upsert_client(
    phone: str,
    payload: WhatsAppClientUpsert,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppQuoteService(db)
    client = service.upsert_client(phone, payload.display_name)

    if payload.preferred_pair_symbol is not None:
        pair_repo = CurrencyPairRepository(db)
        pair = pair_repo.get_by_symbol(payload.preferred_pair_symbol)
        if pair is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "pair_not_found", "message": f"Par {payload.preferred_pair_symbol} no existe"},
            )
        client.preferred_pair_id = pair.id
    elif "preferred_pair_uuid" in payload.model_fields_set:
        if payload.preferred_pair_uuid is None:
            client.preferred_pair_id = None
        else:
            pair_repo = CurrencyPairRepository(db)
            pair = pair_repo.get_by_uuid(payload.preferred_pair_uuid)
            if pair is None:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "pair_not_found", "message": "Currency pair no existe"},
                )
            client.preferred_pair_id = pair.id

    if payload.is_tracked is not None:
        client.is_tracked = payload.is_tracked
    if payload.is_blocked is not None:
        client.is_blocked = payload.is_blocked
    if payload.is_usdt_authorized is not None:
        client.is_usdt_authorized = payload.is_usdt_authorized
    if payload.is_rate_setter is not None:
        client.is_rate_setter = payload.is_rate_setter
    if "default_payment_info" in payload.model_fields_set:
        WhatsAppClientAccountService(db).set_default_account(
            client, payload.default_payment_info, payload.default_payment_currency
        )

    db.commit()
    db.refresh(client)
    return WhatsAppClientResponse.model_validate(client.dict())


# ---------- Saldo a favor (ledger) ----------

@router.get("/clients/{phone}/balance")
def get_client_balance(
    phone: str,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Saldo a favor + movimientos del cliente (por teléfono). {balance, currency, entries}."""
    try:
        return WhatsAppBalanceService(db).summary_by_phone(phone)
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.post("/payments/incoming/{payment_id}/credit-balance", status_code=status.HTTP_201_CREATED)
def credit_balance_from_incoming(
    payment_id: int,
    payload: WhatsAppBalanceCredit,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Acredita un pago entrante (Zelle/PayPal/USD) como saldo a favor del cliente."""
    try:
        return WhatsAppBalanceService(db).credit_from_incoming(
            payment_id, payload.amount, payload.notes,
            created_by_user_id=principal.service_user.id,
        )
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.post("/operations/{op_uuid}/debit-balance", status_code=status.HTTP_201_CREATED)
def debit_balance_for_operation(
    op_uuid: UUID,
    payload: WhatsAppBalanceDebit,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Debita saldo del cliente por una operación de abono (default: from_amount USD)."""
    try:
        return WhatsAppBalanceService(db).debit_for_operation(
            op_uuid, payload.amount, payload.notes,
            created_by_user_id=principal.service_user.id,
        )
    except QuoteServiceError as exc:
        _handle_service_error(exc)


# ---------- Payments (comprobantes OCR) ----------

@router.get("/payments/corrected")
def list_corrected_payments(
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    return WhatsAppPaymentService(db).list_corrected()


@router.post("/payments/{table}", status_code=status.HTTP_201_CREATED)
def create_payment(
    payload: WhatsAppPaymentCreate,
    table: str = _TABLE,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppPaymentService(db)
    try:
        return service.create_payment(table, payload)
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.get("/payments/{table}")
def list_payments(
    table: str = _TABLE,
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppPaymentService(db)
    try:
        return service.list_payments(table, limit)
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.patch("/payments/{table}/{payment_id}")
def update_payment(
    payment_id: int,
    payload: WhatsAppPaymentUpdate,
    table: str = _TABLE,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppPaymentService(db)
    try:
        return service.update_payment(table, payment_id, payload.dict(exclude_unset=True))
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.put("/payments/{table}/{payment_id}/operation")
def link_payment_operation(
    payment_id: int,
    payload: WhatsAppPaymentLink,
    table: str = _TABLE,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppPaymentService(db)
    try:
        # El bot no tiene con quién confirmar: si su desvinculado deja la op sin comprobantes,
        # se conserva y queda firmada a nombre del usuario de servicio (el operador la ve
        # marcada "sin pago asociado" en el panel). El cuadro de decisión es del front.
        return service.set_operation(
            table,
            payment_id,
            payload.operation_uuid,
            completing_user=principal.service_user,
            orphan_action=payload.orphan_action or "KEEP",
            orphan_note=payload.orphan_note or "Desvinculado por el bot",
        )
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.post("/payments/{table}/{payment_id}/create-operation")
def create_operation_from_payment(
    payment_id: int,
    payload: WhatsAppCreateOpFromPayment,
    table: str = _TABLE,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppPaymentService(db)
    try:
        return service.create_operation_from_payment(
            table, payment_id, payload.from_currency, payload.to_currency,
            payload.from_amount, payload.to_amount,
            recorded_by_user_id=principal.service_user.id,
        )
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.patch("/payments/incoming/{payment_id}/forward-to-group")
def forward_incoming_to_group(
    payment_id: int,
    payload: WhatsAppForwardToGroup,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Marca un pago entrante como contabilizado en un grupo (ZELLE_DIRECT). No crea saliente."""
    service = WhatsAppPaymentService(db)
    try:
        return service.mark_incoming_forwarded_to_group(
            payment_id, payload.group_jid, payload.group_uuid, payload.manager_phone
        )
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.patch("/payments/outgoing/{payment_id}/personal-expense")
def set_personal_expense(
    payment_id: int,
    payload: WhatsAppPersonalExpense,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppPaymentService(db)
    try:
        return service.set_personal_expense(payment_id, payload.is_personal_expense, payload.personal_description)
    except QuoteServiceError as exc:
        _handle_service_error(exc)


@router.patch("/payments/outgoing/{payment_id}/irrelevant")
def set_irrelevant(
    payment_id: int,
    payload: WhatsAppIrrelevant,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    service = WhatsAppPaymentService(db)
    try:
        return service.set_irrelevant("outgoing", payment_id, payload.is_irrelevant, payload.irrelevant_description)
    except QuoteServiceError as exc:
        _handle_service_error(exc)


# ---------- Depósitos pendientes (detectados por el bot en el grupo) ----------

@router.post("/pending-deposits", status_code=status.HTTP_201_CREATED)
def create_pending_deposit(
    payload: WhatsAppPendingDepositCreate,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """
    Un gestor reportó un comprobante → crea un depósito PENDING (confirmable en /admin/funds).

    El comprobante puede venir del grupo del fondo o del chat directo con el gestor, según
    cómo se lleve ese fondo.
    """
    service = FundPendingDepositService(db)
    try:
        return service.create_pending(
            group_jid=payload.group_jid,
            manager_phone=payload.manager_phone,
            detected_phone=payload.detected_phone,
            amount=payload.amount,
            currency=payload.currency,
            provider=payload.provider,
            reference=payload.reference,
            raw_text=payload.raw_text,
        )
    except QuoteServiceError as exc:
        _handle_service_error(exc)


# ---------- BCV ----------

@router.get("/bcv", response_model=Optional[BcvRateResponse])
def get_bcv(
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    latest = latest_bcv_rate(db, "USD")
    if latest is None:
        return None
    return BcvRateResponse.model_validate(latest.dict())

@router.post("/bcv/refresh", response_model=Optional[BcvRateResponse])
async def refresh_bcv(
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Forzar refresh sincrónico de la tasa BCV (útil para ops sin Celery worker)."""
    rate = await fetch_bcv_rate(db, "USD")
    if rate is None:
        return None
    latest = latest_bcv_rate(db, "USD")
    return BcvRateResponse.model_validate(latest.dict()) if latest else None


# ---------- Bot runtime config & status ----------

@router.get("/bot/config", response_model=BotRuntimeConfigResponse)
def get_bot_runtime_config(
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Configuración viva que el bot pollea cada ~15 s.

    `allowed_phones` se deriva directamente de los clientes activos (`is_tracked=True`,
    `is_blocked=False`) y todos sus teléfonos en `whatsapp_client_phones`.
    """
    repo = BotConfigRepository(db)
    cfg = repo.get_or_create_config()
    phones = [e["phone"] for e in repo.list_effective_allowed_phones()]
    return BotRuntimeConfigResponse(
        is_paused=bool(cfg.is_paused),
        monitor_mode=cfg.monitor_mode,
        allowed_phones=phones,
        monitor_groups=bool(cfg.monitor_groups),
        pending_command=cfg.pending_command,
    )


@router.post("/bot/status", response_model=BotStatusReportResponse)
def report_bot_status(
    payload: BotStatusReportRequest,
    db: Session = Depends(get_db),
    principal: BotPrincipal = Depends(get_bot_principal),
):
    """Heartbeat y reporte inmediato de estado/QR desde el bot."""
    try:
        BotConfigRepository(db).report_status(
            connection_status=payload.connection_status,
            qr_code=payload.qr_code,
            connected_phone=payload.connected_phone,
            ack_command=payload.ack_command,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return BotStatusReportResponse(ok=True)
