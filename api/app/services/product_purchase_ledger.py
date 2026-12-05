"""Transaction-owned product purchase, valuation, tax and payable posting."""

import hashlib
import logging
import os
from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.schemas.purchases import PurchasePaymentCreate
from app.services import books_access
from app.services.period_lock_service import lock_period_for_write
from app.services.purchases_service import PurchasesService


logger = logging.getLogger(__name__)

PURCHASE_PROBLEMS = (
    ("Stock and valuation must reconcile", "This product already has stock entries dated after this purchase date. "
     "Enter older bills before newer ones, or use today's date."),
    ("Existing stock needs an explicitly reviewed opening valuation", "This product has stock that was counted in "
     "without a value. Give it a cost first (Inventory → Stock → cost per unit), then record the purchase."),
    ("Explicit eligible input GST", "Choose how the supplier's GST is treated, and enter the CGST, SGST and IGST "
     "from the bill. Only GST-registered companies can claim GST back."),
    ("Goods purchase and GST totals do not reconcile", "CGST + SGST + IGST must add up to the total GST of the items."),
    ("Distinct active inventory, payable and input GST accounts", "The standard purchase ledgers are missing or "
     "inactive. Open Company Setup → First-day setup to finish the books."),
    ("A new current-day unpaid goods purchase", "This purchase could not go into the books. Check the date is not "
     "in the future, not in a closed period and not before the books started, and that the shop holds stock."),
    ("This store day is closed", "The shop's day for this date is already closed, so money cannot be paid out on "
     "that date. Save the bill with 0 paid and press Pay in the list today, or reopen that day in Accounting → Store close."),
)


def _plain_database_reason(detail: str) -> str | None:
    """Database rules written as sentences can be shown as-is; constraint names cannot."""
    first = detail.splitlines()[0].strip() if detail else ""
    if not first or any(word in first for word in ("violates", "constraint", "relation", "column", "_", "invalid input")):
        return None
    return first[:300]


def plain_error(error: DBAPIError) -> Exception:
    """Turn a database refusal of a goods purchase into a message the owner can act on."""
    state = getattr(error.orig, "sqlstate", None)
    logger.warning("Product purchase rejected sqlstate=%s: %s", state,
                   str(getattr(error, "orig", error)).splitlines()[0][:300])
    if state == "23505":
        return HTTPException(409, "Purchase reference or original posting inputs differ")
    if state == "42501":
        return HTTPException(403, "Workspace accountant and test posting authorization are required")
    if state in {"23514", "23503", "22P02", "22003"}:
        detail = str(getattr(error, "orig", error))
        for marker, plain in PURCHASE_PROBLEMS:
            if marker in detail:
                return HTTPException(422, plain)
        return HTTPException(422, _plain_database_reason(detail) or "This purchase could not be saved. Check the date is not in a closed "
                                  "period or before the books started, and that every item is a product.")
    return error


def _with_default_accounts(db, company: str, payload):
    """Fill any ledger the screen left empty with the company's standard purchase ledgers."""
    codes = dict(db.execute(text("""select code,id from gl_accounts where company_id=:company and is_active
        and code in ('SUPPLIERS-OWED','INVENTORY','GST-IN-CGST','GST-IN-SGST','GST-IN-IGST')"""),
        {"company": company}).all())
    inventory = codes.get("INVENTORY")
    if inventory is None:
        # Workspaces fenced before books setup existed: their reviewed stock ledger is the one the fence uses.
        try:
            with db.begin_nested():
                inventory = db.execute(text("""select inventory_account_id from inventory_transfer_reviews
                    where company_id=:company order by created_at desc limit 1"""), {"company": company}).scalar_one_or_none()
        except DBAPIError:
            inventory = None
    defaults = {"payable_account_id": codes.get("SUPPLIERS-OWED"), "inventory_account_id": inventory,
                "cgst_account_id": codes.get("GST-IN-CGST"), "sgst_account_id": codes.get("GST-IN-SGST"),
                "igst_account_id": codes.get("GST-IN-IGST")}
    update = {field: value for field, value in defaults.items() if getattr(payload, field) is None and value}
    payload = payload.model_copy(update=update)
    if payload.payable_account_id is None or payload.inventory_account_id is None:
        raise HTTPException(422, "The books are not set up for purchases yet. Finish Company Setup → First-day setup first.")
    return payload


