"""Operator-attested store day close vouchers."""

import hashlib
import json
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.general_ledger import VoucherCreate, VoucherReversal
from app.services import books_access, general_ledger
from app.services.period_lock_service import lock_period_for_write


def _scope(db, company_id) -> str:
    context = db.info.get("tenant_context") or {}
    if str(context.get("company_id")) != str(company_id):
        raise HTTPException(403, "Tenant scope required")
    if context.get("role") not in {"owner", "admin", "accountant"}:
        raise HTTPException(403, "Accountant or administrator access is required")
    return str(company_id)


def _hash(payload) -> str:
    value = payload.model_dump(mode="json", exclude={"confirmation"})
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _store(db, company: str, store_id: UUID):
    row = db.execute(text("""select id,code,name from stores
        where company_id=:company and id=:store and is_active for share"""),
        {"company": company, "store": store_id}).mappings().first()
    if not row:
        raise HTTPException(404, "Active store not found in this workspace")
    return dict(row)


def _require_enabled(db, company: str):
    import os

    if os.getenv("TENALI_STORE_DAILY_CLOSE_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Store day close is unavailable")
    # Every company whose books are switched on needs to close its store days.
    books_on = db.execute(text("""select coalesce((to_jsonb(c)->>'cash_gl_active')::boolean,false)
        from companies c where id=:company"""), {"company": company}).scalar()
    if not books_access.allowed(db, "TENALI_STORE_DAILY_CLOSE_COMPANY_IDS", company) and books_on is not True:
        raise HTTPException(403, "Store day close starts once this company's books are switched on "
                            "(Accounting → Setup & checks)")
    if db.execute(text("select to_regclass('public.store_daily_closes') is not null")).scalar_one() is not True:
        raise HTTPException(503, "Store day close migration is not installed")


def create(db, company_id, payload) -> dict:
    company = _scope(db, company_id)
    _require_enabled(db, company)
    lock_period_for_write(db, company, "Store day close")
    store = _store(db, company, payload.store_id)
    source = None
    if payload.source_hash:
        from app.services.store_close_sources import prepare
        source = prepare(db, company, payload)
        if source["source_hash"] != payload.source_hash:
            raise HTTPException(409, "Sales, payments or mappings changed; prepare and review the close again")
        payload = payload.model_copy(update={"lines": source["lines"]})
    elif db.execute(text("""select exists(select 1 from information_schema.columns
        where table_schema='public' and table_name='store_daily_closes' and column_name='source_snapshot')""")).scalar_one():
        raise HTTPException(422, "Prepare a source-reconciled close before posting; operator totals are not accepted")
    digest = _hash(payload)
    db.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key": f"store-day-close:{company}:{store['id']}:{payload.business_date}"})
    active = db.execute(text("""select id,voucher_id,payload_hash from store_daily_closes
        where company_id=:company and store_id=:store and business_date=:day and status='closed'
        for update"""), {"company": company, "store": store["id"], "day": payload.business_date}).mappings().first()
    if active:
        if active["payload_hash"] != digest:
            raise HTTPException(409, "This store day is already closed with different totals")
        return {"id": active["id"], "voucher_id": active["voucher_id"], "replayed": True}

    account_ids = sorted({str(line.account_id) for line in payload.lines})
    rows = db.execute(text("""select id,account_type,is_active from gl_accounts
        where company_id=:company and id=any(cast(:ids as uuid[]))"""),
        {"company": company, "ids": account_ids}).mappings().all()
    if len(rows) != len(account_ids) or any(not row["is_active"] for row in rows):
        raise HTTPException(422, "Every close line must use an active ledger account in this workspace")
    kinds = {str(row["id"]): row["account_type"] for row in rows}
    if source is None and not any(line.debit > 0 and kinds[str(line.account_id)] == "asset" for line in payload.lines):
        raise HTTPException(422, "A store close requires at least one debit to a cash, tender-clearing or receivable asset")
    if source is None and not any(line.credit > 0 and kinds[str(line.account_id)] == "income" for line in payload.lines):
        raise HTTPException(422, "A store close requires at least one credit to a sales income account")

    attempt = db.execute(text("""select coalesce(max(attempt),0)+1 from store_daily_closes
        where company_id=:company and store_id=:store and business_date=:day"""),
        {"company": company, "store": store["id"], "day": payload.business_date}).scalar_one()
    context = db.info["tenant_context"]
    close_id = db.execute(text(f"""insert into store_daily_closes
        (company_id,store_id,business_date,attempt,payload_hash,notes,created_by{',source_snapshot' if source else ''})
        values(:company,:store,:day,:attempt,:hash,:notes,:actor{',cast(:snapshot as jsonb)' if source else ''}) returning id"""),
        {"company": company, "store": store["id"], "day": payload.business_date,
         "attempt": attempt, "hash": digest, "notes": payload.notes,
         "actor": context["user_id"], **({"snapshot": json.dumps(source["snapshot"])} if source else {})}).scalar_one()
    if not payload.lines:
        return {"id": close_id, "voucher_id": None, "replayed": False, "attempt": attempt}
    command = VoucherCreate(
        voucher_date=payload.business_date,
        description=f"Store daily close: {store['code']} {payload.business_date}",
        source_type="store_daily_close",
        source_id=str(close_id),
        lines=payload.lines,
    )
    posted = general_ledger.post_voucher(db, company, command)
    db.execute(text("update store_daily_closes set voucher_id=:voucher where company_id=:company and id=:id"),
               {"voucher": posted["id"], "company": company, "id": close_id})
    return {"id": close_id, "voucher_id": posted["id"], "replayed": posted["replayed"], "attempt": attempt}


