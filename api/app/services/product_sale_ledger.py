"""Transaction-owned goods sale, stock issue, COGS, output GST and receivable posting."""

import hashlib
import json
import os
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.collections import ReceivablePaymentCreate
from app.services import books_access
from app.services.billing_service import BillingService
from app.services.collections_service import CollectionsService
from app.services.period_lock_service import lock_period_for_write
from app.services.payment_accounts import channel_for, deposit_account, resolve_payment_account
from uuid import UUID


ACCOUNTING_ROLES = {"owner", "admin", "accountant"}
BILLING_ROLES = ACCOUNTING_ROLES | {"staff"}


def _require_allowed(db, company: str, roles=ACCOUNTING_ROLES) -> None:
    if os.getenv("TENALI_LEDGER_SALES_ENABLED", "").lower() != "true":
        raise HTTPException(404, "Ledger product sales are unavailable")
    context = db.info.get("tenant_context") or {}
    if (str(context.get("company_id")) != company
            or not books_access.allowed(db, "TENALI_LEDGER_SALES_COMPANY_IDS", company)
            or context.get("role") not in roles):
        raise HTTPException(403, "Allowlisted workspace accountant access is required")


def _has_fulfilment_sales(db) -> bool:
    return db.execute(text(
        "select to_regprocedure('public.post_product_sale_from(uuid,uuid,uuid,uuid,uuid,uuid,text)') is not null"
    )).scalar_one()


def ledger_goods_active(db, company: str) -> bool:
    """True when this tenant's stock is fenced to ledger-valued writers (plain billing cannot issue stock)."""
    from app.services.inventory_valuation_transfer import is_test_inventory_fenced
    return is_test_inventory_fenced(db, company)


def ledger_sales_required(db, company: str) -> bool:
    """True when counter sales must go through the ledger sale path so none skip the books."""
    return (os.getenv("TENALI_LEDGER_SALES_ENABLED", "").lower() == "true"
            and books_access.allowed(db, "TENALI_LEDGER_SALES_COMPANY_IDS", company)
            and ledger_goods_active(db, company) and get_defaults(db, company) is not None)


def get_defaults(db, company_id):
    company = str(company_id)
    if not _has_fulfilment_sales(db):
        return None
    row = db.execute(text("""select mapping_id,inventory_account_id,cogs_account_id,updated_at
        from ledger_sale_defaults where company_id=:company"""), {"company": company}).mappings().first()
    return dict(row) if row else None


def set_defaults(db, company_id, mapping_id, inventory_account_id, cogs_account_id):
    company = str(company_id)
    _require_allowed(db, company)
    if not _has_fulfilment_sales(db):
        raise HTTPException(503, "Fulfilment-store sale migration is not installed")
    actor = (db.info.get("tenant_context") or {}).get("user_id")
    if not db.execute(text("select 1 from sales_gst_mapping_reviews where company_id=:company and id=:id"),
                      {"company": company, "id": mapping_id}).first():
        raise HTTPException(404, "Sales mapping review not found")
    kinds = {str(identity): kind for identity, kind in db.execute(text("""select id,account_type from gl_accounts
            where company_id=:company and is_active and id in (:inventory,:cogs)"""),
        {"company": company, "inventory": inventory_account_id, "cogs": cogs_account_id}).all()}
    if (str(inventory_account_id) == str(cogs_account_id) or kinds.get(str(inventory_account_id)) != "asset"
            or kinds.get(str(cogs_account_id)) != "expense"):
        raise HTTPException(422, "Choose the fenced inventory asset ledger and an active expense ledger for cost of goods sold")
    db.execute(text("""insert into ledger_sale_defaults(company_id,mapping_id,inventory_account_id,cogs_account_id,updated_by)
        values(:company,:mapping,:inventory,:cogs,:actor)
        on conflict(company_id) do update set mapping_id=excluded.mapping_id,
            inventory_account_id=excluded.inventory_account_id,
            cogs_account_id=excluded.cogs_account_id,updated_by=excluded.updated_by,updated_at=clock_timestamp()"""),
        {"company": company, "mapping": mapping_id, "inventory": inventory_account_id,
         "cogs": cogs_account_id, "actor": actor})
    return get_defaults(db, company)


def create_with_defaults(db, company_id, invoice):
    """Post an automatically raised sale (online dispatch or pickup) with the tenant's ledger sale defaults."""
    from app.schemas.general_ledger_http import ProductSaleLedgerInput

    company = str(company_id)
    defaults = get_defaults(db, company)
    if not defaults:
        raise HTTPException(409, "Set the ledger sale defaults (sales mapping and COGS ledger) before invoicing online orders")
    payload = ProductSaleLedgerInput(invoice=invoice, mapping_id=defaults["mapping_id"],
                                     inventory_account_id=defaults["inventory_account_id"],
                                     cogs_account_id=defaults["cogs_account_id"],
                                     confirmation="POST SALE AND ISSUE GOODS")
    from sqlalchemy.exc import DBAPIError
    try:
        return create(db, company, payload)
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) in {"23514", "23503", "22P02", "22003"}:
            db.rollback()
            raise HTTPException(422, "Order cannot be invoiced: check valued stock at the fulfilment store, "
                                     "today's open period and the ledger sale defaults") from None
        raise


