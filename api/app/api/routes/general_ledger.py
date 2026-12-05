from datetime import date
from decimal import Decimal
import json
import logging
import os
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.schemas.general_ledger import LedgerAccountCreate, LedgerAccountUpdate, VoucherCreate, VoucherReversal
from app.schemas.general_ledger_http import (
    LedgerAccountEditInput,
    LedgerAccountInput,
    ManualVoucherInput,
    ManualVoucherReversalInput,
    TestOpeningBalanceInput,
    TestPurchasePolicyInput,
    TestPurchaseGstInput,
    TestSalesGstInvoiceInput,
    TestSalesGstMappingReviewInput,
    TestSalesPolicyInput,
    StoreDailyCloseInput,
    StoreDailyClosePrepareInput,
    StoreDailyCloseReversalInput,
    ProductPurchaseLedgerInput,
    ProductSaleLedgerInput,
    ProductSaleReturnInput,
    ProductPurchaseReturnInput,
    LedgerSaleDefaultsInput,
    StockWriteoffInput,
)
from app.services import books_access
from app.services import general_ledger
from app.services import general_ledger_interface
from app.services import store_daily_closing
from app.services.access import allowed_stores, check_module, is_super
from app.services.reviewer_session_proof import ReviewerProofUnavailable, authorize_scoped_reviewer

router = APIRouter()
logger = logging.getLogger("tenali.general_ledger")


def _require_enabled() -> None:
    if os.getenv("TENALI_GENERAL_LEDGER_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Not found")


def _authorize(request: Request, *, write: bool = False, accounting_write: bool = False) -> dict:
    identity = getattr(request.state, "tenant", None)
    if not identity:
        raise HTTPException(401, "Workspace access is required")
    check_module(identity, "/accounts")
    if allowed_stores(identity) is not None:
        raise HTTPException(403, "General ledger requires access to all stores")
    if write and not is_super(identity) and not (accounting_write and identity.get("role") == "accountant"):
        raise HTTPException(403, "Administrator access is required")
    return identity


def _report_identity(request: Request, scope: str) -> dict:
    identity = _authorize(request)
    if scope not in {"manual", "all_posted"}:
        raise HTTPException(422, "Invalid report scope")
    if scope == "all_posted":
        if os.getenv("TENALI_GL_RECONCILIATION_ENABLED", "").strip().lower() != "true":
            raise HTTPException(404, "Posted-voucher reconciliation is unavailable")
        if not is_super(identity) and identity.get("role") != "accountant":
            raise HTTPException(403, "Administrator access is required for posted-voucher reconciliation")
    return identity


def _run_write(db: Session, operation):
    try:
        result = operation()
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


def _run_read(db: Session, operation):
    try:
        return operation()
    except Exception:
        db.rollback()
        raise


def _run_report(db: Session, operation, *, single_statement: bool = False):
    try:
        if not single_statement:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        return jsonable_encoder(
            operation(),
            custom_encoder={Decimal: lambda value: format(value, "f")},
        )
    except Exception:
        db.rollback()
        raise


