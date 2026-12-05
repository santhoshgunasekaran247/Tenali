"""Default-off test vendor refund receivables and whole actual receipts."""
import os
from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.routes.test_vendor_refund_review import _authorize as authorize_review
from app.dependencies import get_db
from app.services import books_access
from app.services.access import check_module
from app.services.purchase_gst_test_guard import require_payment_authorized

router = APIRouter()


class CancelWithVendorRefunds(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    review_id: UUID
    cancellation_date: date
    reason: str = Field(min_length=1, max_length=1000)
    confirmation: Literal["CREATE TEST VENDOR REFUND RECEIVABLES"]


class RecordVendorRefundReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    account_id: UUID
    received_on: date
    payment_mode: str = Field(min_length=1, max_length=50)
    reference: str = Field(min_length=1, max_length=200)
    notes: str = Field(min_length=1, max_length=1000)
    confirmation: Literal["RECORD ACTUAL TEST VENDOR REFUND"]


def _authorize(db: Session, request: Request):
    if os.getenv("TENALI_TEST_VENDOR_REFUNDS_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Test vendor refunds are unavailable")
    company, actor = authorize_review(db, request)
    check_module(request.state.tenant, "/purchases")
    if not books_access.allowed(db, "TENALI_TEST_VENDOR_REFUND_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for test vendor refunds")
    require_payment_authorized(db, company)
    if db.execute(text("select to_regclass('public.test_vendor_refund_receivables')")).scalar_one() is None:
        raise HTTPException(503, "Test vendor refund migration is not installed")
    return company, actor


def _error(error):
    state = getattr(error.orig, "sqlstate", None)
    if state == "23505":
        raise HTTPException(409, "Vendor refund was already recorded with different details") from None
    if state in {"23503", "23514"}:
        raise HTTPException(422, "Test vendor refund details or evidence are invalid") from None
    if state == "42501":
        raise HTTPException(403, "Verified reviewer and database test allowlists are required") from None
    raise error


@router.post("/test-vendor-refund-purchases/{purchase_id}/cancel")
def cancel_with_refunds(purchase_id: UUID, payload: CancelWithVendorRefunds, request: Request,
                        db: Session = Depends(get_db)):
    try:
        company, actor = _authorize(db, request)
        rows = db.execute(text("""select * from public.test_vendor_cancel_with_refunds(
            :company,:actor,:purchase,:review,:day,:reason,:confirmation)"""),
            {"company": company, "actor": actor, "purchase": purchase_id, "review": payload.review_id,
             "day": payload.cancellation_date, "reason": payload.reason,
             "confirmation": payload.confirmation}).mappings().all()
        result = {"purchase_id": purchase_id, "receivables": [
            {**dict(row), "amount": format(row["amount"], ".2f")} for row in rows]}
        db.commit()
        return result
    except DBAPIError as error:
        db.rollback()
        _error(error)
    except Exception:
        db.rollback()
        raise


@router.get("/test-vendor-refund-receivables")
def list_receivables(request: Request, db: Session = Depends(get_db)):
    try:
        company, _ = _authorize(db, request)
        rows = db.execute(text("""select r.id,r.purchase_id,r.payment_id,r.amount,r.cancellation_date,
                r.voucher_id,r.review_id,p.id as receipt_id,p.received_on,p.account_id,
                p.transaction_id,p.voucher_id as receipt_voucher_id,p.payment_mode,p.reference,p.notes,p.received_by
            from public.test_vendor_refund_receivables r
            left join public.test_vendor_refund_receipts p on p.company_id=r.company_id and p.receivable_id=r.id
            where r.company_id=:company order by r.cancellation_date desc,r.id limit 100"""),
            {"company": company}).mappings().all()
        return {"items": [{**dict(row), "amount": format(row["amount"], ".2f")} for row in rows]}
    except Exception:
        db.rollback()
        raise


@router.post("/test-vendor-refund-receivables/{receivable_id}/receive")
def receive_refund(receivable_id: UUID, payload: RecordVendorRefundReceipt, request: Request,
                   db: Session = Depends(get_db)):
    try:
        company, actor = _authorize(db, request)
        row = db.execute(text("""select * from public.test_vendor_record_refund_receipt(
            :company,:actor,:receivable,:account,:day,:mode,:reference,:notes,:confirmation)"""),
            {"company": company, "actor": actor, "receivable": receivable_id, "account": payload.account_id,
             "day": payload.received_on, "mode": payload.payment_mode, "reference": payload.reference,
             "notes": payload.notes, "confirmation": payload.confirmation}).mappings().one()
        db.commit()
        return {**dict(row), "receivable_id": receivable_id}
    except DBAPIError as error:
        db.rollback()
        _error(error)
    except Exception:
        db.rollback()
        raise
