"""Gated, unpaid zero-tax test goods invoices through the existing billing service."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.schemas.billing import InvoiceCreate
from app.services.billing_service import BillingService

router = APIRouter()


class TestGoodsSaleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mapping_id: UUID
    invoice: InvoiceCreate
    confirm_zero_tax_unpaid_goods: Literal[True]

    @field_validator("invoice", mode="before")
    @classmethod
    def exact_input(cls, value):
        if isinstance(value, dict):
            for field in ("subtotal", "gst_total", "total", "amount_received"):
                if isinstance(value.get(field), (float, bool)):
                    raise ValueError("Supply exact invoice amounts as strings")
            for line in value.get("lines", []):
                if isinstance(line, dict) and any(isinstance(line.get(field), (float, bool))
                                                  for field in ("quantity", "rate", "gst_rate")):
                    raise ValueError("Supply exact line amounts as strings")
        return value


@router.post("/test-goods-sales-invoices", status_code=201)
def create_invoice(payload: TestGoodsSaleInput, request: Request, db: Session = Depends(get_db)):
    identity = getattr(request.state, "tenant", None)
    if not identity:
        raise HTTPException(401, "Workspace access is required")
    context = db.info.get("tenant_context") or {}
    if any(str(identity.get(key)) != str(context.get(key)) for key in ("company_id", "user_id", "role")):
        raise HTTPException(403, "Tenant session mismatch")
    try:
        invoice = BillingService(db).create_invoice(str(identity.get("company_id")), payload.invoice,
                                                    commit=False, test_goods_sales_mapping_id=payload.mapping_id)
        link = db.execute(text("""select movement_id,valuation_request_id,voucher_id,mapping_id
            from public.test_goods_sales_links where company_id=:company and invoice_id=:invoice"""),
            {"company": identity["company_id"], "invoice": invoice["id"]}).mappings().one()
        db.commit()
        return {"invoice": invoice, **dict(link)}
    except DBAPIError as error:
        db.rollback()
        code = getattr(error.orig, "sqlstate", None)
        if code in {"23503", "23505", "23514", "42501"}:
            raise HTTPException(422, "Test goods invoice is not postable; check mapping, reconciled stock and open period") from None
        raise
    except Exception:
        db.rollback()
        raise
