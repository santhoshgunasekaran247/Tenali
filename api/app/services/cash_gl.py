"""Opt-in manual cash posting. Callers own the SQLAlchemy transaction."""
from __future__ import annotations

import os
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.general_ledger import VoucherReversal
from app.services import books_access, general_ledger
from app.services.access import check_module
from app.services.manual_cash_posting_plan import LedgerAccount, MappedAccount, plan_manual_cash_voucher

BOOKS_ON_CONFIRMATION = "SWITCH ON THE BOOKS"
# The older phrase is still accepted so existing API callers keep working.
BOOKS_ON_CONFIRMATIONS = {BOOKS_ON_CONFIRMATION, "NEW TEST TENANT"}


def available() -> bool:
    return all(os.getenv(name, "").strip().lower() == "true" for name in
               ("TENALI_GENERAL_LEDGER_ENABLED", "TENALI_CASH_GL_ENABLED"))


def _scope(db, company_id) -> str:
    context = db.info.get("tenant_context") or {}
    if not context.get("company_id") or not company_id or str(context["company_id"]) != str(company_id):
        raise HTTPException(403, "Tenant scope required")
    return str(company_id)


def active(db, company_id) -> bool:
    # Do not query migration 073 columns or tables when the deployment is off.
    if not available():
        return False
    company = _scope(db, company_id)
    return bool(db.execute(text("select cash_gl_active from companies where id=:company for share"),
                           {"company": company}).scalar_one())


def locked_active(db, company_id) -> bool:
    if not available():
        return False
    company = _scope(db, company_id)
    general_ledger.lock_ledger_period(db, company)
    return active(db, company)


def _admin(db, company_id) -> str:
    company = _scope(db, company_id)
    if (db.info.get("tenant_context") or {}).get("role") not in {"owner", "admin"}:
        raise HTTPException(403, "Only owners and administrators can configure cash ledger posting")
    return company


def _require_available():
    if not available():
        raise HTTPException(404, "Cash ledger posting is not available")


def status(db, company_id) -> dict:
    _require_available()
    company = _admin(db, company_id)
    enabled = db.execute(text("select cash_gl_active from companies where id=:company"),
                         {"company": company}).scalar_one()
    rows = db.execute(text("""
        select m.account_id,m.ledger_account_id,a.nickname,g.code,g.name
        from cash_gl_mappings m join accounts a on a.company_id=m.company_id and a.id=m.account_id
        join gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
        where m.company_id=:company order by a.nickname,a.id
    """), {"company": company}).mappings().all()
    return {"active": bool(enabled), "mappings": [dict(row) for row in rows]}


def activation_status(db, company_id) -> dict:
    _require_available()
    company = _scope(db, company_id)
    identity = db.info["tenant_context"]
    if identity.get("role") not in {"owner", "admin", "staff", "viewer"}:
        raise HTTPException(403, "Workspace accounts access is required")
    check_module(identity, "/accounts")
    enabled = db.execute(text("select cash_gl_active from companies where id=:company"),
                         {"company": company}).scalar_one()
    return {"active": bool(enabled)}


def counterparts(db, company_id) -> dict:
    state = activation_status(db, company_id)
    if db.info["tenant_context"]["role"] == "viewer":
        raise HTTPException(403, "Posting access is required to select a counterpart")
    if not state["active"]:
        return {"items": []}
    company = _scope(db, company_id)
    reserved_filter = ""
    if _borrowing_active(db, company):
        reserved_filter = """and not exists(select 1 from borrowing_gl_mappings b
                            where b.company_id=g.company_id and b.ledger_account_id=g.id)"""
    if general_ledger.expense_reservations_available(db):
        reserved_filter += " and not expense_gl_ledger_reserved(g.company_id,g.id)"
    rows = db.execute(text(f"""
        select g.id,g.code,g.name,g.account_type from gl_accounts g
        where g.company_id=:company and g.is_active
          and not exists(select 1 from cash_gl_mappings m
                         where m.company_id=g.company_id and m.ledger_account_id=g.id)
          {reserved_filter}
        order by g.code,g.id
    """), {"company": company}).mappings().all()
    return {"items": [{key: row[key] for key in ("id", "code", "name", "account_type")} for row in rows]}


def _load_ledger(db, company: str, account_id) -> LedgerAccount:
    row = db.execute(text("""
        select id,company_id,account_type,is_active from gl_accounts
        where company_id=:company and id=:id for share
    """), {"company": company, "id": account_id}).mappings().first()
    if not row:
        raise HTTPException(422, "Ledger account not found in this workspace")
    return LedgerAccount(**dict(row))


