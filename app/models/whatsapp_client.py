from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey, Text
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship
from app.database.connection import Base
from app.models.mixins import UUIDMixin


class WhatsAppClient(UUIDMixin, Base):
    """
    Cliente del bot de WhatsApp (identificado por teléfono).

    Reemplaza las tablas SQLite del bot: clients, client_preferences,
    tracked_clients, blocked_clients, client_flags.

    No es un User del sistema; los Users son operadores/socios. Si en el
    futuro un operador es también cliente, se vincula con linked_user_id.
    """
    __tablename__ = "whatsapp_clients"

    id = Column(Integer, primary_key=True, index=True)

    # Identificador principal: número de teléfono (sin sufijos WhatsApp)
    phone = Column(String(32), unique=True, nullable=False, index=True)
    display_name = Column(String(120), nullable=True)

    # Par por defecto del cliente (reemplaza client_preferences)
    preferred_pair_id = Column(Integer, ForeignKey("currency_pairs.id"), nullable=True)

    # Estados (reemplazan tracked_clients / blocked_clients / client_flags)
    is_tracked = Column(Boolean, default=False, nullable=False)
    is_blocked = Column(Boolean, default=False, nullable=False)
    is_usdt_authorized = Column(Boolean, default=False, nullable=False)
    # Intermediario: fija él la tasa a la que le compramos. Un mensaje suelto con un número
    # que cuadra con la tasa del par es una INSTRUCCIÓN suya, no un monto — sin esto se
    # cotizaban 935 y 940 dólares que nadie pidió. Ver `is_usdt_authorized`, mismo patrón.
    #
    # **Por qué un número cerca de la tasa no se confunde con un monto**, medido sobre 45
    # días de producción: la tasa se mueve un 2,2 % de un día para otro como mucho (0,55 %
    # de media), y en 45 días USD-VES fue de 812 a 939. Los montos que piden estos mismos
    # clientes van de 10 a 300. O sea que la banda alrededor de la tasa y el rango de los
    # montos ni se rozan, y por eso la regla puede ser exacta en vez de heurística.
    is_rate_setter = Column(Boolean, default=False, nullable=False, server_default="false")

    # Cuenta de pago predeterminada del cliente (una sola). `default_payment_info`
    # es el bloque de datos (banco/cédula/teléfono, cuenta, o llave Pix) en texto;
    # el bot lo re-normaliza al inyectarlo en una cotización sin datos. La moneda
    # fiat indica en qué cotizaciones aplica (VES, BRL, COP...).
    default_payment_info = Column(Text, nullable=True)
    default_payment_currency = Column(String(10), nullable=True)

    # Grupo de WhatsApp por el que llegan los comprobantes de esta entidad. Solo lo usan
    # los clientes-entidad (`entity:{slug}`): sirve para proponer el deudor cuando un pago
    # saliente se mandó al grupo del negocio en vez de a un teléfono.
    linked_group_jid = Column(String(64), nullable=True, unique=True, index=True)

    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    preferred_pair = relationship("CurrencyPair", foreign_keys=[preferred_pair_id])
    operations = relationship("WhatsAppOperation", back_populates="client")
    accounts = relationship(
        "WhatsAppClientAccount",
        back_populates="client",
        cascade="all, delete-orphan",
    )
    phones = relationship(
        "WhatsAppClientPhone",
        back_populates="client",
        cascade="all, delete-orphan",
        order_by="WhatsAppClientPhone.id.asc()",
    )

    def __repr__(self):
        return f"<WhatsAppClient(phone={self.phone}, name={self.display_name})>"

    def dict(self):
        return {
            "uuid": self.uuid,
            "phone": self.phone,
            "display_name": self.display_name,
            "preferred_pair_uuid": self.preferred_pair.uuid if self.preferred_pair else None,
            "preferred_pair_symbol": self.preferred_pair.pair_symbol if self.preferred_pair else None,
            "is_tracked": self.is_tracked,
            "is_blocked": self.is_blocked,
            "is_usdt_authorized": self.is_usdt_authorized,
            "is_rate_setter": self.is_rate_setter,
            # Derivados de la cuenta predeterminada de la libreta (whatsapp_client_accounts).
            # Las columnas homónimas quedan sin uso hasta que una migración posterior las borre.
            "default_payment_info": next(
                (a.payment_info for a in self.accounts if a.is_default), None
            ),
            "default_payment_currency": next(
                (a.currency for a in self.accounts if a.is_default), None
            ),
            "linked_group_jid": self.linked_group_jid,
            "phones": [p.dict() for p in self.phones],
            "last_seen_at": self.last_seen_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
