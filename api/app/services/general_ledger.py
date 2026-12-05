"""Independent general ledger. Callers own the transaction and authorization."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.general_ledger import (
    LedgerAccountCreate,
    LedgerAccountUpdate,
    VoucherCreate,
    VoucherReversal,
    validate_group,
)

ZERO = Decimal("0.00")


def _scope(db, company_id) -> str:
    context = db.info.get("tenant_context")
    if not context or str(context.get("company_id")) != str(company_id):
        raise HTTPException(403, "Tenant scope required")
    return str(company_id)


def lock_ledger_period(db, company_id: str) -> None:
    db.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key": f"gl-period:{company_id}"})


def _hash(payload: VoucherCreate, reversal_of: UUID | None) -> str:
    value = payload.model_dump(mode="json")
    with localcontext() as context:
        context.prec = max(context.prec, 32)
        for line, original in zip(value["lines"], payload.lines):
            line["debit"] = str(original.debit.quantize(Decimal("0.01")) if original.debit else ZERO)
            line["credit"] = str(original.credit.quantize(Decimal("0.01")) if original.credit else ZERO)
    value["reversal_of"] = str(reversal_of) if reversal_of else None
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def create_account(db, company_id, payload: LedgerAccountCreate) -> dict:
    company = _scope(db, company_id)
    row = db.execute(text("""
        insert into gl_accounts(company_id,code,name,account_type,account_group)
        values(:company,:code,:name,:type,:group)
        returning id,company_id,code,name,account_type,account_group,is_active,created_at
    """), {"company": company, "code": payload.code, "name": payload.name,
           "type": payload.account_type, "group": payload.account_group}).mappings().one()
    return dict(row)


def update_account(db, company_id, account_id: UUID, payload: LedgerAccountUpdate) -> dict:
    company = _scope(db, company_id)
    current = db.execute(text("""
        select id,account_type from gl_accounts where company_id=:company and id=:id for update
    """), {"company": company, "id": account_id}).mappings().first()
    if not current:
        raise HTTPException(404, "Ledger account not found")
    try:
        validate_group(current["account_type"], payload.account_group)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    row = db.execute(text("""
        update gl_accounts set name=coalesce(:name,name), account_group=coalesce(:group,account_group)
        where company_id=:company and id=:id
        returning id,company_id,code,name,account_type,account_group,is_active,created_at
    """), {"company": company, "id": account_id, "name": payload.name,
           "group": payload.account_group}).mappings().one()
    return dict(row)


def list_accounts(db, company_id) -> list[dict]:
    company = _scope(db, company_id)
    return [dict(row) for row in db.execute(text("""
        select id,code,name,account_type,account_group,is_active from gl_accounts
        where company_id=:company order by code,id
    """), {"company": company}).mappings()]


def post_voucher(db, company_id, payload: VoucherCreate) -> dict:
    return _post(db, company_id, payload, None)


def expense_reservations_available(db) -> bool:
    return db.execute(text(
        "select to_regprocedure('public.expense_gl_ledger_reserved(uuid,uuid)') is not null"
    )).scalar_one()


def has_reserved_expense_ledger(db, company, account_ids) -> bool:
    if not account_ids or not expense_reservations_available(db):
        return False
    return db.execute(text("""
        select exists(select 1 from unnest(cast(:ids as uuid[])) as account_id
                      where expense_gl_ledger_reserved(:company,account_id))
    """), {"company": company, "ids": [str(account_id) for account_id in account_ids]}).scalar_one()


def _post(db, company_id, payload: VoucherCreate, reversal_of: UUID | None) -> dict:
    company = _scope(db, company_id)
    digest = _hash(payload, reversal_of)
    # Serialize both retries of a source and changes to period locks.
    from app.services.period_lock_service import lock_period_for_write
    lock_period_for_write(db, company, "Ledger posting")
    existing = db.execute(text("""
        select id,payload_hash,posted from gl_vouchers
        where company_id=:company and source_type=:source_type and source_id=:source_id
    """), {"company": company, "source_type": payload.source_type,
           "source_id": payload.source_id}).mappings().first()
    if existing:
        if existing["payload_hash"] != digest or not existing["posted"]:
            raise HTTPException(409, "Source reference already used with different or incomplete posting")
        return {"id": existing["id"], "replayed": True}
    locked = db.execute(text("""
        select 1 from accounting_period_locks where company_id=:company and is_active
        and :day between period_start and period_end limit 1
    """), {"company": company, "day": payload.voucher_date}).scalar()
    if locked:
        raise HTTPException(422, "Accounting period is closed")
    ids = sorted({str(line.account_id) for line in payload.lines})
    accounts = db.execute(text("""
        select id,is_active from gl_accounts where company_id=:company
        and id = any(cast(:ids as uuid[])) order by id for share
    """), {"company": company, "ids": ids}).mappings().all()
    if len(accounts) != len(ids) or any(not row["is_active"] for row in accounts):
        raise HTTPException(422, "Ledger account not found or inactive")
    context = db.info["tenant_context"]
    voucher_id = db.execute(text("""
        insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,
                                payload_hash,reversal_of,created_by)
        values(:company,:day,:description,:source_type,:source_id,:hash,:reversal,:actor)
        returning id
    """), {"company": company, "day": payload.voucher_date, "description": payload.description,
           "source_type": payload.source_type, "source_id": payload.source_id, "hash": digest,
           "reversal": reversal_of, "actor": context.get("user_id") or None}).scalar_one()
    for number, line in enumerate(payload.lines, 1):
        db.execute(text("""
            insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
            values(:company,:voucher,:number,:account,:debit,:credit)
        """), {"company": company, "voucher": voucher_id, "number": number,
               "account": line.account_id, "debit": line.debit, "credit": line.credit})
    db.execute(text("update gl_vouchers set posted=true where company_id=:company and id=:id"),
               {"company": company, "id": voucher_id})
    return {"id": voucher_id, "replayed": False}


def reverse_voucher(db, company_id, voucher_id: UUID, payload: VoucherReversal) -> dict:
    company = _scope(db, company_id)
    from app.services.period_lock_service import lock_period_for_write
    lock_period_for_write(db, company, "Ledger reversal")
    original = db.execute(text("""
        select id,voucher_date,reversal_of from gl_vouchers
        where company_id=:company and id=:id and posted for update
    """), {"company": company, "id": voucher_id}).mappings().first()
    if not original:
        raise HTTPException(404, "Posted voucher not found")
    if original["reversal_of"] is not None:
        raise HTTPException(422, "A reversal cannot itself be reversed")
    if payload.voucher_date < original["voucher_date"]:
        raise HTTPException(422, "Reversal date cannot precede original voucher")
    lines = db.execute(text("""
        select account_id,credit as debit,debit as credit from gl_lines
        where company_id=:company and voucher_id=:id order by line_no
    """), {"company": company, "id": voucher_id}).mappings().all()
    voucher = VoucherCreate(**payload.model_dump(), lines=[dict(line) for line in lines])
    existing = db.execute(text("""
        select source_type,source_id from gl_vouchers
        where company_id=:company and reversal_of=:id
    """), {"company": company, "id": voucher_id}).mappings().first()
    if existing and (existing["source_type"], existing["source_id"]) != (payload.source_type, payload.source_id):
        raise HTTPException(409, "Voucher already reversed")
    return _post(db, company, voucher, voucher_id)


def _balances(db, company, end: date, start: date | None = None) -> list[dict]:
    rows = db.execute(text("""
        select a.id,a.code,a.name,a.account_type,a.account_group,
               coalesce(sum(case when v.id is not null then l.debit else 0 end),0) as debit,
               coalesce(sum(case when v.id is not null then l.credit else 0 end),0) as credit
        from gl_accounts a
        left join gl_lines l on l.company_id=a.company_id and l.account_id=a.id
        left join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
             and v.posted and v.voucher_date<=:end
             and (cast(:start as date) is null or v.voucher_date>=cast(:start as date))
        where a.company_id=:company
        group by a.id,a.code,a.name,a.account_type,a.account_group order by a.code,a.id
    """), {"company": company, "start": start, "end": end}).mappings()
    return [dict(row) for row in rows]


def trial_balance(db, company_id, as_of: date) -> dict:
    rows = _balances(db, _scope(db, company_id), as_of)
    return _trial_balance_rows(rows, as_of)


def _report_precision(rows) -> int:
    values = [row[key] for row in rows for key in ("debit", "credit")]
    if not values:
        return 32
    highest = max(value.adjusted() for value in values)
    lowest = min(value.as_tuple().exponent for value in values)
    return max(32, highest - lowest + 1 + len(str(len(values))) + 2)


def _trial_balance_rows(rows, as_of: date) -> dict:
    with localcontext() as context:
        context.prec = max(context.prec, _report_precision(rows))
        items = []
        for row in rows:
            net = row["debit"] - row["credit"]
            items.append({**row, "debit_balance": max(net, ZERO), "credit_balance": max(-net, ZERO)})
        return {"as_of": as_of, "items": items,
                "debit_total": sum((r["debit_balance"] for r in items), ZERO),
                "credit_total": sum((r["credit_balance"] for r in items), ZERO)}


def profit_and_loss(db, company_id, start: date, end: date) -> dict:
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    rows = _balances(db, _scope(db, company_id), end, start)
    return _profit_and_loss_rows(rows, start, end)


def _profit_and_loss_rows(rows, start: date, end: date) -> dict:
    with localcontext() as context:
        context.prec = max(context.prec, _report_precision(rows))
        income = [{"id": r["id"], "code": r["code"], "name": r["name"], "account_group": r.get("account_group"),
                   "amount": r["credit"] - r["debit"]} for r in rows if r["account_type"] == "income"]
        expenses = [{"id": r["id"], "code": r["code"], "name": r["name"], "account_group": r.get("account_group"),
                     "amount": r["debit"] - r["credit"]} for r in rows if r["account_type"] == "expense"]
        income_total = sum((r["amount"] for r in income), ZERO)
        expense_total = sum((r["amount"] for r in expenses), ZERO)
        return {"start": start, "end": end, "income": income, "expenses": expenses,
                "income_total": income_total, "expense_total": expense_total,
                "net_income": income_total - expense_total,
                "group_totals": _group_totals(income + expenses)}


def _group_totals(items) -> dict:
    totals: dict = {}
    for item in items:
        group = item.get("account_group")
        if group:
            totals[group] = totals.get(group, ZERO) + item["amount"]
    return totals


def balance_sheet(db, company_id, as_of: date) -> dict:
    rows = _balances(db, _scope(db, company_id), as_of)
    return _balance_sheet_rows(rows, as_of)


def _balance_sheet_rows(rows, as_of: date) -> dict:
    with localcontext() as context:
        context.prec = max(context.prec, _report_precision(rows))
        groups = {"asset": [], "liability": [], "equity": []}
        retained = ZERO
        for row in rows:
            net = row["debit"] - row["credit"]
            kind = row["account_type"]
            if kind in groups:
                groups[kind].append({"id": row["id"], "code": row["code"], "name": row["name"],
                                     "account_group": row.get("account_group"),
                                     "amount": net if kind == "asset" else -net})
            else:
                retained -= net
        totals = {kind: sum((r["amount"] for r in items), ZERO) for kind, items in groups.items()}
        return {"as_of": as_of, **groups, "asset_total": totals["asset"],
                "liability_total": totals["liability"], "equity_total": totals["equity"],
                "unclosed_earnings": retained,
                "liabilities_and_equity": totals["liability"] + totals["equity"] + retained,
                "group_totals": _group_totals(groups["asset"] + groups["liability"] + groups["equity"])}