def _load_account(db, company: str, account_id) -> MappedAccount:
    row = db.execute(text("""
        select a.id,a.company_id,a.account_type,a.is_active,a.party_id,a.opening_balance,
               m.ledger_account_id
        from accounts a left join cash_gl_mappings m on m.company_id=a.company_id and m.account_id=a.id
        where a.company_id=:company and a.id=:id for share of a
    """), {"company": company, "id": account_id}).mappings().first()
    if not row or not row["ledger_account_id"]:
        raise HTTPException(422, "Account is missing a cash ledger mapping")
    if row["opening_balance"] != 0:
        raise HTTPException(422, "Mapped accounts must have zero operational opening balance")
    mapping = db.execute(text("""
        select ledger_account_id from cash_gl_mappings
        where company_id=:company and account_id=:id for share
    """), {"company": company, "id": account_id}).scalar_one()
    return MappedAccount(id=row["id"], company_id=row["company_id"], account_type=row["account_type"],
                         is_active=row["is_active"], party_id=row["party_id"],
                         ledger=_load_ledger(db, company, mapping))


def set_mapping(db, company_id, account_id: UUID, ledger_id: UUID) -> dict:
    _require_available()
    company = _admin(db, company_id)
    general_ledger.lock_ledger_period(db, company)
    borrowing_active = _borrowing_active(db, company)
    row = db.execute(text("""
        select id,company_id,account_type,is_active,party_id,opening_balance from accounts
        where company_id=:company and id=:id for share
    """), {"company": company, "id": account_id}).mappings().first()
    if not row:
        raise HTTPException(404, "Account not found in this workspace")
    ledger = _load_ledger(db, company, ledger_id)
    if (not row["is_active"] or row["party_id"] is not None
            or row["account_type"] not in {"cash", "bank"} or row["opening_balance"] != 0):
        raise HTTPException(422, "Only active non-party cash/bank accounts with zero opening balance can be mapped")
    if not ledger.is_active or ledger.account_type != "asset":
        raise HTTPException(422, "Choose an active asset ledger account")
    current = db.execute(text("""
        select ledger_account_id from cash_gl_mappings
        where company_id=:company and account_id=:account for update
    """), {"company": company, "account": account_id}).scalar_one_or_none()
    if borrowing_active and current is not None:
        if current == ledger_id:
            return {"account_id": account_id, "ledger_account_id": ledger_id}
        raise HTTPException(409, "Existing cash mappings are frozen after borrowing ledger activation")
    if current != ledger_id:
        used = db.execute(text("""
            select exists(select 1 from cash_gl_mappings where company_id=:company
                          and ledger_account_id=:ledger and account_id<>:account)
                or exists(select 1 from borrowing_gl_mappings where company_id=:company
                          and ledger_account_id=:ledger)
                or exists(select 1 from gl_lines l join gl_vouchers v
                          on v.company_id=l.company_id and v.id=l.voucher_id
                          where l.company_id=:company and l.account_id=:ledger and v.posted)
                or exists(select 1 from account_transactions where company_id=:company
                          and (from_account_id=:account or to_account_id=:account))
        """), {"company": company, "account": account_id, "ledger": ledger_id}).scalar()
        if used:
            raise HTTPException(422, "Choose an unused ledger; account mappings cannot change after activity")
    db.execute(text("""
        insert into cash_gl_mappings(company_id,account_id,ledger_account_id)
        values(:company,:account,:ledger)
        on conflict(company_id,account_id) do update set ledger_account_id=excluded.ledger_account_id
    """), {"company": company, "account": account_id, "ledger": ledger_id})
    return {"account_id": account_id, "ledger_account_id": ledger_id}


def activate(db, company_id, confirmation: str) -> dict:
    _require_available()
    company = _admin(db, company_id)
    if confirmation not in BOOKS_ON_CONFIRMATIONS:
        raise HTTPException(422, f"Type {BOOKS_ON_CONFIRMATION} to switch on the books")
    if not books_access.allowed(db, "TENALI_CASH_GL_TEST_COMPANY_IDS", company):
        raise HTTPException(403, "The books cannot be switched on for this company yet. Ask Tenali support to allow it.")
    general_ledger.lock_ledger_period(db, company)
    row = db.execute(text("select cash_gl_active from companies where id=:company for update"),
                     {"company": company}).scalar_one()
    if row:
        return {"active": True}
    history_query = text("""
        select exists(select 1 from account_transactions where company_id=:company)
            or exists(select 1 from invoices where company_id=:company)
            or exists(select 1 from purchases where company_id=:company)
            or exists(select 1 from stock_movements where company_id=:company)
            or exists(select 1 from stock_balances where company_id=:company and quantity<>0)
            or exists(select 1 from borrowings where company_id=:company)
            or exists(select 1 from receivables where company_id=:company)
            or exists(select 1 from settlements where company_id=:company)
            or exists(select 1 from expenses where company_id=:company)
            or exists(select 1 from salary_transactions where company_id=:company)
            or exists(select 1 from shop_orders where company_id=:company)
            or exists(select 1 from accounts where company_id=:company and opening_balance<>0)
            or exists(select 1 from gl_vouchers where company_id=:company
                      and id is distinct from cast(:opening as uuid))
            or exists(select 1 from gl_lines l join cash_gl_mappings m
                      on m.company_id=l.company_id and m.ledger_account_id=l.account_id
                      where l.company_id=:company and l.voucher_id=cast(:opening as uuid))
    """)
    history = db.execute(history_query, {"company": company, "opening": None}).scalar()
    # A company carried in through "start the books from today" already has its history fenced off.
    if history and db.execute(text("""select (to_jsonb(c)->>'books_started_at') is not null
            from companies c where id=:company"""), {"company": company}).scalar_one():
        history = False
    if history and db.execute(text(
        "select to_regprocedure('public.test_cash_opening_voucher(uuid)') is not null"
    )).scalar_one():
        opening = db.execute(text("select public.test_cash_opening_voucher(:company)"),
                             {"company": company}).scalar_one_or_none()
        if opening is not None:
            history = db.execute(history_query, {"company": company, "opening": opening}).scalar()
    if history:
        raise HTTPException(422, "The books can only be switched on before this company records any sale, "
                            "purchase, stock, money entry or opening balance")
    db.execute(text("update companies set cash_gl_active=true where id=:company"), {"company": company})
    return {"active": True}


