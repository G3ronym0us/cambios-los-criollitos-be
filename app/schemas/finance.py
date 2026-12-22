from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


AccountType = Literal["BANK", "CRYPTO"]
MovementDirection = Literal["IN", "OUT"]
MovementChannel = Literal[
    "PAGO_MOVIL",
    "TRANSFER",
    "CARD_POS",
    "BINANCE_P2P",
    "BINANCE_DEPOSIT",
    "BINANCE_WITHDRAW",
    "BINANCE_PAY",
    "FEE",
    "OTHER",
]
MovementClassification = Literal[
    "EXPENSE_PERSONAL",
    "INCOME_EXCHANGE",
    "INCOME_OTHER",
    "BUSINESS_FLOW",
    "TRANSFER_INTERNAL",
    "UNCLASSIFIED",
]


class FinanceAccountResponse(BaseModel):
    uuid: str
    provider: str
    account_type: str
    label: str
    currency: str
    account_number_last4: Optional[str] = None
    current_balance: Optional[float] = None
    current_balance_usdt: Optional[float] = None
    last_synced_at: Optional[datetime] = None
    is_active: bool

    class Config:
        from_attributes = True


class FinanceAccountCreateRequest(BaseModel):
    provider: str = Field(..., min_length=2, max_length=32)
    account_type: AccountType = "BANK"
    label: str = Field(..., min_length=2, max_length=100)
    currency: str = Field("VES", min_length=2, max_length=10)
    account_number_last4: Optional[str] = Field(default=None, max_length=8)
    current_balance: Optional[float] = None


class FinanceAccountUpdateRequest(BaseModel):
    label: Optional[str] = Field(default=None, min_length=2, max_length=100)
    account_number_last4: Optional[str] = Field(default=None, max_length=8)
    current_balance: Optional[float] = None
    is_active: Optional[bool] = None


class FinanceMovementResponse(BaseModel):
    uuid: str
    account_uuid: str
    account_label: str
    provider: str
    external_id: str
    occurred_at: datetime
    direction: str
    amount: float
    currency: str
    amount_usdt: float
    usdt_rate_used: Optional[float] = None
    channel: str
    classification: str
    category: Optional[str] = None
    description: Optional[str] = None
    counterparty: Optional[str] = None
    reference: Optional[str] = None
    matched_operation_uuid: Optional[str] = None
    is_manual: bool
    classification_locked: bool


class FinanceMovementListResponse(BaseModel):
    items: list[FinanceMovementResponse]
    total: int


class FinanceMovementCreateRequest(BaseModel):
    account_uuid: str
    occurred_at: Optional[datetime] = None
    direction: MovementDirection
    amount: float = Field(..., gt=0)
    currency: Optional[str] = None
    channel: MovementChannel = "OTHER"
    classification: MovementClassification = "EXPENSE_PERSONAL"
    category: Optional[str] = Field(default=None, max_length=64)
    description: Optional[str] = Field(default=None, max_length=500)
    counterparty: Optional[str] = Field(default=None, max_length=160)
    reference: Optional[str] = Field(default=None, max_length=128)


class FinanceMovementUpdateRequest(BaseModel):
    classification: Optional[MovementClassification] = None
    category: Optional[str] = Field(default=None, max_length=64)
    description: Optional[str] = Field(default=None, max_length=500)


class FinanceIngestItem(BaseModel):
    external_id: str = Field(..., min_length=2, max_length=128)
    occurred_at: datetime
    direction: MovementDirection
    amount: float = Field(..., gt=0)
    currency: Optional[str] = None
    channel: MovementChannel = "OTHER"
    description: Optional[str] = None
    counterparty: Optional[str] = None
    reference: Optional[str] = None
    raw_payload: Optional[dict] = None


class FinanceIngestRequest(BaseModel):
    provider: str = Field(..., min_length=2, max_length=32)
    account_uuid: Optional[str] = None
    source: str = "PLAYWRIGHT_LOCAL"
    current_balance: Optional[float] = None
    items: list[FinanceIngestItem] = Field(default_factory=list)


class FinanceIngestResponse(BaseModel):
    account_uuid: str
    fetched_count: int
    inserted_count: int


class FinanceCsvImportRequest(BaseModel):
    account_uuid: str
    csv_content: str = Field(..., min_length=5)


class FinanceRuleResponse(BaseModel):
    uuid: str
    name: str
    provider: Optional[str] = None
    channel: Optional[str] = None
    direction: Optional[str] = None
    keyword: Optional[str] = None
    classification: str
    category: Optional[str] = None
    priority: int
    is_active: bool

    class Config:
        from_attributes = True


class FinanceRuleCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    provider: Optional[str] = Field(default=None, max_length=32)
    channel: Optional[MovementChannel] = None
    direction: Optional[MovementDirection] = None
    keyword: Optional[str] = Field(default=None, max_length=120)
    classification: MovementClassification
    category: Optional[str] = Field(default=None, max_length=64)
    priority: int = 100


class FinanceSyncRunResponse(BaseModel):
    uuid: str
    provider: str
    source: str
    status: str
    fetched_count: int
    inserted_count: int
    error_message: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class WeeklyDailyBucket(BaseModel):
    date: str
    label: str
    income_usdt: float
    expenses_usdt: float
    net_usdt: float


class CategorySpendItem(BaseModel):
    category: str
    amount_usdt: float


class WeeklyFinanceSummaryResponse(BaseModel):
    week_start: str
    week_end: str
    currency: str = "USDT"
    exchange_profits_usdt: float
    other_income_usdt: float
    total_income_usdt: float
    total_expenses_usdt: float
    net_usdt: float
    burn_ratio: float
    health_status: Literal["HEALTHY", "WARNING", "OVERSPENDING"]
    business_flow_in_usdt: float
    business_flow_out_usdt: float
    unclassified_count: int
    daily: list[WeeklyDailyBucket]
    expenses_by_category: list[CategorySpendItem]
    accounts: list[FinanceAccountResponse]
