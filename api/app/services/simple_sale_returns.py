"""Sales returns while the books are off: take goods back from a paid sale and refund the customer.

The goods go back into the shop's stock and the refund is a money-out entry (``sales_refund``) from the chosen cash
or bank account, linked to the return. Each sale line can be returned in parts until its sold quantity is used up;
the refund for a line is its billed amount (GST included) for the quantity returned. When the full books are on, the
credit-note flow in ``product_sale_ledger`` is used instead.
"""
import json
import os
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.services import books_access, sales_gst_test_guard
from app.services.collection_ledger import lock_invoice_receivables, receipt_totals
from app.services.commerce_stock import book_stock, booked_store
from app.services.period_lock_service import assert_period_open, lock_period_for_write

CENT = Decimal("0.01")


class SimpleReturnLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line: int = Field(ge=1, le=1000)
    quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)


class SimpleSaleReturnInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_key: str = Field(min_length=8, max_length=120)
    invoice_id: UUID
    lines: list[SimpleReturnLine] = Field(min_length=1, max_length=200)
    refund_account_id: UUID
    reason: str = Field(min_length=3, max_length=500)
    return_date: date | None = None


def installed(db) -> bool:
    return db.execute(text("select to_regclass('public.sale_returns') is not null")).scalar_one()


def books_on(db, company: str) -> bool:
    return (os.getenv("TENALI_LEDGER_SALES_ENABLED", "").lower() == "true"
            and books_access.allowed(db, "TENALI_LEDGER_SALES_COMPANY_IDS", company))


def _require_simple(db, company: str) -> None:
    if not installed(db):
        raise HTTPException(503, "Sales returns are being set up. Try again in a few minutes.")
    if books_on(db, company):
        raise HTTPException(409, "Your full books are on, so returns are recorded as credit notes. "
                                 "Use Accounting > Sales returns.")


def _returned_by_line(db, company: str, invoice_id: str) -> dict[int, Decimal]:
    returned: dict[int, Decimal] = {}
    for item in db.execute(text("""select x from sale_returns r, jsonb_array_elements(r.lines) x
        where r.company_id=:company and r.invoice_id=:invoice"""), {"company": company, "invoice": invoice_id}).scalars():
        returned[int(item["line"])] = returned.get(int(item["line"]), Decimal("0")) + Decimal(str(item["quantity"]))
    return returned


def _line_rows(lines, returned: dict[int, Decimal]) -> list[dict]:
    rows = []
    for number, item in enumerate(lines or [], 1):
        if not isinstance(item, dict) or not item.get("product_id"):
            continue
        sold = Decimal(str(item.get("quantity") or "0"))
        done = returned.get(number, Decimal("0"))
        rows.append({"line": number, "product_id": item.get("product_id"), "variant_id": item.get("variant_id"),
                     "name": item.get("name") or item.get("description") or "Item", "quantity": sold,
                     "returned": done, "returnable": max(sold - done, Decimal("0")),
                     "total": Decimal(str(item.get("total") or "0"))})
    return rows


def _ledger_linked(db, company: str, invoice: dict) -> bool:
    if invoice.get("sales_gl_voucher_id"):
        return True
    if db.execute(text("select to_regclass('public.product_sale_postings') is not null")).scalar_one() and \
            db.execute(text("select 1 from product_sale_postings where company_id=:company and invoice_id=:id"),
                       {"company": company, "id": str(invoice["id"])}).scalar_one_or_none():
        return True
    return sales_gst_test_guard.linked_voucher(db, company, str(invoice["id"])) is not None


