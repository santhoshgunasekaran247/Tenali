"""Company setup: open the books (new company) or start them from today (existing company)."""
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.services import books_setup, loan_interest

router = APIRouter()
loans_router = APIRouter()


class StartInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: str


class ModeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["simple", "books"]


class LoanTermsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    party_id: UUID
    side: str
    annual_rate: Decimal = Field(ge=0, le=100, max_digits=7, decimal_places=3)
    monthly_instalment: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    start_date: date | None = None
    notes: str | None = Field(default=None, max_length=500)


class InstalmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    party_id: UUID
    side: str
    account_id: UUID
    principal: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    interest: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    payment_date: date | None = None
    idempotency_key: str = Field(min_length=1, max_length=150)
    notes: str | None = Field(default=None, max_length=300)


def _steps(db: Session, *operations):
    """Each step commits on its own: the books can only be switched on after the balances are saved."""
    result = None
    for operation in operations:
        try:
            result = operation()
            db.commit()
        except Exception:
            db.rollback()
            raise
    return jsonable_encoder(result)


@router.get("")
def books_status(db: Session = Depends(get_db)):
    return _steps(db, lambda: books_setup.status(db))


@router.post("/open")
def open_books(db: Session = Depends(get_db)):
    _steps(db, lambda: books_setup.open_books(db), lambda: books_setup.switch_on(db))
    return _steps(db, lambda: books_setup.status(db))


@router.post("/prepare")
def prepare_books(db: Session = Depends(get_db)):
    _steps(db, lambda: books_setup.prepare(db))
    return _steps(db, lambda: books_setup.status(db))


@router.post("/choice")
def choose_mode(payload: ModeInput, db: Session = Depends(get_db)):
    return _steps(db, lambda: books_setup.choose_mode(db, payload.mode))


@router.get("/start-preview")
def start_preview(db: Session = Depends(get_db)):
    return _steps(db, lambda: books_setup.start_preview(db))


@router.post("/start")
def start_books(payload: StartInput, db: Session = Depends(get_db)):
    _steps(db, lambda: books_setup.start_books(db, payload.confirmation), lambda: books_setup.switch_on(db))
    return _steps(db, lambda: books_setup.status(db))


@router.post("/finish")
def finish_books(db: Session = Depends(get_db)):
    _steps(db, lambda: books_setup.switch_on(db))
    return _steps(db, lambda: books_setup.status(db))


@loans_router.get("/loan-terms")
def list_loan_terms(db: Session = Depends(get_db)):
    return _steps(db, lambda: loan_interest.list_terms(db))


@loans_router.put("/loan-terms")
def save_loan_terms(payload: LoanTermsInput, db: Session = Depends(get_db)):
    return _steps(db, lambda: loan_interest.save_terms(
        db, payload.party_id, payload.side, payload.annual_rate, payload.monthly_instalment,
        payload.start_date, payload.notes))


@loans_router.post("/loan-instalments", status_code=201)
def record_instalment(payload: InstalmentInput, db: Session = Depends(get_db)):
    return _steps(db, lambda: loan_interest.record_instalment(
        db, payload.party_id, payload.side, payload.account_id, payload.principal, payload.interest,
        payload.payment_date, payload.idempotency_key, payload.notes))
