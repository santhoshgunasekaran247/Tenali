from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.money import PositiveMoney


class BorrowingEntryCreate(BaseModel):
    party_id: UUID
    direction: str
    amount: PositiveMoney
    transaction_date: date | None = None
    account_id: UUID | None = None
    reference: str | None = None
    notes: str | None = None
    create_account_transaction: bool = True
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)


class BorrowingEntryOut(BaseModel):
    id: UUID
    company_id: UUID
    party_id: UUID
    party_name: str
    direction: str
    amount: float
    transaction_date: date
    account_id: UUID | None = None
    reference: str | None = None
    notes: str | None = None
    created_at: datetime


class BorrowingListResponse(BaseModel):
    items: list[BorrowingEntryOut]
    next_cursor: str | None = None


class BorrowingSummaryOut(BaseModel):
    party_id: UUID
    party_name: str
    borrowed_amount: float
    repaid_amount: float
    net_outstanding: float
    lent_amount: float = 0
    collected_amount: float = 0
    net_receivable: float = 0


class BorrowingSummaryResponse(BaseModel):
    items: list[BorrowingSummaryOut]
