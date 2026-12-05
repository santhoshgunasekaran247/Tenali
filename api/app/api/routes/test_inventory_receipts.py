"""Explicitly reviewed standalone test goods receipts; no purchase or tax integration."""
import os
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.services import books_access
from app.services.access import is_super
from app.services.reviewer_session_proof import ReviewerProofUnavailable, authorize_scoped_reviewer

router = APIRouter()


def _serialize_review(row):
    result = dict(row)
    result["quantity"] = str(result["quantity"])
    result["total_cost"] = str(result["total_cost"])
    return result


class TestInventoryReceiptReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    external_reference: str = Field(min_length=1, max_length=200)
    store_id: UUID
    product_id: UUID
    variant_id: UUID | None = None
    receipt_date: date
    quantity: Decimal = Field(gt=0, max_digits=14, decimal_places=3)
    total_cost: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    liability_account_id: UUID
    no_tax_or_landed_cost: Literal[True]
    standalone_unlinked_receipt: Literal[True]
    notes: str = Field(min_length=1, max_length=1000)

    @field_validator("quantity", "total_cost", mode="before")
    @classmethod
    def exact_decimal(cls, value):
        if isinstance(value, (float, bool)):
            raise ValueError("Supply exact decimal values as strings")
        return value


def _authorize(db: Session, request: Request):
    if (os.getenv("TENALI_GENERAL_LEDGER_ENABLED", "").strip().lower() != "true"
            or os.getenv("TENALI_TEST_INVENTORY_RECEIPTS_ENABLED", "").strip().lower() != "true"):
        raise HTTPException(404, "Test inventory receipts are unavailable")
    identity = getattr(request.state, "tenant", None)
    if not identity:
        raise HTTPException(401, "Workspace access is required")
    if not is_super(identity):
        raise HTTPException(403, "Administrator access is required")
    try:
        company, actor = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    if not books_access.allowed(db, "TENALI_TEST_INVENTORY_RECEIPT_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for test receipts")
    context = db.info.get("tenant_context") or {}
    if (db.info.get("reviewer_proof_required") is not True
            or str(context.get("company_id")) != str(company)
            or str(context.get("user_id")) != str(actor)
            or context.get("role") != identity.get("role")):
        raise HTTPException(503, "Protected reviewer session is required")
    if db.execute(text("select to_regclass('public.test_inventory_receipt_reviews')")).scalar_one() is None:
        raise HTTPException(503, "Test receipt migration is not installed")
    try:
        authorize_scoped_reviewer(db, company, actor)
    except ReviewerProofUnavailable:
        raise HTTPException(503, "Receipt reviewer proof is unavailable") from None
    if not db.execute(text("select public.borrowing_gl_review_authorized(:company,:actor)"),
                      {"company": company, "actor": actor}).scalar_one():
        raise HTTPException(403, "A verified tenant owner or administrator is required")
    return company, actor


def _database_error(error):
    code = getattr(error.orig, "sqlstate", None)
    if code == "23505":
        return HTTPException(409, "Receipt reference is already in use")
    if code in {"23503", "23514", "42501"}:
        return HTTPException(422, "Test receipt is not reviewable or postable; check the open period, mappings and reconciled opening")
    return None


@router.post("/test-inventory-receipt-reviews", status_code=201)
def create_review(payload: TestInventoryReceiptReviewInput, request: Request, db: Session = Depends(get_db)):
    try:
        company, actor = _authorize(db, request)
        params = {"company": company, "actor": actor, "tax_treatment": "non_taxable_no_landed_cost",
                  "source_kind": "standalone_no_purchase",
                  **payload.model_dump(exclude={"no_tax_or_landed_cost", "standalone_unlinked_receipt"})}
        existing = db.execute(text("""select * from public.test_inventory_receipt_reviews
            where company_id=:company and lower(external_reference)=lower(:external_reference)"""),
            params).mappings().first()
        if existing:
            fields = ("store_id", "product_id", "variant_id", "receipt_date", "quantity",
                      "total_cost", "liability_account_id", "notes")
            if any(existing[field] != params[field] for field in fields):
                raise HTTPException(409, "Receipt reference was reviewed with different values")
            result = _serialize_review(existing)
            result["replayed"] = True
        else:
            result = _serialize_review(db.execute(text("""insert into public.test_inventory_receipt_reviews
                (company_id,external_reference,store_id,product_id,variant_id,receipt_date,quantity,total_cost,
                 tax_treatment,source_kind,liability_account_id,reviewed_by,notes)
                values(:company,:external_reference,:store_id,:product_id,:variant_id,:receipt_date,:quantity,
                    :total_cost,:tax_treatment,:source_kind,:liability_account_id,:actor,:notes) returning *"""),
                params).mappings().one())
            result["replayed"] = False
        db.commit()
        return result
    except DBAPIError as error:
        db.rollback()
        translated = _database_error(error)
        if translated:
            raise translated from None
        raise
    except Exception:
        db.rollback()
        raise


@router.post("/test-inventory-receipt-reviews/{review_id}/post")
def post_review(review_id: UUID, request: Request, db: Session = Depends(get_db)):
    try:
        company, _ = _authorize(db, request)
        result = dict(db.execute(text("select * from public.test_inventory_post_receipt(:company,:review)"),
                                 {"company": company, "review": review_id}).mappings().one())
        db.commit()
        return result
    except DBAPIError as error:
        db.rollback()
        translated = _database_error(error)
        if translated:
            raise translated from None
        raise
    except Exception:
        db.rollback()
        raise


@router.get("/test-inventory-receipt-reviews")
def list_reviews(request: Request, db: Session = Depends(get_db)):
    try:
        company, _ = _authorize(db, request)
        rows = db.execute(text("""select r.*,l.movement_id,l.valuation_request_id,l.voucher_id
            from public.test_inventory_receipt_reviews r
            left join public.test_inventory_receipt_links l on l.company_id=r.company_id and l.review_id=r.id
            where r.company_id=:company order by r.created_at desc,r.id limit 100"""),
            {"company": company}).mappings().all()
        return {"items": [_serialize_review(row) for row in rows]}
    except Exception:
        db.rollback()
        raise
