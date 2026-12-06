"""Derive day-close journals from source sales, never from operator totals."""

import hashlib
import json
from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import text

from app.schemas.general_ledger import LedgerLine
from app.services.billing_service import _sales_register_components

ZERO = Decimal("0.00")


def _has_table(db, name: str) -> bool:
    return db.execute(text("select to_regclass(:name) is not null"), {"name": f"public.{name}"}).scalar_one()


def prepare(db, company: str, payload) -> dict:
    if payload.business_date > date.today():
        raise HTTPException(422, "A future store day cannot be closed")
    # When a trading company starts its books, the cash, bank and stock balances at that moment are carried in.
    # Sales and receipts recorded before then are already inside those balances, so the close must skip them.
    started_at = db.execute(text("select books_started_at from companies where id=:company"),
                            {"company": company}).scalar_one_or_none()
    before_books = {"company": company, "store": payload.store_id, "day": payload.business_date,
                    "started": started_at}
    skipped = db.execute(text("""select
        (select count(*) from invoices i where i.company_id=:company and i.store_id=:store and i.invoice_date=:day
            and i.created_at<cast(:started as timestamptz)) as invoices,
        (select count(*) from account_transactions t where t.company_id=:company and t.store_id=:store
            and t.transaction_date=:day and t.created_at<cast(:started as timestamptz)
            and t.source_type in ('invoice','receivable_payment','reversal')) as payments"""),
        before_books).mappings().one() if started_at else {"invoices": 0, "payments": 0}
    invoices = db.execute(text("""select i.id,i.invoice_number,i.status,i.subtotal,i.gst_total,i.total,
        i.document_data,coalesce(i.sales_gl_voucher_id,x.voucher_id,g.voucher_id) as linked_voucher_id,
        v.posted as linked_voucher_posted
        from invoices i
        left join test_sales_gst_links x on x.company_id=i.company_id and x.invoice_id=i.id
        left join test_goods_sales_links g on g.company_id=i.company_id and g.invoice_id=i.id
        left join gl_vouchers v on v.company_id=i.company_id
            and v.id=coalesce(i.sales_gl_voucher_id,x.voucher_id,g.voucher_id)
        where i.company_id=:company and i.store_id=:store and i.invoice_date=:day
          and (cast(:started as timestamptz) is null or i.created_at>=cast(:started as timestamptz))
        order by i.id limit 10001"""), before_books).mappings().all()
    payments = db.execute(text("""select t.id,t.amount,t.from_account_id,t.to_account_id,t.source_type,
        t.source_id,t.cash_gl_voucher_id,t.reversal_of_transaction_id,
        m.ledger_account_id as tender_ledger_account_id,v.posted as linked_voucher_posted
        from account_transactions t left join cash_gl_mappings m
          on m.company_id=t.company_id and m.account_id=coalesce(t.to_account_id,t.from_account_id)
        left join gl_vouchers v on v.company_id=t.company_id and v.id=t.cash_gl_voucher_id
        where t.company_id=:company and t.store_id=:store and t.transaction_date=:day
          and (t.source_type in ('invoice','receivable_payment') or
              (t.source_type='reversal' and exists(select 1 from account_transactions original
                where original.company_id=t.company_id and original.id=t.reversal_of_transaction_id
                  and original.source_type in ('invoice','receivable_payment'))))
          and (cast(:started as timestamptz) is null or t.created_at>=cast(:started as timestamptz))
        order by t.id limit 10001"""), before_books).mappings().all()
    if len(invoices) + len(payments) > 10000:
        raise HTTPException(422, "This day exceeds the close workflow's 10,000-source limit")
    day_params = {"company": company, "store": payload.store_id, "day": payload.business_date}
    # Store expenses are already in the books one by one; the close only reports them so the day is complete.
    expenses = db.execute(text("""select t.id,t.amount,t.category,coalesce(t.description,t.reference) as description,
        a.nickname as account_name,(t.cash_gl_voucher_id is not null) as in_books
        from account_transactions t join accounts a on a.company_id=t.company_id and a.id=t.from_account_id
        where t.company_id=:company and a.store_id=:store and t.transaction_date=:day
          and t.category in ('business_expense','business_purchase','business_billing')
          and t.reversal_of_transaction_id is null
          and not exists(select 1 from account_transactions r where r.company_id=t.company_id and r.reversal_of_transaction_id=t.id)
        order by t.id limit 1000"""), day_params).mappings().all()
    purchase_in_books = "p.purchase_gl_voucher_id is not null"
    if _has_table(db, "test_purchase_gst_links"):
        purchase_in_books += (" or exists(select 1 from test_purchase_gst_links px"
                              " where px.company_id=p.company_id and px.purchase_id=p.id)")
    purchases = db.execute(text(f"""select p.id,p.voucher_number,p.bill_number,p.total,p.amount_paid,p.payment_status,
        coalesce(v.nickname,v.legal_name) as vendor_name,({purchase_in_books}) as in_books,
        exists(select 1 from purchase_requests r where r.company_id=p.company_id and r.purchase_id=p.id) as requested
        from purchases p left join parties v on v.id=p.vendor_party_id
        where p.company_id=:company and p.store_id=:store and p.purchase_date=:day
          and upper(coalesce(p.status,''))<>'CANCELLED'
        order by p.id limit 1000"""), day_params).mappings().all() if _has_table(db, "purchase_requests") else []
    accounts_today = db.execute(text("""select a.id,a.nickname,to_jsonb(a)->>'payment_channel' as channel,
        coalesce(sum(t.amount) filter (where t.to_account_id=a.id),0) as money_in,
        coalesce(sum(t.amount) filter (where t.from_account_id=a.id),0) as money_out
        from accounts a left join account_transactions t on t.company_id=a.company_id
          and (t.to_account_id=a.id or t.from_account_id=a.id) and t.transaction_date=:day
        where a.company_id=:company and a.store_id=:store and a.is_active
        group by a.id,a.nickname order by a.nickname"""), day_params).mappings().all()
    amounts: dict[str, Decimal] = {}
    types = {}

    def add(identity, amount, kind, label):
        if not amount:
            return
        if identity is None:
            raise HTTPException(422, f"Select or map a {label} ledger before preparing this close")
        key = str(identity)
        if key in types and types[key] != kind:
            raise HTTPException(422, "Close mappings must use distinct accounts for different ledger types")
        types[key] = kind
        amounts[key] = amounts.get(key, ZERO) + amount

    totals = {"subtotal": ZERO, "gst": ZERO, "sales": ZERO, "cgst": ZERO, "sgst": ZERO, "igst": ZERO,
              "receipts": ZERO, "new_receipts": ZERO, "already_posted_receipts": ZERO,
              "already_posted_sales": ZERO, "new_sales": ZERO}
    unlinked = 0
    for row in invoices:
        if row["status"] != "POSTED":
            continue
        for key, column in (("subtotal", "subtotal"), ("gst", "gst_total"), ("sales", "total")):
            totals[key] += row[column]
        lines = (row["document_data"] or {}).get("lines", [])
        if row["subtotal"] + row["gst_total"] != row["total"]:
            raise HTTPException(422, f"Invoice {row['invoice_number']} totals do not reconcile")
        components = _sales_register_components(row["invoice_number"], lines, row["gst_total"])
        if components is None:
            if row["gst_total"]:
                raise HTTPException(422, f"Invoice {row['invoice_number']} needs exact stored GST components")
            components = (ZERO, ZERO, ZERO)
        for component, amount in zip(("cgst", "sgst", "igst"), components):
            totals[component] += amount
        if row["linked_voucher_id"]:
            if not row["linked_voucher_posted"]:
                raise HTTPException(422, "A linked sales voucher is not posted")
            totals["already_posted_sales"] += row["total"]
            continue
        unlinked += 1
        totals["new_sales"] += row["total"]
        if any(line.get("product_id") or line.get("variant_id") for line in lines):
            raise HTTPException(422, "Unlinked goods sales need stock valuation and COGS posting before this day can close")
        add(payload.receivable_account_id, row["total"], "asset", "receivable/store control")
        add(payload.revenue_account_id, -row["subtotal"], "income", "sales income")
        for component, field, amount in zip(("cgst", "sgst", "igst"),
                (payload.cgst_account_id, payload.sgst_account_id, payload.igst_account_id), components):
            add(field, -amount, "liability", f"{component.upper()} output tax")
    for row in payments:
        signed = -row["amount"] if row["from_account_id"] else row["amount"]
        totals["receipts"] += signed
        if row["cash_gl_voucher_id"]:
            if not row["linked_voucher_posted"]:
                raise HTTPException(422, "A linked receipt voucher is not posted")
            totals["already_posted_receipts"] += signed
            continue
        if row["source_type"] == "reversal" or row["from_account_id"] is not None or not row["to_account_id"]:
            raise HTTPException(422, "Unlinked sales refunds require their liability and payout vouchers before closing")
        totals["new_receipts"] += row["amount"]
        add(row["tender_ledger_account_id"], row["amount"], "asset", "cash/bank tender")
        add(payload.receivable_account_id, -row["amount"], "asset", "receivable/store control")
    if types:
        accounts = db.execute(text("""select id,account_type,is_active from gl_accounts
            where company_id=:company and id=any(cast(:ids as uuid[])) order by id for share"""),
            {"company": company, "ids": list(types)}).mappings().all()
        if len(accounts) != len(types) or any(not row["is_active"] or row["account_type"] != types[str(row["id"])]
                                             for row in accounts):
            raise HTTPException(422, "Close mappings must use active accounts of the required types in this workspace")
    lines = [LedgerLine(account_id=identity, debit=max(amount, ZERO), credit=max(-amount, ZERO))
             for identity, amount in sorted(amounts.items()) if amount]
    if sum((line.debit - line.credit for line in lines), ZERO):
        raise HTTPException(422, "Source-derived close does not balance")
    source = jsonable_encoder({
        "store_id": payload.store_id, "business_date": payload.business_date,
        "totals": totals, "invoice_count": len(invoices), "unlinked_invoice_count": unlinked,
        "payment_count": len(payments), "invoices": [dict(row) for row in invoices],
        "before_books": {"invoices": skipped["invoices"], "payments": skipped["payments"]},
        "payments": [dict(row) for row in payments],
        "lines": [line.model_dump(mode="json") for line in lines], "posting_required": bool(lines),
        "store_expenses": [dict(row) for row in expenses],
        "store_expenses_total": sum((row["amount"] for row in expenses), ZERO),
        "store_purchases": [dict(row) for row in purchases],
        "store_purchases_total": sum((row["total"] for row in purchases), ZERO),
        "store_accounts": [{**dict(row), "net": row["money_in"] - row["money_out"]} for row in accounts_today],
        "mappings": {key: str(getattr(payload, key)) if getattr(payload, key) else None for key in
                     ("receivable_account_id", "revenue_account_id", "cgst_account_id", "sgst_account_id", "igst_account_id")},
    }, custom_encoder={Decimal: lambda value: format(value, "f")})
    digest = hashlib.sha256(json.dumps(source, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"source_hash": digest, "snapshot": source, "lines": lines}