def create(db, company_id, payload):
    company = str(company_id)
    _require_allowed(db, company, BILLING_ROLES)
    invoice = payload.invoice
    fulfilment = _has_fulfilment_sales(db)
    store_mismatch = bool(invoice.stock_store_id and invoice.store_id and invoice.stock_store_id != invoice.store_id)
    if (not invoice.idempotency_key or not invoice.lines
            or (not fulfilment and any(not line.product_id for line in invoice.lines))
            or "sales_gl_service_attestation" in invoice.model_fields_set
            or (store_mismatch and not fulfilment)):
        raise HTTPException(422, "Ledger sales require itemized lines (existing products or services) from the billing store and a submission key")
    received = invoice.amount_received or Decimal("0")
    if received and not invoice.account_id and channel_for(invoice.payment_mode):
        from app.services.stores_service import get_store as _get_store
        store_id = str(invoice.store_id) if invoice.store_id else str(_get_store(db, company, None)["id"])
        invoice.account_id = UUID(resolve_payment_account(db, company, store_id, invoice.payment_mode))
    if received and (not invoice.account_id or not (invoice.payment_mode or "").strip()):
        raise HTTPException(422, "An initial collection requires its actual cash/bank/UPI account and payment mode")
    if received:
        account_store = db.execute(text("""select store_id from accounts
            where company_id=:company and id=:account and is_active"""),
            {"company": company, "account": invoice.account_id}).first()
        if not account_store:
            raise HTTPException(404, "Account not found")
        if account_store[0] and invoice.store_id and str(account_store[0]) != str(invoice.store_id):
            raise HTTPException(422, "This account belongs to another store. Choose one of this store's accounts or a company account.")
        invoice.account_id = UUID(deposit_account(db, company, invoice.account_id))
    if not db.execute(text("select to_regclass('public.product_sale_postings') is not null")).scalar_one():
        raise HTTPException(503, "Product sale ledger migration is not installed")
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    lock_period_for_write(db, company, "Product sale ledger")
    unpaid = invoice.model_copy(update={
        "amount_received": Decimal("0"), "account_id": None, "payment_mode": None,
        "auto_create_receivable": True,
    })
    created = BillingService(db).create_invoice(company, unpaid, commit=False, ledger_goods_sale=True)
    if fulfilment:
        from app.services.stores_service import get_store
        store = get_store(db, company, str(created["store_id"]))
        stock_store = (str(invoice.stock_store_id) if invoice.stock_store_id
                       else str(store["fulfilment_store_id"] or store["id"]))
        posted = db.execute(text("""select * from public.post_product_sale_from(
            :company,:invoice,:stock_store,:mapping,:inventory,:cogs,:digest)"""),
            {"company": company, "invoice": created["id"], "stock_store": stock_store,
             "mapping": payload.mapping_id, "inventory": payload.inventory_account_id,
             "cogs": payload.cogs_account_id, "digest": digest}).mappings().one()
    else:
        posted = db.execute(text("""select * from public.post_product_sale(
            :company,:invoice,:mapping,:inventory,:cogs,:digest)"""),
            {"company": company, "invoice": created["id"], "mapping": payload.mapping_id,
             "inventory": payload.inventory_account_id, "cogs": payload.cogs_account_id,
             "digest": digest}).mappings().one()
    if received:
        receivable = db.execute(text("""select id from receivables
            where company_id=:company and invoice_id=:invoice"""),
            {"company": company, "invoice": created["id"]}).scalar_one()
        CollectionsService(db).collect_receivable(str(receivable), company, ReceivablePaymentCreate(
            amount=received, account_id=invoice.account_id, payment_mode=invoice.payment_mode,
            idempotency_key="sale-initial-" + hashlib.sha256(invoice.idempotency_key.encode()).hexdigest(),
            payment_date=created["invoice_date"], reference=invoice.reference,
            notes=f"Collection for {created['invoice_number']}",
        ), commit=False)
    current = db.execute(text("""select i.*,p.legal_name as customer_name
        from invoices i join parties p on p.company_id=i.company_id and p.id=i.customer_party_id
        where i.company_id=:company and i.id=:id"""),
        {"company": company, "id": created["id"]}).mappings().one()
    result = dict(current)
    result["balance_amount"] = current["total"] - current["amount_received"]
    result["test_sales_gst_voucher_id"] = posted["voucher_id"]
    return {"invoice": result, "voucher_id": posted["voucher_id"], "cost_of_goods": posted["cost_of_goods"],
            "replayed": posted["replayed"], "scope": "test_only"}


