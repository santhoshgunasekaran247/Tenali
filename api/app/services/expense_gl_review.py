"""Explicit expense reviews and restricted test-tenant zero-tax postings."""
import os
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services import books_access, cash_gl, general_ledger
from app.services.posting_service import request_hash
from app.services.reviewer_session_proof import authorize_scoped_reviewer


def _authorize(db):
    if not cash_gl.available() or os.getenv("TENALI_EXPENSE_GL_REVIEW_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Expense GL review is unavailable")
    identity = db.info.get("tenant_context") or {}
    if identity.get("role") not in {"owner", "admin"}:
        raise HTTPException(403, "Only owners and administrators can review expense GL")
    try:
        company, actor = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    for name in ("TENALI_CASH_GL_TEST_COMPANY_IDS", "TENALI_EXPENSE_GL_TEST_COMPANY_IDS"):
        if not books_access.allowed(db, name, company):
            raise HTTPException(403, "Tenant is not allowlisted for expense review")
    authorize_scoped_reviewer(db, company, actor)
    authorized = db.execute(text("""select borrowing_gl_review_authorized(:company,:actor)
        and expense_gl_test_authorized(:company)"""), {"company": company, "actor": actor}).scalar_one()
    if not authorized:
        raise HTTPException(403, "Tenant owner/admin and database test allowlist are required")
    return company, actor


def _write(db, statement, params):
    try:
        with db.begin_nested():
            return dict(db.execute(text(statement), params).mappings().one())
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) in {"23505", "23514", "23503"}:
            raise HTTPException(422, "Review requires a current, unused tenant expense ledger not assigned to an active purchase policy, and explicit mappings") from None
        raise


def _posting_available(db, company):
    if os.getenv("TENALI_EXPENSE_GL_ENABLED", "").strip().lower() != "true":
        return False
    if db.execute(text("select to_regclass('expense_gl_postings')")).scalar_one() is None:
        raise HTTPException(503, "Expense GL posting requires migration 081")
    return cash_gl.active(db, company)


def status(db):
    company, _ = _authorize(db)
    reviews = db.execute(text("""select id,category,ledger_account_id,reviewed_by,notes,created_at
        from expense_gl_category_reviews where company_id=:company order by created_at,id"""),
        {"company": company}).mappings().all()
    approvals = db.execute(text("""select category,ledger_account_id,review_id,approved_by,created_at
        from expense_gl_category_approvals where company_id=:company order by category"""),
        {"company": company}).mappings().all()
    return {"posting_available": _posting_available(db, company), "category_reviews": [dict(row) for row in reviews],
            "category_approvals": [dict(row) for row in approvals]}


def list_drafts(db, limit, before=None):
    company, _ = _authorize(db)
    if before is not None:
        exists = db.execute(text("""select 1 from expense_gl_draft_reviews
            where company_id=:company and id=:id"""), {"company": company, "id": before}).scalar()
        if not exists:
            raise HTTPException(404, "Expense draft cursor not found")
    posting_table = db.execute(text("select to_regclass('expense_gl_postings')")).scalar_one() is not None
    fields = ("p.transaction_id,t.cash_gl_voucher_id as voucher_id,"
              "exists(select 1 from account_transactions r where r.company_id=p.company_id "
              "and r.reversal_of_transaction_id=p.transaction_id) as reversed"
              if posting_table else
              "null::uuid as transaction_id,null::uuid as voucher_id,false as reversed")
    joins = ("""left join expense_gl_postings p on p.company_id=d.company_id and p.draft_id=d.id
                left join account_transactions t on t.company_id=p.company_id and t.id=p.transaction_id"""
             if posting_table else "")
    rows = db.execute(text(f"""
        select d.id,d.category,d.account_id,d.amount,d.expense_date,d.description,
               d.reviewed_by,d.created_at,{fields}
        from expense_gl_draft_reviews d {joins}
        where d.company_id=:company and (
          cast(:before as uuid) is null or (d.created_at,d.id) <
            (select created_at,id from expense_gl_draft_reviews
             where company_id=:company and id=cast(:before as uuid)))
        order by d.created_at desc,d.id desc limit :count
    """), {"company": company, "before": before, "count": limit + 1}).mappings().all()
    has_more = len(rows) > limit
    items = [dict(row) for row in rows[:limit]]
    for row in items:
        row["amount"] = str(row["amount"])
    return {"items": items, "next_cursor": str(items[-1]["id"]) if has_more else None}


