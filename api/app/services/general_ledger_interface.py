"""Read-only experimental reports; no scope is a complete accounting statement."""
from datetime import date, timedelta
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import text

from app.services import general_ledger
from app.services.pagination import cursor_page, decode_cursor
from app.services.refund_settlements import PENDING_REFUND_SQL


def _authorize_gst_activity(db, company_id):
    if (db.info.get("tenant_context") or {}).get("role") == "accountant":
        authorized = db.execute(text("select public.ledger_accountant_authorized(:company)"),
            {"company": company_id}).scalar_one()
    else:
        authorized = db.execute(text("""select public.borrowing_gl_review_authorized(
            cast(:company as uuid),nullif(current_setting('app.actor_user_id',true),'')::uuid)"""),
            {"company": company_id}).scalar_one()
    if not authorized:
        raise HTTPException(403, "Verified workspace accountant or reviewer required for GST activity")


def test_sales_gst_activity(db, company_id: str, start: date, end: date) -> dict:
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    if not db.execute(text("select to_regclass('public.test_sales_gst_links') is not null")).scalar_one():
        raise HTTPException(503, "Test GST posting migration is not installed")
    _authorize_gst_activity(db, company_id)
    row = db.execute(text("""
        select count(distinct v.id) as voucher_count, count(distinct l.invoice_id) as invoice_count,
               coalesce(sum(case when x.account_id=m.revenue_account_id then x.credit-x.debit else 0 end),0) as revenue,
               coalesce(sum(case when x.account_id=m.cgst_account_id then x.credit-x.debit else 0 end),0) as cgst,
               coalesce(sum(case when x.account_id=m.sgst_account_id then x.credit-x.debit else 0 end),0) as sgst,
               coalesce(sum(case when x.account_id=m.igst_account_id then x.credit-x.debit else 0 end),0) as igst
        from public.test_sales_gst_links l
        join public.sales_gst_mapping_reviews m on m.company_id=l.company_id and m.id=l.mapping_id
        join public.gl_vouchers v on v.company_id=l.company_id and v.posted
          and (v.id=l.voucher_id or (v.reversal_of=l.voucher_id
               and v.source_type='test_sales_gst_cancellation' and v.source_id=l.invoice_id::text))
        join public.gl_lines x on x.company_id=v.company_id and x.voucher_id=v.id
        where l.company_id=:company and v.voucher_date between :start and :end
    """), {"company": company_id, "start": start, "end": end}).mappings().one()
    return {
        "start": start, "end": end, **dict(row),
        "limitation": (
            "Only linked test GST service invoice vouchers and their reversals are included, by voucher date. "
            "Other sales, purchases, input tax, adjustments and unintegrated transactions are excluded. "
            "This is not a GST return or a complete tax or financial statement."
        ),
    }


def test_purchase_gst_activity(db, company_id: str, start: date, end: date) -> dict:
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    if not db.execute(text("select to_regclass('public.test_purchase_gst_links') is not null")).scalar_one():
        raise HTTPException(503, "Test purchase GST posting migration is not installed")
    _authorize_gst_activity(db, company_id)
    row = db.execute(text("""
        select count(distinct v.id) as voucher_count, count(distinct l.purchase_id) as purchase_count,
               coalesce(sum(case when x.account_id=l.expense_account_id and a.account_type='expense' then x.debit-x.credit else 0 end),0) as expense,
               coalesce(sum(case when x.account_id=l.expense_account_id and a.account_type='asset' then x.debit-x.credit else 0 end),0) as inventory,
               coalesce(sum(case when x.account_id=l.payable_account_id then x.credit-x.debit else 0 end),0) as payable,
               coalesce(sum(case when x.account_id=l.cgst_account_id then x.debit-x.credit else 0 end),0) as cgst,
               coalesce(sum(case when x.account_id=l.sgst_account_id then x.debit-x.credit else 0 end),0) as sgst,
               coalesce(sum(case when x.account_id=l.igst_account_id then x.debit-x.credit else 0 end),0) as igst
        from public.test_purchase_gst_links l
        join public.gl_accounts a on a.company_id=l.company_id and a.id=l.expense_account_id
        join public.gl_vouchers v on v.company_id=l.company_id and v.posted
          and (v.id=l.voucher_id or (v.reversal_of=l.voucher_id
               and v.source_type='test_purchase_gst_cancellation' and v.source_id=l.purchase_id::text))
        join public.gl_lines x on x.company_id=v.company_id and x.voucher_id=v.id
        where l.company_id=:company and v.voucher_date between :start and :end
    """), {"company": company_id, "start": start, "end": end}).mappings().one()
    return {
        "start": start, "end": end, **dict(row),
        "limitation": (
            "Only linked purchase vouchers and their reversals are included, by voucher date. "
            "Goods are inventory assets, not expenses; nonrecoverable tax is included in inventory or service expense. Other purchases, sales, adjustments "
            "and unintegrated transactions are excluded. This is not a GST return or a complete financial statement."
        ),
    }


