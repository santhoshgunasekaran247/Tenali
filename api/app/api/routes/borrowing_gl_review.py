"""Owner/admin-only, non-activating borrowing ledger reviews."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.services import borrowing_gl, borrowing_gl_review

router = APIRouter(prefix="/borrowings/gl-reviews")
config_router = APIRouter(prefix="/borrowings/gl")


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    party_id: UUID
    ledger_account_id: UUID
    side: Literal["asset", "liability"]
    notes: str = Field(min_length=1, max_length=1000)


class MappingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_id: UUID


class ActivationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: str


@router.get("")
def reviews(db: Session = Depends(get_db)):
    items = borrowing_gl_review.list_reviews(db)
    return {"items": items, "posting_available": borrowing_gl.active(db, _company(db))}


@router.post("", status_code=201)
def create_review(payload: ReviewInput, db: Session = Depends(get_db)):
    try:
        result = borrowing_gl_review.record_review(db, **payload.model_dump())
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


def _company(db):
    return (db.info.get("tenant_context") or {}).get("company_id")


@config_router.get("")
def configuration(db: Session = Depends(get_db)):
    return borrowing_gl.status(db, _company(db))


@config_router.post("/mappings", status_code=201)
def add_mapping(payload: MappingInput, db: Session = Depends(get_db)):
    try:
        result = borrowing_gl.add_mapping(db, _company(db), payload.review_id)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


@config_router.post("/activate")
def activate(payload: ActivationInput, db: Session = Depends(get_db)):
    try:
        result = borrowing_gl.activate(db, _company(db), payload.confirmation)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