def review_category(db, payload):
    company, actor = _authorize(db)
    row = _write(db, """insert into expense_gl_category_reviews
        (company_id,category,ledger_account_id,reviewed_by,notes)
        values(:company,:category,:ledger,:actor,:notes)
        returning id,category,ledger_account_id,reviewed_by,notes,created_at""",
        {"company": company, "actor": actor, "category": payload.category,
         "ledger": payload.ledger_account_id, "notes": payload.notes})
    return {"state": "review_only", **row}


def approve_category(db, review_id):
    company, actor = _authorize(db)
    review = db.execute(text("""select category,ledger_account_id from expense_gl_category_reviews
        where company_id=:company and id=:id"""), {"company": company, "id": review_id}).mappings().first()
    if not review:
        raise HTTPException(404, "Expense category review not found")
    row = _write(db, """insert into expense_gl_category_approvals
        (company_id,category,ledger_account_id,review_id,approved_by)
        values(:company,:category,:ledger,:review,:actor)
        returning category,ledger_account_id,review_id,approved_by,created_at""",
        {"company": company, "actor": actor, "category": review["category"],
         "ledger": review["ledger_account_id"], "review": review_id})
    return {"state": "review_only", **row}


def review_draft(db, payload):
    company, actor = _authorize(db)
    general_ledger.lock_ledger_period(db, str(company))
    digest = request_hash(payload)
    prior = db.execute(text("""select id,category,account_id,amount,expense_date,description,
        zero_tax_confirmation,request_key,request_hash,reviewed_by,created_at
        from expense_gl_draft_reviews where company_id=:company and request_key=:key"""),
        {"company": company, "key": payload.idempotency_key}).mappings().first()
    if prior:
        if prior["request_hash"] != digest:
            raise HTTPException(409, "This draft key was already used with different values")
        row = dict(prior)
    else:
        row = _write(db, """insert into expense_gl_draft_reviews
            (company_id,category,account_id,amount,expense_date,description,zero_tax_confirmation,
             request_key,request_hash,reviewed_by)
            values(:company,:category,:account,:amount,:day,:description,:tax,:key,:hash,:actor)
            returning id,category,account_id,amount,expense_date,description,
                zero_tax_confirmation,request_key,request_hash,reviewed_by,created_at""",
            {"company": company, "actor": actor, "category": payload.category, "account": payload.account_id,
             "amount": payload.amount, "day": payload.expense_date, "description": payload.description,
             "tax": payload.zero_tax_confirmation, "key": payload.idempotency_key, "hash": digest})
    row.pop("request_hash")
    row["amount"] = str(row["amount"])
    return {"state": "review_only", "posting_available": _posting_available(db, company), **row}


