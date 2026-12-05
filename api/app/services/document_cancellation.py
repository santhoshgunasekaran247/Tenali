from datetime import date
from decimal import Decimal, InvalidOperation
import re

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.services.collection_ledger import lock_invoice_receivables, receipt_totals
from app.services.commerce_stock import book_stock, booked_store
from app.services.purchase_ledger import purchase_payment_totals
from app.services.period_lock_service import assert_period_open, lock_period_for_write
from app.services.refund_settlements import reverse_document_payments
from app.services.sales_gl import reverse_invoice
from app.services import purchase_gst_test_guard, sales_gst_test_guard, test_goods_sale
from app.services.purchase_gl import reverse_purchase


_TAX_FIELDS = ("cgst", "sgst", "igst", "gst_amount", "gst_rate")
_NUMERIC = re.compile(r"[ \t\r\n\f\v]*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE]([+-]?[0-9]+))?[ \t\r\n\f\v]*")


def _legacy_line_has_tax(line):
    for field in _TAX_FIELDS:
        value = line.get(field)
        if value is None:
            continue
        value = str(value)
        match = _NUMERIC.fullmatch(value) if len(value) <= 1000 else None
        if not match or (match.group(1) and abs(int(match.group(1))) > 1000):
            return True
        try:
            if Decimal(value) != 0:
                return True
        except InvalidOperation:
            return True
    return False


def _line_tax_present(db, company_id, kind, row, lines):
    if not isinstance(lines, list) or not any(
        isinstance(line, dict) and any(line.get(field) is not None for field in _TAX_FIELDS)
        for line in lines
    ):
        return False
    if db.execute(text("select to_regprocedure('public.legacy_return_tax_line(jsonb)')")).scalar() is None:
        return any(_legacy_line_has_tax(line) for line in lines if isinstance(line, dict))
    table = "invoices" if kind == "invoice" else "purchases"
    source = "document_data->'lines'" if kind == "invoice" else "line_items"
    return db.execute(text(f"""select exists(
        select 1 from {table} d,
        lateral jsonb_array_elements(case when jsonb_typeof(d.{source})='array'
            then d.{source} else '[]'::jsonb end) line
        where d.id=:id and d.company_id=:company and public.legacy_return_tax_line(line)
    )"""), {"id": row["id"], "company": company_id}).scalar_one()


def _guard_unlinked_goods_or_tax_return(db, company_id, kind, row):
    voucher = row.get("sales_gl_voucher_id" if kind == "invoice" else "purchase_gl_voucher_id")
    if voucher:
        return
    lines = ((row.get("document_data") or {}).get("lines", []) if kind == "invoice"
             else (row.get("line_items") or []))
    goods = (kind == "purchase" and row.get("receipt_type") != "SERVICE") or any(
        line.get("product_id") or line.get("variant_id") for line in lines if isinstance(line, dict))
    if not goods and kind == "invoice":
        goods = db.execute(text("""select exists(select 1 from stock_movements
            where company_id=:company and reference_type='invoice' and reference_id=:id)"""),
            {"company": company_id, "id": row["id"]}).scalar_one()
    if not goods and not row.get("gst_total") and not _line_tax_present(db, company_id, kind, row, lines):
        return
    policy_table = "sales_gl_policies" if kind == "invoice" else "purchase_gl_policies"
    if db.execute(text("select to_regclass(:name)"), {"name": policy_table}).scalar() is None:
        return
    db.execute(text("select id from companies where id=:company for share"), {"company": company_id})
    active = db.execute(text(f"select 1 from {policy_table} where company_id=:company and active"),
                        {"company": company_id}).scalar()
    if active:
        raise HTTPException(422, "This sale is already in your books, so it can't be cancelled. "
                                 "Use Accounting > Sales returns to take the goods back." if kind == "invoice"
                            else "This bill is already in your books, so it can't be cancelled.")


class Cancellation(BaseModel):
    model_config=ConfigDict(str_strip_whitespace=True)
    reason: str=Field(min_length=1,max_length=1000)
    cancellation_date: date | None=None
    reverse_payments: bool=False


