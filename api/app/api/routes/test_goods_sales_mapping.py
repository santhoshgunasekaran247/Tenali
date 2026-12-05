"""Non-posting, test-only review of proposed goods-sales ledger accounts."""
import os
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.services import books_access
from app.services.access import check_module, is_super
from app.services.reviewer_session_proof import ReviewerProofUnavailable, authorize_scoped_reviewer

router = APIRouter()


class GoodsSalesMappingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    review_reference: str = Field(min_length=1, max_length=200)
    receivable_account_id: UUID
    revenue_account_id: UUID
    cogs_account_id: UUID
    inventory_account_id: UUID
    notes: str = Field(min_length=1, max_length=1000)
    non_posting_review: Literal[True]


def _authorize(db: Session, request: Request):
    if (os.getenv("TENALI_GENERAL_LEDGER_ENABLED", "").strip().lower() != "true"
            or os.getenv("TENALI_TEST_GOODS_SALES_REVIEW_ENABLED", "").strip().lower() != "true"):
        raise HTTPException(404, "Goods sales mapping review is unavailable")
    identity = getattr(request.state, "tenant", None)
    if not identity:
        raise HTTPException(401, "Workspace access is required")
    check_module(identity, "/accounts")
    if not is_super(identity):
        raise HTTPException(403, "Administrator access is required")
    try:
        company, actor = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    if not books_access.allowed(db, "TENALI_TEST_GOODS_SALES_REVIEW_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for goods sales review")
    context = db.info.get("tenant_context") or {}
    if (db.info.get("reviewer_proof_required") is not True
            or str(context.get("company_id")) != str(company)
            or str(context.get("user_id")) != str(actor)
            or context.get("role") != identity.get("role")):
        raise HTTPException(503, "Protected reviewer session is required")
    if db.execute(text("select to_regclass('public.test_goods_sales_mapping_reviews')")).scalar_one() is None:
        raise HTTPException(503, "Goods sales mapping review migration is not installed")
    try:
        authorize_scoped_reviewer(db, company, actor)
    except ReviewerProofUnavailable:
        raise HTTPException(503, "Goods sales reviewer proof is unavailable") from None
    if not db.execute(text("select public.borrowing_gl_review_authorized(:company,:actor)"),
                      {"company": company, "actor": actor}).scalar_one():
        raise HTTPException(403, "A verified tenant owner or administrator is required")
    return company, actor


@router.post("/test-goods-sales-mapping-reviews", status_code=201)
def create_review(payload: GoodsSalesMappingInput, request: Request, db: Session = Depends(get_db)):
    try:
        company, actor = _authorize(db, request)
        params = {"company": company, "actor": actor, **payload.model_dump(exclude={"non_posting_review"})}
        row = db.execute(text("""select * from public.test_goods_sales_mapping_reviews
            where company_id=:company and lower(review_reference)=lower(:review_reference)"""),
            params).mappings().first()
        replayed = row is not None
        if row is None:
            row = db.execute(text("""insert into public.test_goods_sales_mapping_reviews
                (company_id,review_reference,receivable_account_id,revenue_account_id,cogs_account_id,
                 inventory_account_id,reviewed_by,notes)
                values(:company,:review_reference,:receivable_account_id,:revenue_account_id,:cogs_account_id,
                       :inventory_account_id,:actor,:notes)
                on conflict (company_id,(lower(review_reference))) do nothing returning *"""), params).mappings().first()
            if row is None:
                replayed = True
                row = db.execute(text("""select * from public.test_goods_sales_mapping_reviews
                    where company_id=:company and lower(review_reference)=lower(:review_reference)"""),
                    params).mappings().one()
        for field in ("receivable_account_id", "revenue_account_id", "cogs_account_id",
                      "inventory_account_id", "notes"):
            if row[field] != params[field]:
                raise HTTPException(409, "Review reference was used with different values")
        if row["reviewed_by"] != actor:
            raise HTTPException(409, "Review reference belongs to a different reviewer")
        result = dict(row)
        result["replayed"] = replayed
        db.commit()
        return result
    except DBAPIError as error:
        db.rollback()
        if getattr(error.orig, "sqlstate", None) in {"23503", "23514", "42501"}:
            raise HTTPException(422, "Review requires an allowlisted test tenant and distinct active tenant accounts of the required types") from None
        raise
    except Exception:
        db.rollback()
        raise


@router.get("/test-goods-sales-mapping-reviews")
def list_reviews(request: Request, db: Session = Depends(get_db)):
    try:
        company, _ = _authorize(db, request)
        rows = db.execute(text("""select * from public.test_goods_sales_mapping_reviews
            where company_id=:company order by created_at desc,id limit 100"""),
            {"company": company}).mappings().all()
        return {"items": [dict(row) for row in rows]}
    except Exception:
        db.rollback()
        raise
