"""Experimental, explicitly allowlisted borrowing GL integration."""
import os
import json
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.schemas.general_ledger import VoucherReversal
from app.services import books_access, cash_gl, general_ledger
from app.services.borrowing_gl_plan import PartyLedgerSelection, plan_borrowing_voucher
from app.services.posting_service import request_hash
from app.services.reviewer_session_proof import authorize_scoped_reviewer


def available() -> bool:
    return cash_gl.available() and os.getenv("TENALI_BORROWING_GL_ENABLED", "").strip().lower() == "true"


def _company(db, company_id) -> str:
    return cash_gl._scope(db, company_id)


def _permitted(db, name, company):
    return books_access.allowed(db, name, company)


def _admin(db, company_id) -> tuple[str, UUID]:
    company = _company(db, company_id)
    identity = db.info.get("tenant_context") or {}
    if identity.get("role") not in {"owner", "admin"}:
        raise HTTPException(403, "Only owners and administrators can configure borrowing GL")
    try:
        reviewer = UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant reviewer identity is required") from None
    if not _permitted(db, "TENALI_BORROWING_GL_TEST_COMPANY_IDS", company):
        raise HTTPException(403, "This company is not on the borrowing GL test-tenant allowlist")
    authorize_scoped_reviewer(db, company, reviewer)
    if not db.execute(text("select borrowing_gl_review_authorized(:company,:reviewer)"),
                      {"company": company, "reviewer": reviewer}).scalar_one():
        raise HTTPException(403, "Only an active tenant owner or administrator can configure borrowing GL")
    return company, reviewer


def _require_available():
    if not available():
        raise HTTPException(404, "Borrowing GL is unavailable")


def active(db, company_id) -> bool:
    if not available():
        return False
    company = _company(db, company_id)
    enabled = bool(db.execute(text("select borrowing_gl_active from companies where id=:company for share"),
                              {"company": company}).scalar_one())
    if enabled and not all(_permitted(db, name, company) for name in
                           ("TENALI_BORROWING_GL_TEST_COMPANY_IDS", "TENALI_CASH_GL_TEST_COMPANY_IDS")):
        raise HTTPException(503, "Borrowing GL is active but this tenant is not currently test-allowlisted")
    return enabled


def locked_active(db, company_id) -> bool:
    if not available():
        return False
    company = _company(db, company_id)
    general_ledger.lock_ledger_period(db, company)
    return active(db, company)


def was_activated(db, company_id) -> bool:
    # This remains safe on pre-078 schemas and never accesses a new table.
    company = _company(db, company_id)
    return bool(db.execute(text("""select coalesce((to_jsonb(c)->>'borrowing_gl_active')::boolean,false)
        from companies c where id=:company"""), {"company": company}).scalar_one())


def status(db, company_id):
    _require_available()
    company, _ = _admin(db, company_id)
    enabled = db.execute(text("select borrowing_gl_active from companies where id=:company"),
                         {"company": company}).scalar_one()
    rows = db.execute(text("""select party_id,side,ledger_account_id,review_id,approved_by,created_at
        from borrowing_gl_mappings where company_id=:company order by party_id,side"""),
        {"company": company}).mappings().all()
    return {"active": bool(enabled), "mappings": [dict(row) for row in rows]}


def add_mapping(db, company_id, review_id):
    _require_available()
    company, reviewer = _admin(db, company_id)
    general_ledger.lock_ledger_period(db, company)
    review = db.execute(text("""select id,party_id,side,ledger_account_id from borrowing_gl_reviews
        where company_id=:company and id=:id"""),
        {"company": company, "id": review_id}).mappings().first()
    if not review:
        raise HTTPException(404, "Borrowing GL review not found")
    try:
        with db.begin_nested():
            return dict(db.execute(text("""insert into borrowing_gl_mappings
                (company_id,party_id,side,ledger_account_id,review_id,approved_by)
                values(:company,:party,:side,:ledger,:review,:reviewer)
                returning party_id,side,ledger_account_id,review_id,approved_by,created_at"""),
                {"company": company, "party": review["party_id"], "side": review["side"],
                 "ledger": review["ledger_account_id"], "review": review_id, "reviewer": reviewer}).mappings().one())
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) in {"23505", "23514", "23503"}:
            raise HTTPException(422, "Mapping must be a current, unused review with no conflicting mapping") from None
        raise


