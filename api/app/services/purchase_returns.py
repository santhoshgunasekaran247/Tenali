"""Goods returned to the supplier (debit notes) and the valued stock list behind stock write-offs."""

import hashlib
import json
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import text

from app.services import product_sale_ledger
from app.services.period_lock_service import lock_period_for_write


def _installed(db) -> bool:
    return db.execute(text("select to_regclass('public.product_purchase_returns') is not null")).scalar_one()


def return_purchase(db, company_id, payload):
    company = str(company_id)
    product_sale_ledger._require_allowed(db, company)
    if not _installed(db):
        raise HTTPException(503, "Purchase return migration is not installed")
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    lock_period_for_write(db, company, "Purchase return")
    defaults = product_sale_ledger.get_defaults(db, company) or {}
    lines = [{"line": line.line, "quantity": format(line.quantity, "f")} for line in payload.lines]
    row = db.execute(text("""select * from public.post_product_purchase_return(:company,:purchase,
        cast(:lines as jsonb),:refund,:price,:reason,:key,:digest)"""),
        {"company": company, "purchase": payload.purchase_id, "lines": json.dumps(lines),
         "refund": payload.refund_account_id, "price": defaults.get("cogs_account_id"), "reason": payload.reason,
         "key": payload.request_key, "digest": digest}).mappings().one()
    return {"id": row["return_id"], "voucher_id": row["voucher_id"],
            "refund_transaction_id": row["refund_transaction_id"], "total": row["total"],
            "stock_value": row["stock_value"], "price_difference": row["price_difference"],
            "replayed": row["replayed"]}


def returnable_purchases(db, company_id, search: str | None = None, limit: int = 20):
    """Ledger goods bills with the quantity still returnable on each goods line."""
    company = str(company_id)
    if not _installed(db):
        return []
    rows = db.execute(text("""select p.id,p.bill_number,p.purchase_date,p.total,p.amount_paid,p.store_id,
            s.name as store_name,v.legal_name as supplier_name,p.line_items as lines,
            coalesce((select jsonb_agg(x) from product_purchase_returns r, jsonb_array_elements(r.lines) x
                where r.company_id=p.company_id and r.purchase_id=p.id),'[]'::jsonb) as returned
        from product_purchase_postings pp join purchases p on p.company_id=pp.company_id and p.id=pp.purchase_id
        join parties v on v.company_id=p.company_id and v.id=p.vendor_party_id
        left join stores s on s.company_id=p.company_id and s.id=p.store_id
        where pp.company_id=:company and p.status='POSTED' and (cast(:search as text) is null
            or p.bill_number ilike '%' || cast(:search as text) || '%'
            or v.legal_name ilike '%' || cast(:search as text) || '%')
        order by p.created_at desc limit :limit"""),
        {"company": company, "search": (search or "").strip() or None, "limit": limit}).mappings().all()
    result = []
    for row in rows:
        returned: dict[int, Decimal] = {}
        for item in row["returned"] or []:
            returned[int(item["line"])] = returned.get(int(item["line"]), Decimal("0")) + Decimal(str(item["quantity"]))
        lines = []
        for number, item in enumerate(row["lines"] or [], 1):
            if not item.get("product_id"):
                continue
            bought = Decimal(str(item.get("quantity") or "0"))
            lines.append({"line": number, "product_id": item.get("product_id"), "variant_id": item.get("variant_id"),
                          "name": item.get("description") or item.get("name") or "Item",
                          "quantity": bought, "returned": returned.get(number, Decimal("0")),
                          "returnable": bought - returned.get(number, Decimal("0")),
                          "total": Decimal(str(item.get("total") or "0"))})
        result.append({"id": row["id"], "bill_number": row["bill_number"], "purchase_date": row["purchase_date"],
                       "supplier_name": row["supplier_name"], "store_id": row["store_id"],
                       "store_name": row["store_name"], "total": row["total"],
                       "fully_paid": row["amount_paid"] == row["total"], "lines": lines})
    return result


def list_returns(db, company_id, limit: int = 50):
    company = str(company_id)
    if not _installed(db):
        return []
    rows = db.execute(text("""select r.id,r.return_date,r.purchase_id,p.bill_number,v.legal_name as supplier_name,
            r.subtotal,r.gst_total,r.total,r.stock_value,r.price_difference,r.voucher_id,r.refund_account_id,
            a.nickname as refund_account_name,r.refund_transaction_id,r.reason,r.lines,r.created_at
        from product_purchase_returns r join purchases p on p.company_id=r.company_id and p.id=r.purchase_id
        join parties v on v.company_id=p.company_id and v.id=p.vendor_party_id
        left join accounts a on a.company_id=r.company_id and a.id=r.refund_account_id
        where r.company_id=:company order by r.created_at desc limit :limit"""),
        {"company": company, "limit": limit}).mappings().all()
    return [dict(row) for row in rows]


def valued_stock(db, company_id, search: str | None = None, limit: int = 50):
    """Stock that carries a value in the books, per store and item, for choosing what to write off."""
    rows = db.execute(text("""select * from (
            select distinct on (e.store_id,e.product_id,e.variant_id) e.store_id,s.name as store_name,
                e.product_id,p.name as product_name,e.variant_id,v.variant_name,
                e.after_quantity as quantity,e.after_value as value
            from inventory_valuation_events e
            join stores s on s.company_id=e.company_id and s.id=e.store_id
            join products p on p.company_id=e.company_id and p.id=e.product_id
            left join product_variants v on v.id=e.variant_id
            where e.company_id=:company and p.is_active and (cast(:search as text) is null
                or p.name ilike '%' || cast(:search as text) || '%'
                or v.variant_name ilike '%' || cast(:search as text) || '%')
            order by e.store_id,e.product_id,e.variant_id,e.pool_sequence desc) pools
        where quantity>0 order by product_name,variant_name nulls first,store_name limit :limit"""),
        {"company": str(company_id), "search": (search or "").strip() or None, "limit": limit}).mappings().all()
    return [dict(row) for row in rows]


def inventory_ledger(db, company_id) -> str | None:
    """The single fenced inventory ledger that holds the value of this workspace's stock."""
    defaults = product_sale_ledger.get_defaults(db, company_id)
    if defaults and defaults.get("inventory_account_id"):
        return str(defaults["inventory_account_id"])
    rows = db.execute(text("select distinct inventory_account_id from test_inventory_writer_fences where company_id=:company"),
                      {"company": str(company_id)}).scalars().all()
    return str(rows[0]) if len(rows) == 1 else None