def list_closes(db, company_id, start, end) -> dict:
    company = _scope(db, company_id)
    _require_enabled(db, company)
    if start > end:
        raise HTTPException(422, "Start date must not be after end date")
    rows = db.execute(text("""select c.id,c.store_id,s.code as store_code,s.name as store_name,
        c.business_date,c.attempt,c.voucher_id,c.reversal_voucher_id,c.status,c.notes,c.created_by,
        c.reversed_by,c.created_at,c.reversed_at,v.description,
        to_jsonb(c)->'source_snapshot'->'totals' as source_totals
        from store_daily_closes c join stores s on s.company_id=c.company_id and s.id=c.store_id
        left join gl_vouchers v on v.company_id=c.company_id and v.id=c.voucher_id
        where c.company_id=:company and c.business_date between :start and :end
        order by c.business_date desc,c.created_at desc limit 200"""),
        {"company": company, "start": start, "end": end}).mappings().all()
    return {"items": [dict(row) for row in rows]}


def reverse(db, company_id, close_id: UUID, payload) -> dict:
    company = _scope(db, company_id)
    _require_enabled(db, company)
    lock_period_for_write(db, company, "Store close reversal")
    close = db.execute(text("""select id,store_id,business_date,voucher_id,status,reversal_voucher_id
        from store_daily_closes where company_id=:company and id=:id for update"""),
        {"company": company, "id": close_id}).mappings().first()
    if not close:
        raise HTTPException(404, "Store day close not found")
    if close["status"] == "reversed":
        return {"id": close["id"], "reversal_voucher_id": close["reversal_voucher_id"], "replayed": True}
    if payload.voucher_date < close["business_date"]:
        raise HTTPException(422, "A close reversal cannot precede the closed business date")
    result = general_ledger.reverse_voucher(db, company, close["voucher_id"], VoucherReversal(
        voucher_date=payload.voucher_date,
        description=f"Reversed store close {close['store_id']} {close['business_date']}: {payload.reason}",
        source_type="store_daily_close_reversal",
        source_id=str(close["id"]),
    )) if close["voucher_id"] else {"id": None, "replayed": False}
    context = db.info["tenant_context"]
    db.execute(text("""update store_daily_closes set status='reversed',reversal_voucher_id=:voucher,
        reversed_by=:actor,reversed_at=now() where company_id=:company and id=:id and status='closed'"""),
        {"voucher": result["id"], "actor": context["user_id"], "company": company, "id": close_id})
    return {"id": close["id"], "reversal_voucher_id": result["id"], "replayed": result["replayed"]}


def prepare(db, company_id, payload) -> dict:
    company = _scope(db, company_id)
    _require_enabled(db, company)
    lock_period_for_write(db, company, "Preparing store close")
    _store(db, company, payload.store_id)
    from app.services.store_close_sources import prepare as prepare_sources
    result = prepare_sources(db, company, payload)
    return {"source_hash": result["source_hash"], **result["snapshot"]}
