"""Guards for the limited test GST invoice posting lifecycle."""
import os

from fastapi import HTTPException
from sqlalchemy import text
from app.schemas.general_ledger import VoucherReversal
from app.services import books_access, cash_gl, general_ledger


def linked_voucher(db, company_id, invoice_id):
    if db.execute(text("select to_regclass('public.test_sales_gst_links')")).scalar_one() is None:
        return None
    return db.execute(text("""select voucher_id from public.test_sales_gst_links
        where company_id=:company and invoice_id=:invoice"""),
        {"company": company_id, "invoice": invoice_id}).scalar_one_or_none()


def require_unlinked(db, company_id, invoice_id):
    if linked_voucher(db, company_id, invoice_id) is not None:
        raise HTTPException(422, "Status changes are not supported for test GST invoices")


def require_collection_authorized(db, company_id):
    company = str(company_id).lower()
    if not cash_gl.available() or any(
        os.getenv(flag, "").strip().lower() != "true"
        for flag in ("TENALI_TEST_SALES_GST_ENABLED", "TENALI_TEST_GST_COLLECTION_ENABLED")
    ):
        raise HTTPException(422, "Collections on test GST invoices are not supported unless test collections are enabled")
    for key in ("TENALI_TEST_SALES_GST_COMPANY_IDS", "TENALI_TEST_GST_COLLECTION_COMPANY_IDS"):
        if not books_access.allowed(db, key, company):
            raise HTTPException(403, "Tenant is not allowlisted for test GST collections")
    if str((db.info.get("tenant_context") or {}).get("company_id", "")).lower() != company:
        raise HTTPException(403, "Tenant scope required")
    if db.execute(text("select to_regprocedure('public.test_gst_collection_authorized(uuid)')")).scalar_one() is None:
        raise HTTPException(503, "Test GST collection migration is not installed")
    if db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, "Test GST collections require read committed isolation")
    if not db.execute(text("select public.test_gst_collection_authorized(:company)"),
                      {"company": company}).scalar_one():
        raise HTTPException(403, "Test GST collections are not authorized for this tenant")


def post_collection(db, company_id, invoice_id, payment, transaction):
    account = db.execute(text("select public.test_gst_collection_receivable_account(:company,:invoice)"),
                         {"company": company_id, "invoice": invoice_id}).scalar_one_or_none()
    if account is None:
        raise HTTPException(422, "Test GST invoice receivable mapping is unavailable")
    cash_gl.post(db, company_id, transaction, account)
    db.execute(text("""insert into public.test_gst_collection_links(company_id,payment_id,transaction_id)
        values(:company,:payment,:transaction)"""),
        {"company": company_id, "payment": payment["id"], "transaction": transaction["id"]})


def is_linked_collection(db, company_id, transaction_id):
    if db.execute(text("select to_regclass('public.test_gst_collection_links')")).scalar_one() is None:
        return False
    return db.execute(text("""select 1 from public.test_gst_collection_links
        where company_id=:company and transaction_id=:transaction"""),
        {"company": company_id, "transaction": transaction_id}).scalar_one_or_none() is not None


def reverse_collection(db, company_id, original, reversal):
    voucher_id = db.execute(text("""select t.cash_gl_voucher_id from public.account_transactions t
        join public.test_gst_collection_links l on l.company_id=t.company_id and l.transaction_id=t.id
        where t.company_id=:company and t.id=:transaction and l.payment_id=t.source_id"""),
        {"company": company_id, "transaction": original["id"]}).scalar_one_or_none()
    if not voucher_id:
        raise HTTPException(422, "Only linked test GST collections can be refunded")
    result = general_ledger.reverse_voucher(db, company_id, voucher_id, VoucherReversal(
        voucher_date=reversal["transaction_date"], description=reversal["description"],
        source_type="account_transaction", source_id=str(reversal["id"])))
    db.execute(text("""update public.account_transactions set cash_gl_voucher_id=:voucher
        where company_id=:company and id=:transaction"""),
        {"company": company_id, "transaction": reversal["id"], "voucher": result["id"]})


def reverse_invoice(db, company_id, invoice_id, voucher_id, effective):
    general_ledger.reverse_voucher(db, company_id, voucher_id, VoucherReversal(
        voucher_date=effective, description=f"Cancelled test GST service invoice {invoice_id}",
        source_type="test_sales_gst_cancellation", source_id=str(invoice_id)))