def source_coverage(db, company_id: str, as_of: date) -> dict:
    schema_query = text("""select to_regclass('public.test_sales_gst_links')::oid,
                                  to_regclass('public.test_purchase_gst_links')::oid,
                                  to_regclass('public.test_goods_sales_links')::oid""")
    schema = db.execute(schema_query).one()
    has_test_gst, has_purchase_gst, has_goods = schema
    gst_join = ("left join public.test_sales_gst_links x on x.company_id=s.company_id and x.invoice_id=s.id"
                if has_test_gst else "")
    goods_join = ("left join public.test_goods_sales_links g on g.company_id=s.company_id and g.invoice_id=s.id"
                  if has_goods else "")
    invoice_links = ["cast(nullif(to_jsonb(s)->>'sales_gl_voucher_id','') as uuid)"]
    if has_test_gst:
        invoice_links.append("x.voucher_id")
    if has_goods:
        invoice_links.append("g.voucher_id")
    invoice_voucher = f"coalesce({','.join(invoice_links)})" if len(invoice_links) > 1 else invoice_links[0]
    purchase_join = ("left join public.test_purchase_gst_links px on px.company_id=s.company_id and px.purchase_id=s.id"
                     if has_purchase_gst else "")
    purchase_voucher = ("coalesce(cast(nullif(to_jsonb(s)->>'purchase_gl_voucher_id','') as uuid),px.voucher_id)"
                        if has_purchase_gst else "cast(nullif(to_jsonb(s)->>'purchase_gl_voucher_id','') as uuid)")
    rows = db.execute(text(f"""
        select 'sales_invoices' as source, count(*) as total,
               count(v.id) as linked_to_posted_voucher
        from invoices s {gst_join} {goods_join} left join gl_vouchers v
          on v.company_id=s.company_id
         and v.id={invoice_voucher}
         and v.posted and v.voucher_date<=:as_of
        where s.company_id=:company and s.invoice_date<=:as_of
        union all
        select 'purchases', count(*), count(v.id)
        from purchases s {purchase_join} left join gl_vouchers v
          on v.company_id=s.company_id
         and v.id={purchase_voucher}
         and v.posted and v.voucher_date<=:as_of
        where s.company_id=:company and s.purchase_date<=:as_of
        union all
        select 'account_transactions', count(*), count(v.id)
        from account_transactions s left join gl_vouchers v
          on v.company_id=s.company_id
         and v.id=cast(nullif(to_jsonb(s)->>'cash_gl_voucher_id','') as uuid)
         and v.posted and v.voucher_date<=:as_of
        where s.company_id=:company and s.transaction_date<=:as_of
    """), {"company": company_id, "as_of": as_of}).mappings().all()
    if db.execute(schema_query).one() != schema:
        raise HTTPException(503, "Accounting schema changed while reading source coverage; retry")
    return {
        "as_of": as_of,
        "items": [{"source": row["source"], "total": row["total"],
                   "linked_to_posted_voucher": row["linked_to_posted_voucher"],
                   "without_direct_posted_link": row["total"] - row["linked_to_posted_voucher"]}
                  for row in rows],
        "limitation": (
            "Current direct links for sources dated through the selected date, not historical status or a "
            "reconciliation. Counts overlap, may include cancellations and reversals, and exclude other "
            "source types. An unlinked source may be represented by a manual voucher. No count proves "
            "correctness, complete accounting, tax treatment, or opening balances."
        ),
    }


