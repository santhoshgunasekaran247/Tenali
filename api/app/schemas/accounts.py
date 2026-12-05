from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from app.schemas.documents import AttachmentCreate, MAX_ATTACHMENTS
from app.schemas.money import PositiveMoney, SignedMoney

AccountName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
AccountType = Literal["bank", "cash", "upi", "card", "other"]
PaymentChannel = Literal["cash", "upi", "card", "bank", "other"]


def normalize_account_type(value: object) -> object:
    return value.strip().lower() if isinstance(value, str) else value


class AccountOut(BaseModel):
    id: UUID
    company_id: UUID
    nickname: str
    account_type: str
    payment_channel: str | None = None
    store_id: UUID | None = None
    store_name: str | None = None
    ledger_account_id: UUID | None = None
    ledger_name: str | None = None
    ledger_group: str | None = None
    deposits_into_account_id: UUID | None = None
    party_id: UUID | None = None
    holder_name: str | None = None
    phone: str | None = None
    email: str | None = None
    opening_balance: float
    is_company_account: bool
    is_active: bool


class AccountCreate(BaseModel):
    nickname: AccountName
    account_type: AccountType
    payment_channel: PaymentChannel | None = None
    store_id: UUID | None = None
    party_id: UUID | None = None
    holder_name: str | None = None
    phone: str | None = None
    email: str | None = None
    opening_balance: SignedMoney = Decimal("0")
    is_company_account: bool = False

    _normalize_type = field_validator("account_type", mode="before")(normalize_account_type)


class AccountUpdate(BaseModel):
    nickname: AccountName | None = None
    account_type: AccountType | None = None
    payment_channel: PaymentChannel | None = None
    store_id: UUID | None = None
    party_id: UUID | None = None
    holder_name: str | None = None
    phone: str | None = None
    email: str | None = None
    opening_balance: SignedMoney | None = None
    is_company_account: bool | None = None
    is_active: bool | None = None
    # UPI accounts only: the bank account the UPI QR really pays into (null = keep money in the UPI account).
    deposits_into_account_id: UUID | None = None

    _normalize_type = field_validator("account_type", mode="before")(normalize_account_type)

    @model_validator(mode="after")
    def reject_null_required_fields(self):
        for field in ("nickname", "account_type", "opening_balance", "is_company_account", "is_active"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class AccountListResponse(BaseModel):
    items: list[AccountOut]


class AccountTransactionOut(BaseModel):
    id: UUID
    company_id: UUID
    from_account_id: UUID | None = None
    from_account_name: str | None = None
    to_account_id: UUID | None = None
    to_account_name: str | None = None
    direction: str | None = None
    amount: float
    payment_mode: str | None = None
    reference: str | None = None
    category: str | None = None
    description: str | None = None
    transaction_date: date
    source_type: str | None = None
    source_id: UUID | None = None
    reversal_of_transaction_id: UUID | None = None
    is_reversed: bool = False
    is_pending_refund: bool = False
    created_at: datetime


class AccountTransactionCreate(BaseModel):
    from_account_id: UUID | None = None
    to_account_id: UUID | None = None
    counterpart_ledger_account_id: UUID | None = None
    amount: PositiveMoney
    payment_mode: str | None = None
    reference: str | None = None
    category: str | None = None
    description: str | None = None
    transaction_date: date | None = None


class AccountTransactionListResponse(BaseModel):
    items: list[AccountTransactionOut]
    next_cursor: str | None = None


class AccountTallyRowOut(BaseModel):
    account_id: UUID
    account_name: str
    account_type: str
    is_company_account: bool
    opening_balance: float
    total_inflow: float
    total_outflow: float
    current_balance: float
    transaction_count: int
    last_transaction_date: date | None = None


class AccountTallyResponse(BaseModel):
    as_of: date
    total_opening_balance: float
    total_inflow: float
    total_outflow: float
    total_current_balance: float
    items: list[AccountTallyRowOut]


class AuditJournalEntryOut(BaseModel):
    transaction_id: UUID
    transaction_date: date
    period_key: str
    direction: str
    amount: float
    from_account_id: UUID | None = None
    from_account_name: str | None = None
    to_account_id: UUID | None = None
    to_account_name: str | None = None
    payment_mode: str | None = None
    reference: str | None = None
    category: str | None = None
    description: str | None = None
    source_type: str | None = None
    source_id: UUID | None = None
    reversal_of_transaction_id: UUID | None = None
    is_reversed: bool = False
    is_pending_refund: bool = False
    created_at: datetime


class AuditJournalBucketOut(BaseModel):
    period_key: str
    entry_count: int
    total_inflow: float
    total_outflow: float
    total_transfer: float
    net_flow: float


class AuditJournalResponse(BaseModel):
    period: str
    from_date: date
    to_date: date
    items: list[AuditJournalEntryOut]
    buckets: list[AuditJournalBucketOut]
    next_cursor: str | None = None


class BusinessPaymentCreate(BaseModel):
    idempotency_key: str | None = Field(default=None,min_length=8,max_length=120)
    from_account_id: UUID
    amount: PositiveMoney
    purpose: str
    related_party_id: UUID | None = None
    payment_mode: str | None = None
    reference: str | None = None
    notes: str | None = None
    transaction_date: date | None = None
    create_borrowing: bool = True
    expense_ledger_account_id: UUID | None = None
    attachments: list[AttachmentCreate] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)


class CardSettlementCreate(BaseModel):
    card_account_id: UUID
    bank_account_id: UUID | None = None
    amount_received: Decimal = Field(default=Decimal("0"), ge=0, max_digits=14, decimal_places=2)
    fee: Decimal = Field(default=Decimal("0"), ge=0, max_digits=14, decimal_places=2)
    settlement_date: date | None = None
    reference: str | None = Field(default=None, max_length=120)


class BusinessPaymentOut(BaseModel):
    account_transaction: AccountTransactionOut
    borrowing_id: UUID | None = None


class TransactionReverseCreate(BaseModel):
    transaction_date: date | None = None
    reference: str | None = None
    notes: str | None = None


class TransactionReverseOut(BaseModel):
    original_transaction: AccountTransactionOut
    reversal_transaction: AccountTransactionOut


class PeriodLockCreate(BaseModel):
    period_start: date
    period_end: date
    reason: str | None = None
    closed_by: str | None = None


class PeriodLockReopen(BaseModel):
    reopened_by: str | None = None
    reopen_reason: str | None = None


class PeriodLockOut(BaseModel):
    id: UUID
    company_id: UUID
    period_start: date
    period_end: date
    reason: str | None = None
    closed_by: str | None = None
    is_active: bool
    created_at: datetime
    reopened_at: datetime | None = None
    reopened_by: str | None = None
    reopen_reason: str | None = None


class PeriodLockListResponse(BaseModel):
    items: list[PeriodLockOut]
