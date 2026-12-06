"""Guards for limited test GST service purchases."""
import os

from fastapi import HTTPException
from sqlalchemy import text

from app.services import books_access


def linked_voucher(db, company_id, purchase_id):
    if db.execute(text("select to_regclass('public.test_purchase_gst_links')")).scalar() is None:
        return None
    return db.execute(text("""select voucher_id from public.test_purchase_gst_links
        where company_id=:company and purchase_id=:purchase"""),
        {"company": company_id, "purchase": purchase_id}).scalar_one_or_none()


def require_unlinked(db, company_id, purchase_id):
    if linked_voucher(db, company_id, purchase_id) is not None:
        raise HTTPException(422, "Payments and receipts are unsupported for test GST purchases")


def require_payment_authorized(db, company_id):
    from app.services import cash_gl

    company = str(company_id)
    switched_on = all(os.getenv(flag, "").strip().lower() == "true" for flag in (
        "TENALI_TEST_PURCHASE_GST_ENABLED", "TENALI_TEST_PURCHASE_GST_PAYMENTS_ENABLED"))
    # A workspace that opened its books from Company setup pays its suppliers like any other; the
    # database allow-list and authorization function below still decide.
    if not cash_gl.available() or not (switched_on or books_access.self_serve_company(db, company)):
        raise HTTPException(422, "Payments are unsupported for test GST purchases")
    if str((db.info.get("tenant_context") or {}).get("company_id")) != company:
        raise HTTPException(403, "Test GST purchase payment tenant is not authorized")
    for key in ("TENALI_TEST_PURCHASE_GST_COMPANY_IDS", "TENALI_TEST_PURCHASE_GST_PAYMENT_COMPANY_IDS"):
        if not books_access.allowed(db, key, company):
            raise HTTPException(403, "Test GST purchase payment tenant is not authorized")
    if not db.execute(text("select to_regprocedure('public.test_purchase_gst_payment_authorized(uuid)') is not null")).scalar_one():
        raise HTTPException(503, "Test GST purchase payment migration is not installed")
    if db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, "Test GST purchase payments require READ COMMITTED isolation")
    if not db.execute(text("select public.test_purchase_gst_payment_authorized(:company)"),
                      {"company": company}).scalar_one():
        raise HTTPException(403, "Test GST purchase payment tenant is not authorized")


def post_payment(db, company_id, purchase_id, payment, transaction):
    from app.services import cash_gl

    company = str(company_id)
    payable = db.execute(text("""select payable_account_id from public.test_purchase_gst_links
        where company_id=:company and purchase_id=:purchase"""),
        {"company": company, "purchase": purchase_id}).scalar_one()
    cash_gl.post(db, company, transaction, payable)
    db.execute(text("""insert into public.test_purchase_gst_payment_links(company_id,payment_id,transaction_id)
        values(:company,:payment,:transaction)"""),
        {"company": company, "payment": payment["id"], "transaction": transaction["id"]})


def is_linked_payment(db, company_id, transaction_id):
    if db.execute(text("select to_regclass('public.test_purchase_gst_payment_links')")).scalar() is None:
        return False
    return bool(db.execute(text("""select 1 from public.test_purchase_gst_payment_links
        where company_id=:company and transaction_id=:transaction"""),
        {"company": company_id, "transaction": transaction_id}).scalar())


def reverse_payment(db, company_id, original, reversal):
    from app.schemas.general_ledger import VoucherReversal
    from app.services import general_ledger

    company = str(company_id)
    voucher_id = db.execute(text("""select t.cash_gl_voucher_id from public.account_transactions t
        join public.test_purchase_gst_payment_links l on l.company_id=t.company_id and l.transaction_id=t.id
        where t.company_id=:company and t.id=:transaction and l.payment_id=t.source_id"""),
        {"company": company, "transaction": original["id"]}).scalar_one_or_none()
    if not voucher_id:
        raise HTTPException(422, "Only linked test GST purchase payments can be refunded")
    result = general_ledger.reverse_voucher(db, company, voucher_id, VoucherReversal(
        voucher_date=reversal["transaction_date"], description=reversal["description"],
        source_type="account_transaction", source_id=str(reversal["id"])))
    db.execute(text("""update account_transactions set cash_gl_voucher_id=:voucher
        where company_id=:company and id=:transaction"""),
        {"company": company, "transaction": reversal["id"], "voucher": result["id"]})


def reverse_purchase(db, company_id, purchase_id, voucher_id, effective):
    from app.schemas.general_ledger import VoucherReversal
    from app.services import general_ledger

    general_ledger.reverse_voucher(db, company_id, voucher_id, VoucherReversal(
        voucher_date=effective, description=f"Cancelled test GST service purchase {purchase_id}",
        source_type="test_purchase_gst_cancellation", source_id=str(purchase_id)))
