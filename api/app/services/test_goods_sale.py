"""Guards for non-reversible, reviewed test goods invoices."""
import os
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.services import books_access
from app.services.access import check_module, is_super
from app.services.reviewer_session_proof import ReviewerProofUnavailable, authorize_scoped_reviewer


def authorize(db, company_id):
    if (os.getenv("TENALI_GENERAL_LEDGER_ENABLED", "").strip().lower() != "true"
            or os.getenv("TENALI_TEST_GOODS_SALES_POSTING_ENABLED", "").strip().lower() != "true"):
        raise HTTPException(404, "Test goods sales are unavailable")
    context = db.info.get("tenant_context") or {}
    check_module(context, "/accounts")
    if not is_super(context):
        raise HTTPException(403, "Administrator access is required")
    try:
        company, actor = UUID(str(company_id)), UUID(str(context.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    if not books_access.allowed(db, "TENALI_TEST_GOODS_SALES_POSTING_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for test goods sales")
    if (db.info.get("reviewer_proof_required") is not True
            or str(context.get("company_id")) != str(company)):
        raise HTTPException(503, "Protected reviewer session is required")
    if db.execute(text("select to_regprocedure('public.test_post_goods_sale(uuid,uuid,uuid)')")).scalar_one() is None:
        raise HTTPException(503, "Test goods sale migration is not installed")
    try:
        authorize_scoped_reviewer(db, company, actor)
    except ReviewerProofUnavailable:
        raise HTTPException(503, "Goods sale reviewer proof is unavailable") from None
    if not db.execute(text("select public.borrowing_gl_review_authorized(:company,:actor)"),
                      {"company": company, "actor": actor}).scalar_one():
        raise HTTPException(403, "A verified tenant owner or administrator is required")


def is_linked(db, company_id, invoice_id):
    if db.execute(text("select to_regprocedure('public.test_goods_sale_is_linked(uuid,uuid)')")).scalar_one() is None:
        return False
    return db.execute(text("select public.test_goods_sale_is_linked(:company,:invoice)"),
                      {"company": company_id, "invoice": invoice_id}).scalar_one()


def require_unlinked(db, company_id, invoice_id):
    if invoice_id and is_linked(db, company_id, invoice_id):
        raise HTTPException(422, "Test goods sale cancellation, collection and reversal are unsupported")
