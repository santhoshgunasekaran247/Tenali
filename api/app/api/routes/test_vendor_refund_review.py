"""Review-only test vendor refund account selection; never posts a refund."""
import os
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.services import books_access
from app.services.access import check_module, is_super
from app.services.reviewer_session_proof import ReviewerProofUnavailable, authorize_scoped_reviewer

router = APIRouter()


class VendorRefundReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    purchase_id: UUID
    receivable_account_id: UUID
    notes: str = Field(min_length=1, max_length=1000)


def _authorize(db: Session, request: Request):
    if (os.getenv("TENALI_GENERAL_LEDGER_ENABLED", "").strip().lower() != "true"
            or os.getenv("TENALI_TEST_VENDOR_REFUND_REVIEW_ENABLED", "").strip().lower() != "true"):
        raise HTTPException(404, "Vendor refund review is unavailable")
    identity = getattr(request.state, "tenant", None)
    if not identity:
        raise HTTPException(401, "Workspace access is required")
    check_module(identity, "/accounts")
    check_module(identity, "/purchases")
    if not is_super(identity):
        raise HTTPException(403, "Administrator access is required")
    try:
        company, reviewer = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    if not books_access.allowed(db, "TENALI_TEST_VENDOR_REFUND_REVIEW_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for vendor refund review")
    context = db.info.get("tenant_context") or {}
    if (db.info.get("reviewer_proof_required") is not True
            or str(context.get("company_id")) != str(company)
            or str(context.get("user_id")) != str(reviewer)
            or context.get("role") != identity.get("role")):
        raise HTTPException(503, "Protected reviewer session is required")
    if db.execute(text("select to_regclass('public.test_vendor_refund_receivable_reviews')")).scalar_one() is None:
        raise HTTPException(503, "Vendor refund review migration is not installed")
    try:
        authorize_scoped_reviewer(db, company, reviewer)
    except ReviewerProofUnavailable:
        raise HTTPException(503, "Vendor refund reviewer proof is unavailable") from None
    if not db.execute(text("select public.borrowing_gl_review_authorized(:company,:reviewer)"),
                      {"company": company, "reviewer": reviewer}).scalar_one():
        raise HTTPException(403, "A verified tenant owner or administrator is required")
    return company, reviewer


@router.post("/test-vendor-refund-receivable-reviews", status_code=201)
def create_review(payload: VendorRefundReviewInput, request: Request, db: Session = Depends(get_db)):
    try:
        company, reviewer = _authorize(db, request)
        try:
            row = db.execute(text("""insert into public.test_vendor_refund_receivable_reviews
                (company_id,purchase_id,receivable_account_id,reviewed_by,notes)
                values(:company,:purchase,:receivable,:reviewer,:notes)
                returning id,company_id,purchase_id,receivable_account_id,reviewed_by,notes,state,created_at"""),
                {"company": company, "purchase": payload.purchase_id,
                 "receivable": payload.receivable_account_id, "reviewer": reviewer,
                 "notes": payload.notes}).mappings().one()
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            if state == "42501":
                raise HTTPException(403, "Verified reviewer and database test allowlists are required") from None
            if state in {"23503", "23514"}:
                raise HTTPException(422, "Review requires a paid test GST purchase and a distinct active non-cash asset account") from None
            raise
        db.commit()
        return dict(row)
    except Exception:
        db.rollback()
        raise


@router.get("/test-vendor-refund-receivable-reviews")
def list_reviews(request: Request, db: Session = Depends(get_db)):
    try:
        company, _ = _authorize(db, request)
        rows = db.execute(text("""select id,company_id,purchase_id,receivable_account_id,
            reviewed_by,notes,state,created_at from public.test_vendor_refund_receivable_reviews
            where company_id=:company order by created_at desc,id limit 100"""),
            {"company": company}).mappings().all()
        return {"items": [dict(row) for row in rows]}
    except Exception:
        db.rollback()
        raise
