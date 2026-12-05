"""Bind an authenticated reviewer to the current database transaction.

The API has already authenticated the session and resolved the tenant role
before a request reaches these helpers. Database gates confirm the reviewer is
the transaction's actor in the current tenant and hold an owner/admin role.
"""
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text


class ReviewerProofUnavailable(RuntimeError):
    pass


def _matches_context(connection, company_id, user_id):
    try:
        company, user = UUID(str(company_id)), UUID(str(user_id))
    except (ValueError, TypeError, AttributeError):
        return False
    if not connection.in_transaction():
        raise ReviewerProofUnavailable("Reviewer binding requires an open transaction")
    try:
        current_company, actor = connection.execute(text("""select
            nullif(current_setting('app.tenant_id',true),''),
            nullif(current_setting('app.actor_user_id',true),'')""")).one()
    except Exception:
        raise ReviewerProofUnavailable("Reviewer binding unavailable") from None
    try:
        return UUID(current_company) == company and UUID(actor) == user
    except (ValueError, TypeError):
        return False


def verify_reviewer_session(connection, company_id, user_id, cookie=None):
    return _matches_context(connection, company_id, user_id)


def bind_reviewer_session(connection, company_id, user_id, cookie=None):
    return _matches_context(connection, company_id, user_id)


def authorize_scoped_reviewer(db, company_id, user_id):
    """Serialize with period locks and confirm the reviewer is this transaction's actor."""
    if not db.info.get("reviewer_proof_required"):
        return
    db.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key": f"gl-period:{company_id}"})
    if not bind_reviewer_session(db.connection(), company_id, user_id):
        raise HTTPException(401, "Your session has expired. Please sign in again.")