def cancel_document(db, company_id: str, kind: str, document_id: str, payload: Cancellation, commit: bool = True):
    table="invoices" if kind=="invoice" else "purchases"
    lock_period_for_write(db, str(company_id), "Document cancellation")
    row=db.execute(text(f"select * from {table} where id=:id and company_id=:company for update"),{"id":document_id,"company":company_id}).mappings().first()
    if not row:
        raise HTTPException(404,"Document not found")
    if kind == "invoice":
        test_goods_sale.require_unlinked(db, company_id, document_id)
    elif db.execute(text("select to_regclass('public.product_purchase_postings') is not null")).scalar_one():
        if db.execute(text("""select 1 from product_purchase_postings
            where company_id=:company and purchase_id=:id"""),
            {"company": company_id, "id": document_id}).scalar_one_or_none():
            raise HTTPException(422, "This bill's goods are already counted in your stock and books, so the bill can't be cancelled.")
    gst_voucher = sales_gst_test_guard.linked_voucher(db, company_id, document_id) if kind == "invoice" else None
    purchase_gst_voucher = purchase_gst_test_guard.linked_voucher(db, company_id, document_id) if kind == "purchase" else None
    if purchase_gst_voucher and payload.reverse_payments:
        raise HTTPException(422, "Payment reversal is unsupported for test GST purchases")
    if kind == "purchase" and row.get("purchase_gl_voucher_id") and payload.reverse_payments:
        raise HTTPException(422, "Payment reversal inputs are unsupported for ledger-linked service purchases")
    if row["status"]=="CANCELLED":
        if (kind == "invoice" and (row.get("sales_gl_voucher_id") or gst_voucher)) or (kind == "purchase" and (row.get("purchase_gl_voucher_id") or purchase_gst_voucher)):
            if (row["cancelled_at"] != (payload.cancellation_date or date.today())
                    or row["cancellation_reason"] != payload.reason):
                raise HTTPException(409, "Cancellation was already recorded with different details")
        return {"id":document_id,"status":"CANCELLED"}
    if gst_voucher is None and purchase_gst_voucher is None:
        _guard_unlinked_goods_or_tax_return(db, company_id, kind, row)
    if kind == "invoice":
        invoice, receivable = lock_invoice_receivables(db, company_id, document_id)
        paid, _ = receipt_totals(db, company_id, receivable, invoice)
        if gst_voucher is not None and paid:
            raise HTTPException(422, "Money was received for this sale, so it can't be cancelled. "
                                     "Use Accounting > Sales returns to take the goods back and refund the customer.")
        if row.get("sales_gl_voucher_id") and paid:
            raise HTTPException(422, "Reverse linked collections before cancelling this service invoice")
    else:
        paid, _ = purchase_payment_totals(db, company_id, dict(row))
        if purchase_gst_voucher and paid:
            raise HTTPException(422, "Record a full refund for every test GST purchase payment before cancelling")
        if row.get("purchase_gl_voucher_id") and paid:
            raise HTTPException(422, "Reverse linked payments before cancelling this service purchase")
    effective=payload.cancellation_date or date.today()
    source_date=row["invoice_date"] if kind=="invoice" else row["purchase_date"]
    if effective<source_date:
        raise HTTPException(422,"Cancellation cannot precede the document date")
    if kind == "invoice" and (row.get("sales_gl_voucher_id") or gst_voucher is not None):
        latest_payment = db.execute(text("""
            select max(t.transaction_date) from receivable_payments p
            join receivables r on r.company_id=p.company_id and r.id=p.receivable_id
            join account_transactions t on t.company_id=p.company_id and t.id=p.reversed_by_transaction_id
            where r.company_id=:company and r.invoice_id=:id
        """), {"company": company_id, "id": document_id}).scalar_one()
    elif kind == "purchase" and (row.get("purchase_gl_voucher_id") or purchase_gst_voucher is not None):
        latest_payment = db.execute(text("""
            select max(t.transaction_date) from purchase_payments p
            join account_transactions t on t.company_id=p.company_id and t.id=p.reversed_by_transaction_id
            where p.company_id=:company and p.purchase_id=:id
        """), {"company": company_id, "id": document_id}).scalar_one()
    else:
        latest_payment = None
    if latest_payment and effective < latest_payment:
        raise HTTPException(422, "Cancellation cannot precede a linked payment reversal")
    assert_period_open(db,company_id,effective,"Cancelling document")
    if kind == "invoice":
        reverse_invoice(db, company_id, dict(row), effective)
        if gst_voucher is not None:
            sales_gst_test_guard.reverse_invoice(db, company_id, document_id, gst_voucher, effective)
    else:
        reverse_purchase(db, company_id, dict(row), effective)
        if purchase_gst_voucher is not None:
            purchase_gst_test_guard.reverse_purchase(db, company_id, document_id, purchase_gst_voucher, effective)
    refunds=[]
    if paid:
        if not payload.reverse_payments:
            raise HTTPException(422,"This document has payments. Choose to reverse them; each becomes a pending refund to settle.")
        refunds=reverse_document_payments(db,company_id,kind,dict(row),payload.reason,effective)
    if kind=="invoice":
        lines=(row["document_data"] or {}).get("lines",[])
        store=booked_store(db,company_id,"invoice",document_id) or str(row["store_id"])
        book_stock(db,company_id,lines,"IN","invoice_cancellation",document_id,store)
        db.execute(text("update receivables set status='SETTLED',updated_at=now() where invoice_id=:id and company_id=:company"),{"id":document_id,"company":company_id})
    elif row["receipt_status"]=="RECEIVED" and row["receipt_type"]!="SERVICE":
        store=booked_store(db,company_id,"purchase_receipt",document_id) or str(row["store_id"])
        book_stock(db,company_id,row["line_items"],"OUT","purchase_cancellation",document_id,store)
    db.execute(text(f"update {table} set status='CANCELLED',cancelled_at=:date,cancellation_reason=:reason where id=:id"),{"date":effective,"reason":payload.reason,"id":document_id})
    if commit:
        db.commit()
    return {"id":document_id,"status":"CANCELLED","refunds":[{"id":str(item["id"]),"amount":item["amount"]} for item in refunds]}