def _activate_test_service_policy(db: Session, identity: dict, kind: Literal["sales", "purchase"],
                                  first: UUID, second: UUID, confirmation: str):
    if os.getenv("TENALI_SERVICE_GL_POLICY_TEST_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Test service policy approval is unavailable")
    enabled = (os.getenv("TENALI_SALES_GL_ENABLED", "").lower() == "true" if kind == "sales"
               else os.getenv("TENALI_PURCHASE_GL_ENABLED", "") == "true")
    if not enabled:
        raise HTTPException(503, "The corresponding test service ledger must be enabled")
    try:
        company, reviewer = str(UUID(str(identity.get("company_id")))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    if not books_access.allowed(db, "TENALI_SERVICE_GL_POLICY_TEST_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for service policy testing")
    context = db.info.get("tenant_context") or {}
    if (not db.info.get("reviewer_proof_required") or str(context.get("company_id")) != company
            or str(context.get("user_id")) != str(reviewer) or context.get("role") != identity.get("role")):
        raise HTTPException(503, "Protected reviewer session is required")
    authorize_scoped_reviewer(db, company, reviewer)
    try:
        db.execute(text(f"""select public.test_activate_{kind}_service_policy(
            :company,:reviewer,:first,:second,:confirmation)"""),
            {"company": company, "reviewer": reviewer, "first": first,
             "second": second, "confirmation": confirmation})
    except DBAPIError as error:
        state = getattr(error.orig, "sqlstate", None)
        if state == "42501":
            raise HTTPException(403, "Verified reviewer and database test allowlist are required") from None
        if state in {"23514", "23503"}:
            raise HTTPException(422, "Test policy requires unused valid tenant accounts and no document history") from None
        if state == "23505":
            raise HTTPException(409, "A service policy already exists for this tenant") from None
        message = getattr(getattr(error.orig, "diag", None), "message_primary", "")
        if state == "P0001" and message in {
            "Sales policy requires active tenant asset and income accounts",
            "Purchase policy requires active tenant liability and expense accounts",
        }:
            raise HTTPException(422, "Test policy requires active tenant accounts of the correct types") from None
        raise
    return {"active": True, "scope": "test_only"}


@router.post("/test-service-policy/sales")
def activate_test_sales_policy(payload: TestSalesPolicyInput, request: Request,
                               db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True)
    return _run_write(db, lambda: _activate_test_service_policy(
        db, identity, "sales", payload.receivable_account_id, payload.revenue_account_id, payload.confirmation))


@router.post("/test-service-policy/purchase")
def activate_test_purchase_policy(payload: TestPurchasePolicyInput, request: Request,
                                  db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True)
    return _run_write(db, lambda: _activate_test_service_policy(
        db, identity, "purchase", payload.payable_account_id, payload.expense_account_id, payload.confirmation))


@router.post("/test-opening-balances")
def post_test_opening_balances(payload: TestOpeningBalanceInput, request: Request,
                               db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True)

    def operation():
        if os.getenv("TENALI_TEST_OPENING_BALANCE_ENABLED", "").strip().lower() != "true":
            raise HTTPException(404, "Test opening balances are unavailable")
        try:
            company, reviewer = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(403, "Tenant and reviewer identity are required") from None
        if not books_access.allowed(db, "TENALI_TEST_OPENING_BALANCE_COMPANY_IDS", company):
            raise HTTPException(403, "Tenant is not allowlisted for test opening balances")
        context = db.info.get("tenant_context") or {}
        if (db.info.get("reviewer_proof_required") is not True
                or str(context.get("company_id")) != str(company)
                or str(context.get("user_id")) != str(reviewer)
                or context.get("role") != identity.get("role")):
            raise HTTPException(503, "Protected reviewer session is required")
        if db.execute(text("""select to_regprocedure(
            'public.test_post_opening_balance(uuid,uuid,date,jsonb,text)')""")).scalar_one() is None:
            raise HTTPException(503, "Test opening balance migration is not installed")
        try:
            authorize_scoped_reviewer(db, company, reviewer)
        except ReviewerProofUnavailable:
            raise HTTPException(503, "Opening balance reviewer proof is unavailable") from None
        lines = [{"account_id": str(line.account_id), "debit": format(line.debit, ".2f"),
                  "credit": format(line.credit, ".2f")} for line in payload.lines]
        try:
            result = db.execute(text("""select * from public.test_post_opening_balance(
                :company,:reviewer,:day,cast(:lines as jsonb),:confirmation)"""),
                {"company": company, "reviewer": reviewer, "day": payload.opening_date,
                 "lines": json.dumps(lines), "confirmation": payload.confirmation}).mappings().one()
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            if state == "42501":
                raise HTTPException(403, "A verified reviewer and database test allowlist are required") from None
            if state in {"23514", "23503", "22P02"}:
                raise HTTPException(422, "Test opening requires balanced, active tenant accounts and a clean tenant") from None
            if state == "23505":
                raise HTTPException(409, "A different test opening already exists") from None
            raise
        return {**dict(result), "scope": "test_only"}

    return _run_write(db, operation)


@router.post("/product-purchases", status_code=201)
def post_product_purchase(payload: ProductPurchaseLedgerInput, request: Request,
                          db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    check_module(identity, "/purchases")

    def operation():
        from app.services import product_purchase_ledger

        try:
            return jsonable_encoder(product_purchase_ledger.create(db, identity["company_id"], payload),
                                    custom_encoder={Decimal: lambda value: format(value, "f")})
        except DBAPIError as error:
            raise product_purchase_ledger.plain_error(error) from None

    return _run_write(db, operation)


def _authorize_sale(request: Request, payload: ProductSaleLedgerInput, db: Session) -> dict:
    """Store billing: accountants as before; staff only at their own stores and with the saved sale ledgers."""
    identity = getattr(request.state, "tenant", None)
    if not identity:
        raise HTTPException(401, "Workspace access is required")
    check_module(identity, "/billing")
    if is_super(identity) or identity.get("role") == "accountant":
        return _authorize(request, write=True, accounting_write=True)
    if identity.get("role") != "staff":
        raise HTTPException(403, "Billing access is required")
    stores = allowed_stores(identity)
    if stores is not None and str(payload.invoice.store_id) not in stores:
        raise HTTPException(403, "Your account does not include this store")
    from app.services import product_sale_ledger

    defaults = product_sale_ledger.get_defaults(db, identity["company_id"])
    if not defaults or any(str(defaults[key]) != str(getattr(payload, key))
                           for key in ("mapping_id", "inventory_account_id", "cogs_account_id")):
        raise HTTPException(403, "Store billing must use the company's saved sale ledgers")
    return identity


@router.post("/product-sales", status_code=201)
def post_product_sale(payload: ProductSaleLedgerInput, request: Request,
                      db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize_sale(request, payload, db)
    check_module(identity, "/billing")

    def operation():
        from app.services import product_sale_ledger

        try:
            return jsonable_encoder(product_sale_ledger.create(db, identity["company_id"], payload),
                                    custom_encoder={Decimal: lambda value: format(value, "f")})
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            logger.warning("Product sale rejected sqlstate=%s: %s", state,
                           str(getattr(error, "orig", error)).splitlines()[0][:300])
            if state == "23505":
                raise HTTPException(409, "Invoice reference or original posting inputs differ") from None
            if state == "42501":
                raise HTTPException(403, "Workspace accountant and test posting authorization are required") from None
            if state in {"23514", "23503", "22P02", "22003"}:
                if "store day is closed" in str(getattr(error, "orig", error)):
                    raise HTTPException(422, "This store's day is already closed, so no more sales can be added for that "
                                             "date. Ask the accounts team to reopen the day in Store Day Close.") from None
                raise HTTPException(422, "Sale cannot post: check today's open date, valued stock at the billing store, product variants, GST and ledger mappings") from None
            raise

    return _run_write(db, operation)


@router.get("/product-sales/defaults")
def get_ledger_sale_defaults(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = getattr(request.state, "tenant", None)
    if identity and identity.get("role") == "staff":
        check_module(identity, "/billing")
    else:
        identity = _authorize(request)
    from app.services import product_sale_ledger

    return jsonable_encoder({"defaults": product_sale_ledger.get_defaults(db, identity["company_id"]),
                             "ledger_goods_active": product_sale_ledger.ledger_goods_active(db, identity["company_id"])})


@router.put("/product-sales/defaults")
def put_ledger_sale_defaults(payload: LedgerSaleDefaultsInput, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    from app.services import product_sale_ledger

    return jsonable_encoder(_run_write(db, lambda: product_sale_ledger.set_defaults(
        db, identity["company_id"], payload.mapping_id, payload.inventory_account_id, payload.cogs_account_id)))


@router.post("/product-sale-returns", status_code=201)
def post_product_sale_return(payload: ProductSaleReturnInput, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    check_module(identity, "/billing")

    def operation():
        from app.services import product_sale_ledger

        try:
            return jsonable_encoder(product_sale_ledger.return_sale(db, identity["company_id"], payload),
                                    custom_encoder={Decimal: lambda value: format(value, "f")})
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            message = str(getattr(error, "orig", error)).splitlines()[0][:300]
            logger.warning("Sales return rejected sqlstate=%s: %s", state, message)
            if state == "23505":
                raise HTTPException(409, "This return key was already used with different inputs") from None
            if state == "42501":
                raise HTTPException(403, "Workspace accountant authorization is required") from None
            if state in {"23514", "23503", "22P02", "22003"}:
                reason = message.split("ERROR:", 1)[-1].strip() or "check the sale, quantities and refund account"
                raise HTTPException(422, f"Return cannot post: {reason}") from None
            raise

    return _run_write(db, operation)


@router.get("/product-sale-returns")
def list_product_sale_returns(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request)
    from app.services import product_sale_ledger

    return jsonable_encoder(_run_read(db, lambda: product_sale_ledger.list_returns(db, identity["company_id"])),
                            custom_encoder={Decimal: lambda value: format(value, "f")})


@router.get("/product-sales/returnable")
def list_returnable_sales(request: Request, search: str | None = Query(default=None, max_length=80),
                          db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request)
    from app.services import product_sale_ledger

    return jsonable_encoder(_run_read(db, lambda: product_sale_ledger.returnable_sales(
        db, identity["company_id"], search)), custom_encoder={Decimal: lambda value: format(value, "f")})


@router.post("/stock-writeoffs", status_code=201)
def post_stock_writeoff(payload: StockWriteoffInput, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    check_module(identity, "/inventory")

    def operation():
        from app.services import product_sale_ledger

        try:
            return jsonable_encoder(product_sale_ledger.write_off(db, identity["company_id"], payload),
                                    custom_encoder={Decimal: lambda value: format(value, "f")})
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            logger.warning("Stock write-off rejected sqlstate=%s: %s", state,
                           str(getattr(error, "orig", error)).splitlines()[0][:300])
            if state == "23505":
                raise HTTPException(409, "This write-off key was already used with different inputs") from None
            if state == "42501":
                raise HTTPException(403, "Workspace accountant authorization is required") from None
            if state in {"23514", "23503", "22P02", "22003"}:
                reason = (str(getattr(error, "orig", error)).splitlines()[0][:300].split("ERROR:", 1)[-1].strip()
                          or "check valued stock at the store, the open period and ledgers")
                raise HTTPException(422, f"Write-off cannot post: {reason}") from None
            raise

    return _run_write(db, operation)


@router.get("/stock-writeoffs/stock")
def list_writeoff_stock(request: Request, search: str | None = Query(default=None, max_length=80),
                        db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request)
    check_module(identity, "/inventory")
    from app.services import purchase_returns

    return jsonable_encoder(_run_read(db, lambda: purchase_returns.valued_stock(db, identity["company_id"], search)),
                            custom_encoder={Decimal: lambda value: format(value, "f")})


@router.post("/product-purchase-returns", status_code=201)
def post_product_purchase_return(payload: ProductPurchaseReturnInput, request: Request,
                                 db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    check_module(identity, "/purchases")

    def operation():
        from app.services import purchase_returns

        try:
            return jsonable_encoder(purchase_returns.return_purchase(db, identity["company_id"], payload),
                                    custom_encoder={Decimal: lambda value: format(value, "f")})
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            message = str(getattr(error, "orig", error)).splitlines()[0][:300]
            logger.warning("Purchase return rejected sqlstate=%s: %s", state, message)
            if state == "23505":
                raise HTTPException(409, "This return key was already used with different inputs") from None
            if state == "42501":
                raise HTTPException(403, "Workspace accountant authorization is required") from None
            if state in {"23514", "23503", "22P02", "22003"}:
                reason = message.split("ERROR:", 1)[-1].strip() or "check the bill, quantities and refund account"
                raise HTTPException(422, f"Return cannot post: {reason}") from None
            raise

    return _run_write(db, operation)


@router.get("/product-purchase-returns")
def list_product_purchase_returns(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request)
    from app.services import purchase_returns

    return jsonable_encoder(_run_read(db, lambda: purchase_returns.list_returns(db, identity["company_id"])),
                            custom_encoder={Decimal: lambda value: format(value, "f")})


@router.get("/product-purchase-returns/returnable")
def list_returnable_purchases(request: Request, search: str | None = Query(default=None, max_length=80),
                              db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request)
    from app.services import purchase_returns

    return jsonable_encoder(_run_read(db, lambda: purchase_returns.returnable_purchases(
        db, identity["company_id"], search)), custom_encoder={Decimal: lambda value: format(value, "f")})


@router.get("/stock-writeoffs")
def list_stock_writeoffs(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request)
    check_module(identity, "/inventory")
    rows = db.execute(text("""select w.id,w.created_at,w.store_id,s.name as store_name,w.product_id,
            p.name as product_name,w.variant_id,w.quantity,w.value,w.voucher_id,w.notes
        from stock_writeoff_postings w join stores s on s.company_id=w.company_id and s.id=w.store_id
        join products p on p.company_id=w.company_id and p.id=w.product_id
        where w.company_id=:company order by w.created_at desc limit 200"""),
        {"company": identity["company_id"]}).mappings().all()
    return jsonable_encoder({"items": [dict(row) for row in rows]},
                            custom_encoder={Decimal: lambda value: format(value, "f")})


@router.post("/test-purchase-gst")
def post_test_purchase_gst(payload: TestPurchaseGstInput, request: Request,
                           db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True)
    check_module(identity, "/purchases")

    def operation():
        if os.getenv("TENALI_TEST_PURCHASE_GST_ENABLED", "").strip().lower() != "true":
            raise HTTPException(404, "Test GST purchase posting is unavailable")
        try:
            company, reviewer = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(403, "Tenant and reviewer identity are required") from None
        if not books_access.allowed(db, "TENALI_TEST_PURCHASE_GST_COMPANY_IDS", company):
            raise HTTPException(403, "Tenant is not allowlisted for test GST purchases")
        context = db.info.get("tenant_context") or {}
        if (db.info.get("reviewer_proof_required") is not True
                or str(context.get("company_id")) != str(company)
                or str(context.get("user_id")) != str(reviewer)
                or context.get("role") != identity.get("role")):
            raise HTTPException(503, "Protected reviewer session is required")
        if db.execute(text("""select to_regprocedure(
            'public.test_post_purchase_gst(uuid,uuid,uuid,uuid,uuid,uuid,uuid,uuid,text)')""")).scalar_one() is None:
            raise HTTPException(503, "Test purchase GST migration is not installed")
        purchase = payload.purchase
        if (not purchase.idempotency_key or purchase.receipt_type != "SERVICE" or purchase.received_now
                or purchase.amount_paid != 0 or purchase.account_id is not None or purchase.payment_mode
                or purchase.gst_review is None or not purchase.lines
                or "purchase_gl_service_attestation" in purchase.model_fields_set
                or any(line.product_id or line.variant_id or line.new_product for line in purchase.lines)):
            raise HTTPException(422, "Test GST purchase requires an itemized, unpaid, non-stock service and submission key")
        try:
            authorize_scoped_reviewer(db, company, reviewer)
        except ReviewerProofUnavailable:
            raise HTTPException(503, "GST reviewer proof is unavailable") from None
        from app.services.purchases_service import PurchasesService
        created = PurchasesService(db).create_purchase(str(company), purchase, commit=False)
        try:
            result = db.execute(text("""select * from public.test_post_purchase_gst(
                :company,:reviewer,:purchase,:payable,:expense,:cgst,:sgst,:igst,:confirmation)"""),
                {"company": company, "reviewer": reviewer, "purchase": created["id"],
                 "payable": payload.payable_account_id, "expense": payload.expense_account_id,
                 "cgst": payload.cgst_account_id, "sgst": payload.sgst_account_id,
                 "igst": payload.igst_account_id, "confirmation": payload.confirmation}).mappings().one()
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            if state == "42501":
                raise HTTPException(403, "A verified reviewer and database test allowlist are required") from None
            if state in {"23514", "23503", "22P02"}:
                raise HTTPException(422, "Test GST posting requires a new unpaid service purchase and valid accounts") from None
            if state == "23505":
                raise HTTPException(409, "The purchase was cancelled or already posted with different accounts") from None
            raise
        return {"purchase": created, "voucher_id": result["voucher_id"], "replayed": result["replayed"],
                "scope": "test_only"}

    return _run_write(db, operation)


@router.post("/test-sales-gst-invoices")
def post_test_sales_gst_invoice(payload: TestSalesGstInvoiceInput, request: Request,
                                db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True)

    def operation():
        if os.getenv("TENALI_TEST_SALES_GST_ENABLED", "").strip().lower() != "true":
            raise HTTPException(404, "Test GST service posting is unavailable")
        try:
            company, reviewer = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(403, "Tenant and reviewer identity are required") from None
        if not books_access.allowed(db, "TENALI_TEST_SALES_GST_COMPANY_IDS", company):
            raise HTTPException(403, "Tenant is not allowlisted for test GST posting")
        context = db.info.get("tenant_context") or {}
        if (db.info.get("reviewer_proof_required") is not True
                or str(context.get("company_id")) != str(company)
                or str(context.get("user_id")) != str(reviewer)
                or context.get("role") != identity.get("role")):
            raise HTTPException(503, "Protected reviewer session is required")
        if db.execute(text("""select to_regprocedure(
            'public.test_post_sales_gst_invoice(uuid,uuid,uuid,uuid,text)')""")).scalar_one() is None:
            raise HTTPException(503, "Test GST posting migration is not installed")
        invoice = payload.invoice
        if (not invoice.idempotency_key or not invoice.auto_create_receivable
                or invoice.amount_received != 0 or invoice.account_id is not None
                or invoice.payment_mode or not invoice.lines
                or "sales_gl_service_attestation" in invoice.model_fields_set
                or any(line.product_id or line.variant_id or line.new_product for line in invoice.lines)):
            raise HTTPException(422, "Test GST posting requires an itemized, unpaid, non-stock service and submission key")
        try:
            authorize_scoped_reviewer(db, company, reviewer)
        except ReviewerProofUnavailable:
            raise HTTPException(503, "GST reviewer proof is unavailable") from None
        from app.services.billing_service import BillingService
        created = BillingService(db).create_invoice(str(company), invoice, commit=False)
        try:
            result = db.execute(text("""select * from public.test_post_sales_gst_invoice(
                :company,:reviewer,:invoice,:mapping,:confirmation)"""),
                {"company": company, "reviewer": reviewer, "invoice": created["id"],
                 "mapping": payload.mapping_id, "confirmation": payload.confirmation}).mappings().one()
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            if state == "42501":
                raise HTTPException(403, "A verified reviewer and database test allowlist are required") from None
            if state in {"23514", "23503", "22P02"}:
                raise HTTPException(422, "Test GST posting requires a new unpaid service invoice and valid reviewed mapping") from None
            if state == "23505":
                raise HTTPException(409, "This invoice was already posted with a different mapping") from None
            raise
        return {"invoice": created, "voucher_id": result["voucher_id"], "replayed": result["replayed"],
                "scope": "test_only"}

    return _run_write(db, operation)


def _authorize_test_gst_review(db: Session, identity: dict) -> tuple[UUID, UUID]:
    if os.getenv("TENALI_SALES_GST_REVIEW_TEST_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Test GST mapping review is unavailable")
    try:
        company, reviewer = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    if not books_access.allowed(db, "TENALI_SALES_GST_REVIEW_TEST_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for GST mapping review")
    context = db.info.get("tenant_context") or {}
    if (db.info.get("reviewer_proof_required") is not True
            or str(context.get("company_id")) != str(company)
            or str(context.get("user_id")) != str(reviewer)
            or context.get("role") != identity.get("role")):
        raise HTTPException(503, "Protected reviewer session is required")
    if db.execute(text("select to_regclass('public.sales_gst_mapping_reviews')")).scalar_one() is None:
        raise HTTPException(503, "GST mapping review migration is not installed")
    try:
        authorize_scoped_reviewer(db, company, reviewer)
    except ReviewerProofUnavailable:
        raise HTTPException(503, "GST reviewer proof is unavailable") from None
    if not db.execute(text("select public.borrowing_gl_review_authorized(:company,:reviewer)"),
                      {"company": company, "reviewer": reviewer}).scalar_one():
        raise HTTPException(403, "A verified tenant owner or administrator is required")
    return company, reviewer


@router.post("/test-sales-gst-mapping-reviews", status_code=201)
def create_test_sales_gst_mapping_review(payload: TestSalesGstMappingReviewInput, request: Request,
                                         db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True)

    def operation():
        company, reviewer = _authorize_test_gst_review(db, identity)
        try:
            row = db.execute(text("""insert into public.sales_gst_mapping_reviews
                (company_id,receivable_account_id,revenue_account_id,cgst_account_id,sgst_account_id,
                 igst_account_id,reviewed_by,notes)
                values(:company,:receivable,:revenue,:cgst,:sgst,:igst,:reviewer,:notes)
                returning id,company_id,receivable_account_id,revenue_account_id,cgst_account_id,
                    sgst_account_id,igst_account_id,reviewed_by,notes,state,created_at"""), {
                "company": company, "receivable": payload.receivable_account_id,
                "revenue": payload.revenue_account_id, "cgst": payload.cgst_account_id,
                "sgst": payload.sgst_account_id, "igst": payload.igst_account_id,
                "reviewer": reviewer, "notes": payload.notes,
            }).mappings().one()
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) in {"23503", "23514"}:
                raise HTTPException(422, "Review requires an allowlisted test tenant and distinct active tenant accounts of the correct types") from None
            raise
        return dict(row)

    return _run_write(db, operation)


@router.get("/test-sales-gst-mapping-reviews")
def list_test_sales_gst_mapping_reviews(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True)

    def operation():
        company, _ = _authorize_test_gst_review(db, identity)
        rows = db.execute(text("""select id,company_id,receivable_account_id,revenue_account_id,cgst_account_id,
            sgst_account_id,igst_account_id,reviewed_by,notes,state,created_at
            from public.sales_gst_mapping_reviews where company_id=:company
            order by created_at desc,id limit 100"""), {"company": company}).mappings().all()
        return {"items": [dict(row) for row in rows]}

    return _run_read(db, operation)


@router.get("/accounts")
def list_accounts(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request)
    return _run_read(db, lambda: general_ledger.list_accounts(db, identity["company_id"]))


@router.post("/accounts", status_code=201)
def create_account(payload: LedgerAccountInput, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    try:
        command = LedgerAccountCreate(**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(422, "Ledger group does not belong to the account type") from exc
    return _run_write(db, lambda: general_ledger.create_account(db, identity["company_id"], command))


@router.put("/accounts/{account_id}")
def update_account(account_id: UUID, payload: LedgerAccountEditInput, request: Request,
                   db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    command = LedgerAccountUpdate(**payload.model_dump())
    return _run_write(db, lambda: general_ledger.update_account(db, identity["company_id"], account_id, command))


@router.post("/vouchers", status_code=201)
def post_voucher(payload: ManualVoucherInput, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    command = VoucherCreate(
        voucher_date=payload.voucher_date,
        description=payload.description,
        source_type="manual",
        source_id=payload.source_id,
        lines=payload.lines,
    )
    def operation():
        general_ledger.lock_ledger_period(db, identity["company_id"])
        if general_ledger.has_reserved_expense_ledger(db, identity["company_id"],
                                                       [line.account_id for line in command.lines]):
            raise HTTPException(422, "Approved expense ledgers can only be used for reviewed expenses")
        return general_ledger.post_voucher(db, identity["company_id"], command)

    return _run_write(db, operation)


@router.post("/vouchers/{voucher_id}/reverse")
def reverse_voucher(
    voucher_id: UUID,
    payload: ManualVoucherReversalInput,
    request: Request,
    db: Session = Depends(get_db),
):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)

    def operation():
        original_is_manual = db.execute(text("""
            select 1 from gl_vouchers
            where company_id=:company and id=:id and posted and source_type='manual'
        """), {"company": identity["company_id"], "id": voucher_id}).scalar()
        if not original_is_manual:
            raise HTTPException(404, "Manually posted voucher not found")
        command = VoucherReversal(
            voucher_date=payload.voucher_date,
            description=payload.description,
            source_type="manual",
            source_id=payload.source_id,
        )
        return general_ledger.reverse_voucher(db, identity["company_id"], voucher_id, command)

    return _run_write(db, operation)


@router.post("/store-daily-closes/prepare")
def prepare_store_daily_close(payload: StoreDailyClosePrepareInput, request: Request,
                              db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    return _run_read(db, lambda: jsonable_encoder(store_daily_closing.prepare(db, identity["company_id"], payload)))


@router.get("/store-daily-closes")
def list_store_daily_closes(start: date, end: date, request: Request,
                            db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request)
    return _run_read(db, lambda: store_daily_closing.list_closes(
        db, identity["company_id"], start, end))


@router.post("/store-daily-closes", status_code=201)
def create_store_daily_close(payload: StoreDailyCloseInput, request: Request,
                             db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    return _run_write(db, lambda: store_daily_closing.create(
        db, identity["company_id"], payload))


@router.post("/store-daily-closes/{close_id}/reverse")
def reverse_store_daily_close(close_id: UUID, payload: StoreDailyCloseReversalInput,
                              request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _authorize(request, write=True, accounting_write=True)
    return _run_write(db, lambda: store_daily_closing.reverse(
        db, identity["company_id"], close_id, payload))


@router.get("/reports/trial-balance")
def get_trial_balance(as_of: date, request: Request, db: Session = Depends(get_db),
                      scope: Literal["manual", "all_posted"] = "manual", start: date | None = None):
    _require_enabled()
    identity = _report_identity(request, scope)
    if start is not None:
        return _run_report(db, lambda: general_ledger_interface.period_trial_balance(
            db, identity["company_id"], start, as_of, all_posted=scope == "all_posted"))
    return _run_report(
        db, lambda: general_ledger_interface.trial_balance(db, identity["company_id"], as_of,
                                                           all_posted=scope == "all_posted"),
        single_statement=True,
    )


@router.get("/reports/ledger-statements")
def get_ledger_statements(start: date, end: date, request: Request, db: Session = Depends(get_db),
                          scope: Literal["manual", "all_posted"] = "manual"):
    _require_enabled()
    identity = _report_identity(request, scope)
    return _run_report(db, lambda: general_ledger_interface.ledger_statements(
        db, identity["company_id"], start, end, all_posted=scope == "all_posted"))


@router.get("/reports/stock-valuation")
def get_stock_valuation(as_of: date, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _report_identity(request, "all_posted")
    return _run_report(db, lambda: general_ledger_interface.stock_valuation(db, identity["company_id"], as_of))


@router.get("/reports/source-coverage")
def get_source_coverage(as_of: date, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _report_identity(request, "all_posted")
    return _run_report(db, lambda: general_ledger_interface.source_coverage(db, identity["company_id"], as_of),
                       single_statement=True)


@router.get("/reports/cash-reconciliation")
def get_cash_reconciliation(as_of: date, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _report_identity(request, "all_posted")
    if os.getenv("TENALI_CASH_GL_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Cash ledger reconciliation is unavailable")
    return _run_report(db, lambda: general_ledger_interface.cash_reconciliation(db, identity["company_id"], as_of),
                       single_statement=True)


@router.get("/reports/test-sales-gst-activity")
def get_test_sales_gst_activity(start: date, end: date, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _report_identity(request, "all_posted")
    if os.getenv("TENALI_TEST_SALES_GST_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Test GST reporting is unavailable")
    if not books_access.allowed(db, "TENALI_TEST_SALES_GST_COMPANY_IDS", identity["company_id"]):
        raise HTTPException(403, "Tenant is not allowlisted for test GST posting")
    def operation():
        company = identity["company_id"]
        if identity.get("role") != "accountant":
            company, _ = _authorize_test_gst_review(db, identity)
        return jsonable_encoder(general_ledger_interface.test_sales_gst_activity(db, str(company), start, end),
                                custom_encoder={Decimal: lambda value: format(value, "f")})

    return _run_read(db, operation)


@router.get("/reports/test-purchase-gst-activity")
def get_test_purchase_gst_activity(start: date, end: date, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _report_identity(request, "all_posted")
    check_module(identity, "/purchases")
    if os.getenv("TENALI_TEST_PURCHASE_GST_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "Test purchase GST reporting is unavailable")
    try:
        company, reviewer = UUID(str(identity.get("company_id"))), UUID(str(identity.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant and reviewer identity are required") from None
    if not books_access.allowed(db, "TENALI_TEST_PURCHASE_GST_COMPANY_IDS", company):
        raise HTTPException(403, "Tenant is not allowlisted for test GST purchases")

    def operation():
        context = db.info.get("tenant_context") or {}
        if (db.info.get("reviewer_proof_required") is not True
                or str(context.get("company_id")) != str(company)
                or str(context.get("user_id")) != str(reviewer)
                or context.get("role") != identity.get("role")):
            raise HTTPException(503, "Protected reviewer session is required")
        if identity.get("role") != "accountant":
            try:
                authorize_scoped_reviewer(db, company, reviewer)
            except ReviewerProofUnavailable:
                raise HTTPException(503, "GST reviewer proof is unavailable") from None
        return jsonable_encoder(general_ledger_interface.test_purchase_gst_activity(db, str(company), start, end),
                                custom_encoder={Decimal: lambda value: format(value, "f")})

    return _run_read(db, operation)


@router.get("/reports/profit-and-loss")
def get_profit_and_loss(start: date, end: date, request: Request, db: Session = Depends(get_db),
                        scope: Literal["manual", "all_posted"] = "manual"):
    _require_enabled()
    identity = _report_identity(request, scope)
    return _run_report(
        db, lambda: general_ledger_interface.profit_and_loss(db, identity["company_id"], start, end,
                                                             all_posted=scope == "all_posted"),
        single_statement=True,
    )


@router.get("/reports/balance-sheet")
def get_balance_sheet(as_of: date, request: Request, db: Session = Depends(get_db),
                      scope: Literal["manual", "all_posted"] = "manual"):
    _require_enabled()
    identity = _report_identity(request, scope)
    return _run_report(
        db, lambda: general_ledger_interface.balance_sheet(db, identity["company_id"], as_of,
                                                            all_posted=scope == "all_posted"),
        single_statement=True,
    )


@router.get("/reports/account-ledger/{account_id}")
def get_account_ledger(
    account_id: UUID, start: date, end: date, request: Request,
    limit: int = Query(100, ge=1, le=500), cursor: str | None = Query(None, max_length=1000),
    db: Session = Depends(get_db), scope: Literal["manual", "all_posted"] = "manual",
):
    _require_enabled()
    identity = _report_identity(request, scope)
    return _run_report(
        db, lambda: general_ledger_interface.account_ledger(
            db, identity["company_id"], account_id, start, end, limit, cursor, all_posted=scope == "all_posted"
        ),
        single_statement=True,
    )


@router.get("/reports/ledger-directory")
def get_ledger_directory(as_of: date, request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    identity = _report_identity(request, "all_posted")
    from app.services import ledger_directory
    return _run_report(db, lambda: ledger_directory.directory(db, identity["company_id"], as_of))


@router.get("/reports/day-book")
def get_day_book(
    start: date, end: date, request: Request,
    limit: int = Query(50, ge=1, le=200), cursor: str | None = Query(None, max_length=1000),
    db: Session = Depends(get_db), scope: Literal["manual", "all_posted"] = "manual",
):
    _require_enabled()
    identity = _report_identity(request, scope)
    return _run_report(
        db, lambda: general_ledger_interface.day_book(
            db, identity["company_id"], start, end, limit, cursor, all_posted=scope == "all_posted"),
        single_statement=True,
    )
