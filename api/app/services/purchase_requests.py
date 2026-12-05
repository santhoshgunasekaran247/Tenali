"""Store purchase requests: stores ask, the company approves, the store then records the purchase bill."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.access import allowed_stores

APPROVER_ROLES = {"owner", "admin", "accountant"}
Status = Literal["requested", "approved", "rejected", "purchased", "cancelled"]


class RequestItem(BaseModel):
    description: str = Field(min_length=1, max_length=200)
    quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    estimated_rate: Decimal = Field(default=Decimal("0"), ge=0, max_digits=14, decimal_places=2)


class PurchaseRequestCreate(BaseModel):
    store_id: str
    title: str = Field(min_length=2, max_length=200)
    items: list[RequestItem] = Field(default_factory=list, max_length=100)
    estimated_amount: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    needed_by: date | None = None
    notes: str | None = Field(default=None, max_length=1000)


class PurchaseRequestDecision(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=500)


class PurchaseRequestLink(BaseModel):
    purchase_id: str


_SELECT = """
    select r.id, r.store_id, s.name as store_name, r.title, r.items, r.estimated_amount, r.needed_by, r.notes,
           r.status, r.requested_by, r.decided_by, r.decided_at, r.decision_note, r.purchase_id,
           p.voucher_number as purchase_voucher, p.bill_number as purchase_bill, p.total as purchase_total,
           r.created_at, r.updated_at
    from purchase_requests r
    join stores s on s.id = r.store_id
    left join purchases p on p.id = r.purchase_id
"""


class PurchaseRequestsService:
    def __init__(self, db: Session):
        self.db = db
        self.context = db.info.get("tenant_context") or {}
        self.company = str(self.context.get("company_id") or "")
        if not self.company:
            raise HTTPException(401, "Workspace access is required")

    def _stores(self) -> list[str] | None:
        return allowed_stores(self.context)

    def _check_store(self, store_id: str) -> None:
        stores = self._stores()
        if stores is not None and store_id not in stores:
            raise HTTPException(403, "Your account does not include this store")
        found = self.db.execute(text("select 1 from stores where company_id=:c and id=cast(:s as uuid) and is_active"),
                                {"c": self.company, "s": store_id}).scalar()
        if not found:
            raise HTTPException(404, "Store not found or inactive")

    def _get(self, request_id: str, *, lock: bool = False) -> dict:
        row = self.db.execute(text(_SELECT + " where r.company_id=:c and r.id=cast(:id as uuid)"
                                   + (" for update of r" if lock else "")),
                              {"c": self.company, "id": request_id}).mappings().first()
        if not row:
            raise HTTPException(404, "Purchase request not found")
        stores = self._stores()
        if stores is not None and str(row["store_id"]) not in stores:
            raise HTTPException(404, "Purchase request not found")
        return dict(row)

    def list(self, *, store_id: str | None = None, status: str | None = None, limit: int = 100) -> dict:
        clauses, params = ["r.company_id=:c"], {"c": self.company, "limit": limit}
        if store_id:
            clauses.append("r.store_id=cast(:store as uuid)")
            params["store"] = store_id
        if status:
            clauses.append("r.status=:status")
            params["status"] = status
        stores = self._stores()
        if stores is not None:
            clauses.append("r.store_id = any(cast(:allowed as uuid[]))")
            params["allowed"] = stores
        rows = self.db.execute(text(_SELECT + " where " + " and ".join(clauses)
                                    + " order by r.created_at desc limit :limit"), params).mappings().all()
        return {"items": [dict(row) for row in rows]}

    def create(self, payload: PurchaseRequestCreate) -> dict:
        self._check_store(str(payload.store_id))
        items = [item.model_dump(mode="json") for item in payload.items]
        estimate = payload.estimated_amount
        if estimate is None:
            estimate = sum((item.quantity * item.estimated_rate for item in payload.items), Decimal("0")).quantize(Decimal("0.01"))
        new_id = self.db.execute(text("""
            insert into purchase_requests(company_id,store_id,title,items,estimated_amount,needed_by,notes,requested_by)
            values(:c,cast(:s as uuid),:title,cast(:items as jsonb),:estimate,:needed_by,:notes,
                   nullif(:actor,'')::uuid)
            returning id
        """), {"c": self.company, "s": str(payload.store_id), "title": payload.title.strip(), "items": json.dumps(items),
               "estimate": estimate, "needed_by": payload.needed_by, "notes": payload.notes,
               "actor": str(self.context.get("user_id") or "")}).scalar_one()
        self.db.commit()
        return self._get(str(new_id))

    def decide(self, request_id: str, payload: PurchaseRequestDecision) -> dict:
        if self.context.get("role") not in APPROVER_ROLES:
            raise HTTPException(403, "Only an owner, administrator or accountant can approve purchase requests")
        row = self._get(request_id, lock=True)
        if row["status"] != "requested":
            raise HTTPException(409, f"This request is already {row['status']}")
        self.db.execute(text("""
            update purchase_requests set status=:status, decided_by=nullif(:actor,'')::uuid, decided_at=now(),
                   decision_note=:note, updated_at=now()
            where company_id=:c and id=cast(:id as uuid)
        """), {"status": "approved" if payload.decision == "approve" else "rejected", "note": payload.note,
               "actor": str(self.context.get("user_id") or ""), "c": self.company, "id": request_id})
        self.db.commit()
        return self._get(request_id)

    def cancel(self, request_id: str) -> dict:
        row = self._get(request_id, lock=True)
        if row["status"] not in {"requested", "approved"}:
            raise HTTPException(409, f"This request is already {row['status']}")
        self.db.execute(text("update purchase_requests set status='cancelled', updated_at=now() "
                             "where company_id=:c and id=cast(:id as uuid)"), {"c": self.company, "id": request_id})
        self.db.commit()
        return self._get(request_id)

    def link_purchase(self, request_id: str, payload: PurchaseRequestLink) -> dict:
        row = self._get(request_id, lock=True)
        if row["status"] != "approved":
            raise HTTPException(409, "Only an approved request can be marked as bought")
        purchase = self.db.execute(text("""
            select id, store_id, status from purchases where company_id=:c and id=cast(:p as uuid)
        """), {"c": self.company, "p": str(payload.purchase_id)}).mappings().first()
        if not purchase:
            raise HTTPException(404, "Purchase bill not found")
        if str(purchase["store_id"]) != str(row["store_id"]):
            raise HTTPException(422, "The purchase bill belongs to a different store than the request")
        if str(purchase["status"] or "").upper() == "CANCELLED":
            raise HTTPException(422, "A cancelled purchase bill cannot be linked")
        used = self.db.execute(text("select 1 from purchase_requests where company_id=:c and purchase_id=cast(:p as uuid)"),
                               {"c": self.company, "p": str(payload.purchase_id)}).scalar()
        if used:
            raise HTTPException(409, "This purchase bill is already linked to another request")
        self.db.execute(text("""
            update purchase_requests set status='purchased', purchase_id=cast(:p as uuid), updated_at=now()
            where company_id=:c and id=cast(:id as uuid)
        """), {"c": self.company, "p": str(payload.purchase_id), "id": request_id})
        self.db.commit()
        return self._get(request_id)