def cash_reconciliation(db, company_id: str, as_of: date) -> dict:
    schema_query = text("""select to_regclass('public.cash_gl_mappings')::oid,
                                  to_regclass('public.refund_settlements')::oid""")
    schema = db.execute(schema_query).one()
    if not all(schema):
        raise HTTPException(503, "Cash reconciliation requires the cash ledger and refund migrations")
    rows = db.execute(text(f"""
        select a.id as account_id,a.nickname as account_name,a.account_type,a.is_active,
               m.ledger_account_id,g.code as ledger_code,g.name as ledger_name,
               a.opening_balance + coalesce(t.movement,0) as operational_balance,
               case when m.ledger_account_id is not null then coalesce(l.balance,0) end as ledger_balance,
               case when m.ledger_account_id is not null
                    then a.opening_balance + coalesce(t.movement,0) - coalesce(l.balance,0) end as difference
        from accounts a
        left join cash_gl_mappings m on m.company_id=a.company_id and m.account_id=a.id
        left join gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
        left join lateral (
            select coalesce(sum(case when t.to_account_id=a.id then t.amount else 0 end
                                - case when t.from_account_id=a.id then t.amount else 0 end),0) as movement
            from account_transactions t
            where t.company_id=a.company_id and t.transaction_date<=:as_of
              and (t.to_account_id=a.id or t.from_account_id=a.id) and not {PENDING_REFUND_SQL}
        ) t on true
        left join lateral (
            select coalesce(sum(x.debit-x.credit),0) as balance
            from gl_lines x join gl_vouchers v on v.company_id=x.company_id and v.id=x.voucher_id
            where x.company_id=a.company_id and x.account_id=m.ledger_account_id
              and v.posted and v.voucher_date<=:as_of
        ) l on true
        where a.company_id=:company and a.party_id is null and a.account_type in ('cash','bank')
        order by a.nickname,a.id
    """), {"company": company_id, "as_of": as_of}).mappings().all()
    if db.execute(schema_query).one() != schema:
        raise HTTPException(503, "Accounting schema changed while reading cash reconciliation; retry")
    return {
        "as_of": as_of, "items": [dict(row) for row in rows],
        "limitation": (
            "Compares current cash/bank mappings with operational movements and posted ledger entries through "
            "the selected date. Operational opening balances have no effective date, and current refund status "
            "and mappings may differ from their historical state. Unmapped accounts have no ledger comparison. "
            "Matching balances do not prove complete accounting, correct source links or bank reconciliation."
        ),
    }


def _scope_from_counts(count: int, source_types: list, *, all_posted: bool) -> dict:
    if all_posted:
        return {
            "manual_only": False,
            "included_source_type": "all_posted",
            "included_posted_voucher_count": int(count or 0),
            "included_posted_source_types": list(source_types or []),
            "excluded_posted_voucher_count": 0,
            "excluded_posted_source_types": [],
            "limitation": (
                "Experimental reconciliation includes posted vouchers only. Unintegrated operations, "
                "historical balances, tax and inventory may be missing. This is not a complete financial statement."
            ),
        }
    return {
        "manual_only": True,
        "included_source_type": "manual",
        "excluded_posted_voucher_count": int(count or 0),
        "excluded_posted_source_types": list(source_types or []),
        "limitation": (
            "This report includes only posted vouchers with source_type='manual'. "
            "Operational sources, including any partial integrations, are excluded."
        ),
    }