def returnable_sales(db, company_id, search: str | None = None, limit: int = 20) -> list[dict]:
    """Recent goods sales that are fully paid, with the quantity still returnable on each goods line."""
    company = str(company_id)
    if not installed(db):
        return []
    rows = db.execute(text("""select i.id,i.invoice_number,i.invoice_date,i.total,i.amount_received,i.store_id,
            s.name as store_name,p.legal_name as customer_name,i.document_data->'lines' as lines
        from invoices i join parties p on p.company_id=i.company_id and p.id=i.customer_party_id
        left join stores s on s.company_id=i.company_id and s.id=i.store_id
        where i.company_id=:company and i.status<>'CANCELLED'
          and to_jsonb(i)->>'sales_gl_voucher_id' is null
          and jsonb_typeof(i.document_data->'lines')='array'
          and exists(select 1 from jsonb_array_elements(i.document_data->'lines') l where l->>'product_id' is not null)
          and (cast(:search as text) is null or i.invoice_number ilike '%' || cast(:search as text) || '%'
               or p.legal_name ilike '%' || cast(:search as text) || '%')
        order by i.invoice_date desc, i.created_at desc limit :limit"""),
        {"company": company, "search": (search or "").strip() or None, "limit": limit}).mappings().all()
    result = []
    for row in rows:
        lines = _line_rows(row["lines"], _returned_by_line(db, company, str(row["id"])))
        result.append({"id": row["id"], "invoice_number": row["invoice_number"], "invoice_date": row["invoice_date"],
                       "customer_name": row["customer_name"], "store_id": row["store_id"],
                       "store_name": row["store_name"], "total": row["total"],
                       "fully_collected": Decimal(row["amount_received"] or 0) >= Decimal(row["total"]),
                       "lines": lines})
    return result


def list_returns(db, company_id, limit: int = 50) -> list[dict]:
    company = str(company_id)
    if not installed(db):
        return []
    rows = db.execute(text("""select r.id,r.return_date,r.invoice_id,i.invoice_number,p.legal_name as customer_name,
            r.total,r.refund_account_id,a.nickname as refund_account_name,r.refund_transaction_id,r.reason,r.lines,
            r.created_at
        from sale_returns r join invoices i on i.company_id=r.company_id and i.id=r.invoice_id
        join parties p on p.company_id=i.company_id and p.id=i.customer_party_id
        left join accounts a on a.company_id=r.company_id and a.id=r.refund_account_id
        where r.company_id=:company order by r.return_date desc, r.created_at desc limit :limit"""),
        {"company": company, "limit": limit}).mappings().all()
    return [dict(row) for row in rows]


