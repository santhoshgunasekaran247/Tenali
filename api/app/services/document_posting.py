"""One way to record a purchase bill or a sale, whichever screen or tool starts it.

The Purchases and Billing screens send goods bills and sales through the books when the books are on. Bulk Excel
upload and the AI assistant use these helpers so their bills and sales land in the same place, with the same checks.
"""
from __future__ import annotations

import os
from decimal import ROUND_DOWN, Decimal

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.schemas.billing import InvoiceCreate
from app.schemas.purchases import PurchaseCreate, PurchaseGstReview
from app.services import books_access, books_setup

GOODS_CONFIRMATION = "POST PURCHASE AND RECEIVE GOODS"
SALE_CONFIRMATION = "POST SALE AND ISSUE GOODS"
CLAIM, COST = "recoverable_input_tax", "nonrecoverable_cost"


def _role(db) -> str | None:
    return (db.info.get("tenant_context") or {}).get("role")


def purchase_goes_to_books(db, company: str, payload: PurchaseCreate) -> bool:
    """Same rule as the Purchases screen: goods bills go through the books for owners, admins and accountants."""
    receipt = (payload.receipt_type or "PRODUCT").strip().upper()
    return (os.getenv("TENALI_LEDGER_PURCHASES_ENABLED", "").lower() == "true"
            and bool(payload.lines) and receipt != "SERVICE"
            and _role(db) in {"owner", "admin", "accountant"}
            and books_access.allowed(db, "TENALI_LEDGER_PURCHASE_COMPANY_IDS", company))


def price_purchase(db, company: str, payload: PurchaseCreate) -> PurchaseCreate:
    """A copy of the bill with each line's HSN rate applied and subtotal, GST and total worked out."""
    from app.services.commerce_stock import purchase_line_totals, resolve_product_lines, supplier_has_gstin
    from app.services.masters_service import MastersService

    priced = payload.model_copy(deep=True)
    existing = [line for line in priced.lines if not line.new_product]
    resolve_product_lines(db, company, existing, str(priced.vendor_party_id), allow_drafts=True, persist_hsn=False)
    MastersService(db).apply_hsn_rates(priced.lines, company)
    purchase_line_totals(priced, supplier_has_gstin(db, company, priced.vendor_party_id))
    return priced


def split_gst(db, company: str, vendor_id, gst_total: Decimal) -> dict[str, Decimal]:
    """Same state as the supplier: half CGST and half SGST. Another state (by GSTIN): all IGST."""
    ours = db.execute(text("select coalesce(gst_number,'') from companies where id=:company"),
                      {"company": company}).scalar_one_or_none() or ""
    theirs = db.execute(text("select coalesce(gst_number,'') from parties where id=:id and company_id=:company"),
                        {"id": str(vendor_id), "company": company}).scalar_one_or_none() or ""
    zero = Decimal("0.00")
    if len(ours) >= 2 and len(theirs) >= 2 and ours[:2] != theirs[:2]:
        return {"cgst": zero, "sgst": zero, "igst": gst_total}
    cgst = (gst_total / 2).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return {"cgst": cgst, "sgst": gst_total - cgst, "igst": zero}


def gst_review_for(db, company: str, payload: PurchaseCreate, *, claim: bool | None = None,
                   split: dict[str, Decimal] | None = None) -> PurchaseGstReview | None:
    """How the supplier's GST is booked: claimed back (GST-registered companies) or added to the cost of the goods."""
    priced = price_purchase(db, company, payload)
    gst_total = Decimal(priced.gst_total)
    if gst_total <= 0:
        return None
    registered = bool(db.execute(text("select coalesce(gst_registered,false) from companies where id=:company"),
                                 {"company": company}).scalar_one_or_none())
    treatment = COST if not registered or claim is False else CLAIM
    parts = split or split_gst(db, company, payload.vendor_party_id, gst_total)
    if sum(parts.values(), Decimal("0")) != gst_total:
        raise HTTPException(422, f"CGST + SGST + IGST must add up to {gst_total}, the GST on the items.")
    return PurchaseGstReview(treatment=treatment, **parts)


def _gst_review_needed(db, ledger: bool) -> bool:
    return ledger or os.getenv("TENALI_PURCHASE_GST_REVIEW_ENABLED", "") == "true"


def prepare_purchase(db, company: str, payload: PurchaseCreate, *, claim: bool | None = None,
                     split: dict[str, Decimal] | None = None) -> PurchaseCreate:
    """Fill in what the screen would: goods arriving now and the GST treatment, for books-on goods bills."""
    ledger = purchase_goes_to_books(db, company, payload)
    updates: dict = {}
    if ledger:
        manual = next((index for index, line in enumerate(payload.lines, 1) if not line.product_id and not line.new_product), None)
        if manual:
            raise HTTPException(422, f"Item {manual} is not a product. Pick one from your list or mark it as a new product. "
                                     "Services such as repairs, rent or transport go under Accounting → Expenses.")
        updates["received_now"] = True
    if payload.gst_review is None and payload.lines and _gst_review_needed(db, ledger):
        updates["gst_review"] = gst_review_for(db, company, payload, claim=claim, split=split)
    if not updates:
        return payload
    return payload.model_copy(update=updates)


def post_purchase(db, company: str, payload: PurchaseCreate, *, claim: bool | None = None,
                  split: dict[str, Decimal] | None = None,
                  new_product_selling_prices: dict[str, Decimal] | None = None) -> dict:
    """Record a supplier bill: through the books (stock, supplier owed and GST in one step) when they are on."""
    from app.schemas.general_ledger_http import ProductPurchaseLedgerInput
    from app.services import product_purchase_ledger
    from app.services.purchases_service import PurchasesService

    company = str(company)
    if payload.lines:
        books_setup.assert_books_open(db, company, "purchase")
    payload = prepare_purchase(db, company, payload, claim=claim, split=split)
    if not purchase_goes_to_books(db, company, payload):
        return PurchasesService(db).create_purchase(company, payload, commit=False,
                                                    new_product_selling_prices=new_product_selling_prices)
    try:
        with db.begin_nested():
            result = product_purchase_ledger.create(
                db, company, ProductPurchaseLedgerInput(purchase=payload, confirmation=GOODS_CONFIRMATION),
                new_product_selling_prices=new_product_selling_prices)
    except DBAPIError as error:
        raise product_purchase_ledger.plain_error(error) from None
    purchase = dict(result["purchase"])
    purchase["purchase_gl_voucher_id"] = purchase.get("purchase_gl_voucher_id") or result["voucher_id"]
    return purchase


def post_invoice(db, company: str, payload: InvoiceCreate) -> dict:
    """Record a sale: through the books (stock out, cost of goods, GST and money in) when the workspace requires it."""
    from app.services import product_sale_ledger
    from app.services.billing_service import BillingService

    company = str(company)
    if product_sale_ledger.ledger_sales_required(db, company):
        from app.schemas.general_ledger_http import ProductSaleLedgerInput

        defaults = product_sale_ledger.get_defaults(db, company)
        with db.begin_nested():
            result = product_sale_ledger.create(db, company, ProductSaleLedgerInput(
                invoice=payload, mapping_id=defaults["mapping_id"],
                inventory_account_id=defaults["inventory_account_id"], cogs_account_id=defaults["cogs_account_id"],
                confirmation=SALE_CONFIRMATION))
        return dict(result["invoice"])
    books_setup.assert_books_open(db, company, "sale")
    return BillingService(db).create_invoice(company, payload, commit=False)
