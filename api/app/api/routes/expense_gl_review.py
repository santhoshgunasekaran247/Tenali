"""Owner/admin-only expense GL review and restricted posting endpoints."""
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.schemas.money import PositiveMoney
from app.services import expense_gl_review

router = APIRouter(prefix="/expense-gl/review")
ExactCategory = Annotated[str, StringConstraints(min_length=1, max_length=120, pattern=r"^\S(?:.*\S)?$")]
ReviewNotes = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
RequestKey = Annotated[str, StringConstraints(min_length=8, max_length=120, pattern=r"^\S(?:.*\S)?$")]


class CategoryReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: ExactCategory
    ledger_account_id: UUID
    notes: ReviewNotes


class CategoryApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_id: UUID


class DraftReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: ExactCategory
    account_id: UUID
    amount: PositiveMoney
    expense_date: date
    description: Description
    zero_tax_confirmation: Literal["ZERO TAX"]
    idempotency_key: RequestKey


def _write(db, fn):
    try:
        result = fn()
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


@router.get("")
def status(db: Session = Depends(get_db)):
    return expense_gl_review.status(db)


@router.post("/categories", status_code=201)
def review_category(payload: CategoryReviewInput, db: Session = Depends(get_db)):
    return _write(db, lambda: expense_gl_review.review_category(db, payload))


@router.post("/approvals", status_code=201)
def approve_category(payload: CategoryApprovalInput, db: Session = Depends(get_db)):
    return _write(db, lambda: expense_gl_review.approve_category(db, payload.review_id))


@router.post("/drafts", status_code=201)
def review_draft(payload: DraftReviewInput, db: Session = Depends(get_db)):
    return _write(db, lambda: expense_gl_review.review_draft(db, payload))


@router.get("/drafts")
def list_drafts(limit: int = Query(50, ge=1, le=100), before: UUID | None = None,
                db: Session = Depends(get_db)):
    return expense_gl_review.list_drafts(db, limit, before)


@router.post("/drafts/{draft_id}/post")
def post_draft(draft_id: UUID, db: Session = Depends(get_db)):
    return _write(db, lambda: expense_gl_review.post_draft(db, draft_id))