def activate(db, company_id, confirmation):
    _require_available()
    company, reviewer = _admin(db, company_id)
    if confirmation not in cash_gl.BOOKS_ON_CONFIRMATIONS:
        raise HTTPException(422, f"Type {cash_gl.BOOKS_ON_CONFIRMATION} to put loans into the books")
    general_ledger.lock_ledger_period(db, company)
    enabled = db.execute(text("select borrowing_gl_active from companies where id=:company for update"),
                         {"company": company}).scalar_one()
    if enabled:
        return {"active": True}
    try:
        with db.begin_nested():
            db.execute(text("insert into borrowing_gl_activation(company_id,approved_by) values(:company,:reviewer)"),
                       {"company": company, "reviewer": reviewer})
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23514":
            message = getattr(getattr(exc.orig, "diag", None), "message_primary", "")
            if "not database-allowlisted" in message:
                raise HTTPException(403, "Loans cannot be put into the books for this company yet. Ask Tenali support to allow it.") from None
            raise HTTPException(422, "Loans can only be put into the books before any loan is recorded, "
                                "and every money account and lender/borrower must already be linked to a ledger") from None
        raise
    return {"active": True}


def post(db, company_id, borrowing, transaction_id):
    company = _company(db, company_id)
    row = db.execute(text("""select m.party_id,m.side,m.ledger_account_id,
        g.company_id,g.account_type,g.is_active from borrowing_gl_mappings m
        join gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
        where m.company_id=:company and m.party_id=:party and m.side=:side for share of g"""),
        {"company": company, "party": borrowing["party_id"],
         "side": "liability" if borrowing["direction"] in {"borrow", "repay"} else "asset"}).mappings().first()
    if not row:
        raise HTTPException(422, "An approved party ledger mapping is required")
    cash = cash_gl._load_account(db, company, borrowing["account_id"])
    ledger = cash_gl._load_ledger(db, company, row["ledger_account_id"])
    selection = PartyLedgerSelection(row["company_id"], row["party_id"], row["side"], ledger)
    try:
        voucher = plan_borrowing_voucher(
            company_id=UUID(company), party_id=borrowing["party_id"], source_id=transaction_id,
            direction=borrowing["direction"], voucher_date=borrowing["transaction_date"],
            description=f"Borrowing transaction {transaction_id}", amount=borrowing["amount"],
            cash_account=cash, selection=selection)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    result = general_ledger.post_voucher(db, company, voucher)
    db.execute(text("""update account_transactions set cash_gl_voucher_id=:voucher
        where company_id=:company and id=:transaction"""),
        {"company": company, "transaction": transaction_id, "voucher": result["id"]})


def finish(db, company_id, payload, response):
    encoded = jsonable_encoder(response, custom_encoder={Decimal: str})
    db.execute(text("""insert into posting_requests(company_id,operation,request_key,payload_hash,response)
        values(:company,'borrowing_gl',:key,:hash,cast(:response as jsonb))"""),
        {"company": _company(db, company_id), "key": payload.idempotency_key,
         "hash": request_hash(payload), "response": json.dumps(encoded)})


def reverse(db, company_id, original, reversal):
    company = _company(db, company_id)
    voucher_id = db.execute(text("""select cash_gl_voucher_id from account_transactions
        where company_id=:company and id=:id"""), {"company": company, "id": original["id"]}).scalar_one()
    if original["source_type"] != "borrowing" or not voucher_id:
        raise HTTPException(422, "Only a linked borrowing can be reversed through borrowing GL")
    result = general_ledger.reverse_voucher(db, company, voucher_id, VoucherReversal(
        voucher_date=reversal["transaction_date"], description=reversal["description"],
        source_type="account_transaction", source_id=str(reversal["id"])))
    db.execute(text("""update account_transactions set cash_gl_voucher_id=:voucher
        where company_id=:company and id=:transaction"""),
        {"company": company, "transaction": reversal["id"], "voucher": result["id"]})