def post_draft(db, draft_id):
    if os.getenv("TENALI_EXPENSE_GL_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Expense GL posting is unavailable")
    company, actor = _authorize(db)
    if db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, "Expense posting requires read committed isolation")
    general_ledger.lock_ledger_period(db, str(company))
    if not _posting_available(db, company):
        raise HTTPException(422, "Expense posting requires an active cash ledger")
    prior = db.execute(text("""
        select p.draft_id,p.transaction_id,t.cash_gl_voucher_id as voucher_id
        from expense_gl_postings p join account_transactions t
          on t.company_id=p.company_id and t.id=p.transaction_id
        where p.company_id=:company and p.draft_id=:draft
    """), {"company": company, "draft": draft_id}).mappings().first()
    if prior:
        return {**dict(prior), "replayed": True}
    draft = db.execute(text("""
        select d.id,d.category,d.account_id,d.amount,d.expense_date,d.description,a.ledger_account_id
        from expense_gl_draft_reviews d
        join expense_gl_category_approvals a on a.company_id=d.company_id and a.category=d.category
        join gl_accounts g on g.company_id=a.company_id and g.id=a.ledger_account_id
        join accounts cash on cash.company_id=d.company_id and cash.id=d.account_id
        join cash_gl_mappings m on m.company_id=d.company_id and m.account_id=d.account_id
        where d.company_id=:company and d.id=:draft and d.zero_tax_confirmation='ZERO TAX'
          and g.is_active and g.account_type='expense'
          and cash.is_active and cash.party_id is null
          and cash.account_type in ('cash','bank') and cash.opening_balance=0
        for share of g,cash
    """), {"company": company, "draft": draft_id}).mappings().first()
    if not draft:
        raise HTTPException(422, "Expense needs a reviewed draft, active expense ledger and company-owned cash/bank account")
    from app.schemas.accounts import AccountTransactionCreate
    from app.services.accounts_service import AccountsService

    transaction = AccountsService(db).create_transaction(str(company), AccountTransactionCreate(
        from_account_id=draft["account_id"], counterpart_ledger_account_id=draft["ledger_account_id"],
        amount=draft["amount"], transaction_date=draft["expense_date"],
        category="business_expense", description=draft["description"],
    ), commit=False, reviewed_expense=True)
    db.execute(text("""insert into expense_gl_postings(company_id,draft_id,transaction_id,posted_by)
        values(:company,:draft,:transaction,:actor)"""),
        {"company": company, "draft": draft_id, "transaction": transaction["id"], "actor": actor})
    voucher_id = db.execute(text("""select cash_gl_voucher_id from account_transactions
        where company_id=:company and id=:transaction"""),
        {"company": company, "transaction": transaction["id"]}).scalar_one()
    return {"draft_id": draft["id"], "transaction_id": transaction["id"],
            "voucher_id": voucher_id, "replayed": False}


def record_business_expense(db, payload):
    """Post a store expense under cash GL through an approved category, draft and posting."""
    from app.api.routes.expense_gl_review import DraftReviewInput

    if not payload.idempotency_key:
        raise HTTPException(422, "An idempotency key is required for ledger-posted store expenses")
    if payload.reference or payload.related_party_id or payload.attachments:
        raise HTTPException(422, "Ledger-posted store expenses cannot carry a reference, party or attachments; "
                                 "record vendor bills from Purchases")
    company, _ = _authorize(db)
    category = db.execute(text("""select category from expense_gl_category_approvals
        where company_id=:company and ledger_account_id=:ledger"""),
        {"company": company, "ledger": payload.expense_ledger_account_id}).scalar()
    if category is None:
        raise HTTPException(422, "Approve this expense ledger in Expense review before paying from it")
    draft = review_draft(db, DraftReviewInput(
        category=category, account_id=payload.from_account_id, amount=payload.amount,
        expense_date=payload.transaction_date or db.execute(text("select current_date")).scalar_one(),
        description=(payload.notes or f"{category} expense").strip()[:500],
        zero_tax_confirmation="ZERO TAX", idempotency_key=payload.idempotency_key))
    posted = post_draft(db, draft["id"])
    transaction = db.execute(text("""
        select t.id,t.company_id,t.from_account_id,a.nickname as from_account_name,t.to_account_id,
               t.amount,t.payment_mode,t.reference,t.category,t.description,t.transaction_date,
               t.source_type,t.source_id,t.reversal_of_transaction_id,t.created_at
        from account_transactions t join accounts a on a.company_id=t.company_id and a.id=t.from_account_id
        where t.company_id=:company and t.id=:id
    """), {"company": company, "id": posted["transaction_id"]}).mappings().one()
    return {"account_transaction": dict(transaction), "borrowing_id": None}