def _balances_with_scope(db, company_id: str, end: date, start: date | None = None, *, all_posted: bool = False):
    rows = db.execute(text("""
        with counts as (
            select count(*) as voucher_count,
                   coalesce(array_agg(distinct source_type order by source_type), array[]::text[]) as source_types
            from gl_vouchers
            where company_id=:company and posted and (:all_posted or source_type <> 'manual')
              and voucher_date<=:end
              and (cast(:start as date) is null or voucher_date>=cast(:start as date))
        ), balances as (
            select a.id,a.code,a.name,a.account_type,a.account_group,
                   coalesce(sum(case when v.id is not null then l.debit else 0 end),0) as debit,
                   coalesce(sum(case when v.id is not null then l.credit else 0 end),0) as credit
            from gl_accounts a
            left join gl_lines l on l.company_id=a.company_id and l.account_id=a.id
            left join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
                 and v.posted and (:all_posted or v.source_type='manual') and v.voucher_date<=:end
                 and (cast(:start as date) is null or v.voucher_date>=cast(:start as date))
            where a.company_id=:company
            group by a.id,a.code,a.name,a.account_type,a.account_group
        )
        select balances.*, counts.voucher_count, counts.source_types
        from counts left join balances on true order by balances.code,balances.id
    """), {"company": company_id, "start": start, "end": end, "all_posted": all_posted}).mappings().all()
    scope = _scope_from_counts(rows[0]["voucher_count"], rows[0]["source_types"], all_posted=all_posted)
    balances = [{**{key: row[key] for key in ("id", "code", "name", "account_type", "debit", "credit")},
                 "account_group": row.get("account_group")}
                for row in rows if row["id"] is not None]
    return balances, scope


def trial_balance(db, company_id: str, as_of: date, *, all_posted: bool = False) -> dict:
    rows, scope = _balances_with_scope(db, company_id, as_of, all_posted=all_posted)
    result = general_ledger._trial_balance_rows(rows, as_of)
    result["scope"] = scope
    return result


PROFIT_TYPES = {"income", "expense"}
EARLIER_PROFIT_ID = "earlier-years-profit"


def financial_year_start(day: date) -> date:
    return date(day.year if day.month >= 4 else day.year - 1, 4, 1)


def _nets(rows) -> dict:
    return {row["id"]: row["debit"] - row["credit"] for row in rows}


def _sides(net: Decimal) -> tuple[Decimal, Decimal]:
    return (net, Decimal(0)) if net > 0 else (Decimal(0), -net)


def _period_openings(db, company_id: str, start: date, *, all_posted: bool):
    """Opening balances as at `start`, the way Tally carries them into a financial year.

    Asset, liability and capital ledgers carry their full balance. Income and expense ledgers
    restart at the financial year beginning; profit from earlier years is returned separately.
    """
    year_start = financial_year_start(start)
    before_year, _ = _balances_with_scope(db, company_id, year_start - timedelta(days=1), all_posted=all_posted)
    before_year_nets = _nets(before_year)
    year_nets = {}
    if start > year_start:
        year_rows, _ = _balances_with_scope(db, company_id, start - timedelta(days=1), year_start,
                                            all_posted=all_posted)
        year_nets = _nets(year_rows)
    openings, earlier_profit = {}, Decimal(0)
    for row in before_year:
        earlier = before_year_nets.get(row["id"], Decimal(0))
        this_year = year_nets.get(row["id"], Decimal(0))
        if row["account_type"] in PROFIT_TYPES:
            openings[row["id"]] = this_year
            earlier_profit -= earlier
        else:
            openings[row["id"]] = earlier + this_year
    return openings, earlier_profit


def period_trial_balance(db, company_id: str, start: date, end: date, *, all_posted: bool = False) -> dict:
    """Trial balance with opening, entries in the period and closing for every ledger."""
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    openings, earlier_profit = _period_openings(db, company_id, start, all_posted=all_posted)
    period_rows, scope = _balances_with_scope(db, company_id, end, start, all_posted=all_posted)
    items = []
    for row in period_rows:
        opening = openings.get(row["id"], Decimal(0))
        items.append({"id": row["id"], "code": row["code"], "name": row["name"],
                      "account_type": row["account_type"], "account_group": row.get("account_group"),
                      "opening": opening, "debit": row["debit"], "credit": row["credit"],
                      "closing": opening + row["debit"] - row["credit"]})
    if earlier_profit:
        items.append({"id": EARLIER_PROFIT_ID, "code": "P&L", "account_type": "equity", "account_group": None,
                      "name": "Profit & loss from earlier years (not yet moved to capital)",
                      "opening": -earlier_profit, "debit": Decimal(0), "credit": Decimal(0),
                      "closing": -earlier_profit})
    totals = {key: Decimal(0) for key in ("opening_debit", "opening_credit", "debit", "credit",
                                           "closing_debit", "closing_credit")}
    for item in items:
        item["opening_debit"], item["opening_credit"] = _sides(item["opening"])
        item["closing_debit"], item["closing_credit"] = _sides(item["closing"])
        for key in totals:
            totals[key] += item[key]
    return {"start": start, "end": end, "financial_year_start": financial_year_start(start),
            "earlier_years_profit": earlier_profit, "items": items,
            **{f"{key}_total": value for key, value in totals.items()}, "scope": scope}


