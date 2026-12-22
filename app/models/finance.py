import uuid as _uuid

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database.connection import Base


class FinanceAccount(Base):
    """Cuenta bancaria o exchange rastreada (Banesco, BDV, Binance, futuros bancos)."""

    __tablename__ = "finance_accounts"

    id = Column(Integer, primary_key=True, index=True)
    uuid = Column(String(36), unique=True, nullable=False, default=lambda: str(_uuid.uuid4()), index=True)
    provider = Column(String(32), nullable=False, index=True)       # BANESCO | BDV | BINANCE | ...
    account_type = Column(String(16), nullable=False)               # BANK | CRYPTO
    label = Column(String(100), nullable=False)
    currency = Column(String(10), nullable=False)                   # VES | USDT | USD | ...
    account_number_last4 = Column(String(8), nullable=True)
    current_balance = Column(Float, nullable=True)
    current_balance_usdt = Column(Float, nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    sync_config = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    movements = relationship("FinanceMovement", back_populates="account", cascade="all, delete-orphan")


class FinanceMovement(Base):
    """Movimiento unificado (banco o Binance) con valorización automática en USDT."""

    __tablename__ = "finance_movements"
    __table_args__ = (
        UniqueConstraint("account_id", "external_id", name="uq_finance_movements_account_external"),
    )

    id = Column(Integer, primary_key=True, index=True)
    uuid = Column(String(36), unique=True, nullable=False, default=lambda: str(_uuid.uuid4()), index=True)
    account_id = Column(Integer, ForeignKey("finance_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    external_id = Column(String(128), nullable=False)
    occurred_at = Column(DateTime(timezone=True), nullable=False, index=True)
    direction = Column(String(8), nullable=False)                   # IN | OUT
    amount = Column(Float, nullable=False)
    currency = Column(String(10), nullable=False)
    amount_usdt = Column(Float, nullable=False, default=0.0)
    usdt_rate_used = Column(Float, nullable=True)
    channel = Column(String(32), nullable=False, default="OTHER")   # PAGO_MOVIL | TRANSFER | CARD_POS | BINANCE_P2P | BINANCE_DEPOSIT | BINANCE_WITHDRAW | BINANCE_PAY | OTHER
    classification = Column(String(32), nullable=False, default="UNCLASSIFIED", index=True)
    category = Column(String(64), nullable=True)
    description = Column(Text, nullable=True)
    counterparty = Column(String(160), nullable=True)
    reference = Column(String(128), nullable=True, index=True)
    matched_operation_uuid = Column(String(36), nullable=True, index=True)
    is_manual = Column(Boolean, nullable=False, default=False, server_default="false")
    classification_locked = Column(Boolean, nullable=False, default=False, server_default="false")
    raw_payload = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    account = relationship("FinanceAccount", back_populates="movements")


class FinanceClassificationRule(Base):
    """Regla configurable para clasificar movimientos automáticamente."""

    __tablename__ = "finance_classification_rules"

    id = Column(Integer, primary_key=True, index=True)
    uuid = Column(String(36), unique=True, nullable=False, default=lambda: str(_uuid.uuid4()), index=True)
    name = Column(String(100), nullable=False)
    provider = Column(String(32), nullable=True)        # None = cualquier proveedor
    channel = Column(String(32), nullable=True)         # None = cualquier canal
    direction = Column(String(8), nullable=True)        # IN | OUT | None
    keyword = Column(String(120), nullable=True)        # substring case-insensitive en description/counterparty
    classification = Column(String(32), nullable=False) # EXPENSE_PERSONAL | BUSINESS_FLOW | TRANSFER_INTERNAL | INCOME_OTHER | INCOME_EXCHANGE
    category = Column(String(64), nullable=True)
    priority = Column(Integer, nullable=False, default=100)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class FinanceSyncRun(Base):
    """Bitácora de sincronizaciones (Binance API, scraping local Banesco/BDV, importación CSV)."""

    __tablename__ = "finance_sync_runs"

    id = Column(Integer, primary_key=True, index=True)
    uuid = Column(String(36), unique=True, nullable=False, default=lambda: str(_uuid.uuid4()), index=True)
    account_id = Column(Integer, ForeignKey("finance_accounts.id", ondelete="SET NULL"), nullable=True, index=True)
    provider = Column(String(32), nullable=False)
    source = Column(String(32), nullable=False)         # BINANCE_API | PLAYWRIGHT_LOCAL | CSV_IMPORT
    status = Column(String(16), nullable=False)         # SUCCESS | ERROR
    fetched_count = Column(Integer, nullable=False, default=0)
    inserted_count = Column(Integer, nullable=False, default=0)
    error_message = Column(Text, nullable=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    finished_at = Column(DateTime(timezone=True), nullable=True)
