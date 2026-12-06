from uuid import UUID
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.schemas.billing import (
    InvoiceCreate,
    InvoiceListResponse,
    InvoiceOut,
    InvoiceReconcileResponse,
    InvoiceReconcileRunListResponse,
    QuotationCreate, QuotationOut, QuotationListResponse,
)
from app.services.billing_service import BillingService
from app.services import product_sale_ledger
from app.services.quotation_service import QuotationService
from app.services.document_cancellation import Cancellation,cancel_document
from app.services.simple_sale_returns import SimpleSaleReturnInput
from app.schemas.parties import PartyCreate, PartyOut
from app.services.parties_service import PartiesService

router = APIRouter()


@router.get("/quotations", response_model=QuotationListResponse)
def list_quotations(company_id: str | None = None, store_id: str | None = None,
                    page_size: int | None = Query(None, ge=1, le=100), cursor: str | None = Query(None, max_length=1000),
                    from_date: date | None = None, to_date: date | None = None,
                    db: Session = Depends(get_db)):
    if cursor and page_size is None:
        raise HTTPException(422, "page_size is required with cursor")
    if from_date and to_date and from_date > to_date:
        raise HTTPException(422, "from_date cannot be after to_date")
    return QuotationService(db).list(company_id, store_id, page_size=page_size, cursor=cursor, from_date=from_date, to_date=to_date)


@router.post("/quotations", response_model=QuotationOut, status_code=201)
def create_quotation(payload: QuotationCreate, company_id: str | None = None, db: Session = Depends(get_db)):
    return QuotationService(db).create(company_id, payload)


@router.get("/quotations/{quotation_id}", response_model=QuotationOut)
def get_quotation(quotation_id: UUID, company_id: str | None = None, db: Session = Depends(get_db)):
    items = QuotationService(db).list(company_id, quotation_id=str(quotation_id))["items"]
    if not items:
        raise HTTPException(404, "Quotation not found")
    return items[0]


@router.get("/customers")
def billing_customers(search: str | None = None, company_id: str | None = None, db: Session = Depends(get_db)):
    result = PartiesService(db).list(company_id, search, True)
    return {"items": [party for party in result["items"] if party["party_type"] in {"customer", "customer_vendor"}]}


@router.post("/customers", response_model=PartyOut, status_code=201)
def add_billing_customer(payload: PartyCreate, company_id: str | None = None, db: Session = Depends(get_db)):
    if payload.party_type != "customer":
        raise HTTPException(422, "Only customers can be created from billing")
    return PartiesService(db).create(company_id, payload)


@router.post("/invoices/{invoice_id}/cancel")
def cancel_invoice(invoice_id: str,payload:Cancellation,company_id:str|None=None,db:Session=Depends(get_db)):
    company=BillingService(db)._resolve_company_id(company_id)
    return cancel_document(db,company,"invoice",invoice_id,payload)


def _encoded(value):
    from decimal import Decimal
    from fastapi.encoders import jsonable_encoder
    return jsonable_encoder(value, custom_encoder={Decimal: lambda number: format(number, "f")})


@router.get("/sale-returns")
def list_simple_sale_returns(company_id: str | None = None, db: Session = Depends(get_db)):
    from app.services import simple_sale_returns
    company = BillingService(db)._resolve_company_id(company_id)
    return _encoded({"books_on": simple_sale_returns.books_on(db, company),
                     "items": simple_sale_returns.list_returns(db, company)})


@router.get("/sale-returns/returnable")
def list_simple_returnable_sales(search: str | None = Query(default=None, max_length=80), company_id: str | None = None,
                                 db: Session = Depends(get_db)):
    from app.services import simple_sale_returns
    company = BillingService(db)._resolve_company_id(company_id)
    return _encoded(simple_sale_returns.returnable_sales(db, company, search))


@router.post("/sale-returns", status_code=201)
def create_simple_sale_return(payload: SimpleSaleReturnInput, company_id: str | None = None,
                              db: Session = Depends(get_db)):
    from app.services import simple_sale_returns
    company = BillingService(db)._resolve_company_id(company_id)
    user = (db.info.get("tenant_context") or {}).get("user_id")
    result = simple_sale_returns.return_sale(db, company, payload, user)
    db.commit()
    return _encoded(result)


@router.get("/invoices", response_model=InvoiceListResponse)
def list_invoices(
    company_id: str | None = None,
    collection_status: str | None = None,
    store_id: str | None = None,
    page_size: int | None = Query(None, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1000),
    from_date: date | None = None,
    to_date: date | None = None,
    db: Session = Depends(get_db),
):
    if cursor and page_size is None:
        raise HTTPException(422, "page_size is required with cursor")
    if from_date and to_date and from_date > to_date:
        raise HTTPException(422, "from_date cannot be after to_date")
    service = BillingService(db)
    return service.list_invoices(company_id=company_id, collection_status=collection_status, store_id=store_id, page_size=page_size, cursor=cursor, from_date=from_date, to_date=to_date)


@router.post("/invoices", response_model=InvoiceOut, status_code=201)
def create_invoice(
    payload: InvoiceCreate,
    company_id: str | None = None,
    db: Session = Depends(get_db),
):
    service = BillingService(db)
    company = str((db.info.get("tenant_context") or {}).get("company_id") or company_id or "")
    if company and product_sale_ledger.ledger_sales_required(db, company):
        raise HTTPException(409, "This workspace keeps every sale in the books. Post the invoice from the Billing "
                                 "screen (ledger sale) so the sale and GST are recorded.")
    return service.create_invoice(company_id=company_id, payload=payload)


@router.post("/invoices/reconcile", response_model=InvoiceReconcileResponse)
def reconcile_invoices(
    company_id: str | None = None,
    triggered_by: str | None = None,
    db: Session = Depends(get_db),
):
    service = BillingService(db)
    return service.reconcile_invoices(company_id=company_id, triggered_by=triggered_by)


@router.get("/invoices/reconcile-runs", response_model=InvoiceReconcileRunListResponse)
def list_reconcile_runs(
    company_id: str | None = None,
    limit: int = 10,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    service = BillingService(db)
    return service.list_reconcile_runs(company_id=company_id, limit=limit, offset=offset)


@router.get("/invoices/reconcile-runs/export")
def export_reconcile_runs(company_id: str | None = None, db: Session = Depends(get_db)):
    return Response(content=BillingService(db).export_reconcile_runs_csv(company_id), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="billing_reconcile_runs.csv"'})


@router.get("/invoices/reports/sales-register/export")
def export_sales_register_csv(
    company_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    store_id: UUID | None = None,
    collection_status: str | None = None,
    all_time: bool = False,
    db: Session = Depends(get_db),
):
    service = BillingService(db)
    csv_data = service.export_sales_register_csv(
        company_id=company_id,
        from_date=from_date,
        to_date=to_date,
        store_id=str(store_id) if store_id else None,
        collection_status=collection_status,
        all_time=all_time,
    )
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="sales_register.csv"'},
    )


@router.get("/invoices/{invoice_id}", response_model=InvoiceOut)
def get_invoice(invoice_id: UUID, company_id: str | None = None, db: Session = Depends(get_db)):
    items = BillingService(db).list_invoices(company_id, invoice_id=str(invoice_id), limit=1)["items"]
    if not items:
        raise HTTPException(404, "Invoice not found")
    return items[0]