def ledger_statements(db, company_id: str, start: date, end: date, *, all_posted: bool = False) -> dict:
    """Every ledger's opening balance, entries in the period and closing balance, for an auditor."""
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    if (end - start).days > 400:
        raise HTTPException(422, "Choose a period of at most one financial year")
    balance = period_trial_balance(db, company_id, start, end, all_posted=all_posted)
    lines = db.execute(text("""
        select l.account_id,v.id as voucher_id,v.voucher_date,v.description,v.source_type,
               l.line_no,l.debit,l.credit
        from gl_lines l join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
        where l.company_id=:company and v.posted and (:all_posted or v.source_type='manual')
          and v.voucher_date between :start and :end
        order by l.account_id,v.voucher_date,v.created_at,v.id,l.line_no
    """), {"company": company_id, "start": start, "end": end, "all_posted": all_posted}).mappings().all()
    by_account: dict = {}
    for line in lines:
        by_account.setdefault(line["account_id"], []).append(line)
    ledgers = []
    for item in balance["items"]:
        entries, running = [], item["opening"]
        for line in by_account.get(item["id"], []):
            running += line["debit"] - line["credit"]
            entries.append({"voucher_id": line["voucher_id"], "date": line["voucher_date"],
                            "description": line["description"], "source_type": line["source_type"],
                            "debit": line["debit"], "credit": line["credit"], "balance": running})
        if item["opening"] or entries:
            ledgers.append({**{key: item[key] for key in ("id", "code", "name", "account_type", "account_group",
                                                        "opening", "debit", "credit", "closing")},
                            "entries": entries})
    return {"start": start, "end": end, "ledgers": ledgers, "scope": balance["scope"]}


def stock_valuation(db, company_id: str, as_of: date) -> dict:
    """Closing stock item by item on a date (moving weighted average cost), checked against the stock ledgers."""
    rows = db.execute(text("""
        with latest as (
            select distinct on (e.store_id, e.product_id, e.variant_id)
                   e.store_id, e.product_id, e.variant_id, e.after_quantity as quantity, e.after_value as value
            from inventory_valuation_events e
            where e.company_id=:company and e.effective_date<=:as_of
            order by e.store_id, e.product_id, e.variant_id, e.pool_sequence desc
        )
        select l.product_id, l.variant_id, l.store_id, s.name as store_name, p.name as product_name,
               coalesce(v.sku, p.sku) as sku,
               nullif(concat_ws(' ', v.variant_name, v.size, v.colour), '') as variant_name,
               coalesce(to_jsonb(p)->>'inventory_purpose', 'for_sale') as purpose,
               l.quantity, l.value
        from latest l
        join products p on p.company_id=:company and p.id=l.product_id
        join stores s on s.company_id=:company and s.id=l.store_id
        left join product_variants v on v.id=l.variant_id
        where l.quantity<>0 or l.value<>0
        order by p.name, variant_name nulls first, s.name
    """), {"company": company_id, "as_of": as_of}).mappings().all()
    items = [{**dict(row), "average_cost": (row["value"] / row["quantity"]).quantize(Decimal("0.01"))
              if row["quantity"] else Decimal("0.00")} for row in rows]
    ledger = db.execute(text("""
        select coalesce(sum(l.debit-l.credit),0)
        from gl_lines l
        join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
        join gl_accounts a on a.company_id=l.company_id and a.id=l.account_id
        where l.company_id=:company and v.posted and v.voucher_date<=:as_of
          and to_jsonb(a)->>'account_group'='stock_in_hand'
    """), {"company": company_id, "as_of": as_of}).scalar_one()
    total = sum((item["value"] for item in items), Decimal("0"))
    return {"as_of": as_of, "items": items, "total_quantity": sum((i["quantity"] for i in items), Decimal("0")),
            "total_value": total, "ledger_value": ledger, "difference": total - ledger}