def _borrowing_active(db, company):
    return bool(db.execute(text("""select coalesce((to_jsonb(c)->>'borrowing_gl_active')::boolean,false)
        from companies c where id=:company"""), {"company": company}).scalar_one())


def _counterpart(db, company, account_id, *, reviewed_expense=False):
    if account_id is None:
        return None
    ledger = _load_ledger(db, company, account_id)
    if db.execute(text("""
        select 1 from cash_gl_mappings where company_id=:company and ledger_account_id=:id limit 1
    """), {"company": company, "id": account_id}).scalar():
        raise HTTPException(422, "Use a transfer instead of a mapped cash or bank ledger as counterpart")
    if _borrowing_active(db, company) and db.execute(text("""
        select 1 from borrowing_gl_mappings where company_id=:company and ledger_account_id=:id limit 1
    """), {"company": company, "id": account_id}).scalar():
        raise HTTPException(422, "This ledger is reserved for its mapped borrowing or lending party")
    if not reviewed_expense and general_ledger.has_reserved_expense_ledger(db, company, [account_id]):
        raise HTTPException(422, "This ledger is reserved for reviewed expenses")
    return ledger


def preview(db, company_id, payload) -> dict:
    company = _scope(db, company_id)
    source = _load_account(db, company, payload.from_account_id) if payload.from_account_id else None
    destination = _load_account(db, company, payload.to_account_id) if payload.to_account_id else None
    counterpart = _counterpart(db, company, payload.counterpart_ledger_account_id)
    try:
        voucher = plan_manual_cash_voucher(
            company_id=UUID(company), source_id=UUID(int=0), voucher_date=payload.transaction_date,
            description=payload.description or "Account transaction", amount=payload.amount,
            from_account=source, to_account=destination, counterpart=counterpart)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"debit_ledger_account_id": str(voucher.lines[0].account_id),
            "credit_ledger_account_id": str(voucher.lines[1].account_id)}


def post(db, company_id, transaction, counterpart_id, *, reviewed_expense=False) -> None:
    company = _scope(db, company_id)
    source = _load_account(db, company, transaction["from_account_id"]) if transaction["from_account_id"] else None
    destination = _load_account(db, company, transaction["to_account_id"]) if transaction["to_account_id"] else None
    counterpart = _counterpart(db, company, counterpart_id, reviewed_expense=reviewed_expense)
    try:
        voucher = plan_manual_cash_voucher(
            company_id=UUID(company), source_id=transaction["id"], voucher_date=transaction["transaction_date"],
            description=transaction["description"] or f"Account transaction {transaction['id']}",
            amount=transaction["amount"], from_account=source, to_account=destination, counterpart=counterpart)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    result = general_ledger.post_voucher(db, company, voucher)
    db.execute(text("update account_transactions set cash_gl_voucher_id=:voucher where company_id=:company and id=:id"),
               {"company": company, "id": transaction["id"], "voucher": result["id"]})


def reverse(db, company_id, original, reversal) -> None:
    company = _scope(db, company_id)
    voucher_id = db.execute(text("""
        select cash_gl_voucher_id from account_transactions where company_id=:company and id=:id
    """), {"company": company, "id": original["id"]}).scalar_one()
    if not voucher_id or original["source_type"] is not None:
        raise HTTPException(422, "Only linked manual transactions can be reversed while cash ledger is active")
    try:
        payload = VoucherReversal(voucher_date=reversal["transaction_date"],
                                  description=reversal["description"] or f"Reversal of transaction {original['id']}",
                                  source_type="account_transaction", source_id=str(reversal["id"]))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    result = general_ledger.reverse_voucher(db, company, voucher_id, payload)
    db.execute(text("update account_transactions set cash_gl_voucher_id=:voucher where company_id=:company and id=:id"),
               {"company": company, "id": reversal["id"], "voucher": result["id"]})
