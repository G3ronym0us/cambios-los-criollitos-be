"""
Servicio orquestador del ciclo de vida de una operación de WhatsApp.

Flujo:
  create_quote   -> QUOTED sin datos / PENDING con datos de pago
  approve_quote  -> QUOTED -> PENDING
  cancel_op      -> ... -> CANCELLED
  complete_op    -> PENDING -> COMPLETED y sincroniza su Transaction

El servicio nunca habla con HTTP; recibe Sessions y devuelve modelos.
La capa router lo expone vía /whatsapp/...
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import and_, func as safunc, or_
from sqlalchemy.orm import Session, lazyload, selectinload

from app.models.currency_pair import CurrencyPair
from app.models.fund import FundGroup, FundGroupMember, FundMovement, FundMovementType
from app.models.transaction import Transaction, TransactionProfitSplit, TransactionStatus
from app.models.user import User
from app.models.whatsapp_balance import WhatsAppBalanceEntry
from app.models.whatsapp_client import WhatsAppClient
from app.models.whatsapp_payment import (
    WhatsAppIncomingPayment,
    WhatsAppOutgoingPayment,
    WhatsAppOutgoingSettlement,
    WhatsAppPaymentAllocation,
)
from app.models.whatsapp_operation_message import WhatsAppOperationMessage
from app.models.whatsapp_operation import (
    ORIGIN_TEXT,
    ORIGIN_TEXT_RECEIPT,
    RECEIPT_BEFORE_QUOTE_MINUTES,
    WhatsAppAmountSide,
    WhatsAppDeliveryStatus,
    WhatsAppOperation,
    WhatsAppOperationScenario,
    WhatsAppOperationStatus,
)
from app.repositories.currency_pair_repository import CurrencyPairRepository
from app.repositories.transaction_repository import TransactionRepository
from app.repositories.whatsapp_client_account_repository import WhatsAppClientAccountRepository
from app.schemas.transaction import ProfitSplitCreate, TransactionCreate
from app.schemas.whatsapp import (
    WhatsAppOperationApprove,
    WhatsAppOperationCancel,
    WhatsAppOperationComplete,
    WhatsAppOperationCreate,
    WhatsAppOperationScenarioUpdate,
    WhatsAppOperationUpdate,
)
from app.services import valuation
from app.services.bcv_service import get_cached_bcv_rate
from app.services.profit_allocation_service import PAIR_DEFAULT_NOTE, ProfitAllocationService
from app.services.whatsapp_client_account_service import WhatsAppClientAccountService
from app.services.whatsapp_rate_resolver import WhatsAppRateResolver, apply_rounding


QUOTE_TTL_MINUTES = 30


def is_unassigned_client_phone(phone: Optional[str]) -> bool:
    """
    ¿Este "cliente" es en realidad un marcador de que aún no sabemos quién es? Cubre el
    JID de un grupo contable (comprobante reenviado; ops antiguas) y los clientes
    anónimos. Sirve para decidir si conviene adoptar un teléfono real cuando aparece.
    """
    if not phone:
        return False
    return phone.endswith("@g.us") or phone.startswith("anon:")


class QuoteServiceError(Exception):
    """Error de negocio del servicio. El router lo mapea a HTTPException."""

    def __init__(self, code: str, message: str, http_status: int = 400):
        self.code = code
        self.message = message
        self.http_status = http_status
        super().__init__(message)


class WhatsAppQuoteService:
    def __init__(self, db: Session):
        self.db = db
        self.resolver = WhatsAppRateResolver(db)
        self.pair_repo = CurrencyPairRepository(db)

    # ---------- Cliente ----------

    def upsert_client(self, phone: str, display_name: Optional[str] = None) -> WhatsAppClient:
        from app.repositories.whatsapp_client_repository import (
            WhatsAppClientRepository,
            normalize_client_phone,
        )

        client_repo = WhatsAppClientRepository(self.db)
        client = client_repo.get_by_phone(phone)
        now = datetime.now(timezone.utc)
        if client is None:
            normalized = normalize_client_phone(phone) or phone
            client = WhatsAppClient(phone=normalized, display_name=display_name, last_seen_at=now)
            self.db.add(client)
            self.db.flush()
            client_repo.ensure_primary_phone_row(client)
            return client

        # El nombre que llega del bot es el que el contacto se puso en su propio WhatsApp, y
        # cambia cuando a él se le antoja. Solo sirve para estrenar la ficha: una vez que hay
        # un nombre, manda el que decidió el operador. Si no, un cliente que se llame «.....»
        # renombra su ficha en cada cotización.
        if display_name and not client.display_name:
            client.display_name = display_name
        client.last_seen_at = now
        return client

    def upsert_anonymous_group_client(self, group: FundGroup) -> WhatsAppClient:
        """
        Cliente anónimo de un grupo contable. Un FundGroup NO es un cliente: cuando el
        operador atiende al cliente por fuera del bot y solo reenvía los comprobantes al
        grupo, la op no debe quedar a nombre del grupo. Queda anónima hasta que se vincule
        el pago saliente (ver `set_operation`) o se corrija desde el detalle de la op.

        Clave propia (`anon:group:`) para no colisionar con `anon:partner:{user_id}` de
        VIA_PARTNER, que indexa por usuario receptor sobre el mismo espacio de enteros.
        """
        return self.upsert_client(f"anon:group:{group.id}", f"Anónimo (vía {group.name})")

    # ---------- Crear cotización ----------

    def _text_quote_origin(self, phone: str, now: datetime) -> str:
        """
        `create_quote` sólo lo llama el bot, con lo que el cliente escribió: es TEXT. Pasa a
        TEXT_RECEIPT si el cliente mandó un comprobante justo antes, que es cuando el monto
        se cotizó desde la captura. El caso inverso —el comprobante llega después— lo marca
        `WhatsAppPaymentService.mark_text_quote_with_receipt` al guardarlo.
        """
        since = now - timedelta(minutes=RECEIPT_BEFORE_QUOTE_MINUTES)
        receipt = (
            self.db.query(WhatsAppIncomingPayment.id)
            .filter(
                WhatsAppIncomingPayment.client_phone == phone,
                WhatsAppIncomingPayment.created_at >= since,
            )
            .first()
        )
        return ORIGIN_TEXT_RECEIPT if receipt is not None else ORIGIN_TEXT

    def create_quote(self, payload: WhatsAppOperationCreate) -> WhatsAppOperation:
        client = self.upsert_client(payload.client_phone, payload.client_display_name)

        if client.is_blocked:
            raise QuoteServiceError("client_blocked", f"Cliente {payload.client_phone} está bloqueado", 403)

        # Resolver currency_pair_id: buscamos un pair "FROM-TO" registrado en el sistema.
        pair_symbol = f"{payload.from_currency}-{payload.to_currency}"
        currency_pair = self.pair_repo.get_by_symbol(pair_symbol)
        if currency_pair is None:
            # Buscamos el inverso; si existe lo usamos pero registramos la op con el par inverso
            inverse_symbol = f"{payload.to_currency}-{payload.from_currency}"
            currency_pair = self.pair_repo.get_by_symbol(inverse_symbol)
        if currency_pair is None:
            raise QuoteServiceError(
                "pair_not_found",
                f"No existe currency pair para {payload.from_currency}/{payload.to_currency}",
                404,
            )

        # El bot puede enviar el monto USD original de una cotización anclada al
        # BCV. El `amount` recibido ya es el monto efectivo convertido a VES;
        # este campo se conserva como referencia y para mostrarlo en el panel.
        bcv_usd: Optional[float] = payload.bcv_usd

        # Compatibilidad del path backend USDT↔VES: si no vino una referencia
        # explícita y el cliente no está autorizado, usar el BCV cacheado.
        bcv_rate: Optional[float] = None
        if (
            bcv_usd is None
            and not client.is_usdt_authorized
            and "USDT" in (payload.from_currency, payload.to_currency)
            and "VES" in (payload.from_currency, payload.to_currency)
        ):
            bcv_rate = get_cached_bcv_rate(self.db)
            # Compatibilidad con operaciones creadas por este path histórico,
            # donde el campo guardaba la tasa BCV en vez del monto de referencia.
            bcv_usd = bcv_rate

        entry = self.resolver.get_rate_entry_for_pair(payload.from_currency, payload.to_currency)
        if entry is None and bcv_rate is None:
            raise QuoteServiceError(
                "rate_not_available",
                f"No hay tasa disponible para {payload.from_currency}/{payload.to_currency}",
                422,
            )

        # Cuando entramos por el path BCV legacy, sobreescribimos la tasa:
        # si el pedido es USDT->VES usamos directo; si es VES->USDT, inverso.
        if bcv_rate is not None and entry is None:
            if payload.from_currency == "USDT" and payload.to_currency == "VES":
                rate = bcv_rate
                inverse_percentage = False
                base_rate = bcv_rate
                base_percentage = None
            else:
                rate = bcv_rate
                inverse_percentage = True
                base_rate = bcv_rate
                base_percentage = None
            applied_percentage = None
            default_percentage = None
        else:
            rate = entry.rate
            inverse_percentage = entry.inverse_percentage
            base_rate = entry.base_rate
            base_percentage = entry.base_percentage
            applied_percentage = entry.base_percentage
            default_percentage = entry.base_percentage

            # Margin override (solo si tenemos base_percentage para anchor)
            if payload.margin_override is not None and base_percentage is not None:
                override_rate = self.resolver.rate_with_margin(base_rate, payload.margin_override, inverse_percentage)
                if override_rate is not None:
                    rate = override_rate
                    applied_percentage = payload.margin_override

        # Calcular amounts según side
        if payload.amount_side == "SEND":
            from_amount = payload.amount
            to_amount = self.resolver.apply_rate(payload.amount, rate, inverse_percentage)
            side_enum = WhatsAppAmountSide.SEND
        else:
            to_amount = payload.amount
            from_amount = self.resolver.apply_rate(payload.amount, rate, not inverse_percentage)
            side_enum = WhatsAppAmountSide.RECEIVE

        # Redondeo configurable del par (modo RATE o AMOUNT). No-op si el par no lo define.
        from_amount, to_amount, rate, inverse_percentage = self._apply_pair_rounding(
            currency_pair,
            payload.from_currency,
            payload.to_currency,
            payload.amount_side,
            from_amount,
            to_amount,
            rate,
            inverse_percentage,
        )

        now = datetime.now(timezone.utc)
        has_payment_data = bool(payload.notes and payload.notes.strip())
        # El valor del trato es lo que entrega el cliente; el par y el `to` son la cotización.
        value = valuation.equivalents(self.db, from_amount, payload.from_currency, now)
        op = WhatsAppOperation(
            client_id=client.id,
            currency_pair_id=currency_pair.id,
            amount=from_amount,
            currency=payload.from_currency,
            amount_usdt=value["usdt_amount"],
            usdt_rate=value["usdt_rate"],
            bcv_amount=value["bcv_amount"],
            bcv_rate=value["bcv_rate"],
            valuation_at=now,
            from_amount=from_amount,
            to_amount=to_amount,
            rate_used=rate,
            inverse_percentage=inverse_percentage,
            applied_percentage=applied_percentage,
            default_percentage=default_percentage,
            amount_side=side_enum,
            bcv_usd=bcv_usd,
            # Monto + datos de pago ya constituye una operación interna en curso.
            # Una cotización sin datos permanece QUOTED hasta recibirlos.
            status=(
                WhatsAppOperationStatus.PENDING
                if has_payment_data
                else WhatsAppOperationStatus.QUOTED
            ),
            notes=payload.notes,
            beneficiary_alias=payload.beneficiary_alias,
            beneficiary_ambiguous=payload.beneficiary_ambiguous,
            quoted_at=now,
            approved_at=now if has_payment_data else None,
            expires_at=now + timedelta(minutes=QUOTE_TTL_MINUTES),
            origin=self._text_quote_origin(payload.client_phone, now),
        )
        # Si las notas vinieron de una cuenta de la libreta, dejar la operación apuntando a
        # ella; si son datos nuevos para un nombre nuevo, aprenderla acá mismo (no habrá
        # attach_notes posterior que lo dispare).
        if payload.beneficiary_alias and payload.notes:
            account_repo = WhatsAppClientAccountRepository(self.db)
            existing = account_repo.get_by_payment_info(client.id, payload.notes)
            if existing is not None:
                op.beneficiary_account_id = existing.id
        self.db.add(op)
        self.db.flush()

        # Las operaciones que nacen de una cotización del bot —la mayoría— también traen sus
        # fondos por defecto del par, igual que las que nacen de un comprobante. El import va
        # adentro de la función: a nivel de módulo sería circular (whatsapp_payment_service ya
        # importa whatsapp_quote_service).
        from app.services.whatsapp_payment_service import WhatsAppPaymentService

        WhatsAppPaymentService(self.db)._resolve_fund_legs_for_new_op(op)

        self.db.commit()
        self.db.refresh(op)
        WhatsAppClientAccountService(self.db).learn(op, op.notes, source="MESSAGE")
        return op

    # ---------- Aprobar / Cancelar ----------

    def approve_quote(self, op_uuid: UUID, payload: WhatsAppOperationApprove) -> WhatsAppOperation:
        op = self._get_op_or_404(op_uuid)
        if op.status != WhatsAppOperationStatus.QUOTED:
            raise QuoteServiceError(
                "invalid_status",
                f"Solo se puede aprobar una op en QUOTED; estado actual: {op.status.value}",
                409,
            )
        if op.expires_at <= datetime.now(timezone.utc):
            raise QuoteServiceError("quote_expired", "La cotización expiró", 409)

        op.status = WhatsAppOperationStatus.PENDING
        op.approved_at = datetime.now(timezone.utc)
        self._sync_linked_transaction(op)
        if payload.notes:
            op.notes = (op.notes + "\n" if op.notes else "") + payload.notes
        self.db.commit()
        self.db.refresh(op)
        return op

    def cancel_operation(self, op_uuid: UUID, payload: WhatsAppOperationCancel) -> WhatsAppOperation:
        op = self._get_op_or_404(op_uuid)
        if op.status in (WhatsAppOperationStatus.COMPLETED, WhatsAppOperationStatus.CANCELLED):
            raise QuoteServiceError(
                "invalid_status",
                f"No se puede cancelar una op en {op.status.value}",
                409,
            )
        op.status = WhatsAppOperationStatus.CANCELLED
        op.cancelled_at = datetime.now(timezone.utc)
        self._sync_linked_transaction(op)
        if payload.reason:
            op.notes = (op.notes + "\n" if op.notes else "") + f"[cancel] {payload.reason}"
        self.db.commit()
        self.db.refresh(op)
        return op

    def orphan_fund_movements(self, op: WhatsAppOperation) -> list:
        """
        Movimientos de fondo que se irían con la operación. Los que cuelgan de su Transaction
        salen por CASCADE al borrarla; además hay EXCHANGE antiguos creados sin
        `transaction_id` (ver `create_operation_from_payment`), que solo se pueden reconocer
        por fondo + fecha del movimiento, que es la de la operación.
        """
        movements = []
        if op.transaction_id is not None:
            movements.extend(
                self.db.query(FundMovement)
                .filter(FundMovement.transaction_id == op.transaction_id)
                .all()
            )
        stamp = op.completed_at or op.created_at
        if op.fund_group_id is not None and stamp is not None:
            loose = (
                self.db.query(FundMovement)
                .filter(
                    FundMovement.group_id == op.fund_group_id,
                    FundMovement.transaction_id.is_(None),
                    FundMovement.movement_type == FundMovementType.EXCHANGE,
                    FundMovement.movement_date == stamp,
                )
                .all()
            )
            known = {m.id for m in movements}
            movements.extend(m for m in loose if m.id not in known)
        return movements

    def delete_operation(self, op: WhatsAppOperation) -> dict:
        """
        Borra una operación sin comprobantes junto con su rastro contable: la Transaction
        (que arrastra por CASCADE sus profit splits y los movimientos ligados a ella) y los
        movimientos EXCHANGE sueltos del mismo fondo y fecha.

        No toca el ledger de saldo del cliente: si la op tiene abonos/créditos, se rechaza
        para que el operador resuelva el saldo antes.
        """
        payments = (
            self.db.query(WhatsAppIncomingPayment.id)
            .filter(WhatsAppIncomingPayment.whatsapp_operation_id == op.id)
            .count()
            + self.db.query(WhatsAppOutgoingPayment.id)
            .filter(WhatsAppOutgoingPayment.whatsapp_operation_id == op.id)
            .count()
        )
        if payments:
            raise QuoteServiceError(
                "operation_has_payments",
                "La operación todavía tiene pagos vinculados; desvincúlalos primero",
                409,
            )

        entries = (
            self.db.query(WhatsAppBalanceEntry.id)
            .filter(WhatsAppBalanceEntry.whatsapp_operation_id == op.id)
            .count()
        )
        if entries:
            raise QuoteServiceError(
                "operation_has_balance_entries",
                "La operación movió el saldo a favor del cliente; resuelve esos abonos antes "
                "de borrarla",
                409,
            )

        movements = self.orphan_fund_movements(op)
        deleted = {
            "operation_uuid": op.uuid,
            "transaction_uuid": op.transaction.uuid if op.transaction else None,
            "fund_movements": [m.uuid for m in movements],
        }

        for movement in movements:
            self.db.delete(movement)
        transaction_id = op.transaction_id
        op.transaction_id = None
        self.db.delete(op)
        self.db.flush()
        if transaction_id is not None:
            TransactionRepository(self.db).delete_transaction(transaction_id)
        self.db.commit()
        return deleted

    def restore_quote(self, op_uuid: UUID) -> WhatsAppOperation:
        """Revierte una cancelación reciente: CANCELLED -> QUOTED (refresca expires_at).

        Lo usa el bot cuando detecta que una "corrección de monto" era en realidad
        una operación aparte: la op que se había cancelado al asumir la corrección
        debe volver a estar activa. Idempotente si ya está QUOTED.
        """
        op = self._get_op_or_404(op_uuid)
        if op.status == WhatsAppOperationStatus.QUOTED:
            return op
        if op.status != WhatsAppOperationStatus.CANCELLED:
            raise QuoteServiceError(
                "invalid_status",
                f"Solo se puede restaurar una op CANCELLED, no {op.status.value}",
                409,
            )
        now = datetime.now(timezone.utc)
        op.status = WhatsAppOperationStatus.QUOTED
        op.cancelled_at = None
        op.expires_at = now + timedelta(minutes=QUOTE_TTL_MINUTES)
        self._sync_linked_transaction(op)
        self.db.commit()
        self.db.refresh(op)
        return op

    def attach_notes(self, op_uuid: UUID, notes: str, set_pending: bool = False) -> WhatsAppOperation:
        """Adjunta/actualiza las notas (datos de pago) de una op activa.

        Reemplaza `op.notes` (igual semántica que `updateOperationStatus(..., { notes })`
        del bot). Si `set_pending` y la op está QUOTED → la transiciona a PENDING
        (validando expiración), seteando `approved_at`. No-op de estado si ya es PENDING.
        """
        op = self._get_op_or_404(op_uuid)
        if op.status in (WhatsAppOperationStatus.COMPLETED, WhatsAppOperationStatus.CANCELLED):
            raise QuoteServiceError(
                "invalid_status",
                f"No se pueden adjuntar notas a una op en {op.status.value}",
                409,
            )

        op.notes = notes

        if set_pending and op.status == WhatsAppOperationStatus.QUOTED:
            if op.expires_at <= datetime.now(timezone.utc):
                raise QuoteServiceError("quote_expired", "La cotización expiró", 409)
            op.status = WhatsAppOperationStatus.PENDING
            op.approved_at = datetime.now(timezone.utc)
            self._sync_linked_transaction(op)

        # Datos que llegaron después de cotizar "a <nombre>": es el momento de aprender la
        # cuenta del beneficiario.
        WhatsAppClientAccountService(self.db).learn(op, notes, source="MESSAGE")

        self.db.commit()
        self.db.refresh(op)
        return op

    # ---------- Completar (genera Transaction) ----------

    def complete_operation(
        self,
        op_uuid: UUID,
        payload: WhatsAppOperationComplete,
        bot_service_user: User,
    ) -> WhatsAppOperation:
        op = self._get_op_or_404(op_uuid)
        if op.status not in (WhatsAppOperationStatus.QUOTED, WhatsAppOperationStatus.PENDING):
            raise QuoteServiceError(
                "invalid_status",
                f"Solo se puede completar una op en QUOTED o PENDING; actual: {op.status.value}",
                409,
            )

        # Flujo sin confirmación de cliente: el operador completa directo desde QUOTED.
        # Completar implica la aprobación (el operador es quien decide proceder). El camino
        # QUOTED→PENDING→COMPLETED sigue válido para flujos que sí confirmen con el cliente.
        if op.status == WhatsAppOperationStatus.QUOTED:
            # La expiración es un concepto de "el cliente no acepta una tasa vieja" y solo
            # protege el paso de aprobación por el cliente (approve_quote). Cuando la op ya
            # tiene un saliente vinculado, el dinero YA se movió: la tasa se congeló al cotizar
            # y el cierre es el match del comprobante, no una confirmación del cliente. En
            # escenarios donde el cliente ni siquiera habla con el bot (VIA_PARTNER: el socio
            # recibe el entrante y reporta), completar por comprobante tras el TTL es normal.
            # Bloquearlo dejaba la op huérfana en QUOTED con el saliente colgando.
            has_linked_outgoing = (
                self.db.query(WhatsAppOutgoingPayment.id)
                .filter(WhatsAppOutgoingPayment.whatsapp_operation_id == op.id)
                .first()
                is not None
            )
            if not has_linked_outgoing and op.expires_at <= datetime.now(timezone.utc):
                raise QuoteServiceError("quote_expired", "La cotización expiró", 409)
            op.approved_at = datetime.now(timezone.utc)

        # En un par de efectivo nuestros bolívares no cierran el trato: falta que el cliente
        # traiga los billetes, y eso lo marca la cola «por cobrar» (`collected_amount`). El
        # bot pide completar al registrar el saliente, y así nacía COMPLETED con el efectivo
        # sin cobrar (op 5091 de Neurys: completada en el mismo segundo de su pago). Se queda
        # PENDING, que es lo que la lleva a «por cobrar».
        cp = op.currency_pair
        if cp is not None and cp.settles_in_cash and op.to_collect > 0.01:
            op.status = WhatsAppOperationStatus.PENDING
            self.db.commit()
            self.db.refresh(op)
            return op

        op.status = WhatsAppOperationStatus.COMPLETED
        op.completed_at = datetime.now(timezone.utc)
        # Crea la transacción si aún no existe o actualiza la que nació con el fondo.
        tx = self._create_transaction_for_op(op, payload, bot_service_user)
        op.transaction_id = tx.id

        # Delivery tracking: si la op es venta de USD efectivo y el operador todavía
        # no recibió los billetes, marcar pending_delivery (espejo de la lógica del bot
        # en whatsapp-bot/src/operations.ts createOperationFromPayment).
        cp = op.currency_pair
        from_symbol = cp.from_currency.symbol if cp and cp.from_currency else None
        if payload.pending_delivery and from_symbol == "USD":
            op.delivery_status = WhatsAppDeliveryStatus.PENDING

        if payload.notes:
            op.notes = (op.notes + "\n" if op.notes else "") + payload.notes

        self.db.commit()
        self.db.refresh(op)
        return op

    def _operation_value_usdt(self, op: WhatsAppOperation) -> tuple[float, str, float, float]:
        """
        Valor del trato y su equivalente USDT, con los que se contabiliza — no la cotización.
        Devuelve (valor, moneda, valor_usdt, tasa valor→USDT). Si a la op le faltan los
        equivalentes (creada antes de O2 sin backfill), los calcula al vuelo.
        """
        cp = op.currency_pair
        value = op.amount if op.amount is not None else op.from_amount
        currency = op.currency or (cp.from_currency.symbol if cp and cp.from_currency else "")
        value_usdt = op.amount_usdt
        usdt_rate = op.usdt_rate
        if value_usdt is None and value and currency:
            eq = valuation.equivalents(self.db, value, currency, op.valuation_at or datetime.now(timezone.utc))
            value_usdt = eq["usdt_amount"]
            usdt_rate = eq["usdt_rate"]
        # Sin tasa disponible se asume paridad (ZELLE/PAYPAL/USD ≈ USDT).
        value_usdt = value_usdt if value_usdt is not None else value
        usdt_rate = usdt_rate if usdt_rate else 1.0
        return float(value or 0), currency, float(value_usdt or 0), float(usdt_rate or 1)

    def _create_transaction_for_op(
        self,
        op: WhatsAppOperation,
        payload: WhatsAppOperationComplete,
        bot_service_user: User,
    ) -> Transaction:
        # La transacción contabiliza el VALOR del trato → su equivalente USDT, no la cotización.
        value, value_currency, value_usdt, usdt_rate = self._operation_value_usdt(op)

        if payload.commission_config_uuid:
            raise QuoteServiceError(
                "commission_config_unsupported",
                "El reparto de una operación lo definen sus destinos (fondos/cliente), "
                "no una configuración de comisión por par",
                400,
            )

        # Lo que se le cobró al cliente se reparte entre destinos; el negocio contabiliza como
        # ganancia lo que se quedan los fondos, y cada fondo lo divide entre sus socios.
        total_pct, profit_splits = self._profit_from_allocations(op, value_usdt)

        if op.transaction_id is not None:
            tx = self.db.query(Transaction).filter(Transaction.id == op.transaction_id).first()
            if tx is None:
                raise QuoteServiceError("transaction_not_found", "Transaction vinculada no encontrada", 409)

            self._sync_linked_transaction(op)
            return tx

        tx_create = TransactionCreate(
            currency_pair_uuid=None,
            from_currency=value_currency,
            to_currency="USDT",
            from_amount=value,
            to_amount=value_usdt,
            exchange_rate=usdt_rate,
            description=f"WhatsApp op {op.uuid}",
            transaction_type="whatsapp",
            total_profit_percentage=total_pct,
            profit_splits=profit_splits,
            # La ganancia ya está en USDT (to_amount=USDT), así que su conversión es 1:1.
            usdt_rate=1.0,
            skip_fund=payload.skip_fund,
            status=op.status.value.lower(),
        )

        tx_repo = TransactionRepository(self.db)
        tx = tx_repo.create_transaction(
            tx_create,
            created_by_user_id=bot_service_user.id,
            currency_pair_id=None,
        )
        return tx

    def resync_transaction(self, op: WhatsAppOperation) -> None:
        """
        Re-deriva la transacción del valor y el margen actuales de la operación. Para quien
        corrige la operación por fuera de los flujos que ya la sincronizan solos (CLIs).
        """
        self._sync_linked_transaction(op)

    def _profit_from_allocations(
        self, op: WhatsAppOperation, value_usdt: float
    ) -> tuple[float, Optional[list[ProfitSplitCreate]]]:
        """
        Cuánta ganancia contabiliza la transacción y cómo se reparte entre socios.

        Sale del reparto de la operación: los fondos son la ganancia del negocio, cada uno
        dividido entre sus socios. Una operación sin fondo no reparte y su ganancia sigue
        siendo el margen cobrado, sin atribuir a nadie.
        """
        allocation_svc = ProfitAllocationService(self.db)
        allocations = allocation_svc.ensure_defaults(op)
        if not allocations:
            return float(op.applied_percentage or 0.0), None

        allocation_svc.sync_amounts(op, value_usdt)
        total_pct = allocation_svc.fund_percentage(op)
        if total_pct <= 0:
            return 0.0, None

        splits = [
            ProfitSplitCreate(user_uuid=user.uuid, profit_percentage=percentage)
            for user, percentage in allocation_svc.member_shares(op)
            if percentage > 0
        ]
        return total_pct, splits or None

    def _rebuild_profit_splits(
        self, tx: Transaction, op: WhatsAppOperation, value_usdt: float
    ) -> None:
        """
        Rehace el reparto por socio de una transacción desde el reparto de la operación. Lo
        que no le toca a ningún socio (un fondo sin partes configuradas) se queda en la
        transacción sin atribuir, que es mejor que inventarle un dueño.
        """
        self.db.query(TransactionProfitSplit).filter(
            TransactionProfitSplit.transaction_id == tx.id
        ).delete(synchronize_session=False)

        for user, percentage in ProfitAllocationService(self.db).member_shares(op):
            if percentage <= 0:
                continue
            amount = round(float(value_usdt or 0) * percentage / 100, 6)
            settlement_currency = user.preferred_settlement_currency
            self.db.add(
                TransactionProfitSplit(
                    transaction_id=tx.id,
                    user_id=user.id,
                    profit_percentage=percentage,
                    profit_amount=amount,
                    profit_amount_usdt=amount,
                    settlement_currency=settlement_currency,
                    settlement_amount=(
                        amount
                        if settlement_currency and settlement_currency.upper() in ("USD", "USDT")
                        else None
                    ),
                )
            )
        self.db.flush()
        self.db.expire(tx, ["profit_splits"])

    def _sync_linked_transaction(self, op: WhatsAppOperation) -> None:
        """Mantiene la transacción derivada como espejo contable del VALOR de la operación."""
        if op.transaction_id is None:
            return

        tx = self.db.query(Transaction).filter(Transaction.id == op.transaction_id).first()
        if tx is None:
            raise QuoteServiceError("transaction_not_found", "Transaction vinculada no encontrada", 409)

        value, value_currency, value_usdt, usdt_rate = self._operation_value_usdt(op)
        previous_profit = float(tx.profit_amount or 0)
        previous_total = float(tx.total_profit_percentage or 0)

        allocation_svc = ProfitAllocationService(self.db)
        allocations = allocation_svc.ensure_defaults(op)
        if allocations:
            allocation_svc.sync_amounts(op, value_usdt)
            total_pct = allocation_svc.fund_percentage(op)
        else:
            total_pct = float(op.applied_percentage or 0)
        # Ganancia sobre el valor, en USDT (el `to` de la transacción ya es USDT).
        profit_amount = value_usdt * total_pct / 100

        tx.currency_pair_id = None
        tx.from_currency_symbol = value_currency
        tx.to_currency_symbol = "USDT"
        tx.from_amount = value
        tx.to_amount = value_usdt
        tx.exchange_rate = usdt_rate
        tx.total_profit_percentage = total_pct
        tx.profit_amount = profit_amount
        tx.profit_amount_usdt = profit_amount
        tx.status = TransactionStatus[op.status.name]
        tx.completed_at = op.completed_at if op.status == WhatsAppOperationStatus.COMPLETED else None

        if allocations:
            # Con reparto, los splits se rehacen: son una consecuencia de él, no un dato propio.
            self._rebuild_profit_splits(tx, op, value_usdt)
        elif tx.profit_splits and previous_total > 0:
            # Sin reparto (transacciones anteriores a este modelo) se escalan los que ya tenía.
            profit_scale = profit_amount / previous_profit if previous_profit else None
            all_splits_have_usdt = True
            total_profit_usdt = 0.0
            for split in tx.profit_splits:
                ratio = float(split.profit_percentage) / previous_total
                split.profit_percentage = total_pct * ratio
                split.profit_amount = profit_amount * ratio
                if split.profit_amount_usdt is not None and profit_scale is not None:
                    split.profit_amount_usdt *= profit_scale
                    if split.settlement_currency and split.settlement_currency.upper() in ("USD", "USDT"):
                        split.settlement_amount = split.profit_amount_usdt
                    total_profit_usdt += split.profit_amount_usdt
                else:
                    all_splits_have_usdt = False
            tx.profit_amount_usdt = total_profit_usdt if all_splits_have_usdt else None

    # ---------- Lookup ----------

    def get_by_uuid(self, op_uuid: UUID) -> Optional[WhatsAppOperation]:
        return self.db.query(WhatsAppOperation).filter(WhatsAppOperation.uuid == op_uuid).first()

    def get_active_for_phone(self, phone: str) -> Optional[WhatsAppOperation]:
        from app.repositories.whatsapp_client_repository import WhatsAppClientRepository

        client = WhatsAppClientRepository(self.db).get_by_phone(phone)
        if client is None:
            return None
        return (
            self.db.query(WhatsAppOperation)
            .filter(WhatsAppOperation.client_id == client.id)
            .filter(WhatsAppOperation.status.in_(
                [WhatsAppOperationStatus.QUOTED, WhatsAppOperationStatus.PENDING]
            ))
            .order_by(WhatsAppOperation.created_at.desc())
            .first()
        )

    def list_operations(
        self,
        phone: Optional[str] = None,
        status: Optional[str] = None,
        since: Optional[datetime] = None,
        limit: int = 100,
        delivery_status: Optional[str] = None,
        offset: int = 0,
        search: Optional[str] = None,
        scenario: Optional[str] = None,
        needs: Optional[str] = None,
        order_by: str = "created",
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
    ) -> tuple[list[WhatsAppOperation], int]:
        """
        Una página de operaciones y el total que hay tras los filtros.

        El total viaja aparte porque el listado del admin necesita paginar de verdad: antes
        se pedían 500 de golpe y se filtraba en el navegador, lo que era una espera larga al
        entrar y un techo silencioso — la 501 no existía.

        `order_by` elige por qué fecha se ordena:

        - `created` — cuándo se registró la operación. Es el histórico y sigue siendo el
          predeterminado, porque el bot depende de él.
        - `paid` — cuándo salió la plata: la fecha del comprobante de salida más reciente,
          cayendo a la de la operación mientras no haya ninguno. Es lo que pide el listado
          del admin, donde la pregunta es «qué se pagó últimamente» y una operación armada
          a mano hoy por un pago de la semana pasada no debe colarse arriba.

        El orden tiene que resolverse ACÁ y no en el navegador: la lista viene paginada, y
        reordenar una página ya recortada sólo reordena esas 25 filas, no la lista.

        `date_from`/`date_to` (rango semiabierto `[desde, hasta)`, ver `day_bounds`) filtran
        por LA MISMA fecha por la que se ordena: con `paid`, la del pago; si no, la de la
        operación. Así el rango coincide con la fecha que el listado enseña en cada fila.
        """
        # `delivered_amount` recorre los comprobantes de salida de cada operación, y
        # `first_incoming_payment_at` los de entrada: sin precargarlos, listar una página
        # entera dispararía varias consultas por fila.
        q = self.db.query(WhatsAppOperation).options(
            selectinload(WhatsAppOperation.outgoing_payments),
            selectinload(WhatsAppOperation.outgoing_settlements).selectinload(
                WhatsAppOutgoingSettlement.payment
            ),
            selectinload(WhatsAppOperation.incoming_payments),
            selectinload(WhatsAppOperation.incoming_allocations).selectinload(
                WhatsAppPaymentAllocation.payment
            ),
        )
        # El buscador cruza cliente, así que el join tiene que existir aunque no haya phone.
        if phone or search:
            q = q.join(WhatsAppClient, WhatsAppClient.id == WhatsAppOperation.client_id)
        if phone:
            from app.repositories.whatsapp_client_repository import WhatsAppClientRepository

            resolved_client = WhatsAppClientRepository(self.db).get_by_phone(phone)
            if resolved_client is not None:
                q = q.filter(WhatsAppOperation.client_id == resolved_client.id)
            else:
                q = q.filter(WhatsAppClient.phone == phone)
        if search:
            like = f"%{search.strip()}%"
            q = q.filter(
                or_(
                    WhatsAppClient.display_name.ilike(like),
                    WhatsAppClient.phone.ilike(like),
                )
            )
        if status:
            try:
                q = q.filter(WhatsAppOperation.status == WhatsAppOperationStatus(status.upper()))
            except ValueError:
                raise QuoteServiceError("invalid_status", f"Status inválido: {status}", 400)
        if scenario:
            try:
                q = q.filter(
                    WhatsAppOperation.scenario == WhatsAppOperationScenario(scenario.upper())
                )
            except ValueError:
                raise QuoteServiceError("invalid_scenario", f"scenario inválido: {scenario}", 400)
        if delivery_status:
            try:
                q = q.filter(WhatsAppOperation.delivery_status == WhatsAppDeliveryStatus(delivery_status.upper()))
            except ValueError:
                raise QuoteServiceError("invalid_delivery_status", f"delivery_status inválido: {delivery_status}", 400)
        if since:
            q = q.filter(WhatsAppOperation.created_at >= since)
        if needs:
            q = self._filter_needs_action(q, needs)

        if order_by == "paid":
            paid = self._last_outgoing_subquery()
            q = q.outerjoin(paid, paid.c.op_id == WhatsAppOperation.id)
            # Coalesce y no `paid_at` a secas: si no, las que aún no se han pagado —que son
            # justo las que hay que atender— se irían todas al fondo con fecha nula.
            fecha = safunc.coalesce(paid.c.paid_at, WhatsAppOperation.created_at)
        elif order_by != "created":
            raise QuoteServiceError(
                "invalid_order_by", f"order_by inválido: {order_by}. Use created | paid", 400
            )
        else:
            fecha = WhatsAppOperation.created_at
        ordering = fecha.desc()
        if date_from:
            q = q.filter(fecha >= date_from)
        if date_to:
            q = q.filter(fecha < date_to)

        # El conteo va sobre los mismos filtros pero sin cargar relaciones ni ordenar. El
        # outerjoin de arriba agrega por operación, así que no multiplica filas.
        total = q.order_by(None).count()
        items = (
            q.order_by(ordering)
            .offset(max(0, offset))
            .limit(limit)
            .all()
        )
        return items, total

    def _last_outgoing_subquery(self):
        """La fecha del comprobante de salida más reciente de cada operación."""
        from app.models.whatsapp_payment import WhatsAppOutgoingSettlement

        return (
            self.db.query(
                WhatsAppOutgoingSettlement.whatsapp_operation_id.label("op_id"),
                safunc.max(WhatsAppOutgoingPayment.created_at).label("paid_at"),
            )
            .join(
                WhatsAppOutgoingPayment,
                WhatsAppOutgoingPayment.id == WhatsAppOutgoingSettlement.outgoing_payment_id,
            )
            .group_by(WhatsAppOutgoingSettlement.whatsapp_operation_id)
            .subquery()
        )

    def mark_delivered(self, op_uuid: UUID, completed_by_user: User) -> WhatsAppOperation:
        """Recibe los USD físicos y cierra contablemente la operación.

        Las operaciones USD→VES creadas desde el pago saliente permanecen PENDING
        hasta que el cliente entrega el efectivo. Recibirlo debe completar la op y
        crear (o sincronizar) su transacción dentro de la misma acción.

        El SELECT es `FOR UPDATE`: un doble clic en "marcar entregada" (o un reintento del
        front tras un timeout) manda dos peticiones casi a la vez. Sin el lock, las dos leen
        `delivery_status == PENDING` y `op.transaction_id is None`, y las dos crean su propia
        `Transaction` -- una queda enganchada a la operación y la otra huérfana en el libro
        contable, duplicando la ganancia registrada de un solo trato. Con el lock, la segunda
        espera a que la primera comitee y entonces ve `delivery_status` ya en `RECEIVED`, así
        que el chequeo de abajo la rechaza con 409 en vez de crear una segunda transacción.
        """
        op = (
            self.db.query(WhatsAppOperation)
            # `currency_pair` es `lazy="joined"` en el modelo (LEFT OUTER JOIN); Postgres no
            # permite `FOR UPDATE` sobre el lado nulable de un outer join, así que se apaga
            # el eager load para esta lectura puntual (no hace falta el par acá).
            .options(lazyload(WhatsAppOperation.currency_pair))
            .filter(WhatsAppOperation.uuid == op_uuid)
            .with_for_update()
            .first()
        )
        if op is None:
            raise QuoteServiceError("not_found", f"Operation {op_uuid} no encontrada", 404)
        if op.delivery_status != WhatsAppDeliveryStatus.PENDING:
            raise QuoteServiceError(
                "invalid_status",
                "La operación no tiene entrega de USD pendiente",
                409,
            )
        if op.status == WhatsAppOperationStatus.CANCELLED:
            raise QuoteServiceError(
                "invalid_operation_status",
                f"No se puede completar una operación {op.status.value}",
                409,
            )

        now = datetime.now(timezone.utc)
        op.delivery_status = WhatsAppDeliveryStatus.RECEIVED
        op.delivered_at = now
        if op.status != WhatsAppOperationStatus.COMPLETED:
            op.status = WhatsAppOperationStatus.COMPLETED
            op.completed_at = now

        tx = self._create_transaction_for_op(
            op,
            WhatsAppOperationComplete(),
            completed_by_user,
        )
        op.transaction_id = tx.id
        tx.completed_at = op.completed_at
        self.db.commit()
        self.db.refresh(op)
        return op

    def repair_received_deliveries(self, completed_by_user: User) -> list[str]:
        """Repara entregas RECEIVED que quedaron PENDING por la lógica anterior."""
        operations = (
            self.db.query(WhatsAppOperation)
            .filter(
                WhatsAppOperation.delivery_status == WhatsAppDeliveryStatus.RECEIVED,
                WhatsAppOperation.status.in_((
                    WhatsAppOperationStatus.QUOTED,
                    WhatsAppOperationStatus.PENDING,
                    WhatsAppOperationStatus.COMPLETED,
                )),
                or_(
                    WhatsAppOperation.status != WhatsAppOperationStatus.COMPLETED,
                    WhatsAppOperation.transaction_id.is_(None),
                ),
            )
            .order_by(WhatsAppOperation.delivered_at.asc())
            .all()
        )
        repaired: list[str] = []
        for op in operations:
            if op.status != WhatsAppOperationStatus.COMPLETED:
                op.status = WhatsAppOperationStatus.COMPLETED
                op.completed_at = op.delivered_at or datetime.now(timezone.utc)
            elif op.completed_at is None:
                op.completed_at = op.delivered_at or datetime.now(timezone.utc)
            tx = self._create_transaction_for_op(
                op,
                WhatsAppOperationComplete(),
                completed_by_user,
            )
            op.transaction_id = tx.id
            tx.completed_at = op.completed_at
            self.db.commit()
            repaired.append(str(op.uuid))
        return repaired

    # ---------- Escenario / grupo / receptor del entrante ----------

    def _apply_scenario(
        self,
        op: WhatsAppOperation,
        payload: WhatsAppOperationScenarioUpdate,
    ) -> None:
        if payload.scenario is not None:
            op.scenario = WhatsAppOperationScenario(payload.scenario)

        # Grupo: por uuid (front) o por JID del grupo de WhatsApp (bot). clear_fund_group lo limpia.
        if payload.clear_fund_group:
            op.fund_group_id = None
        elif payload.fund_group_uuid is not None:
            group = (
                self.db.query(FundGroup)
                .filter(FundGroup.uuid == str(payload.fund_group_uuid))
                .first()
            )
            if group is None:
                raise QuoteServiceError("fund_group_not_found", "FundGroup no encontrado", 404)
            op.fund_group_id = group.id
        elif payload.group_jid or payload.fund_manager_phone:
            # El canal del fondo: su grupo, o el chat directo con su gestor. La regla es una
            # sola (`fund_channel`) — ver el caso del pago 4951.
            #
            # El import va acá dentro y no arriba porque `fund_channel` levanta
            # `QuoteServiceError`, que se define en ESTE módulo: a nivel de módulo el ciclo
            # rompe la carga.
            from app.services.fund_channel import resolve_fund_channel

            group = resolve_fund_channel(
                self.db, payload.group_jid, None, payload.fund_manager_phone
            )
            op.fund_group_id = group.id

        # Fondo de la pata que SALE. clear_fund_group_out lo limpia.
        if payload.clear_fund_group_out:
            op.fund_group_out_id = None
        elif payload.fund_group_out_uuid is not None:
            group_out = (
                self.db.query(FundGroup)
                .filter(FundGroup.uuid == str(payload.fund_group_out_uuid))
                .first()
            )
            if group_out is None:
                raise QuoteServiceError("fund_group_not_found", "FundGroup no encontrado", 404)
            op.fund_group_out_id = group_out.id

        # Receptor del entrante. clear_received_by lo limpia (vuelve a operador).
        if payload.clear_received_by:
            op.received_by_user_id = None
        elif payload.received_by_user_uuid is not None:
            user = self.db.query(User).filter(User.uuid == str(payload.received_by_user_uuid)).first()
            if user is None:
                raise QuoteServiceError("user_not_found", "Usuario receptor no encontrado", 404)
            op.received_by_user_id = user.id

        # Cliente anónimo: en VIA_PARTNER el "cliente" no debe ser el socio/gestor que reportó
        # el cambio. Se reasigna la op a un cliente anónimo dedicado y determinístico por
        # receptor del entrante (o grupo), para no atribuirle operaciones al número del socio.
        if payload.anonymize_client:
            key = op.received_by_user_id or op.fund_group_id or 0
            label = "socio"
            if op.received_by_user_id:
                ru = self.db.query(User).filter(User.id == op.received_by_user_id).first()
                if ru and ru.username:
                    label = ru.username
            anon = self.upsert_client(f"anon:partner:{key}", f"Anónimo (vía {label})")
            op.client_id = anon.id

    def set_scenario(
        self,
        op_uuid: UUID,
        payload: WhatsAppOperationScenarioUpdate,
        operator: User,
    ) -> WhatsAppOperation:
        """
        Setea/edita el escenario, el FundGroup y el receptor del pago entrante de una op.
        Usado tanto por el bot (clasificación automática, resuelve el grupo por `group_jid`)
        como por el front (edición manual, resuelve por `fund_group_uuid`/`received_by_user_uuid`).
        """
        op = self._get_op_or_404(op_uuid)
        self._apply_scenario(op, payload)
        if (op.fund_group_id or op.fund_group_out_id) and op.transaction_id is None:
            tx = self._create_transaction_for_op(op, WhatsAppOperationComplete(), operator)
            op.transaction_id = tx.id
        else:
            self._sync_linked_transaction(op)

        from app.services.whatsapp_payment_service import WhatsAppPaymentService

        WhatsAppPaymentService(self.db)._sync_fund_legs(op, operator)

        self.db.commit()
        self.db.refresh(op)
        return op

    def _assign_client(
        self,
        op: WhatsAppOperation,
        phone: str,
        display_name: Optional[str],
        update_display_name: bool,
    ) -> None:
        client = self.upsert_client(phone)
        if update_display_name:
            client.display_name = display_name
        op.client_id = client.id
        op.client = client

        # El operador afirma "esta operación es de este cliente": los comprobantes ya
        # vinculados heredan el teléfono (mismo criterio que set_operation en pagos).
        for Model in (WhatsAppIncomingPayment, WhatsAppOutgoingPayment):
            self.db.query(Model).filter(Model.whatsapp_operation_id == op.id).update(
                {"client_phone": client.phone}, synchronize_session=False
            )

    def update_operation(
        self,
        op_uuid: UUID,
        payload: WhatsAppOperationUpdate,
        operator: User,
    ) -> WhatsAppOperation:
        """Actualiza par, cliente y escenario en una sola transacción."""
        op = self._get_op_or_404(op_uuid)
        fields_set = payload.model_fields_set

        if payload.currency_pair_uuid is not None:
            pair = (
                self.db.query(CurrencyPair)
                .filter(CurrencyPair.uuid == payload.currency_pair_uuid)
                .first()
            )
            if pair is None:
                raise QuoteServiceError(
                    "currency_pair_not_found",
                    "Par de monedas no encontrado",
                    404,
                )
            # Corrección administrativa: conserva montos y tasa históricos.
            op.currency_pair_id = pair.id
            op.currency_pair = pair

        if "applied_percentage" in fields_set and payload.applied_percentage is not None:
            if op.status == WhatsAppOperationStatus.COMPLETED:
                raise QuoteServiceError(
                    "completed_margin_is_locked",
                    "No se puede cambiar el margen de una operación completada porque su transacción ya fue generada",
                    409,
                )

            previous_percentage = op.applied_percentage or 0.0
            previous_factor = 1 - previous_percentage / 100
            if previous_factor <= 0:
                raise QuoteServiceError(
                    "invalid_previous_margin",
                    "No se pudo reconstruir la tasa base desde el margen anterior",
                    409,
                )

            # Reconstruye la tasa cruda histórica y aplica el margen corregido.
            base_rate = (
                op.rate_used * previous_factor
                if op.inverse_percentage
                else op.rate_used / previous_factor
            )
            new_rate = self.resolver.rate_with_margin(
                base_rate,
                payload.applied_percentage,
                op.inverse_percentage,
            )
            if new_rate is None:
                raise QuoteServiceError("invalid_margin", "Margen inválido", 422)

            op.rate_used = new_rate
            op.applied_percentage = payload.applied_percentage
            if op.amount_side == WhatsAppAmountSide.SEND:
                op.to_amount = self.resolver.apply_rate(
                    op.from_amount,
                    new_rate,
                    op.inverse_percentage,
                )
            else:
                op.from_amount = self.resolver.apply_rate(
                    op.to_amount,
                    new_rate,
                    not op.inverse_percentage,
                )

            # Re-aplica el redondeo del par sobre los montos recalculados, con la misma
            # convención canónica que usa el resto del sistema (op.from == pair.from,
            # ver WhatsAppOperation.dict()). El lado que el cliente fijó (amount_side)
            # se preserva; el lado calculado se redondea igual que en create_quote.
            cp = op.currency_pair
            if cp is not None and cp.from_currency and cp.to_currency:
                (
                    op.from_amount,
                    op.to_amount,
                    op.rate_used,
                    op.inverse_percentage,
                ) = self._apply_pair_rounding(
                    cp,
                    cp.from_currency.symbol,
                    cp.to_currency.symbol,
                    op.amount_side.value,
                    op.from_amount,
                    op.to_amount,
                    op.rate_used,
                    op.inverse_percentage,
                )

        if "client_display_name" in fields_set and payload.client_phone is None:
            raise QuoteServiceError(
                "client_phone_required",
                "El teléfono es requerido para actualizar el cliente",
                422,
            )
        if payload.client_phone is not None:
            self._assign_client(
                op,
                payload.client_phone,
                payload.client_display_name,
                "client_display_name" in fields_set,
            )

        self._apply_scenario(op, payload)
        if op.fund_group_id is not None and op.transaction_id is None:
            tx = self._create_transaction_for_op(op, WhatsAppOperationComplete(), operator)
            op.transaction_id = tx.id
        else:
            self._sync_linked_transaction(op)

        # `_apply_scenario` puede haber cambiado `fund_group_id`/`fund_group_out_id`: sin
        # este resync, una op COMPLETED que cambia de fondo desde este endpoint dejaba el
        # FundMovement viejo apuntando al fondo ANTERIOR mientras la operación ya decía
        # otro -la plata "se movió" por un fondo que la operación ya no dice tocar-. Es el
        # mismo resync que ya hace `set_scenario` para el mismo campo; acá faltaba. Sólo
        # corre si el payload de verdad tocó alguno de esos campos: evita trabajo (y
        # consultas) de más en la corrección de cliente/par/margen, que es la mayoría de
        # las llamadas a este endpoint.
        fund_fields = {
            "clear_fund_group", "fund_group_uuid", "clear_fund_group_out",
            "fund_group_out_uuid", "group_jid", "fund_manager_phone",
        }
        if fund_fields & fields_set:
            from app.services.whatsapp_payment_service import WhatsAppPaymentService

            WhatsAppPaymentService(self.db)._sync_fund_legs(op, operator)

        self.db.commit()
        self.db.refresh(op)
        return op

    @staticmethod
    def _requote_at(op: WhatsAppOperation) -> datetime:
        """La hora cuya tasa se usa al recotizar: la de la cotización, no la de hoy."""
        return op.quoted_at or op.created_at or datetime.now(timezone.utc)

    def _requote_figures(
        self,
        op: WhatsAppOperation,
        pair: CurrencyPair,
        at: datetime,
        *,
        amount: Optional[float] = None,
        side: Optional[WhatsAppAmountSide] = None,
        keep_rate: bool = False,
    ):
        """
        Cómo quedaría `op` cotizada con `pair` a la hora `at`: `(entry, from_amount,
        to_amount, rate, inverse)` con el redondeo del par ya aplicado, o None si ese par no
        tenía tasa entonces. Lo comparten la recotización y la lista de tasas del selector,
        para que el número del selector sea exactamente el que se va a aplicar.

        `amount`/`side` corrigen lo que fijó el cliente (el bot tomó por COP enviados los
        6000 Bs a entregar); `keep_rate` conserva la tasa cotizada en vez de pedir la del
        par, que es lo que corresponde cuando el par no cambia. Con `keep_rate`, `entry` es
        None.
        """
        frm, to = pair.from_currency.symbol, pair.to_currency.symbol
        if keep_rate:
            entry, base_rate, base_inverse = None, op.rate_used, bool(op.inverse_percentage)
        else:
            entry = self.resolver.get_rate_entry_for_pair(frm, to, at=at)
            if entry is None:
                return None
            base_rate, base_inverse = entry.rate, entry.inverse_percentage
        side = side or op.amount_side or WhatsAppAmountSide.SEND
        if side == WhatsAppAmountSide.SEND:
            from_amount = amount if amount is not None else op.from_amount
            to_amount = self.resolver.apply_rate(from_amount, base_rate, base_inverse)
        else:
            to_amount = amount if amount is not None else op.to_amount
            from_amount = self.resolver.apply_rate(to_amount, base_rate, not base_inverse)
        from_amount, to_amount, rate, inverse = self._apply_pair_rounding(
            pair, frm, to, side.value, from_amount, to_amount, base_rate, base_inverse
        )
        return entry, from_amount, to_amount, rate, inverse

    def requote_rates(self, op_uuid: UUID) -> dict:
        """
        La tasa con la que se recotizaría la operación en cada par activo, a la hora de su
        cotización. Es lo que enseña el selector de «Cambiar par»: con las tasas de hoy no
        coincidía con la vista previa (USD-VES 935 hoy contra 945 el día que se cotizó).
        Un par sin tasa en esa fecha no aparece.
        """
        op = self._get_op_or_404(op_uuid)
        at = self._requote_at(op)
        pairs = self.db.query(CurrencyPair).filter(CurrencyPair.is_active.is_(True)).all()
        rates = []
        for pair in pairs:
            if pair.from_currency is None or pair.to_currency is None:
                continue
            figures = self._requote_figures(op, pair, at)
            if figures is None:
                continue
            _, _, _, rate, inverse = figures
            rates.append(
                {"pair_uuid": str(pair.uuid), "rate": rate, "inverse_percentage": inverse}
            )
        return {"rate_at": at.isoformat(), "rates": rates}

    def requote_with_pair(
        self,
        op_uuid: UUID,
        pair_uuid: Optional[UUID],
        operator: User,
        *,
        amount: Optional[float] = None,
        amount_side: Optional[str] = None,
        dry_run: bool = False,
    ) -> dict:
        """
        Corrige la cotización de una operación: otro par (el bot le puso el por defecto del
        cliente y era otro: ZELLE-VES cuando pagó por PayPal, o USD-VES en efectivo) y/o otro
        monto o lado (`amount`/`amount_side`: el bot tomó como COP enviados los 6000 Bs que
        había que entregar, op 5178).

        Sin par (o con el mismo) se conserva la tasa con la que se cotizó y sólo se recalcula
        el otro lado; un monto nuevo sólo si la operación no tiene comprobantes, que se
        midieron contra los montos de ahora. Con par nuevo vale lo de abajo.

        A diferencia de `update_operation`, que cambia sólo la etiqueta, aquí la operación
        queda como si el bot la hubiera cotizado con el par correcto: se conserva el monto
        que fijó el cliente (`amount_side`) y el otro se recalcula con la tasa que ese par
        tenía AL COTIZAR, con su margen por defecto y su redondeo. Los fondos y el reparto que
        eran los por defecto del par viejo pasan a los del nuevo; lo puesto a mano no se toca.

        Sólo en operaciones abiertas, y nunca si cambia la moneda de un lado que ya tiene
        comprobantes: esos montos están en la moneda vieja.

        `dry_run` devuelve el antes/después sin tocar nada, para mostrarlo antes de guardar.
        """
        op = self._get_op_or_404(op_uuid)
        if op.status not in (WhatsAppOperationStatus.QUOTED, WhatsAppOperationStatus.PENDING):
            raise QuoteServiceError(
                "requote_closed_operation",
                "Sólo se puede recotizar una operación cotizada o pendiente",
                409,
            )
        old = op.currency_pair
        if pair_uuid is None:
            pair = old
        else:
            pair = self.db.query(CurrencyPair).filter(CurrencyPair.uuid == pair_uuid).first()
            if pair is None:
                raise QuoteServiceError(
                    "currency_pair_not_found", "Par de monedas no encontrado", 404
                )
        if pair is None:
            raise QuoteServiceError("currency_pair_not_found", "La operación no tiene par", 409)
        same_pair = old is not None and pair.id == old.id
        if amount is not None and amount <= 0:
            raise QuoteServiceError("invalid_amount", "El monto debe ser mayor que cero", 400)
        side = WhatsAppAmountSide(amount_side) if amount_side else None
        changes_amount = amount is not None or (side is not None and side != op.amount_side)
        if same_pair and not changes_amount:
            raise QuoteServiceError("requote_same_pair", "No hay nada que corregir", 400)

        if changes_amount:
            linked = (
                self.db.query(WhatsAppPaymentAllocation.id)
                .filter(WhatsAppPaymentAllocation.whatsapp_operation_id == op.id)
                .first()
                or self.db.query(WhatsAppIncomingPayment.id)
                .filter(WhatsAppIncomingPayment.whatsapp_operation_id == op.id)
                .first()
                or self.db.query(WhatsAppOutgoingSettlement.id)
                .filter(WhatsAppOutgoingSettlement.whatsapp_operation_id == op.id)
                .first()
                or self.db.query(WhatsAppOutgoingPayment.id)
                .filter(WhatsAppOutgoingPayment.whatsapp_operation_id == op.id)
                .first()
            )
            if linked:
                raise QuoteServiceError(
                    "requote_side_has_payments",
                    "La operación ya tiene comprobantes vinculados: desvincúlalos antes de "
                    "corregir el monto",
                    409,
                )

        if not same_pair and (old is None or old.from_currency_id != pair.from_currency_id):
            has_incoming = (
                self.db.query(WhatsAppPaymentAllocation.id)
                .filter(WhatsAppPaymentAllocation.whatsapp_operation_id == op.id)
                .first()
                or self.db.query(WhatsAppIncomingPayment.id)
                .filter(WhatsAppIncomingPayment.whatsapp_operation_id == op.id)
                .first()
            )
            if has_incoming:
                raise QuoteServiceError(
                    "requote_side_has_payments",
                    "La operación ya tiene comprobantes del cliente en la otra moneda: "
                    "desvincúlalos antes de cambiar el par",
                    409,
                )
        if not same_pair and (old is None or old.to_currency_id != pair.to_currency_id):
            has_outgoing = (
                self.db.query(WhatsAppOutgoingSettlement.id)
                .filter(WhatsAppOutgoingSettlement.whatsapp_operation_id == op.id)
                .first()
                or self.db.query(WhatsAppOutgoingPayment.id)
                .filter(WhatsAppOutgoingPayment.whatsapp_operation_id == op.id)
                .first()
            )
            if has_outgoing:
                raise QuoteServiceError(
                    "requote_side_has_payments",
                    "La operación ya tiene pagos nuestros en la otra moneda: "
                    "desvincúlalos antes de cambiar el par",
                    409,
                )

        frm, to = pair.from_currency.symbol, pair.to_currency.symbol
        at = self._requote_at(op)
        figures = self._requote_figures(
            op, pair, at, amount=amount, side=side, keep_rate=same_pair
        )
        if figures is None:
            raise QuoteServiceError(
                "rate_not_available", f"No hay tasa de {frm}/{to} para esa fecha", 422
            )
        entry, from_amount, to_amount, rate, inverse = figures
        side = side or op.amount_side or WhatsAppAmountSide.SEND

        preview = {
            "pair_uuid": str(pair.uuid),
            "pair_symbol": pair.pair_symbol,
            "from_currency": frm,
            "to_currency": to,
            "from_amount": round(from_amount, 2),
            "to_amount": round(to_amount, 2),
            "rate": rate,
            "inverse_percentage": inverse,
            "rate_at": at.isoformat(),
            "amount_side": side.value,
            "previous": {
                "pair_symbol": old.pair_symbol if old else None,
                "from_amount": op.from_amount,
                "to_amount": op.to_amount,
                "rate": op.rate_used,
                "amount_side": op.amount_side.value if op.amount_side else None,
            },
        }
        if dry_run:
            return preview

        from app.services.whatsapp_payment_service import WhatsAppPaymentService

        old_in = old.default_fund_in_id if old else None
        old_out = old.default_fund_out_id if old else None
        legs_before = (op.fund_group_id, op.fund_group_out_id)

        op.currency_pair_id = pair.id
        op.currency_pair = pair
        op.amount_side = side
        op.from_amount = from_amount
        op.to_amount = to_amount
        op.rate_used = rate
        op.inverse_percentage = inverse
        if entry is not None:
            op.applied_percentage = entry.base_percentage
            op.default_percentage = entry.base_percentage
        value = valuation.equivalents(self.db, from_amount, frm, at)
        op.amount = from_amount
        op.currency = frm
        op.amount_usdt = value["usdt_amount"]
        op.usdt_rate = value["usdt_rate"]
        op.bcv_amount = value["bcv_amount"]
        op.bcv_rate = value["bcv_rate"]

        # Un fondo que estaba porque era el por defecto del par viejo se va con él.
        if op.fund_group_id is not None and op.fund_group_id == old_in:
            op.fund_group_id = None
        if op.fund_group_out_id is not None and op.fund_group_out_id == old_out:
            op.fund_group_out_id = None
        payments = WhatsAppPaymentService(self.db)
        payments._resolve_fund_legs_for_new_op(op)
        if (op.fund_group_id, op.fund_group_out_id) != legs_before:
            # El reparto automático apuntaba a los fondos viejos; uno puesto a mano lleva
            # otra nota y se respeta.
            allocations = ProfitAllocationService(self.db).allocations(op)
            if allocations and all(a.notes in (None, PAIR_DEFAULT_NOTE) for a in allocations):
                for a in allocations:
                    self.db.delete(a)
                self.db.flush()
                self.db.refresh(op)
            ProfitAllocationService(self.db).ensure_defaults(op)

        self._sync_linked_transaction(op)
        payments._sync_fund_legs(op, operator)
        self.db.commit()
        self.db.refresh(op)
        return preview

    def update_status(
        self,
        op_uuid: UUID,
        requested_status: str,
        operator: User,
    ) -> WhatsAppOperation:
        """Cambio administrativo de estado preservando invariantes contables."""
        op = self._get_op_or_404(op_uuid)
        target = WhatsAppOperationStatus(requested_status)

        if op.status == target:
            return op
        if op.status == WhatsAppOperationStatus.COMPLETED:
            raise QuoteServiceError(
                "completed_status_is_terminal",
                "Una operación completada no puede volver a otro estado porque ya tiene una transacción contable",
                409,
            )
        if (
            op.status == WhatsAppOperationStatus.CANCELLED
            and target != WhatsAppOperationStatus.QUOTED
        ):
            # Reactivar una cancelada tiene un solo camino sancionado: `restore_quote`
            # (CANCELLED -> QUOTED, con su propio refresh de `expires_at`). Dejar que este
            # cambio administrativo la mande directo a PENDING o COMPLETED se salta esa
            # revisión y resucita movimientos de fondo/transacción para un trato que el
            # operador había cancelado a propósito.
            raise QuoteServiceError(
                "cancelled_must_be_restored_first",
                "Una operación cancelada sólo puede reactivarse con /restore (vuelve a "
                "QUOTED); desde ahí sigue su curso normal",
                409,
            )

        now = datetime.now(timezone.utc)
        if target == WhatsAppOperationStatus.COMPLETED:
            if op.transaction_id is None:
                tx = self._create_transaction_for_op(
                    op,
                    WhatsAppOperationComplete(),
                    operator,
                )
                op.transaction_id = tx.id
            op.status = target
            op.completed_at = now
            op.cancelled_at = None

            # Completar por este camino administrativo también deja las dos patas en el
            # libro. El import va adentro de la función: a nivel de módulo sería circular
            # (whatsapp_payment_service ya importa whatsapp_quote_service).
            from app.services.whatsapp_payment_service import WhatsAppPaymentService

            WhatsAppPaymentService(self.db)._sync_fund_legs(op, operator)
        elif target == WhatsAppOperationStatus.CANCELLED:
            op.status = target
            op.cancelled_at = now
            op.completed_at = None
        elif target == WhatsAppOperationStatus.PENDING:
            op.status = target
            op.approved_at = op.approved_at or now
            op.cancelled_at = None
            op.completed_at = None
        else:
            op.status = WhatsAppOperationStatus.QUOTED
            op.approved_at = None
            op.cancelled_at = None
            op.completed_at = None
            op.expires_at = now + timedelta(minutes=QUOTE_TTL_MINUTES)

        self._sync_linked_transaction(op)

        self.db.commit()
        self.db.refresh(op)
        return op

    def find_operation_for_group_forwarding(self, client_phone: str) -> Optional[WhatsAppOperation]:
        """
        Resuelve la operación a etiquetar cuando se reenvía un comprobante al grupo
        (escenario ZELLE_DIRECT). Prioriza la op activa del cliente; si no hay, la más
        reciente (cualquier estado).
        """
        active = self.get_active_for_phone(client_phone)
        if active is not None:
            return active
        from app.repositories.whatsapp_client_repository import WhatsAppClientRepository

        client = WhatsAppClientRepository(self.db).get_by_phone(client_phone)
        if client is None:
            return None
        return (
            self.db.query(WhatsAppOperation)
            .filter(WhatsAppOperation.client_id == client.id)
            .order_by(WhatsAppOperation.created_at.desc())
            .first()
        )

    def list_partners(self) -> list[dict]:
        """
        Lista socios: miembros de fondo con `whatsapp_phone` principal, teléfonos
        adicionales del cliente en `whatsapp_client_phones` y legacy `user_whatsapp_phones`.
        Emite una entrada por cada teléfono activo del socio para que `partnerCache` en el
        bot reconozca todos sus números.
        """
        from app.repositories.bot_config_repository import BotConfigRepository
        from app.repositories.whatsapp_client_repository import (
            WhatsAppClientRepository,
            normalize_client_phone,
        )

        aliases_by_user: dict[int, list[str]] = {}
        try:
            for row in BotConfigRepository(self.db).list_partner_phones():
                d = normalize_client_phone(row.phone) or row.phone
                aliases_by_user.setdefault(row.user_id, []).append(d)
        except Exception:
            pass

        client_repo = WhatsAppClientRepository(self.db)
        members = self.db.query(FundGroupMember).all()
        result: list[dict] = []
        seen: set[tuple[str, Optional[str]]] = set()
        for m in members:
            phones: list[str] = []
            seed_candidates: list[str] = []
            if m.whatsapp_phone:
                seed_candidates.append(normalize_client_phone(m.whatsapp_phone) or m.whatsapp_phone)
            if m.user and m.user.phone_number:
                d_user = normalize_client_phone(m.user.phone_number)
                if d_user and d_user not in seed_candidates:
                    seed_candidates.append(d_user)
            for extra in aliases_by_user.get(m.user_id, []):
                if extra not in seed_candidates:
                    seed_candidates.append(extra)

            for cand in seed_candidates:
                if cand not in phones:
                    phones.append(cand)
                # Expand with all phones attached to the partner's WhatsAppClient
                try:
                    wc = client_repo.get_by_phone(cand)
                except Exception:
                    wc = None
                if wc is not None:
                    for cp in client_repo.all_normalized_phones(wc):
                        if cp not in phones:
                            phones.append(cp)

            if not phones:
                continue
            group = m.group
            group_uuid = group.uuid if group else None
            for phone in phones:
                key = (phone, group_uuid)
                if key in seen:
                    continue
                seen.add(key)
                result.append({
                    "whatsapp_phone": phone,
                    "user_uuid": m.user.uuid if m.user else None,
                    "username": m.user.username if m.user else None,
                    "group_uuid": group_uuid,
                    "group_name": group.name if group else None,
                    "group_currency": group.currency if group else None,
                    "group_jid": group.whatsapp_group_jid if group else None,
                    "is_fund_manager": bool(m.is_fund_manager),
                })
        return result

    def get_stats(self) -> dict:
        """Conteos por estado + completados hoy (espejo de `getOperationStats` del bot)."""
        from sqlalchemy import func as safunc

        rows = (
            self.db.query(WhatsAppOperation.status, safunc.count(WhatsAppOperation.id))
            .group_by(WhatsAppOperation.status)
            .all()
        )
        counts = {s.value: 0 for s in WhatsAppOperationStatus}
        for st, cnt in rows:
            counts[st.value] = cnt

        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        completed_today = (
            self.db.query(WhatsAppOperation)
            .filter(
                WhatsAppOperation.status == WhatsAppOperationStatus.COMPLETED,
                WhatsAppOperation.completed_at >= today_start,
            )
            .count()
        )
        # Semana corrida (hoy + 6 atrás), mismo corte UTC que `completed_today`: es lo que
        # necesita `/admin/overview` para el ritmo («7 hoy, 5.4 en promedio»). Extra sobre
        # `WhatsAppStatsResponse` (pydantic lo ignora en el endpoint viejo).
        week_start = today_start - timedelta(days=6)
        completed_week = (
            self.db.query(WhatsAppOperation)
            .filter(
                WhatsAppOperation.status == WhatsAppOperationStatus.COMPLETED,
                WhatsAppOperation.completed_at >= week_start,
            )
            .count()
        )
        return {
            "pending": counts["PENDING"],
            "completed": counts["COMPLETED"],
            "quoted": counts["QUOTED"],
            "cancelled": counts["CANCELLED"],
            "completed_today": completed_today,
            "completed_daily_avg_week": round(completed_week / 7, 2),
            **self._actionable_stats(),
        }

    def _settled_subquery(self):
        """Cuánto cubren ya los comprobantes de cada operación, agregado en SQL."""
        from sqlalchemy import func as safunc

        from app.models.whatsapp_payment import WhatsAppOutgoingSettlement

        return (
            self.db.query(
                WhatsAppOutgoingSettlement.whatsapp_operation_id.label("op_id"),
                safunc.coalesce(safunc.sum(WhatsAppOutgoingSettlement.settled_amount), 0).label(
                    "delivered"
                ),
            )
            .group_by(WhatsAppOutgoingSettlement.whatsapp_operation_id)
            .subquery()
        )

    def _filter_needs_action(self, q, needs: str):
        """
        Filtra por lo que hace falta HACER, no por el estado.

        Es lo que convierte las tarjetas de la cabecera en una bandeja: cada una aplica su
        segmento en vez de obligar al operador a armarlo con tres selects. `action` es la
        unión de las cuatro — todo lo que espera algo de alguien.
        """
        from sqlalchemy import func as safunc, or_ as sa_or

        key = needs.strip().lower()
        valid = {"settle", "deliver", "client", "expiring", "action"}
        if key not in valid:
            raise QuoteServiceError(
                "invalid_needs", f"needs inválido: {needs}. Use uno de {sorted(valid)}", 400
            )

        now = datetime.now(timezone.utc)
        settled = self._settled_subquery()
        value = safunc.coalesce(WhatsAppOperation.amount, WhatsAppOperation.from_amount)
        missing = value - safunc.coalesce(settled.c.delivered, 0) - safunc.coalesce(
            WhatsAppOperation.uncovered_amount, 0
        )

        needs_settle = and_(
            WhatsAppOperation.status.in_(
                [WhatsAppOperationStatus.PENDING, WhatsAppOperationStatus.QUOTED]
            ),
            missing > 0,
        )
        needs_deliver = and_(
            WhatsAppOperation.delivery_status == WhatsAppDeliveryStatus.PENDING,
            WhatsAppOperation.status != WhatsAppOperationStatus.CANCELLED,
        )
        needs_client = and_(
            WhatsAppOperation.client_id.is_(None),
            WhatsAppOperation.status != WhatsAppOperationStatus.CANCELLED,
        )
        is_expiring = and_(
            WhatsAppOperation.status == WhatsAppOperationStatus.QUOTED,
            WhatsAppOperation.expires_at.isnot(None),
            WhatsAppOperation.expires_at >= now,
        )

        # El join va siempre: sin él, `missing` no puede resolverse.
        q = q.outerjoin(settled, settled.c.op_id == WhatsAppOperation.id)
        clauses = {
            "settle": needs_settle,
            "deliver": needs_deliver,
            "client": needs_client,
            "expiring": is_expiring,
        }
        if key == "action":
            return q.filter(sa_or(*clauses.values()))
        return q.filter(clauses[key])

    def _actionable_stats(self) -> dict:
        """
        Los cuatro números que sí cambian lo que haces al abrir la pantalla.

        El censo por estado no es una bandeja: dice cuántas hay de cada color, no cuál hay
        que tocar hoy. Estos cuentan TODO, no la página — el listado los usa como filtros.

        `por cuadrar` necesita el valor menos lo ya cubierto, y lo cubierto vive en los
        settlements, así que se agregan en SQL: recorrerlo en Python obligaría a cargar
        todas las operaciones abiertas con sus comprobantes.
        """
        from sqlalchemy import func as safunc

        now = datetime.now(timezone.utc)
        # El valor del trato: `amount` cuando existe, si no el monto de origen.
        value = safunc.coalesce(WhatsAppOperation.amount, WhatsAppOperation.from_amount)
        settled = self._settled_subquery()
        delivered = safunc.coalesce(settled.c.delivered, 0)
        uncovered = safunc.coalesce(WhatsAppOperation.uncovered_amount, 0)
        missing = value - delivered - uncovered

        # Una operación viva a la que aún le falta comprobante por cubrir. Se agregan también
        # el valor total y lo ya cubierto (no solo lo que falta) en la MISMA consulta: es lo
        # que necesita `/admin/overview` para pintar «4.920 cubiertos de 7.230 · faltan 2.310»
        # sin disparar una segunda query idéntica con una proyección distinta.
        open_ops = (
            self.db.query(
                safunc.count(WhatsAppOperation.id),
                safunc.coalesce(safunc.sum(missing), 0),
                safunc.coalesce(safunc.sum(value), 0),
                safunc.coalesce(safunc.sum(delivered + uncovered), 0),
            )
            .outerjoin(settled, settled.c.op_id == WhatsAppOperation.id)
            .filter(
                WhatsAppOperation.status.in_(
                    [WhatsAppOperationStatus.PENDING, WhatsAppOperationStatus.QUOTED]
                ),
                missing > 0,
            )
            .one()
        )

        to_deliver = (
            self.db.query(
                safunc.count(WhatsAppOperation.id),
                safunc.min(WhatsAppOperation.created_at),
            )
            .filter(
                WhatsAppOperation.delivery_status == WhatsAppDeliveryStatus.PENDING,
                WhatsAppOperation.status != WhatsAppOperationStatus.CANCELLED,
            )
            .one()
        )

        without_client = (
            self.db.query(safunc.count(WhatsAppOperation.id))
            .filter(
                WhatsAppOperation.client_id.is_(None),
                WhatsAppOperation.status != WhatsAppOperationStatus.CANCELLED,
            )
            .scalar()
        )

        expiring = (
            self.db.query(
                safunc.count(WhatsAppOperation.id),
                safunc.min(WhatsAppOperation.expires_at),
            )
            .filter(
                WhatsAppOperation.status == WhatsAppOperationStatus.QUOTED,
                WhatsAppOperation.expires_at.isnot(None),
                WhatsAppOperation.expires_at >= now,
            )
            .one()
        )

        return {
            "to_settle": open_ops[0] or 0,
            "to_settle_amount": round(float(open_ops[1] or 0), 2),
            # Extra sobre `WhatsAppStatsResponse` (pydantic los ignora): total del trato y lo
            # ya cubierto, para el overview. OJO nombre: `to_settle_amount` de este dict es lo
            # que FALTA (missing); estos dos son otra cosa.
            "to_settle_total_amount": round(float(open_ops[2] or 0), 2),
            "to_settle_covered_amount": round(float(open_ops[3] or 0), 2),
            "to_deliver": to_deliver[0] or 0,
            "to_deliver_oldest_at": to_deliver[1],
            "without_client": without_client or 0,
            "expiring": expiring[0] or 0,
            "expiring_next_at": expiring[1],
        }

    # ---------- Helpers ----------

    def _apply_pair_rounding(
        self,
        pair: CurrencyPair,
        quote_from: str,
        quote_to: str,
        amount_side: str,
        from_amount: float,
        to_amount: float,
        rate: float,
        inverse: bool,
    ) -> tuple[float, float, float, bool]:
        """Aplica el redondeo configurado en el par a la cotización recién calculada.

        Devuelve `(from_amount, to_amount, rate_used, inverse)` ya ajustados. Si el
        par no define redondeo (o el config es inválido) devuelve los valores intactos.

        - `quote_from`/`quote_to`: monedas EN LA DIRECCIÓN de esta cotización (las del
          payload), que pueden ser el par canónico o su inverso.
        - Modo RATE: redondea la tasa efectiva (unidades de `to` por 1 de `from`) y
          recalcula el lado calculado; se persiste esa tasa efectiva como no-inversa.
        - Modo AMOUNT: redondea el monto de la moneda canónica configurada, pero solo
          cuando esa moneda es el lado CALCULADO (no el input del cliente).
        """
        mode = pair.rounding_mode if pair is not None else None
        if not mode:
            return from_amount, to_amount, rate, inverse
        step = float(pair.rounding_step) if pair.rounding_step is not None else 0.0
        if step <= 0:
            return from_amount, to_amount, rate, inverse
        direction = pair.rounding_direction or "UP"
        quote_from = (quote_from or "").upper()
        quote_to = (quote_to or "").upper()

        if mode == "RATE":
            eff = self.resolver.apply_rate(1.0, rate, inverse)  # `to` por 1 de `from`
            eff_round = apply_rounding(eff, step, direction)
            if eff_round <= 0:
                return from_amount, to_amount, rate, inverse
            if amount_side == "SEND":
                to_amount = from_amount * eff_round
            else:  # RECEIVE
                from_amount = to_amount / eff_round
            return from_amount, to_amount, eff_round, False

        if mode == "AMOUNT":
            side = pair.rounding_amount_side
            if side is None or not (pair.from_currency and pair.to_currency):
                return from_amount, to_amount, rate, inverse
            target = (pair.from_currency.symbol if side == "FROM" else pair.to_currency.symbol).upper()
            # SEND calcula el `to`; RECEIVE calcula el `from`. Solo redondeamos si la
            # moneda objetivo es justamente ese lado calculado.
            if amount_side == "SEND" and target == quote_to:
                to_amount = apply_rounding(to_amount, step, direction)
            elif amount_side == "RECEIVE" and target == quote_from:
                from_amount = apply_rounding(from_amount, step, direction)

        return from_amount, to_amount, rate, inverse

    def _get_op_or_404(self, op_uuid: UUID) -> WhatsAppOperation:
        op = self.get_by_uuid(op_uuid)
        if op is None:
            raise QuoteServiceError("not_found", f"Operation {op_uuid} no encontrada", 404)
        return op

    # ---------- De qué mensaje nació una operación ----------

    def record_source_message(
        self, op_uuid: UUID, wa_message_id: str, client_phone: str
    ) -> WhatsAppOperationMessage:
        """
        Deja constancia de que `wa_message_id` —el mensaje del cliente— originó esta operación.
        Reenganchar el mismo id reapunta la fila: el mensaje sigue siendo uno solo.
        """
        op = self._get_op_or_404(op_uuid)
        row = (
            self.db.query(WhatsAppOperationMessage)
            .filter(WhatsAppOperationMessage.wa_message_id == wa_message_id)
            .first()
        )
        if row is None:
            row = WhatsAppOperationMessage(wa_message_id=wa_message_id)
            self.db.add(row)
        row.whatsapp_operation_id = op.id
        row.client_phone = client_phone
        self.db.commit()
        self.db.refresh(row)
        return row

    def find_by_source_messages(
        self, wa_message_ids: list[str]
    ) -> Optional[WhatsAppOperationMessage]:
        """
        La operación que originó alguno de estos mensajes. El orden de la lista manda: el bot
        prueba varios ids candidatos del mismo mensaje borrado (la key del protocolo y la que
        la librería alcanzó a capturar) y quiere el primero que exista.
        """
        wanted = [i for i in wa_message_ids if i]
        if not wanted:
            return None
        rows = (
            self.db.query(WhatsAppOperationMessage)
            .filter(WhatsAppOperationMessage.wa_message_id.in_(wanted))
            .all()
        )
        by_id = {r.wa_message_id: r for r in rows}
        for candidate in wanted:
            if candidate in by_id:
                return by_id[candidate]
        return None
