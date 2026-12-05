from __future__ import annotations

import os

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from fastapi import HTTPException, Request

from app.core.protected_database import protect_database_parameters
load_dotenv(override=True)

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set")

_protected_parameters = os.getenv("TENALI_PROTECTED_DATABASE_PARAMETERS", "false").strip().lower()
if _protected_parameters not in {"true", "false"}:
    raise RuntimeError("TENALI_PROTECTED_DATABASE_PARAMETERS must be true or false")

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    hide_parameters=_protected_parameters == "true",
)

if _protected_parameters == "true":
    protect_database_parameters(engine)

# Posting functions compare business dates with current_date; it must be the shop's local date, not UTC.
BUSINESS_TIMEZONE = os.getenv("TENALI_BUSINESS_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"


@event.listens_for(engine, "connect")
def _set_business_timezone(dbapi_connection, _record):
    with dbapi_connection.cursor() as cursor:
        cursor.execute("select set_config('TimeZone', %s, false)", (BUSINESS_TIMEZONE,))
    dbapi_connection.commit()

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


def scoped_session(fallback):
    return fallback()


@event.listens_for(Session, "after_begin")
def apply_tenant_scope(session, transaction, connection):
    context = session.info.get("tenant_context")
    # SQLAlchemy also fires after_begin for savepoints; the scope belongs to the outer transaction.
    if context and not transaction.nested:
        connection.exec_driver_sql("SET LOCAL ROLE tenali_runtime")
        connection.execute(text("select set_config('app.tenant_id',:company,true),set_config('app.actor_user_id',:actor,true),"
                                "set_config('TimeZone',:zone,true)"),
                           {"company": str(context["company_id"]), "actor": str(context.get("user_id") or ""),
                            "zone": BUSINESS_TIMEZONE})


def get_db(request: Request):
    context = getattr(request.state, "tenant", None)
    if not context:
        raise HTTPException(401, "Workspace access is required")
    db = SessionLocal()
    db.info["tenant_context"] = context
    # The authenticated session's user is the transaction actor that reviewer gates check.
    db.info["reviewer_proof_required"] = True
    try:
        yield db
    finally:
        db.close()
