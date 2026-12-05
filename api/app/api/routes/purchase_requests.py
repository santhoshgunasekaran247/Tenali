from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.services.purchase_requests import (
    PurchaseRequestCreate,
    PurchaseRequestDecision,
    PurchaseRequestLink,
    PurchaseRequestsService,
)

router = APIRouter()


@router.get("")
def list_requests(store_id: UUID | None = None, status: str | None = None,
                  limit: int = Query(100, ge=1, le=200), db: Session = Depends(get_db)):
    return PurchaseRequestsService(db).list(store_id=str(store_id) if store_id else None, status=status, limit=limit)


@router.post("", status_code=201)
def create_request(payload: PurchaseRequestCreate, db: Session = Depends(get_db)):
    return PurchaseRequestsService(db).create(payload)


@router.post("/{request_id}/decision")
def decide_request(request_id: UUID, payload: PurchaseRequestDecision, db: Session = Depends(get_db)):
    return PurchaseRequestsService(db).decide(str(request_id), payload)


@router.post("/{request_id}/cancel")
def cancel_request(request_id: UUID, db: Session = Depends(get_db)):
    return PurchaseRequestsService(db).cancel(str(request_id))


@router.post("/{request_id}/purchase")
def link_purchase(request_id: UUID, payload: PurchaseRequestLink, db: Session = Depends(get_db)):
    return PurchaseRequestsService(db).link_purchase(str(request_id), payload)