def profit_and_loss(db, company_id: str, start: date, end: date, *, all_posted: bool = False) -> dict:
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    rows, scope = _balances_with_scope(db, company_id, end, start, all_posted=all_posted)
    result = general_ledger._profit_and_loss_rows(rows, start, end)
    result["scope"] = scope
    return result


def balance_sheet(db, company_id: str, as_of: date, *, all_posted: bool = False) -> dict:
    rows, scope = _balances_with_scope(db, company_id, as_of, all_posted=all_posted)
    result = general_ledger._balance_sheet_rows(rows, as_of)
    result["scope"] = scope
    return result


def account_ledger(
    db, company_id: str, account_id, start: date, end: date, limit: int = 100, cursor: str | None = None,
    *, all_posted: bool = False,
) -> dict:
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    fields = ("transaction_date", "created_at", "id", "line_no")
    boundary = decode_cursor(cursor, fields)
    if boundary:
        try:
            line_no = int(boundary["line_no"])
            if not 1 <= line_no <= 2**31 - 1:
                raise ValueError
        except ValueError as error:
            raise HTTPException(422, "Invalid page cursor") from error
    else:
        line_no = None
    rows = db.execute(text("""
        with account as (
            select id,code,name,account_type from gl_accounts
            where company_id=:company and id=:account
        ), opening as (
            -- Sales and expense ledgers restart every financial year (1 April); others carry their full balance.
            select coalesce(sum(l.debit-l.credit),0) as balance
            from gl_lines l join gl_vouchers v
              on v.company_id=l.company_id and v.id=l.voucher_id
            cross join account a
            where l.company_id=:company and l.account_id=:account and v.posted
              and (:all_posted or v.source_type='manual') and v.voucher_date<:start
              and (a.account_type not in ('income','expense') or v.voucher_date>=:year_start)
        ), entries as (
            select v.id,v.id as voucher_id,v.voucher_date,v.voucher_date as transaction_date,
                   v.created_at,v.description,v.source_type,v.source_id,l.line_no,l.debit,l.credit,
                   opening.balance + sum(l.debit-l.credit) over (
                       order by v.voucher_date,v.created_at,v.id,l.line_no
                       rows unbounded preceding
                   ) as running_balance
            from gl_lines l join gl_vouchers v
              on v.company_id=l.company_id and v.id=l.voucher_id
            cross join opening
            where l.company_id=:company and l.account_id=:account and v.posted
              and (:all_posted or v.source_type='manual') and v.voucher_date between :start and :end
        ), selected as (
            select * from entries
            where cast(:cursor_date as date) is null or
                  (transaction_date,created_at,id,line_no) >
                  (cast(:cursor_date as date),cast(:cursor_created as timestamptz),
                   cast(:cursor_id as uuid),cast(:cursor_line as integer))
            order by transaction_date,created_at,id,line_no limit :limit
        ), totals as (
            select coalesce(sum(debit),0) as period_debit_total,
                   coalesce(sum(credit),0) as period_credit_total,
                   coalesce(sum(debit-credit),0) as movement from entries
        ), counts as (
            select count(*) as voucher_count,
                   coalesce(array_agg(distinct source_type order by source_type),array[]::text[]) as source_types
            from gl_vouchers
            where company_id=:company and posted and (:all_posted or source_type <> 'manual')
              and voucher_date<=:end
        )
        select account.id as account_id,account.code,account.name,account.account_type,
               opening.balance as opening_balance,totals.movement,totals.period_debit_total,
               totals.period_credit_total,opening.balance + totals.movement as closing_balance,
               counts.voucher_count,counts.source_types,
               selected.*
        from opening cross join totals cross join counts
        left join account on true left join selected on true
        order by selected.transaction_date,selected.created_at,selected.id,selected.line_no
    """), {"company": company_id, "account": account_id, "start": start, "end": end,
           "year_start": financial_year_start(start),
           "limit": limit + 1, "cursor_date": boundary.get("transaction_date"),
           "cursor_created": boundary.get("created_at"), "cursor_id": boundary.get("id"),
           "cursor_line": line_no, "all_posted": all_posted}).mappings().all()
    if rows[0]["account_id"] is None:
        raise HTTPException(404, "Ledger account not found")
    account = {key: rows[0][key] for key in ("code", "name", "account_type")}
    account["id"] = rows[0]["account_id"]
    opening = rows[0]["opening_balance"]
    entry_fields = ("id", "voucher_id", "voucher_date", "transaction_date", "created_at",
                    "description", "source_type", "source_id", "line_no", "debit", "credit", "running_balance")
    entries = [{key: row[key] for key in entry_fields} for row in rows if row["id"] is not None]
    page = cursor_page(entries, limit, fields)
    entries = page["items"]
    if entries:
        balance = entries[-1]["running_balance"]
    elif boundary:
        balance = rows[0]["closing_balance"]
    else:
        balance = opening
    return {
        "account": dict(account), "start": start, "end": end,
        "opening_balance": opening, "items": entries,
        "period_debit_total": rows[0]["period_debit_total"],
        "period_credit_total": rows[0]["period_credit_total"],
        "closing_balance": rows[0]["closing_balance"],
        "displayed_closing_balance": balance, "has_more": bool(page["next_cursor"]),
        "next_cursor": page["next_cursor"],
        "scope": _scope_from_counts(rows[0]["voucher_count"], rows[0]["source_types"], all_posted=all_posted),
    }


