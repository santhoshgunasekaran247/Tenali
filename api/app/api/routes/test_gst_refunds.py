"""Default-off, test-only customer GST refund obligations and payouts."""
import os
from datetime import date
from typing import Literal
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
from app.services.sales_gst_test_guard import require_collection_authorized

router = APIRouter()


class CancelWithRefunds(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    review_id: UUID
    cancellation_date: date
    reason: str = Field(min_length=1, max_length=1000)
    confirmation: Literal["CREATE TEST REFUND OBLIGATIONS"]


class RecordPayout(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    account_id: UUID
    paid_on: date
    payment_mode: str = Field(min_length=1, max_length=50)
    reference: str = Field(min_length=1, max_length=200)
    notes: str = Field(min_length=1, max_length=1000)
    confirmation: Literal["RECORD ACTUAL TEST REFUND"]

class RecordPartialPayout(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    amount: str = Field(pattern=r"^(?:0|[1-9][0-9]{0,11})\.[0-9]{2}$")
    account_id: UUID
    paid_on: date
    payment_mode: str = Field(min_length=1, max_length=50)
    reference: str = Field(min_length=1, max_length=200)
    notes: str = Field(min_length=1, max_length=1000)
    confirmation: Literal["RECORD ACTUAL TEST PARTIAL REFUND"]


def _authorize(db: Session, request: Request):
    if (os.getenv("TENALI_GENERAL_LEDGER_ENABLED", "").strip().lower() != "true"
            or os.getenv("TENALI_TEST_GST_REFUNDS_ENABLED", "").strip().lower() != "true"):
        raise HTTPException(404, "Test GST refunds are unavailable")
    identity = getattr(request.state, "tenant", None)
    if not identity:
        raise HTTPException(401, "Workspace access is required")
    check_module(identity, "/accounts")
    check_module(identity, "/billing")
    if not is_super(identity):
        raise HTTPException(403, "Administrator access is required")
    try:
        company, actor = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    if not books_access.allowed(db, "TENALI_TEST_GST_REFUND_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for test GST refunds")
    context = db.info.get("tenant_context") or {}
    if (db.info.get("reviewer_proof_required") is not True
            or str(context.get("company_id")) != str(company)
            or str(context.get("user_id")) != str(actor)
            or context.get("role") != identity.get("role")):
        raise HTTPException(503, "Protected reviewer session is required")
    if db.execute(text("select to_regclass('public.test_gst_refund_obligations')")).scalar_one() is None:
        raise HTTPException(503, "Test GST refund migration is not installed")
    require_collection_authorized(db, company)
    try:
        authorize_scoped_reviewer(db, company, actor)
    except ReviewerProofUnavailable:
        raise HTTPException(503, "Refund reviewer proof is unavailable") from None
    if not db.execute(text("select public.test_gst_refund_authorized(:company,:actor)"),
                      {"company": company, "actor": actor}).scalar_one():
        raise HTTPException(403, "Verified reviewer and database test allowlists are required")
    return company, actor


def _error(error):
    state = getattr(error.orig, "sqlstate", None)
    if state == "23505":
        raise HTTPException(409, "Refund was already recorded with different details") from None
    if state in {"23503", "23514"}:
        raise HTTPException(422, "Test refund details or evidence are invalid") from None
    if state == "42501":
        raise HTTPException(403, "Verified reviewer and database test allowlists are required") from None
    raise error


@router.post("/test-gst-refund-invoices/{invoice_id}/cancel")
def cancel_with_refunds(invoice_id: UUID, payload: CancelWithRefunds, request: Request,
                        db: Session = Depends(get_db)):
    try:
        company, actor = _authorize(db, request)
        rows = db.execute(text("""select * from public.test_gst_cancel_with_refunds(
            :company,:actor,:invoice,:review,:day,:reason,:confirmation)"""),
            {"company": company, "actor": actor, "invoice": invoice_id, "review": payload.review_id,
             "day": payload.cancellation_date, "reason": payload.reason,
             "confirmation": payload.confirmation}).mappings().all()
        result = {"invoice_id": invoice_id, "obligations": [
            {**dict(row), "amount": format(row["amount"], ".2f")} for row in rows]}
        db.commit()
        return result
    except DBAPIError as error:
        db.rollback()
        _error(error)
    except Exception:
        db.rollback()
        raise


@router.get("/test-gst-refund-obligations")
def list_obligations(request: Request, db: Session = Depends(get_db)):
    try:
        company, _ = _authorize(db, request)
        partial_installed = db.execute(text("select to_regclass('public.test_gst_partial_refund_payouts')")).scalar_one() is not None
        partial_join = """left join lateral (
            select coalesce(sum(x.amount),0) as paid,count(*) as payout_count
            from public.test_gst_partial_refund_payouts x
            where x.company_id=o.company_id and x.obligation_id=o.id
        ) partial on true""" if partial_installed else ""
        partial_amount = "partial.paid" if partial_installed else "0::numeric"
        partial_count = "partial.payout_count" if partial_installed else "0::bigint"
        rows = db.execute(text(f"""select o.id,o.invoice_id,o.payment_id,o.amount,o.cancellation_date,
                o.obligation_voucher_id,p.id as payout_id,p.paid_on,p.account_id,
                p.transaction_id,p.voucher_id as payout_voucher_id,p.payment_mode,p.reference,p.notes,p.paid_by,
                {partial_amount} as partial_paid,{partial_count} as partial_count,
                o.amount - {partial_amount} - case when p.id is null then 0 else o.amount end as outstanding
            from public.test_gst_refund_obligations o
            left join public.test_gst_refund_payouts p on p.company_id=o.company_id and p.obligation_id=o.id
            {partial_join}
            where o.company_id=:company order by o.cancellation_date desc,o.id limit 100"""),
            {"company": company}).mappings().all()
        return {"items": [{**dict(row), "amount": format(row["amount"], ".2f"),
                           "partial_paid": format(row["partial_paid"], ".2f"),
                           "outstanding": format(row["outstanding"], ".2f")} for row in rows]}
    except Exception:
        db.rollback()
        raise


@router.get("/test-gst-refund-liability-summary")
def refund_liability_summary(as_of: date, request: Request, db: Session = Depends(get_db)):
    try:
        company, _ = _authorize(db, request)
        oid_query = text("select to_regclass('public.test_gst_partial_refund_payouts')::oid")
        partial_oid = db.execute(oid_query).scalar_one_or_none()
        partial_join = """left join lateral (
            select coalesce(sum(x.amount) filter (where x.paid_on<=:as_of),0) as paid,
                coalesce(sum(x.amount),0) as total, count(*) as count,
                coalesce(bool_or(x.paid_on<o.cancellation_date),false) as invalid_date
            from public.test_gst_partial_refund_payouts x
            where x.company_id=o.company_id and x.obligation_id=o.id
        ) partial on true""" if partial_oid else ""
        paid = "partial.paid" if partial_oid else "0::numeric"
        total = "partial.total" if partial_oid else "0::numeric"
        count = "partial.count" if partial_oid else "0::bigint"
        invalid_date = "partial.invalid_date" if partial_oid else "false"
        row = db.execute(text(f"""with facts as (
            select o.amount,
                (case when p.id is not null and p.paid_on<=:as_of then o.amount else 0 end + {paid}) as paid,
                (p.id is not null and ({count}>0 or p.paid_on<o.cancellation_date)
                    or {total}>o.amount or {invalid_date}) as invalid
            from public.test_gst_refund_obligations o
            left join public.test_gst_refund_payouts p on p.company_id=o.company_id and p.obligation_id=o.id
            {partial_join}
            where o.company_id=:company and o.cancellation_date<=:as_of
        )
        select count(*) as obligation_count, count(*) filter (where amount>paid) as pending_count,
            coalesce(sum(amount),0) as obligations, coalesce(sum(paid),0) as paid,
            coalesce(sum(amount-paid),0) as outstanding, coalesce(bool_or(invalid),false) as invalid
        from facts"""), {"company": company, "as_of": as_of}).mappings().one()
        if db.execute(oid_query).scalar_one_or_none() != partial_oid:
            raise HTTPException(503, "Refund evidence schema changed; retry the report")
        if row["invalid"]:
            raise HTTPException(503, "Refund payout evidence is inconsistent; review the records")
        return {"as_of": as_of, "obligation_count": row["obligation_count"], "pending_count": row["pending_count"],
                "obligations": format(row["obligations"], ".2f"), "paid": format(row["paid"], ".2f"),
                "outstanding": format(row["outstanding"], ".2f"),
                "limitation": "Test GST service refunds only; excludes legacy and vendor refunds. "
                              "Uses currently recorded evidence by effective date, not a historical snapshot."}
    except Exception:
        db.rollback()
        raise


@router.post("/test-gst-refund-obligations/{obligation_id}/settle")
def settle_obligation(obligation_id: UUID, payload: RecordPayout, request: Request,
                      db: Session = Depends(get_db)):
    try:
        company, actor = _authorize(db, request)
        row = db.execute(text("""select * from public.test_gst_settle_refund(
            :company,:actor,:obligation,:account,:day,:mode,:reference,:notes,:confirmation)"""),
            {"company": company, "actor": actor, "obligation": obligation_id, "account": payload.account_id,
             "day": payload.paid_on, "mode": payload.payment_mode, "reference": payload.reference,
             "notes": payload.notes, "confirmation": payload.confirmation}).mappings().one()
        db.commit()
        return {**dict(row), "obligation_id": obligation_id}
    except DBAPIError as error:
        db.rollback()
        _error(error)
    except Exception:
        db.rollback()
        raise


@router.get("/test-gst-refund-obligations/{obligation_id}/partial-payouts")
def list_partial_payouts(obligation_id: UUID, request: Request, db: Session = Depends(get_db)):
    try:
        company, _ = _authorize(db, request)
        if db.execute(text("select to_regclass('public.test_gst_partial_refund_payouts')")).scalar_one() is None:
            raise HTTPException(503, "Test partial refund migration is not installed")
        if not db.execute(text("""select 1 from public.test_gst_refund_obligations
            where company_id=:company and id=:obligation"""),
            {"company": company, "obligation": obligation_id}).scalar_one_or_none():
            raise HTTPException(404, "Refund obligation not found")
        rows = db.execute(text("""select id,obligation_id,request_id,amount,transaction_id,voucher_id,
                account_id,paid_on,payment_mode,reference,notes,paid_by
            from public.test_gst_partial_refund_payouts
            where company_id=:company and obligation_id=:obligation
            order by paid_on desc,id limit 101"""),
            {"company": company, "obligation": obligation_id}).mappings().all()
        return {"obligation_id": obligation_id, "has_more": len(rows) > 100,
                "items": [{**dict(row), "amount": format(row["amount"], ".2f")} for row in rows[:100]]}
    except Exception:
        db.rollback()
        raise


@router.post("/test-gst-refund-obligations/{obligation_id}/partial-payouts")
def record_partial_payout(obligation_id: UUID, payload: RecordPartialPayout, request: Request,
                          db: Session = Depends(get_db)):
    try:
        if os.getenv("TENALI_TEST_GST_PARTIAL_REFUNDS_ENABLED", "").strip().lower() != "true":
            raise HTTPException(404, "Test partial refunds are unavailable")
        company, actor = _authorize(db, request)
        if not books_access.allowed(db, "TENALI_TEST_GST_PARTIAL_REFUND_COMPANY_IDS", company):
            raise HTTPException(403, "Tenant is not allowlisted for test partial refunds")
        if db.execute(text("""select to_regprocedure('public.test_gst_record_partial_refund(
            uuid,uuid,uuid,uuid,numeric,uuid,date,text,text,text,text)')""")).scalar_one() is None:
            raise HTTPException(503, "Test partial refund migration is not installed")
        row = db.execute(text("""select * from public.test_gst_record_partial_refund(
            :company,:actor,:obligation,:key,cast(:amount as numeric),:account,:day,:mode,:reference,:notes,:confirmation)"""),
            {"company": company, "actor": actor, "obligation": obligation_id, "key": payload.request_id,
             "amount": payload.amount, "account": payload.account_id, "day": payload.paid_on,
             "mode": payload.payment_mode, "reference": payload.reference, "notes": payload.notes,
             "confirmation": payload.confirmation}).mappings().one()
        result = {**dict(row), "amount": format(row["amount"], ".2f"),
                  "obligation_id": obligation_id, "request_id": payload.request_id}
        db.commit()
        return result
    except DBAPIError as error:
        db.rollback()
        _error(error)
    except Exception:
        db.rollback()
        raise