def write_off(db, company_id, payload):
    company = str(company_id)
    _require_allowed(db, company)
    if not db.execute(text("select to_regclass('public.stock_writeoff_postings') is not null")).scalar_one():
        raise HTTPException(503, "Stock write-off migration is not installed")
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    lock_period_for_write(db, company, "Stock write-off")
    inventory = payload.inventory_account_id
    if inventory is None:
        from app.services.purchase_returns import inventory_ledger
        inventory = inventory_ledger(db, company)
        if inventory is None:
            raise HTTPException(422, "Set the ledger sale defaults (inventory ledger) before writing off stock")
    row = db.execute(text("""select * from public.post_stock_writeoff(:company,:store,:product,:variant,
        :quantity,:loss,:inventory,:reason,:key,:digest)"""),
        {"company": company, "store": payload.store_id, "product": payload.product_id,
         "variant": payload.variant_id, "quantity": payload.quantity, "loss": payload.loss_account_id,
         "inventory": inventory, "reason": payload.reason, "key": payload.request_key,
         "digest": digest}).mappings().one()
    return {"id": row["writeoff_id"], "voucher_id": row["voucher_id"], "value": row["value"],
            "replayed": row["replayed"], "scope": "test_only"}


def _returns_installed(db) -> bool:
    return db.execute(text("select to_regclass('public.product_sale_returns') is not null")).scalar_one()


def return_sale(db, company_id, payload):
    company = str(company_id)
    _require_allowed(db, company)
    if not _returns_installed(db):
        raise HTTPException(503, "Sales return migration is not installed")
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    lock_period_for_write(db, company, "Sales return")
    lines = [{"line": line.line, "quantity": format(line.quantity, "f")} for line in payload.lines]
    row = db.execute(text("""select * from public.post_product_sale_return(:company,:invoice,
        cast(:lines as jsonb),:refund,:reason,:key,:digest)"""),
        {"company": company, "invoice": payload.invoice_id, "lines": json.dumps(lines),
         "refund": payload.refund_account_id, "reason": payload.reason, "key": payload.request_key,
         "digest": digest}).mappings().one()
    return {"id": row["return_id"], "voucher_id": row["voucher_id"],
            "refund_transaction_id": row["refund_transaction_id"], "total": row["total"],
            "cost_of_goods": row["cost_of_goods"], "replayed": row["replayed"]}


def returnable_sales(db, company_id, search: str | None = None, limit: int = 20):
    """Fully collected ledger goods sales with the quantity still returnable on each goods line."""
    company = str(company_id)
    if not _returns_installed(db):
        return []
    rows = db.execute(text("""select i.id,i.invoice_number,i.invoice_date,i.total,i.amount_received,i.store_id,
            s.name as store_name,p.legal_name as customer_name,i.document_data->'lines' as lines,
            coalesce((select jsonb_agg(x) from product_sale_returns r, jsonb_array_elements(r.lines) x
                where r.company_id=i.company_id and r.invoice_id=i.id),'[]'::jsonb) as returned
        from product_sale_postings ps join invoices i on i.company_id=ps.company_id and i.id=ps.invoice_id
        join parties p on p.company_id=i.company_id and p.id=i.customer_party_id
        left join stores s on s.company_id=i.company_id and s.id=i.store_id
        where ps.company_id=:company and (cast(:search as text) is null
            or i.invoice_number ilike '%' || cast(:search as text) || '%'
            or p.legal_name ilike '%' || cast(:search as text) || '%')
        order by i.created_at desc limit :limit"""),
        {"company": company, "search": (search or "").strip() or None, "limit": limit}).mappings().all()
    result = []
    for row in rows:
        returned: dict[int, Decimal] = {}
        for item in row["returned"] or []:
            returned[int(item["line"])] = returned.get(int(item["line"]), Decimal("0")) + Decimal(str(item["quantity"]))
        lines = []
        for number, item in enumerate(row["lines"] or [], 1):
            if not item.get("product_id"):
                continue
            sold = Decimal(str(item.get("quantity") or "0"))
            lines.append({"line": number, "product_id": item.get("product_id"), "variant_id": item.get("variant_id"),
                          "name": item.get("name") or item.get("description") or "Item",
                          "quantity": sold, "returned": returned.get(number, Decimal("0")),
                          "returnable": sold - returned.get(number, Decimal("0")),
                          "total": Decimal(str(item.get("total") or "0"))})
        result.append({"id": row["id"], "invoice_number": row["invoice_number"], "invoice_date": row["invoice_date"],
                       "customer_name": row["customer_name"], "store_id": row["store_id"],
                       "store_name": row["store_name"], "total": row["total"],
                       "fully_collected": row["amount_received"] == row["total"], "lines": lines})
    return result


def list_returns(db, company_id, limit: int = 50):
    company = str(company_id)
    if not _returns_installed(db):
        return []
    rows = db.execute(text("""select r.id,r.return_date,r.invoice_id,i.invoice_number,p.legal_name as customer_name,
            r.subtotal,r.gst_total,r.total,r.cost_of_goods,r.voucher_id,r.refund_account_id,
            a.nickname as refund_account_name,r.refund_transaction_id,r.reason,r.lines,r.created_at
        from product_sale_returns r join invoices i on i.company_id=r.company_id and i.id=r.invoice_id
        join parties p on p.company_id=i.company_id and p.id=i.customer_party_id
        left join accounts a on a.company_id=r.company_id and a.id=r.refund_account_id
        where r.company_id=:company order by r.created_at desc limit :limit"""),
        {"company": company, "limit": limit}).mappings().all()
    return [dict(row) for row in rows]
