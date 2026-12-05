"""Narrow service sales posting; the caller owns the database transaction."""
import os
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.general_ledger import VoucherReversal
from app.services import general_ledger
from app.services.sales_gl_plan import Account, Invoice, Line, Policy, plan_invoice


def policy_for_invoice(db, company_id):
    if os.environ.get("TENALI_SALES_GL_ENABLED", "").lower() != "true":
        return None
    if db.execute(text("select to_regclass('sales_gl_policies')")).scalar() is None:
        raise HTTPException(503, "Sales ledger is enabled but migration 074 is not installed")
    if str((db.info.get("tenant_context") or {}).get("company_id")) != str(company_id):
        raise HTTPException(403, "Tenant scope required for service sales ledger")
    row = db.execute(text("""
        select p.*, a.account_type as ar_type,a.is_active as ar_active,
               b.account_type as revenue_type,b.is_active as revenue_active
        from sales_gl_policies p
        join gl_accounts a on a.company_id=p.company_id and a.id=p.receivable_account_id
        join gl_accounts b on b.company_id=p.company_id and b.id=p.revenue_account_id
        where p.company_id=:company and p.active
    """), {"company": company_id}).mappings().first()
    if not row:
        return None
    if db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, "Service sales ledger requires read committed isolation")
    general_ledger.lock_ledger_period(db, str(company_id))
    company = UUID(str(company_id))
    return Policy(company, Account(row["receivable_account_id"], company, row["ar_type"], row["ar_active"]),
                  Account(row["revenue_account_id"], company, row["revenue_type"], row["revenue_active"]),
                  row["reviewed_by"], row["service_only"], row["zero_tax_only"])


def assert_disabled_policy_allows_new_invoice(db, company_id):
    if os.environ.get("TENALI_SALES_GL_ENABLED", "").lower() == "true":
        return
    if db.execute(text("select to_regclass('sales_gl_policies')")).scalar() is None:
        return
    # Policy activation takes this row exclusively, so the subsequent READ COMMITTED
    # lookup sees an activation that completed while this invoice was waiting.
    db.execute(text("select id from companies where id=:company for share"), {"company": company_id})
    active = db.execute(text("select 1 from sales_gl_policies where company_id=:company and active"),
                        {"company": company_id}).scalar()
    if active:
        raise HTTPException(503, "Sales ledger is disabled while the tenant sales policy is active; invoice posting is unavailable")


def validate_request(payload, document):
    if (payload.sales_gl_service_attestation is not True or not payload.idempotency_key
            or payload.amount_received != 0 or payload.account_id is not None
            or payload.payment_mode or not document):
        raise HTTPException(422, "Sales ledger supports only attested, itemized, unpaid services with a submission key")
    if any(line.product_id or line.variant_id or line.new_product for line in payload.lines):
        raise HTTPException(422, "Stock and product sales are unsupported by the sales ledger")
    if Decimal(document["gst_total"]) != 0:
        raise HTTPException(422, "Taxed sales are unsupported by the sales ledger")


def post_invoice(db, company_id, row, document, policy):
    company = UUID(str(company_id))
    lines = tuple(Line(Decimal(line["taxable"]),
                       sum((Decimal(line[name]) for name in ("cgst", "sgst", "igst")), Decimal(0)),
                       True, UUID(line["product_id"]) if line.get("product_id") else None,
                       UUID(line["variant_id"]) if line.get("variant_id") else None)
                  for line in document["lines"])
    facts = Invoice(UUID(str(row["id"])), company, row["invoice_date"], row["subtotal"], row["gst_total"],
                    row["total"], row["amount_received"], lines, row["status"], True)
    try:
        voucher = plan_invoice(policy, facts)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    result = general_ledger.post_voucher(db, company_id, voucher)
    db.execute(text("""update invoices set sales_gl_voucher_id=:voucher,sales_gl_service_attested=true
        where id=:invoice and company_id=:company and sales_gl_voucher_id is null"""),
        {"voucher": result["id"], "invoice": row["id"], "company": company_id})


def reverse_invoice(db, company_id, row, effective):
    voucher_id = row.get("sales_gl_voucher_id")
    if voucher_id is None:
        return
    if db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, "Service sales ledger requires read committed isolation")
    payload = VoucherReversal(voucher_date=effective, description=f"Cancelled service invoice {row['id']}",
                              source_type="sales_invoice_cancellation", source_id=str(row["id"]))
    general_ledger.reverse_voucher(db, company_id, voucher_id, payload)
