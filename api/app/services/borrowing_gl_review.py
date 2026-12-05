"""Review-only borrowing ledger selections; these records do not activate posting."""
import os
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.reviewer_session_proof import authorize_scoped_reviewer


def _authorize(db):
    if os.getenv("TENALI_BORROWING_GL_REVIEW_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise HTTPException(404, "Borrowing ledger review is unavailable")
    identity = db.info.get("tenant_context") or {}
    if identity.get("role") not in {"owner", "admin"}:
        raise HTTPException(403, "Only a tenant owner or administrator may review borrowing ledgers")
    try:
        company, reviewer = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    authorize_scoped_reviewer(db, company, reviewer)
    if not db.execute(text("select borrowing_gl_review_authorized(:company,:reviewer)"),
                      {"company": company, "reviewer": reviewer}).scalar_one():
        raise HTTPException(403, "Only an active tenant owner or administrator may review borrowing ledgers")
    return company, reviewer


def record_review(db, party_id: UUID, ledger_account_id: UUID, side: str, notes: str):
    company, reviewer = _authorize(db)
    if side not in {"asset", "liability"}:
        raise HTTPException(422, "Select asset or liability explicitly")
    if not isinstance(notes, str) or not 1 <= len(notes.strip()) <= 1000:
        raise HTTPException(422, "Review notes are required")
    try:
        with db.begin_nested():
            return dict(db.execute(text("""insert into borrowing_gl_reviews
                (company_id,party_id,ledger_account_id,side,reviewed_by,notes)
                values(:company,:party,:ledger,:side,:reviewer,:notes)
                returning id,company_id,party_id,ledger_account_id,side,reviewed_by,notes,state,created_at"""),
                {"company": company, "party": party_id, "ledger": ledger_account_id,
                 "side": side, "reviewer": reviewer, "notes": notes.strip()}).mappings().one())
    except DBAPIError as exc:
        if getattr(getattr(exc.orig, "diag", None), "message_primary", "") == (
            "Borrowing ledger review requires the current tenant owner or administrator"
        ):
            raise HTTPException(403, "Only a tenant owner or administrator may review borrowing ledgers") from None
        if getattr(exc.orig, "sqlstate", None) in {"23514", "23503"}:
            raise HTTPException(422, "Review requires an active tenant party and matching unused ledger, "
                                "with no existing borrowing history or cash mapping") from None
        raise


def list_reviews(db):
    company, _ = _authorize(db)
    return [dict(row) for row in db.execute(text("""select id,company_id,party_id,ledger_account_id,
        side,reviewed_by,notes,state,created_at from borrowing_gl_reviews
        where company_id=:company order by created_at desc,id limit 100"""),
        {"company": company}).mappings().all()]
