"""Restricted collection posting for reviewed service invoices."""
import os

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.general_ledger import VoucherReversal
from app.services import books_access, cash_gl, general_ledger


def available() -> bool:
    return cash_gl.available() and all(
        os.environ.get(name, "").strip().lower() == "true"
        for name in ("TENALI_SALES_GL_ENABLED", "TENALI_SALES_COLLECTION_GL_ENABLED")
    )


def require_authorized(db, company_id) -> None:
    company = str(company_id)
    if not available():
        raise HTTPException(422, "Collections on ledger-linked invoices are not available")
    if not books_access.allowed(db, "TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS", company):
        raise HTTPException(403, "This company is not on the collection ledger test-tenant allowlist")
    if str((db.info.get("tenant_context") or {}).get("company_id")) != company:
        raise HTTPException(403, "Tenant scope required")
    if not db.execute(text("select to_regprocedure('public.sales_collection_gl_authorized(uuid)') is not null")).scalar_one():
        raise HTTPException(503, "Collection ledger migration is not installed")
    if db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, "Collection ledger requires read committed isolation")
    if not db.execute(text("select sales_collection_gl_authorized(:company)"),
                      {"company": company}).scalar_one():
        raise HTTPException(403, "Collection ledger is not authorized for this test tenant")


def post(db, company_id, payment, transaction) -> None:
    company = str(company_id)
    receivable_account = db.execute(text("""
        select receivable_account_id from sales_gl_policies where company_id=:company and active
    """), {"company": company}).scalar_one()
    cash_gl.post(db, company, transaction, receivable_account)
    db.execute(text("""
        insert into sales_collection_gl_links(company_id,payment_id,transaction_id)
        values(:company,:payment,:transaction)
    """), {"company": company, "payment": payment["id"], "transaction": transaction["id"]})


def reverse(db, company_id, original, reversal) -> None:
    company = str(company_id)
    voucher_id = db.execute(text("""
        select t.cash_gl_voucher_id from account_transactions t
        join sales_collection_gl_links l on l.company_id=t.company_id and l.transaction_id=t.id
        where t.company_id=:company and t.id=:transaction and l.payment_id=t.source_id
    """), {"company": company, "transaction": original["id"]}).scalar_one_or_none()
    if not voucher_id:
        raise HTTPException(422, "Only linked collections can be reversed through the collection ledger")
    result = general_ledger.reverse_voucher(db, company, voucher_id, VoucherReversal(
        voucher_date=reversal["transaction_date"], description=reversal["description"],
        source_type="account_transaction", source_id=str(reversal["id"])))
    db.execute(text("""update account_transactions set cash_gl_voucher_id=:voucher
        where company_id=:company and id=:transaction"""),
        {"company": company, "transaction": reversal["id"], "voucher": result["id"]})
