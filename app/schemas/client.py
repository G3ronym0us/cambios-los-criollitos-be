"""
Schemas de "Clientes" de cara al operador (front).

Modelan `WhatsAppClient` (clientes del bot, identificados por teléfono), pero
con naming de negocio "cliente" — sin exponer el detalle de que vienen del bot.
No confundir con `users` (operadores/socios del sistema, con login y rol).
"""

from datetime import datetime
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel

from app.schemas.whatsapp import WhatsAppOperationResponse


class ClientPendingByPair(BaseModel):
    """
    Lo que le debemos al cliente en un par.

    Los montos van en la moneda del VALOR del trato (lo que entrega el cliente), que es la
    unidad de lo que falta por cubrir. `payout_*` es el equivalente en la moneda con la que
    se le paga, derivado de la proporción del propio trato: se enseña con «≈» y no se suma.
    `None` cuando alguna operación del grupo no se puede convertir.
    """
    pair_symbol: Optional[str] = None
    #: El par se cambia en efectivo. Entonces esto NO es lo que debemos sino lo que nos
    #: deben: los bolívares ya salieron y falta el efectivo del cliente. Quien lo pinte
    #: tiene que rotularlo distinto.
    settles_in_cash: bool = False
    currency: Optional[str] = None
    amount: float
    operations: int
    #: La más vieja sin cubrir, medida desde que entró el dinero (no desde la operación).
    oldest_at: Optional[datetime] = None
    payout_currency: Optional[str] = None
    payout_amount: Optional[float] = None


class ClientPendingOperation(WhatsAppOperationResponse):
    """Una operación de la cola del cliente, con lo que el servidor calculó de ella."""
    #: Lo que falta, del lado que toca: lo nuestro en un par normal, el efectivo del
    #: cliente en uno de efectivo. En la moneda del valor.
    outstanding_amount: float
    #: Desde cuándo espera: el primer entrante, si no la primera salida, si no la operación.
    pending_since: Optional[datetime] = None


class ClientPending(BaseModel):
    """Lo pendiente de un cliente: agregado por par y la cola, de la más vieja a la nueva."""
    by_pair: List[ClientPendingByPair] = []
    operations: List[ClientPendingOperation] = []


class ClientPhoneResponse(BaseModel):
    uuid: str
    phone: str
    label: Optional[str] = None
    is_primary: bool = False
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ClientPhoneCreate(BaseModel):
    phone: str
    label: Optional[str] = None
    is_primary: bool = False


class ClientPhoneUpdate(BaseModel):
    label: Optional[str] = None
    is_primary: Optional[bool] = None


class ClientResponse(BaseModel):
    uuid: UUID
    phone: str
    display_name: Optional[str] = None
    preferred_pair_uuid: Optional[UUID] = None
    preferred_pair_symbol: Optional[str] = None
    is_tracked: bool
    is_blocked: bool
    is_usdt_authorized: bool
    is_rate_setter: bool = False
    # Cuenta de pago predeterminada del cliente (bloque de datos + moneda fiat).
    default_payment_info: Optional[str] = None
    default_payment_currency: Optional[str] = None
    # Grupo de WhatsApp vinculado; solo lo llevan los clientes-entidad.
    linked_group_jid: Optional[str] = None
    # Teléfonos asociados al cliente (principal + adicionales).
    phones: List[ClientPhoneResponse] = []
    # Si el cliente corresponde a un socio de un fondo activo (ej. "Cambios Colombia").
    partner_group_name: Optional[str] = None
    # Saldo a favor en USD (ledger whatsapp_balance_entries); 0 si no tiene.
    balance: float = 0.0
    # Deuda por entregar agrupada por par; lista vacía —no null— si no debe nada.
    pending_by_pair: List[ClientPendingByPair] = []
    last_seen_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ClientUpdate(BaseModel):
    display_name: Optional[str] = None
    is_tracked: Optional[bool] = None
    is_blocked: Optional[bool] = None
    is_usdt_authorized: Optional[bool] = None
    is_rate_setter: Optional[bool] = None
    # Par preferido por uuid; enviar null para desasignar.
    preferred_pair_uuid: Optional[UUID] = None
    # Cuenta de pago predeterminada; enviar null para borrarla.
    default_payment_info: Optional[str] = None
    default_payment_currency: Optional[str] = None
    # Grupo vinculado de una entidad; enviar null para desvincular.
    linked_group_jid: Optional[str] = None


class ClientList(BaseModel):
    items: List[ClientResponse]
    total: int
    skip: int
    limit: int


class ClientCreate(BaseModel):
    """
    Alta manual de cliente desde `/admin/clients`:
    - Con `phone`: cliente de WhatsApp real (crea `WhatsAppClient` + fila primaria en
      `whatsapp_client_phones`).
    - Sin `phone`: cliente-entidad (negocio sin teléfono propio; `display_name` obligatorio).
    """
    phone: Optional[str] = None
    display_name: Optional[str] = None
    preferred_pair_uuid: Optional[UUID] = None
    is_tracked: bool = True
    linked_group_jid: Optional[str] = None


class PendingDeliveryItem(BaseModel):
    """Una operación del lote. Sin `amount` se entrega todo lo que le falte."""
    operation_uuid: UUID
    amount: Optional[float] = None


class PendingDeliveryCreate(BaseModel):
    operations: List[PendingDeliveryItem]
    note: Optional[str] = None


class PendingDeliveryUndo(BaseModel):
    """Qué operaciones del lote deshacer; vacío o ausente = todas las que siguen marcadas."""
    operation_uuids: Optional[List[UUID]] = None
