import uuid as _uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database.connection import Base
from app.models.mixins import UUIDMixin


class WhatsAppBotConfig(Base):
    """Configuración singleton (id=1) y estado en vivo del bot de WhatsApp."""

    __tablename__ = "whatsapp_bot_config"

    id = Column(Integer, primary_key=True, default=1)
    is_paused = Column(Boolean, nullable=False, default=False, server_default="false")
    monitor_mode = Column(String(20), nullable=False, default="allowlist", server_default="allowlist")
    allowed_phones = Column(JSON, nullable=False, default=list)
    monitor_groups = Column(Boolean, nullable=False, default=False, server_default="false")

    connection_status = Column(String(20), nullable=False, default="OFFLINE", server_default="OFFLINE")
    qr_code = Column(Text, nullable=True)
    qr_updated_at = Column(DateTime(timezone=True), nullable=True)
    connected_phone = Column(String(32), nullable=True)
    last_heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    pending_command = Column(String(32), nullable=True)

    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class UserWhatsAppPhone(UUIDMixin, Base):
    """Teléfonos adicionales de WhatsApp asociados a un usuario/socio."""

    __tablename__ = "user_whatsapp_phones"

    uuid = Column(String(36), unique=True, nullable=False, default=lambda: str(_uuid.uuid4()), index=True)
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    phone = Column(String(32), unique=True, nullable=False, index=True)
    label = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User")
