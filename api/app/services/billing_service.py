from __future__ import annotations

import csv
import json
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from io import StringIO

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.billing import InvoiceCreate
from app.services.collection_ledger import lock_invoice_receivables, sync_receivable
from app.services.document_numbers import next_document_number
from app.services.financial_amounts import MAX_MONEY, document_total
from app.services.period_lock_service import assert_period_open, lock_period_for_write
from app.services.invoice_document import build_invoice_document
from app.services.masters_service import MastersService
from app.services.commerce_stock import resolve_product_lines, book_stock
from app.services.posting_service import replay_posting, finish_posting, request_hash
from app.services.runtime_schema import managed_schema
from app.services.access import allowed_stores
from app.services.stores_service import get_store, stock_store
from app.services.payment_accounts import channel_for, deposit_account, resolve_payment_account
from uuid import UUID
from app.services import sales_gl
from app.services import test_goods_sale


def _sales_register_components(invoice_number: str, lines, gst_total: Decimal):
    if lines is None or lines == []:
        return None
    names = ("cgst", "sgst", "igst")

    def invalid():
        raise HTTPException(422, f"Invoice {invoice_number} has incomplete or inconsistent GST components")

    if not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines):
        invalid()
    if not any(name in line for line in lines for name in names):
        return None
    if any(name not in line for line in lines for name in names):
        invalid()
    with localcontext() as context:
        context.prec = 50
        totals = [Decimal("0.00")] * 3
        for line in lines:
            for index, name in enumerate(names):
                try:
                    value = Decimal(str(line[name]))
                    if (not value.is_finite() or value < 0 or value > MAX_MONEY
                            or value.quantize(Decimal("0.01")) != value):
                        invalid()
                except (InvalidOperation, ValueError):
                    invalid()
                totals[index] += value
        if sum(totals, Decimal("0.00")) != gst_total:
            invalid()
    return tuple(totals)


