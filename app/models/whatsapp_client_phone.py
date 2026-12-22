import uuid as _uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database.connection import Base
from app.models.mixins import UUIDMixin


class WhatsAppClientPhone(UUIDMixin, Base):
    """
    Teléfonos de WhatsApp asociados a un `WhatsAppClient` (relación muchos-a-uno).

    Permite que un mismo cliente o socio escriba desde varios números (por ejemplo,
    un número anterior y uno nuevo) compartiendo el mismo par por defecto, permisos
    (`is_tracked`, `is_usdt_authorized`, `is_rate_setter`), libreta de cuentas, saldo
    y rol de socio (`VIA_PARTNER`).
    """

    __tablename__ = "whatsapp_client_phones"

    id = Column(Integer, primary_key=True, index=True)
    # varchar(36) para mantener consistencia con whatsapp_client_accounts / user_whatsapp_phones
    uuid = Column(String(36), unique=True, nullable=False, default=lambda: str(_uuid.uuid4()), index=True)
    client_id = Column(
        Integer,
        ForeignKey("whatsapp_clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    phone = Column(String(32), unique=True, nullable=False, index=True)
    label = Column(String(100), nullable=True)
    is_primary = Column(Boolean, default=False, nullable=False, server_default="false")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    client = relationship("WhatsAppClient", back_populates="phones")

    def __repr__(self):
        return f"<WhatsAppClientPhone(client_id={self.client_id}, phone={self.phone}, primary={self.is_primary})>"

    def dict(self):
        return {
            "uuid": self.uuid,
            "phone": self.phone,
            "label": self.label,
            "is_primary": bool(self.is_primary),
            "created_at": self.created_at,
        }