def create(db, company_id, payload, *, new_product_selling_prices: dict[str, Decimal] | None = None):
    company = str(company_id)
    if os.getenv("TENALI_LEDGER_PURCHASES_ENABLED", "").lower() != "true":
        raise HTTPException(404, "Ledger product purchases are unavailable")
    context = db.info.get("tenant_context") or {}
    if (str(context.get("company_id")) != company
            or not books_access.allowed(db, "TENALI_LEDGER_PURCHASE_COMPANY_IDS", company)
            or context.get("role") not in {"owner", "admin", "accountant"}):
        raise HTTPException(403, "Allowlisted workspace accountant access is required")
    purchase = payload.purchase
    if (not purchase.idempotency_key or purchase.receipt_type not in {"PRODUCT", "STOCK"}
            or not purchase.received_now or not purchase.lines
            or "purchase_gl_service_attestation" in purchase.model_fields_set):
        raise HTTPException(422, "Goods that go into stock must have arrived. Tick 'Goods have arrived' and try again.")
    if any(not line.product_id and not line.new_product for line in purchase.lines):
        raise HTTPException(422, "Every item must be a product from your list or a new product. "
                                 "Pick one in 'Product' for each item, or record services under Accounting → Expenses.")
    if purchase.purchase_date and purchase.purchase_date > date.today():
        raise HTTPException(422, "The purchase date cannot be in the future.")
    if purchase.amount_paid and (not purchase.account_id or not (purchase.payment_mode or "").strip()):
        raise HTTPException(422, "You entered an amount paid. Choose how it was paid and the cash or bank account it came from.")
    payload = _with_default_accounts(db, company, payload)
    if not db.execute(text("select to_regclass('public.product_purchase_postings') is not null")).scalar_one():
        raise HTTPException(503, "Product purchase ledger migration is not installed")
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    lock_period_for_write(db, company, "Product purchase ledger")
    service = PurchasesService(db)
    unpaid = purchase.model_copy(update={
        "received_now": False, "amount_paid": Decimal("0"), "account_id": None, "payment_mode": None,
    })
    created = service.create_purchase(company, unpaid, commit=False,
                                      new_product_selling_prices=new_product_selling_prices)
    posted = db.execute(text("""select * from public.post_product_purchase(
        :company,:purchase,:payable,:inventory,:cgst,:sgst,:igst,:digest)"""),
        {"company": company, "purchase": created["id"], "payable": payload.payable_account_id,
         "inventory": payload.inventory_account_id, "cgst": payload.cgst_account_id,
         "sgst": payload.sgst_account_id, "igst": payload.igst_account_id,
         "digest": digest}).mappings().one()
    if purchase.amount_paid:
        payment = PurchasePaymentCreate(
            amount=purchase.amount_paid, account_id=purchase.account_id,
            payment_mode=purchase.payment_mode,
            idempotency_key="product-initial-" + hashlib.sha256(purchase.idempotency_key.encode()).hexdigest(),
            payment_date=purchase.purchase_date, reference=purchase.reference, notes=purchase.notes,
        )
        service.add_purchase_payment(str(created["id"]), company, payment, commit=False)
    current = db.execute(text("""select p.*,v.legal_name as vendor_name
        from purchases p join parties v on v.company_id=p.company_id and v.id=p.vendor_party_id
        where p.company_id=:company and p.id=:id"""),
        {"company": company, "id": created["id"]}).mappings().one()
    result = dict(current)
    result["balance_amount"] = current["total"] - current["amount_paid"]
    result["test_purchase_gst_voucher_id"] = posted["voucher_id"]
    return {"purchase": result, "voucher_id": posted["voucher_id"], "replayed": posted["replayed"],
            "scope": "test_only"}