class BillingService:
    def __init__(self, db: Session):
        self.db = db

    def _resolve_company_id(self, company_id: str | None) -> str:
        if company_id:
            return company_id

        first_company = self.db.execute(
            text("select id from companies where is_active = true order by created_at asc limit 1")
        ).scalar_one_or_none()
        if not first_company:
            raise HTTPException(status_code=404, detail="No company configured")
        return str(first_company)

    def _ensure_tables(self) -> None:
        if managed_schema(self.db): return
        self.db.execute(
            text(
                """
                create table if not exists invoices (
                    id uuid primary key default gen_random_uuid(),
                    company_id uuid not null references companies(id),
                    invoice_number text not null,
                    customer_party_id uuid not null references parties(id),
                    customer_gst text,
                    invoice_date date not null default current_date,
                    subtotal numeric(14,2) not null default 0,
                    gst_total numeric(14,2) not null default 0,
                    total numeric(14,2) not null default 0,
                    payment_mode text,
                    account_id uuid references accounts(id),
                    reference text,
                    status text not null default 'POSTED',
                    collection_status text not null default 'UNPAID' check (collection_status in ('UNPAID','PARTIAL','SETTLED','BAD_DEBT')),
                    amount_received numeric(14,2) not null default 0,
                    due_date date,
                    reminder_date date,
                    bad_debt_reason text,
                    created_by uuid references user_profiles(id),
                    created_at timestamptz not null default now(),
                    unique(company_id, invoice_number)
                )
                """
            )
        )
        self.db.execute(
            text(
                "alter table invoices add column if not exists collection_status text not null default 'UNPAID'"
            )
        )
        self.db.execute(
            text("alter table invoices add column if not exists amount_received numeric(14,2) not null default 0")
        )
        self.db.execute(text("alter table invoices add column if not exists due_date date"))
        self.db.execute(text("alter table invoices add column if not exists reminder_date date"))
        self.db.execute(text("alter table invoices add column if not exists bad_debt_reason text"))
        self.db.execute(text("alter table invoices add column if not exists document_data jsonb"))
        self.db.execute(
            text(
                """
                create table if not exists receivables (
                    id uuid primary key default gen_random_uuid(),
                    company_id uuid not null references companies(id),
                    party_id uuid not null references parties(id),
                    invoice_id uuid references invoices(id),
                    reference text,
                    amount_due numeric(14,2) not null check (amount_due > 0),
                    amount_received numeric(14,2) not null default 0,
                    status text not null default 'UNPAID' check (status in ('UNPAID','PARTIAL','SETTLED','BAD_DEBT')),
                    due_date date,
                    reminder_date date,
                    last_reminded_at timestamptz,
                    bad_debt_reason text,
                    notes text,
                    created_by uuid references user_profiles(id),
                    created_at timestamptz not null default now(),
                    updated_at timestamptz not null default now()
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                create table if not exists invoice_sequences (
                    id uuid primary key default gen_random_uuid(),
                    company_id uuid not null references companies(id),
                    year integer not null,
                    month integer not null,
                    last_number integer not null default 0,
                    unique(company_id, year, month)
                )
                """
            )
        )
        self.db.execute(
            text(
                """
                create table if not exists invoice_reconcile_runs (
                    id uuid primary key default gen_random_uuid(),
                    company_id uuid not null references companies(id),
                    healed_count integer not null default 0,
                    triggered_by text,
                    created_at timestamptz not null default now()
                )
                """
            )
        )
        self.db.execute(
            text(
                "create index if not exists idx_invoice_reconcile_runs_company_date on invoice_reconcile_runs(company_id, created_at desc)"
            )
        )

    def _new_invoice_number(self, company_id: str, store: dict, invoice_date: date) -> str:
        return next_document_number(self.db, company_id, store, "invoice", invoice_date)

    def _reconcile_invoice_collection_fields(self, company_id: str) -> int:
        invoice_ids = self.db.execute(
            text(
                """
                select distinct r.invoice_id
                from receivables r
                join invoices i on i.id = r.invoice_id and i.company_id = r.company_id
                where r.company_id = :company_id and i.status <> 'CANCELLED'
                order by r.invoice_id
                """
            ),
            {"company_id": company_id},
        ).scalars().all()
        healed_count = 0
        for invoice_id in invoice_ids:
            invoice, receivable = lock_invoice_receivables(self.db, company_id, str(invoice_id))
            if receivable and invoice["status"] != "CANCELLED":
                _, _, changed = sync_receivable(self.db, company_id, receivable, invoice)
                healed_count += int(changed)
        return healed_count

    def reconcile_invoices(self, company_id: str | None, triggered_by: str | None = None) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)
        healed_count = self._reconcile_invoice_collection_fields(company_id=resolved_company_id)
        self.db.execute(
            text(
                """
                insert into invoice_reconcile_runs (
                    company_id,
                    healed_count,
                    triggered_by
                ) values (
                    :company_id,
                    :healed_count,
                    :triggered_by
                )
                """
            ),
            {
                "company_id": resolved_company_id,
                "healed_count": healed_count,
                "triggered_by": triggered_by,
            },
        )
        self.db.commit()
        return {"healed_count": healed_count}

    def list_reconcile_runs(self, company_id: str | None, limit: int = 10, offset: int = 0) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)
        safe_limit = min(max(limit, 1), 100)
        safe_offset = max(offset, 0)

        total = self.db.execute(
            text(
                """
                select count(*)
                from invoice_reconcile_runs
                where company_id = :company_id
                """
            ),
            {"company_id": resolved_company_id},
        ).scalar_one()

        rows = self.db.execute(
            text(
                """
                select id, company_id, healed_count, triggered_by, created_at
                from invoice_reconcile_runs
                where company_id = :company_id
                order by created_at desc
                limit :limit
                offset :offset
                """
            ),
            {"company_id": resolved_company_id, "limit": safe_limit, "offset": safe_offset},
        ).mappings().all()
        return {
            "items": [dict(row) for row in rows],
            "total": int(total or 0),
            "limit": safe_limit,
            "offset": safe_offset,
        }

    def export_reconcile_runs_csv(self, company_id: str | None) -> str:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)
        rows = self.db.execute(text("""
            select created_at, healed_count, triggered_by from invoice_reconcile_runs
            where company_id = :company_id order by created_at desc, id desc
        """), {"company_id": resolved_company_id}).mappings()
        output = StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["run_at", "healed_count", "triggered_by"])
        for row in rows:
            writer.writerow([row["created_at"], row["healed_count"], row["triggered_by"] or ""])
        return output.getvalue()

    def create_invoice(self, company_id: str | None, payload: InvoiceCreate, *, commit: bool = True,
                       test_goods_sales_mapping_id=None, ledger_goods_sale: bool = False) -> dict:
        payload = payload.model_copy(deep=True)
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)
        if test_goods_sales_mapping_id is not None:
            test_goods_sale.authorize(self.db, resolved_company_id)
            if (not payload.idempotency_key or not payload.auto_create_receivable
                    or payload.amount_received != 0 or payload.account_id is not None
                    or payload.payment_mode or payload.sales_gl_service_attestation is not None
                    or len(payload.lines) != 1 or not payload.lines[0].product_id):
                raise HTTPException(422, "Test goods sales require one unpaid product line, a receivable and a submission key")
        lock_period_for_write(self.db, resolved_company_id, "Invoice posting")
        original_hash=request_hash(payload)
        cached=replay_posting(self.db,resolved_company_id,"invoice",payload)
        sales_policy = sales_gl.policy_for_invoice(self.db, resolved_company_id)
        attestation_supplied = "sales_gl_service_attestation" in payload.model_fields_set
        if attestation_supplied and not sales_policy:
            raise HTTPException(422, "A sales ledger attestation requires an active tenant policy")
        if cached is not None:
            if test_goods_sales_mapping_id is not None:
                if not test_goods_sale.is_linked(self.db, resolved_company_id, cached.get("id")):
                    raise HTTPException(409, "Saved invoice has no linked test goods sale")
                mapping = self.db.execute(text("""select mapping_id from public.test_goods_sales_links
                    where company_id=:company and invoice_id=:invoice"""),
                    {"company": resolved_company_id, "invoice": cached["id"]}).scalar_one()
                if str(mapping) != str(test_goods_sales_mapping_id):
                    raise HTTPException(409, "Invoice was posted with a different goods mapping")
            if attestation_supplied:
                if payload.sales_gl_service_attestation is not True:
                    raise HTTPException(422, "Sales ledger service attestation must be true")
                invoice_id = cached.get("id")
                voucher_id = None
                if invoice_id:
                    voucher_id = self.db.execute(text("""
                        select sales_gl_voucher_id from invoices
                        where id=:invoice and company_id=:company
                    """), {"invoice": str(invoice_id), "company": resolved_company_id}).scalar_one_or_none()
                if voucher_id is None:
                    raise HTTPException(409, "Saved invoice has no linked sales ledger voucher")
            return cached

        sales_gl.assert_disabled_policy_allows_new_invoice(self.db, resolved_company_id)
        customer = self.db.execute(
            text(
                """
                select id, legal_name, gst_number, address
                from parties
                where id = :party_id and company_id = :company_id and is_active = true
                """
            ),
            {"party_id": str(payload.customer_party_id), "company_id": resolved_company_id},
        ).mappings().first()
        if not customer:
            raise HTTPException(status_code=404, detail="Customer party not found")
        store = get_store(self.db, resolved_company_id, str(payload.store_id) if payload.store_id else None)
        stock_store_id = str(payload.stock_store_id) if payload.stock_store_id else str(store["fulfilment_store_id"] or store["id"])
        if test_goods_sales_mapping_id is not None and stock_store_id != str(store["id"]):
            raise HTTPException(422, "Test goods sales require the invoice store to hold the issued stock")
        if not stock_store(self.db, resolved_company_id, stock_store_id):
            raise HTTPException(422, "Stock store not found")

        company = self.db.execute(
            text("select company_name, address, gst_number, gst_registered, udyam_number, logo_url, phone, email, website, invoice_settings, prices_include_gst from companies where id = :company_id"),
            {"company_id": resolved_company_id},
        ).mappings().one()
        document_data = None
        if payload.lines:
            resolve_product_lines(self.db, resolved_company_id, payload.lines, require_hsn=bool(company["gst_registered"]))
            if company["gst_registered"]:
                MastersService(self.db).apply_hsn_rates(payload.lines, resolved_company_id)
            document_data = build_invoice_document(payload, dict(company), dict(customer), store, bool(company["prices_include_gst"]))
            payload.subtotal = Decimal(document_data["subtotal"])
            payload.gst_total = Decimal(document_data["gst_total"])
            payload.total = Decimal(document_data["total"])
        elif not company["gst_registered"] and payload.gst_total:
            raise HTTPException(422, "GST cannot be charged when the company is not GST registered")

        if payload.subtotal < 0 or payload.gst_total < 0:
            raise HTTPException(status_code=422, detail="subtotal and gst_total must be non-negative")

        total_amount = document_total(payload.subtotal, payload.gst_total, payload.total)
        total = total_amount
        amount_received = payload.amount_received
        if amount_received < Decimal("0"):
            raise HTTPException(status_code=422, detail="amount_received cannot be negative")
        if amount_received > total_amount:
            raise HTTPException(status_code=422, detail="amount_received cannot exceed total")

        if payload.amount_received > 0 and not (payload.payment_mode or "").strip():
            raise HTTPException(status_code=422, detail="payment_mode required when amount_received > 0")
        if payload.amount_received > 0 and not payload.account_id and channel_for(payload.payment_mode):
            payload.account_id = UUID(resolve_payment_account(self.db, resolved_company_id, str(store["id"]), payload.payment_mode))
        if payload.amount_received > 0 and not payload.account_id:
            raise HTTPException(status_code=422, detail="account_id required when amount_received > 0")

        if payload.account_id:
            account = self.db.execute(
                text(
                    """
                    select id, store_id
                    from accounts
                    where id = :account_id and company_id = :company_id and is_active = true
                    """
                ),
                {"account_id": str(payload.account_id), "company_id": resolved_company_id},
            ).mappings().first()
            if not account:
                raise HTTPException(status_code=404, detail="Account not found")
            if account["store_id"] and str(account["store_id"]) != str(store["id"]):
                raise HTTPException(status_code=422,
                                    detail="This account belongs to another store. Choose one of this store's accounts or a company account.")
            if payload.amount_received > 0:
                payload.account_id = UUID(deposit_account(self.db, resolved_company_id, payload.account_id))

        balance = total_amount - amount_received
        if balance <= Decimal("0.0001"):
            collection_status = "SETTLED"
        elif amount_received > Decimal("0"):
            collection_status = "PARTIAL"
        else:
            collection_status = "UNPAID"

        invoice_date_value = payload.invoice_date or date.today()
        if sales_policy:
            if test_goods_sales_mapping_id is not None:
                raise HTTPException(422, "Test goods sales cannot use a service sales ledger policy")
            sales_gl.validate_request(payload, document_data)
        if test_goods_sales_mapping_id is not None and (not document_data or Decimal(document_data["gst_total"]) != 0):
            raise HTTPException(422, "Test goods sales require an itemized zero-tax invoice")
        assert_period_open(
            db=self.db,
            company_id=resolved_company_id,
            transaction_date=invoice_date_value,
            action_label="Posting invoice",
        )

        invoice_row = self.db.execute(
            text(
                """
                insert into invoices (
                    company_id,
                    store_id,
                    invoice_number,
                    customer_party_id,
                    customer_gst,
                    invoice_date,
                    subtotal,
                    gst_total,
                    total,
                    payment_mode,
                    account_id,
                    reference,
                    status,
                    collection_status,
                    amount_received,
                    due_date,
                    reminder_date,
                    document_data
                ) values (
                    :company_id,
                    :store_id,
                    :invoice_number,
                    :customer_party_id,
                    :customer_gst,
                    :invoice_date,
                    :subtotal,
                    :gst_total,
                    :total,
                    :payment_mode,
                    :account_id,
                    :reference,
                    'POSTED',
                    :collection_status,
                    :amount_received,
                    :due_date,
                    :reminder_date,
                    cast(:document_data as jsonb)
                )
                returning
                    id,
                    company_id,
                    store_id,
                    invoice_number,
                    customer_party_id,
                    customer_gst,
                    invoice_date,
                    subtotal,
                    gst_total,
                    total,
                    payment_mode,
                    account_id,
                    reference,
                    status,
                    collection_status,
                    amount_received,
                    due_date,
                    reminder_date,
                    bad_debt_reason,
                    created_at
                """
            ),
            {
                "company_id": resolved_company_id,
                "store_id": str(store["id"]),
                "invoice_number": self._new_invoice_number(resolved_company_id, store, invoice_date_value),
                "customer_party_id": str(payload.customer_party_id),
                "customer_gst": customer["gst_number"],
                "invoice_date": invoice_date_value,
                "subtotal": payload.subtotal,
                "gst_total": payload.gst_total,
                "total": total,
                "payment_mode": payload.payment_mode.strip() if payload.payment_mode else None,
                "account_id": str(payload.account_id) if payload.account_id else None,
                "reference": payload.reference,
                "collection_status": collection_status,
                "amount_received": amount_received,
                "due_date": payload.due_date,
                "reminder_date": payload.reminder_date,
                "document_data": json.dumps(document_data) if document_data else None,
            },
        ).mappings().first()

        if not invoice_row:
            raise HTTPException(status_code=500, detail="Failed to create invoice")

        invoice_id = str(invoice_row["id"])

        if payload.auto_create_receivable:
            self.db.execute(
                text(
                    """
                    insert into receivables (
                        company_id,
                        party_id,
                        invoice_id,
                        reference,
                        amount_due,
                        amount_received,
                        status,
                        due_date,
                        reminder_date,
                        notes,
                        updated_at
                    ) values (
                        :company_id,
                        :party_id,
                        :invoice_id,
                        :reference,
                        :amount_due,
                        :amount_received,
                        :status,
                        :due_date,
                        :reminder_date,
                        :notes,
                        now()
                    )
                    """
                ),
                {
                    "company_id": resolved_company_id,
                    "party_id": str(payload.customer_party_id),
                    "invoice_id": invoice_id,
                    "reference": payload.reference or invoice_row["invoice_number"],
                    "amount_due": total,
                    "amount_received": amount_received,
                    "status": collection_status,
                    "due_date": payload.due_date,
                    "reminder_date": payload.reminder_date,
                    "notes": payload.notes,
                },
            )

        if amount_received > 0 and payload.account_id:
            self.db.execute(
                text(
                    """
                    insert into account_transactions (
                        company_id,
                        from_account_id,
                        to_account_id,
                        amount,
                        payment_mode,
                        reference,
                        category,
                        description,
                        transaction_date,
                        source_type,
                        source_id
                    ) values (
                        :company_id,
                        null,
                        :to_account_id,
                        :amount,
                        :payment_mode,
                        :reference,
                        'sales_collection',
                        :description,
                        :transaction_date,
                        'invoice',
                        :source_id
                    )
                    """
                ),
                {
                    "company_id": resolved_company_id,
                    "to_account_id": str(payload.account_id),
                    "amount": amount_received,
                    "payment_mode": payload.payment_mode.strip() if payload.payment_mode else None,
                    "reference": payload.reference,
                    "description": f"Collection for {invoice_row['invoice_number']}",
                    "transaction_date": invoice_date_value,
                    "source_id": invoice_id,
                },
            )

        if document_data and test_goods_sales_mapping_id is None and not ledger_goods_sale:
            book_stock(self.db,resolved_company_id,document_data["lines"],"OUT","invoice",invoice_id,stock_store_id)
        if sales_policy:
            sales_gl.post_invoice(self.db, resolved_company_id, invoice_row, document_data, sales_policy)
        result = {
            **dict(invoice_row),
            "customer_name": customer["legal_name"],
            "document_data": document_data,
        }
        finish_posting(self.db,resolved_company_id,"invoice",payload,result,original_hash)
        if test_goods_sales_mapping_id is not None:
            self.db.execute(text("select * from public.test_post_goods_sale(:company,:invoice,:mapping)"),
                            {"company": resolved_company_id, "invoice": invoice_id,
                             "mapping": test_goods_sales_mapping_id}).mappings().one()
        if commit:
            self.db.commit()
        return result

    def list_invoices(self, company_id: str | None, collection_status: str | None = None, store_id: str | None = None,
                      *, search: str = "", limit: int | None = None, from_date: date | None = None,
                      to_date: date | None = None, cancelled_only: bool = False, summary_only: bool = False,
                      invoice_id: str | None = None, page_size: int | None = None, cursor: str | None = None) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)
        has_test_gst_links = self.db.execute(
            text("select to_regclass('public.test_sales_gst_links') is not null")
        ).scalar_one()

        query = f"""
            select
                i.id,
                i.company_id,
                i.store_id,
                s.code as store_code,
                i.invoice_number,
                i.customer_party_id,
                p.legal_name as customer_name,
                i.customer_gst,
                i.invoice_date,
                i.subtotal,
                i.gst_total,
                i.total,
                i.payment_mode,
                i.account_id,
                i.reference,
                i.status,
                i.collection_status,
                i.amount_received,
                i.due_date,
                i.reminder_date,
                i.bad_debt_reason,
                to_jsonb(i)->>'sales_gl_voucher_id' as sales_gl_voucher_id,
                {"(select l.voucher_id from public.test_sales_gst_links l where l.company_id=i.company_id and l.invoice_id=i.id) as test_sales_gst_voucher_id," if has_test_gst_links else "null as test_sales_gst_voucher_id,"}
                {"i.document_data," if not summary_only else ""}
                i.cancelled_at,
                i.cancellation_reason,
                i.created_at
            from invoices i
            join parties p on p.id = i.customer_party_id
            left join stores s on s.id = i.store_id
            where i.company_id = :company_id
        """
        params: dict[str, object] = {"company_id": resolved_company_id}
        if invoice_id:
            query += " and i.id = :invoice_id"
            params["invoice_id"] = invoice_id
        if store_id:
            query += " and i.store_id = :store_id"
            params["store_id"] = store_id
        permitted = allowed_stores(self.db.info.get("tenant_context"))
        if permitted is not None:
            query += " and i.store_id = any(cast(:permitted as uuid[]))"
            params["permitted"] = permitted

        if collection_status:
            normalized = collection_status.strip().upper()
            if normalized not in {"UNPAID", "PARTIAL", "SETTLED", "BAD_DEBT"}:
                raise HTTPException(status_code=422, detail="Invalid collection_status")
            query += " and i.collection_status = :collection_status"
            params["collection_status"] = normalized

        query += """ and (:search='' or strpos(lower(i.invoice_number),lower(:search))>0
            or strpos(lower(p.legal_name),lower(:search))>0)
            and (cast(:from_date as date) is null or i.invoice_date>=cast(:from_date as date))
            and (cast(:to_date as date) is null or i.invoice_date<=cast(:to_date as date))
            and (not :cancelled or i.status='CANCELLED')"""
        params.update(search=search, limit=limit, from_date=from_date, to_date=to_date, cancelled=cancelled_only)
        if page_size is not None:
            from app.services.pagination import cursor_page, decode_cursor
            boundary = decode_cursor(cursor, ("invoice_date", "created_at", "id"))
            if boundary:
                query += """ and (i.invoice_date,i.created_at,i.id) <
                    (cast(:cursor_date as date),cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))"""
                params.update(cursor_date=boundary["invoice_date"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])
            params["limit"] = page_size + 1
            query += " order by i.invoice_date desc,i.created_at desc,i.id desc limit :limit"
        else:
            query += " order by i.invoice_date desc, i.created_at desc,i.id limit :limit"
        rows = self.db.execute(text(query), params).mappings().all()
        if page_size is not None:
            return cursor_page(rows, page_size, ("invoice_date", "created_at", "id"))
        return {"items": [dict(row) for row in rows]}

    def export_sales_register_csv(
        self,
        company_id: str | None,
        from_date: str | None = None,
        to_date: str | None = None,
        *,
        store_id: str | None = None,
        collection_status: str | None = None,
        all_time: bool = False,
    ) -> str:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        try:
            from_value = date.fromisoformat(from_date) if from_date else (None if all_time else date.today().replace(day=1))
            to_value = date.fromisoformat(to_date) if to_date else (None if all_time else date.today())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="from_date/to_date must be YYYY-MM-DD") from exc
        if from_value and to_value and from_value > to_value:
            raise HTTPException(status_code=422, detail="from_date cannot be after to_date")
        status = collection_status.strip().upper() if collection_status else None
        if collection_status and status not in {"UNPAID", "PARTIAL", "SETTLED", "BAD_DEBT"}:
            raise HTTPException(status_code=422, detail="Invalid collection_status")
        permitted = allowed_stores(self.db.info.get("tenant_context"))

        company_gst = self.db.execute(
            text(
                """
                select gst_number
                from companies
                where id = :company_id
                """
            ),
            {"company_id": resolved_company_id},
        ).scalar_one_or_none()
        company_state = (str(company_gst)[:2] if company_gst else "")

        filters = {
            "company_id": resolved_company_id,
            "from_date": from_value,
            "to_date": to_value,
            "store_id": store_id,
            "permitted": permitted,
            "collection_status": status,
        }
        # Goods taken back after a paid sale are credit notes: they reduce sales and GST in the period of the return.
        credit_notes = [] if status not in (None, "SETTLED") else self.db.execute(
            text(
                """
                select i.invoice_number, r.return_date, p.legal_name as customer_name, i.customer_gst,
                    r.subtotal, r.gst_total, r.total, r.reason, i.document_data
                from (
                    select company_id, invoice_id, return_date, total, reason,
                        subtotal, gst_total
                    from product_sale_returns
                    union all
                    select s.company_id, s.invoice_id, s.return_date, s.total, s.reason,
                        s.total - round(s.total * coalesce(inv.gst_total, 0) / nullif(inv.total, 0), 2),
                        round(s.total * coalesce(inv.gst_total, 0) / nullif(inv.total, 0), 2)
                    from sale_returns s join invoices inv on inv.id = s.invoice_id and inv.company_id = s.company_id
                ) r
                join invoices i on i.id = r.invoice_id and i.company_id = r.company_id
                join parties p on p.id = i.customer_party_id
                where r.company_id = :company_id
                  and (cast(:from_date as date) is null or r.return_date >= cast(:from_date as date))
                  and (cast(:to_date as date) is null or r.return_date <= cast(:to_date as date))
                  and (cast(:store_id as uuid) is null or i.store_id = cast(:store_id as uuid))
                  and (cast(:permitted as uuid[]) is null or i.store_id = any(cast(:permitted as uuid[])))
                order by r.return_date asc, i.invoice_number asc
                """
            ),
            {key: value for key, value in filters.items() if key != "collection_status"},
        ).mappings().all()

        rows = self.db.execute(
            text(
                """
                select
                    i.invoice_number,
                    i.invoice_date,
                    p.legal_name as customer_name,
                    i.customer_gst as customer_gst,
                    i.subtotal,
                    i.gst_total,
                    i.total,
                    i.amount_received,
                    i.collection_status,
                    i.reference,i.document_data,i.status,i.cancelled_at
                from invoices i
                join parties p on p.id = i.customer_party_id
                where i.company_id = :company_id
                  and (cast(:from_date as date) is null or i.invoice_date >= cast(:from_date as date))
                  and (cast(:to_date as date) is null or i.invoice_date <= cast(:to_date as date))
                  and (cast(:store_id as uuid) is null or i.store_id = cast(:store_id as uuid))
                  and (cast(:permitted as uuid[]) is null or i.store_id = any(cast(:permitted as uuid[])))
                  and (cast(:collection_status as text) is null or i.collection_status = :collection_status)
                order by i.invoice_date asc, i.invoice_number asc
                """
            ),
            filters,
        ).mappings().all()

        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "invoice_number",
                "invoice_date",
                "customer_name",
                "customer_gst",
                "taxable_value",
                "gst_total",
                "cgst",
                "sgst",
                "igst",
                "invoice_total",
                "amount_received",
                "collection_status",
                "reference",
                "supply_type",
                "document_status","cancelled_at",
            ]
        )

        zero = Decimal("0.00")

        def supply_split(snapshot, customer_gst: str, gst_total: Decimal):
            customer_state = customer_gst[:2] if customer_gst else ""
            seller_state = str(snapshot.get("seller", {}).get("gst_number") or company_gst or "")[:2]
            supply_state = str(snapshot.get("place_of_supply") or customer_state)[:2]
            interstate = snapshot.get("interstate")
            is_intra = (not interstate if isinstance(interstate, bool)
                        else bool(seller_state and supply_state and seller_state == supply_state))
            if is_intra:
                cgst = (gst_total / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                return cgst, (gst_total - cgst).quantize(Decimal("0.01")), zero, "INTRA_STATE"
            return zero, zero, gst_total.quantize(Decimal("0.01")), "INTER_STATE_OR_UNKNOWN"

        for row in rows:
            if row["status"] == "CANCELLED":
                # Keep the number so the invoice series has no gaps, but a cancelled bill carries no value or tax.
                writer.writerow([
                    row["invoice_number"], row["invoice_date"], row["customer_name"], row["customer_gst"] or "",
                    zero, zero, zero, zero, zero, zero, zero, row["collection_status"], row["reference"] or "",
                    "CANCELLED", row["status"], row["cancelled_at"] or "",
                ])
                continue
            gst_total = Decimal(str(row["gst_total"] or 0))
            customer_gst = str(row["customer_gst"] or "")
            customer_state = customer_gst[:2] if customer_gst else ""
            snapshot=row["document_data"] or {}
            seller_state=str(snapshot.get("seller",{}).get("gst_number") or company_gst or "")[:2]
            supply_state=str(snapshot.get("place_of_supply") or customer_state)[:2]
            interstate = snapshot.get("interstate")
            is_intra = (not interstate if isinstance(interstate, bool)
                        else bool(seller_state and supply_state and seller_state == supply_state))

            if is_intra:
                cgst = (gst_total / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                sgst = (gst_total - cgst).quantize(Decimal("0.01"))
                igst = Decimal("0.00")
                supply_type = "INTRA_STATE"
            else:
                cgst = Decimal("0.00")
                sgst = Decimal("0.00")
                igst = gst_total.quantize(Decimal("0.01"))
                supply_type = "INTER_STATE_OR_UNKNOWN"

            components = _sales_register_components(row["invoice_number"], snapshot.get("lines"), gst_total)
            if components is not None:
                cgst, sgst, igst = components

            writer.writerow(
                [
                    row["invoice_number"],
                    row["invoice_date"],
                    row["customer_name"],
                    row["customer_gst"] or "",
                    row["subtotal"],
                    row["gst_total"],
                    cgst,
                    sgst,
                    igst,
                    row["total"],
                    row["amount_received"],
                    row["collection_status"],
                    row["reference"] or "",
                    supply_type,
                    row["status"],row["cancelled_at"] or "",
                ]
            )

        for note in credit_notes:
            gst_total = Decimal(str(note["gst_total"] or 0)).quantize(Decimal("0.01"))
            cgst, sgst, igst, supply_type = supply_split(note["document_data"] or {}, str(note["customer_gst"] or ""), gst_total)
            total = Decimal(str(note["total"] or 0)).quantize(Decimal("0.01"))
            writer.writerow([
                note["invoice_number"], note["return_date"], note["customer_name"], note["customer_gst"] or "",
                -Decimal(str(note["subtotal"] or 0)).quantize(Decimal("0.01")), -gst_total, -cgst, -sgst, -igst,
                -total, -total, "REFUNDED", f"Return: {note['reason'] or ''}".strip(), supply_type, "CREDIT_NOTE", "",
            ])

        return output.getvalue()
