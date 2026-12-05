"""Who may use the books (ledger) features.

A company qualifies when an operator lists it in the matching env allow-list, or when
self-serve books are switched on for the deployment and the company owner opened the
books from Company setup (companies.books_self_serve_at is set).
"""
from __future__ import annotations

import os

from sqlalchemy import text


def _listed(env_name: str, company) -> bool:
    values = {value.strip().lower() for value in os.getenv(env_name, "").split(",") if value.strip()}
    return str(company).lower() in values


def self_serve_enabled() -> bool:
    return os.getenv("TENALI_BOOKS_SELF_SERVE_ENABLED", "").strip().lower() == "true"


def self_serve_company(db, company) -> bool:
    if not self_serve_enabled() or db is None or not company:
        return False
    cache = db.info.setdefault("books_self_serve", {})
    key = str(company).lower()
    if key not in cache:
        cache[key] = bool(db.execute(text("""
            select coalesce((to_jsonb(c)->>'books_self_serve_at') is not null,false)
            from companies c where id=cast(:company as uuid)
        """), {"company": key}).scalar())
    return cache[key]


def forget(db, company) -> None:
    db.info.get("books_self_serve", {}).pop(str(company).lower(), None)


def allowed(db, env_name: str, company) -> bool:
    """True when the company is env-listed for env_name or has opened its books self-serve."""
    if not company:
        return False
    return _listed(env_name, company) or self_serve_company(db, company)