def day_book(db, company_id: str, start: date, end: date, limit: int = 50, cursor: str | None = None,
             *, all_posted: bool = False) -> dict:
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    fields = ("transaction_date", "created_at", "id")
    boundary = decode_cursor(cursor, fields)
    rows = db.execute(text("""
        with counts as (
            select count(*) as voucher_count,
                   coalesce(array_agg(distinct source_type order by source_type),array[]::text[]) as source_types
            from gl_vouchers
            where company_id=:company and posted and (:all_posted or source_type <> 'manual')
              and voucher_date between :start and :end
        ), headers as (
            select id,voucher_date,voucher_date as transaction_date,created_at,description,source_type,source_id,reversal_of
            from gl_vouchers
            where company_id=:company and posted and (:all_posted or source_type='manual')
              and voucher_date between :start and :end
              and (cast(:cursor_date as date) is null or
                   (voucher_date,created_at,id) >
                   (cast(:cursor_date as date),cast(:cursor_created as timestamptz),cast(:cursor_id as uuid)))
            order by voucher_date,created_at,id limit :limit
        )
        select headers.*, counts.voucher_count,counts.source_types,
               l.voucher_id as line_voucher_id,l.line_no,l.debit,l.credit,
               a.code as line_code,a.name as line_name,a.account_type as line_account_type
        from counts left join headers on true
        left join gl_lines l on l.company_id=:company and l.voucher_id=headers.id
        left join gl_accounts a on a.company_id=l.company_id and a.id=l.account_id
        order by headers.transaction_date,headers.created_at,headers.id,l.line_no
    """), {"company": company_id, "start": start, "end": end, "limit": limit + 1,
           "cursor_date": boundary.get("transaction_date"), "cursor_created": boundary.get("created_at"),
           "cursor_id": boundary.get("id"), "all_posted": all_posted}).mappings().all()
    headers = {}
    header_fields = ("id", "voucher_date", "transaction_date", "created_at", "description",
                     "source_type", "source_id", "reversal_of")
    for row in rows:
        if row["id"] is None:
            continue
        header = headers.setdefault(row["id"], {**{key: row[key] for key in header_fields}, "lines": []})
        if row["line_voucher_id"] is not None and row["line_code"] is not None:
            header["lines"].append({
                "voucher_id": row["line_voucher_id"], "line_no": row["line_no"],
                "debit": row["debit"], "credit": row["credit"], "code": row["line_code"],
                "name": row["line_name"], "account_type": row["line_account_type"],
            })
    page = cursor_page(list(headers.values()), limit, fields)
    return {
        "start": start, "end": end,
        "items": page["items"],
        "has_more": bool(page["next_cursor"]), "next_cursor": page["next_cursor"],
        "scope": _scope_from_counts(rows[0]["voucher_count"], rows[0]["source_types"], all_posted=all_posted),
    }
