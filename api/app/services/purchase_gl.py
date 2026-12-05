"""Explicit zero-tax service purchases only. The caller owns the transaction."""
import os
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.general_ledger import LedgerLine, VoucherCreate, VoucherReversal
from app.services import general_ledger
from app.services.reviewer_session_proof import authorize_scoped_reviewer


def policy_for_purchase(db, company_id, payload):
    explicit = "purchase_gl_service_attestation" in payload.model_fields_set
    if not explicit:
        if db.execute(text("select to_regclass('purchase_gl_policies')")).scalar() is None:
            return None
        active = db.execute(text("select 1 from purchase_gl_policies where company_id=:company and active"),
                            {"company": company_id}).scalar()
        if not active:
            return None
        raise HTTPException(422, "Active purchase policy requires explicit reviewed service integration; ordinary purchases are unsupported")
    if os.getenv("TENALI_PURCHASE_GL_ENABLED", "") != "true":
        raise HTTPException(422, "Purchase general-ledger integration is disabled")
    if payload.purchase_gl_service_attestation is not True:
        raise HTTPException(422, "Purchase integration requires explicit service review")
    context = db.info.get("tenant_context") or {}
    if (str(context.get("company_id")) != str(company_id) or context.get("role") not in ("owner", "admin")
            or not context.get("user_id")):
        raise HTTPException(403, "Tenant owner or administrator review required")
    if db.execute(text("select to_regclass('purchase_gl_policies')")).scalar() is None:
        raise HTTPException(503, "Purchase ledger requires migration 075")
    if db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, "Purchase ledger requires read committed isolation")
    general_ledger.lock_ledger_period(db, str(company_id))
    authorize_scoped_reviewer(db, company_id, context["user_id"])
    row = db.execute(text("""
        select p.* from purchase_gl_policies p
        join gl_accounts a on a.company_id=p.company_id and a.id=p.payable_account_id
        join gl_accounts b on b.company_id=p.company_id and b.id=p.expense_account_id
        where p.company_id=:company and p.active
          and a.is_active and a.account_type='liability'
          and b.is_active and b.account_type='expense'
        for share of a,b
    """), {"company": company_id}).mappings().first()
    if not row:
        raise HTTPException(422, "An active tenant-approved payable and expense policy is required")
    validate_request(payload)
    return dict(row)


def validate_request(payload):
    if (not payload.idempotency_key or payload.receipt_type != "SERVICE" or payload.received_now
            or payload.amount_paid != 0 or payload.account_id is not None or payload.payment_mode
            or payload.gst_review is not None or not payload.lines):
        raise HTTPException(422, "Purchase ledger supports only reviewed, itemized, unpaid zero-tax services without stock or payment inputs")
    if any(line.product_id or line.variant_id or line.new_product or line.gst_rate != 0 for line in payload.lines):
        raise HTTPException(422, "Products, stock and taxed purchases are unsupported by the purchase ledger")


def post_purchase(db, company_id, row, lines, policy):
    if (row["gst_total"] != 0 or row["amount_paid"] != 0 or row["total"] <= 0
            or row["subtotal"] != row["total"]
            or sum((Decimal(line["taxable"]) for line in lines), Decimal(0)) != row["subtotal"]
            or any(Decimal(line["gst_amount"]) != 0 or line.get("product_id") or line.get("variant_id") for line in lines)):
        raise HTTPException(422, "Final service purchase amounts do not satisfy the zero-tax ledger policy")
    voucher = VoucherCreate(
        voucher_date=row["purchase_date"], description=f"Reviewed service purchase {row['id']}",
        source_type="purchase_service", source_id=str(row["id"]),
        lines=[LedgerLine(account_id=policy["expense_account_id"], debit=row["total"]),
               LedgerLine(account_id=policy["payable_account_id"], credit=row["total"])],
    )
    posted = general_ledger.post_voucher(db, company_id, voucher)
    db.execute(text("""update purchases set purchase_gl_voucher_id=:voucher
        where company_id=:company and id=:purchase and purchase_gl_voucher_id is null"""),
        {"voucher": posted["id"], "company": company_id, "purchase": row["id"]})
    return posted["id"]


def reverse_purchase(db, company_id, row, effective):
    voucher = row.get("purchase_gl_voucher_id")
    if voucher is None:
        return
    if db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, "Purchase ledger requires read committed isolation")
    general_ledger.reverse_voucher(db, company_id, voucher, VoucherReversal(
        voucher_date=effective, description=f"Cancelled service purchase {row['id']}",
        source_type="purchase_service_cancellation", source_id=str(row["id"])))