def return_sale(db, company_id, payload: SimpleSaleReturnInput, user_id=None) -> dict:
    company = str(company_id)
    _require_simple(db, company)
    lock_period_for_write(db, company, "Sales return")
    existing = db.execute(text("""select id,invoice_id,total,refund_transaction_id,lines from sale_returns
        where company_id=:company and request_key=:key"""), {"company": company, "key": payload.request_key}).mappings().first()
    wanted = [{"line": item.line, "quantity": format(item.quantity, "f")} for item in payload.lines]
    if existing:
        if str(existing["invoice_id"]) != str(payload.invoice_id) or existing["lines"] != wanted:
            raise HTTPException(409, "This return was already saved with different items.")
        return {"id": existing["id"], "total": existing["total"],
                "refund_transaction_id": existing["refund_transaction_id"], "replayed": True}

    invoice, receivable = lock_invoice_receivables(db, company, str(payload.invoice_id))
    row = db.execute(text("""select id,invoice_number,invoice_date,status,store_id,total,document_data,
            to_jsonb(invoices)->>'sales_gl_voucher_id' as sales_gl_voucher_id
        from invoices where company_id=:company and id=:id"""), {"company": company, "id": str(payload.invoice_id)}).mappings().one()
    if row["status"] == "CANCELLED":
        raise HTTPException(422, "This sale was cancelled, so there is nothing to return.")
    if _ledger_linked(db, company, dict(row)):
        raise HTTPException(409, "This sale is in your books. Use the books sales return so the credit note is recorded.")
    paid, _ = receipt_totals(db, company, receivable, invoice)
    if paid < Decimal(row["total"]):
        raise HTTPException(422, "This sale is not fully paid yet. Collect the payment first, or cancel the sale "
                                 "if the customer is returning everything before paying.")
    return_date = payload.return_date or date.today()
    if return_date < row["invoice_date"]:
        raise HTTPException(422, "The return date cannot be before the sale date.")
    if return_date > date.today():
        raise HTTPException(422, "The return date cannot be in the future.")
    assert_period_open(db, company, return_date, "Sales return")

    account = db.execute(text("""select id,account_type,nickname from accounts where company_id=:company and id=:id
        and is_active and party_id is null"""), {"company": company, "id": str(payload.refund_account_id)}).mappings().first()
    if not account:
        raise HTTPException(422, "Choose an active cash or bank account to pay the refund from.")

    lines = row["document_data"].get("lines") or []
    available = {item["line"]: item for item in _line_rows(lines, _returned_by_line(db, company, str(row["id"])))}
    seen: set[int] = set()
    stock_lines, stored, total = [], [], Decimal("0")
    for item in payload.lines:
        if item.line in seen:
            raise HTTPException(422, f"Item {item.line} is listed twice.")
        seen.add(item.line)
        line = available.get(item.line)
        if not line:
            raise HTTPException(422, f"Item {item.line} is not a product on this sale, so it cannot be returned.")
        if item.quantity > line["returnable"]:
            raise HTTPException(422, f"Only {format(line['returnable'].normalize(), 'f')} of {line['name']} can still "
                                     "be returned.")
        value = (line["total"] * item.quantity / line["quantity"]).quantize(CENT, rounding=ROUND_HALF_UP) \
            if line["quantity"] else Decimal("0")
        if item.quantity == line["returnable"]:
            # The last part of a line refunds whatever is left of its billed amount, so rounding never drifts.
            already = (line["total"] * line["returned"] / line["quantity"]).quantize(CENT, rounding=ROUND_HALF_UP) \
                if line["quantity"] else Decimal("0")
            value = line["total"] - already
        total += value
        stored.append({"line": item.line, "quantity": format(item.quantity, "f")})
        stock_lines.append({"product_id": line["product_id"], "variant_id": line["variant_id"],
                            "quantity": format(item.quantity, "f")})
    if total <= 0:
        raise HTTPException(422, "The returned items have no value to refund.")
    refunded = db.execute(text("""select coalesce(sum(total),0) from sale_returns
        where company_id=:company and invoice_id=:invoice"""), {"company": company, "invoice": str(row["id"])}).scalar_one()
    if Decimal(refunded) + total > paid:
        raise HTTPException(422, "The refund would be more than the customer paid for this sale.")

    return_id = db.execute(text("select gen_random_uuid()")).scalar_one()
    store = booked_store(db, company, "invoice", str(row["id"])) or (str(row["store_id"]) if row["store_id"] else None)
    transaction_id = db.execute(text("""insert into account_transactions(company_id,store_id,from_account_id,amount,
            payment_mode,reference,category,description,transaction_date,source_type,source_id)
        values(:company,:store,:account,:amount,:mode,:reference,'sales_refund',:description,:date,'sale_return',:source)
        returning id"""),
        {"company": company, "store": store, "account": str(account["id"]), "amount": total,
         "mode": "cash" if account["account_type"] == "cash" else "bank", "reference": row["invoice_number"],
         "description": f"Refund for goods returned from sale {row['invoice_number']}", "date": return_date,
         "source": str(return_id)}).scalar_one()
    db.execute(text("""insert into sale_returns(id,company_id,invoice_id,store_id,request_key,return_date,lines,total,
            refund_account_id,refund_transaction_id,reason,created_by)
        values(:id,:company,:invoice,:store,:key,:date,cast(:lines as jsonb),:total,:account,:tx,:reason,:user)"""),
        {"id": return_id, "company": company, "invoice": str(row["id"]), "store": store, "key": payload.request_key,
         "date": return_date, "lines": json.dumps(stored), "total": total, "account": str(account["id"]),
         "tx": transaction_id, "reason": payload.reason, "user": str(user_id) if user_id else None})
    if store:
        book_stock(db, company, stock_lines, "IN", "sale_return", str(return_id), store)
    return {"id": return_id, "total": total, "refund_transaction_id": transaction_id, "replayed": False}
