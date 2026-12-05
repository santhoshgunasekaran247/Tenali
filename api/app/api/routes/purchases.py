from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.schemas.purchases import (
    PurchaseCreate,
    PurchaseListResponse,
    PurchaseOut,
    PurchasePaymentListResponse,
    PurchasePaymentCreate,
    PurchaseReceiptConfirm,
)
from app.services import books_setup
from app.services.purchases_service import PurchasesService
from app.services.document_cancellation import Cancellation,cancel_document

router = APIRouter()


@router.post("/{purchase_id}/cancel")
def cancel_purchase(purchase_id:str,payload:Cancellation,company_id:str|None=None,db:Session=Depends(get_db)):
    company=PurchasesService(db)._resolve_company_id(company_id)
    return cancel_document(db,company,"purchase",purchase_id,payload)


@router.get("", response_model=PurchaseListResponse)
def list_purchases(
    company_id: str | None = None,
    vendor_party_id: str | None = None,
    payment_status: str | None = None,
    store_id: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    page_size: int | None = Query(None, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1000),
    db: Session = Depends(get_db),
):
    if cursor and page_size is None:
        raise HTTPException(422, "page_size is required with cursor")
    if from_date and to_date and from_date > to_date:
        raise HTTPException(422, "from_date cannot be after to_date")
    service = PurchasesService(db)
    return service.list_purchases(
        company_id=company_id,
        vendor_party_id=vendor_party_id,
        payment_status=payment_status,
        store_id=store_id,
        from_date=from_date,
        to_date=to_date,
        page_size=page_size,
        cursor=cursor,
    )


@router.post("", response_model=PurchaseOut, status_code=201)
def create_purchase(
    payload: PurchaseCreate,
    company_id: str | None = None,
    db: Session = Depends(get_db),
):
    service = PurchasesService(db)
    if payload.lines:
        # A bill without item lines is an old supplier due entered during first-day setup; it is allowed.
        company = str((db.info.get("tenant_context") or {}).get("company_id") or company_id or "")
        books_setup.assert_books_open(db, company, "purchase")
    return service.create_purchase(company_id=company_id, payload=payload)


@router.post("/{purchase_id}/payments", response_model=PurchaseOut)
def add_purchase_payment(
    purchase_id: str,
    payload: PurchasePaymentCreate,
    company_id: str | None = None,
    db: Session = Depends(get_db),
):
    service = PurchasesService(db)
    return service.add_purchase_payment(
        purchase_id=purchase_id,
        company_id=company_id,
        payload=payload,
    )


@router.get("/{purchase_id}/payments", response_model=PurchasePaymentListResponse)
def list_purchase_payments(
    purchase_id: str,
    company_id: str | None = None,
    page_size: int | None = Query(None, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1000),
    db: Session = Depends(get_db),
):
    if cursor and page_size is None:
        raise HTTPException(422, "page_size is required with cursor")
    service = PurchasesService(db)
    return service.list_purchase_payments(
        purchase_id=purchase_id,
        company_id=company_id,
        page_size=page_size,
        cursor=cursor,
    )


@router.post("/{purchase_id}/confirm-receipt", response_model=PurchaseOut)
def confirm_purchase_receipt(
    purchase_id: str,
    payload: PurchaseReceiptConfirm,
    company_id: str | None = None,
    db: Session = Depends(get_db),
):
    service = PurchasesService(db)
    return service.confirm_purchase_receipt(
        purchase_id=purchase_id,
        company_id=company_id,
        payload=payload,
    )


@router.get("/reports/purchase-register/export")
def export_purchase_register_csv(
    company_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    all_dates: bool = False,
    payment_status: str | None = None,
    store_id: str | None = None,
    entered_gst_only: bool = False,
    db: Session = Depends(get_db),
):
    service = PurchasesService(db)
    csv_data = service.export_purchase_register_csv(
        company_id=company_id,
        from_date=from_date,
        to_date=to_date,
        all_dates=all_dates,
        payment_status=payment_status,
        store_id=store_id,
        entered_gst_only=entered_gst_only,
    )
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="purchase_register.csv"'},
    )


@router.get("/reports/ap-aging/export")
def export_ap_aging_csv(
    company_id: str | None = None,
    as_of: str | None = None,
    db: Session = Depends(get_db),
):
    service = PurchasesService(db)
    csv_data = service.export_ap_aging_csv(company_id=company_id, as_of=as_of)
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="ap_aging.csv"'},
    )
