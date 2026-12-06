from __future__ import annotations

import csv
import json
import os
from contextlib import nullcontext
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
from io import StringIO

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.purchases import PurchaseCreate, PurchaseGstReview, PurchasePaymentCreate, PurchaseReceiptConfirm
from app.services.financial_amounts import document_total
from app.services.purchase_ledger import purchase_payment_totals, sync_purchase_payments
from app.services.period_lock_service import assert_period_open, lock_period_for_write
from app.services.masters_service import MastersService
from app.services.documents_service import DocumentsService
from app.services.commerce_stock import create_draft_products, resolve_product_lines, book_stock
from app.services.document_numbers import next_document_number
from app.services.access import allowed_stores
from app.services.payment_accounts import assert_pay_out_account
from app.services.stores_service import stock_store
from app.services.posting_service import replay_posting, finish_posting, request_body, request_hash
from app.services.runtime_schema import managed_schema
from app.services.purchase_gl import policy_for_purchase, post_purchase
from app.services import purchase_payment_gl
from app.services import purchase_gst_test_guard


def validate_purchase_gst_review(payload: PurchaseCreate) -> None:
    review = payload.gst_review
    if review is None:
        return
    if payload.gst_total <= 0:
        raise HTTPException(422, "GST review requires a positive GST total")
    if review.cgst + review.sgst + review.igst != payload.gst_total:
        raise HTTPException(422, "Entered CGST, SGST and IGST must add up exactly to the purchase GST total")


class PurchasesService:
    def __init__(self, db: Session):
        self.db = db
        self.gst_review_enabled = os.getenv("TENALI_PURCHASE_GST_REVIEW_ENABLED", "") == "true"

    def _gst_review_select(self) -> str:
        return "p.gst_review," if self.gst_review_enabled else ""

    def _resolve_company_id(self, company_id: str | None) -> str:
        if company_id:
            return company_id

        first_company = self.db.execute(
            text("select id from companies where is_active = true order by created_at asc limit 1")
        ).scalar_one_or_none()
        if not first_company:
            raise HTTPException(status_code=404, detail="No company configured")
        return str(first_company)

    def _reject_duplicate(self, company_id: str, vendor_id: str, bill_number: str, total: Decimal,
                          purchase_date: date) -> None:
        duplicate = self.db.execute(text("""
            select p.id from purchases p
            where p.company_id=:company
              and p.vendor_party_id=:vendor_id
              and lower(btrim(p.bill_number, chr(32)||chr(9)||chr(10)||chr(13)||chr(12)||chr(11)))
                  =lower(btrim(:bill_number, chr(32)||chr(9)||chr(10)||chr(13)||chr(12)||chr(11)))
              and p.total=:total
              and p.purchase_date=:purchase_date
            limit 1
        """), {"company": company_id, "bill_number": bill_number,
               "vendor_id": vendor_id, "total": total, "purchase_date": purchase_date}).scalar_one_or_none()
        if duplicate:
            raise HTTPException(409, "Duplicate purchase: vendor code, purchase date, amount and supplier invoice or reference number match an existing purchase")

    def _ensure_tables(self) -> None:
        if managed_schema(self.db): return
        self.db.execute(
            text(
                """
                create table if not exists purchases (
                    id uuid primary key default gen_random_uuid(),
                    company_id uuid not null references companies(id),
                    vendor_party_id uuid not null references parties(id),
                    bill_number text,
                    purchase_date date not null default current_date,
                    subtotal numeric(14,2) not null default 0,
                    gst_total numeric(14,2) not null default 0,
                    total numeric(14,2) not null default 0,
                    amount_paid numeric(14,2) not null default 0,
                    payment_status text not null default 'UNPAID' check (payment_status in ('UNPAID','PARTIAL','PAID')),
                    payment_mode text,
                    account_id uuid references accounts(id),
                    reference text,
                    due_date date,
                    notes text,
                    receipt_type text not null default 'PRODUCT' check (receipt_type in ('PRODUCT','STOCK','SERVICE')),
                    receipt_status text not null default 'PENDING' check (receipt_status in ('PENDING','RECEIVED')),
                    received_at timestamptz,
                    received_notes text,
                    status text not null default 'POSTED',
                    document_id uuid,
                    created_by uuid references user_profiles(id),
                    created_at timestamptz not null default now()
                )
                """
            )
        )
        self.db.execute(
            text("alter table purchases add column if not exists amount_paid numeric(14,2) not null default 0")
        )
        self.db.execute(
            text("alter table purchases add column if not exists payment_status text not null default 'UNPAID'")
        )
        self.db.execute(text("alter table purchases add column if not exists due_date date"))
        self.db.execute(text("alter table purchases add column if not exists notes text"))
        self.db.execute(
            text("alter table purchases add column if not exists receipt_type text not null default 'PRODUCT'")
        )
        self.db.execute(
            text("alter table purchases add column if not exists receipt_status text not null default 'PENDING'")
        )
        self.db.execute(text("alter table purchases add column if not exists received_at timestamptz"))
        self.db.execute(text("alter table purchases add column if not exists received_notes text"))
        self.db.execute(text("alter table purchases add column if not exists line_items jsonb not null default '[]'::jsonb"))

        self.db.execute(
            text(
                """
                create index if not exists idx_purchases_company_date
                on purchases(company_id, purchase_date desc, created_at desc)
                """
            )
        )
        self.db.execute(
            text(
                """
                create index if not exists idx_purchases_receipt_status
                on purchases(company_id, receipt_status, receipt_type)
                """
            )
        )

        self.db.execute(
            text(
                """
                create table if not exists account_transactions (
                    id uuid primary key default gen_random_uuid(),
                    company_id uuid not null references companies(id),
                    from_account_id uuid references accounts(id),
                    to_account_id uuid references accounts(id),
                    amount numeric(14,2) not null check (amount > 0),
                    payment_mode text,
                    reference text,
                    category text,
                    description text,
                    transaction_date date not null default current_date,
                    source_type text,
                    source_id uuid,
                    created_by uuid references user_profiles(id),
                    created_at timestamptz not null default now(),
                    check (from_account_id is not null or to_account_id is not null)
                )
                """
            )
        )

        self.db.execute(
            text(
                """
                create table if not exists purchase_payments (
                    id uuid primary key default gen_random_uuid(),
                    purchase_id uuid not null references purchases(id) on delete cascade,
                    company_id uuid not null references companies(id),
                    account_id uuid not null references accounts(id),
                    amount numeric(14,2) not null check (amount > 0),
                    payment_mode text not null,
                    idempotency_key text,
                    reference text,
                    payment_date date not null default current_date,
                    notes text,
                    reversed_at timestamptz,
                    reversed_by_transaction_id uuid references account_transactions(id),
                    created_by uuid references user_profiles(id),
                    created_at timestamptz not null default now()
                )
                """
            )
        )
        self.db.execute(text("alter table purchase_payments add column if not exists idempotency_key text"))
        self.db.execute(text("alter table purchase_payments add column if not exists reversed_at timestamptz"))
        self.db.execute(
            text(
                """
                alter table purchase_payments
                add column if not exists reversed_by_transaction_id uuid references account_transactions(id)
                """
            )
        )
        self.db.execute(
            text(
                """
                create index if not exists idx_purchase_payments_purchase
                on purchase_payments(purchase_id, payment_date desc, created_at desc)
                """
            )
        )
        self.db.execute(
            text(
                """
                create unique index if not exists uq_purchase_payments_idempotency
                on purchase_payments(company_id, idempotency_key)
                where idempotency_key is not null
                """
            )
        )

    def _sync_purchase_payment_summary(self, purchase_id: str, company_id: str) -> None:
        sync_purchase_payments(self.db, company_id, purchase_id)

    def _derive_payment_status(self, total: Decimal, amount_paid: Decimal) -> str:
        if total - amount_paid <= Decimal("0.0001"):
            return "PAID"
        if amount_paid > Decimal("0"):
            return "PARTIAL"
        return "UNPAID"

    def _normalize_receipt_type(self, receipt_type: str | None) -> str:
        normalized = (receipt_type or "PRODUCT").strip().upper()
        if normalized not in {"PRODUCT", "STOCK", "SERVICE"}:
            raise HTTPException(status_code=422, detail="receipt_type must be PRODUCT, STOCK, or SERVICE")
        return normalized

    def list_purchases(
        self,
        company_id: str | None,
        vendor_party_id: str | None = None,
        payment_status: str | None = None,
        store_id: str | None = None,
        *, search: str = "", limit: int = 500, from_date: date | None = None,
        to_date: date | None = None, cancelled_only: bool = False, summary_only: bool = False,
        page_size: int | None = None, cursor: str | None = None,
    ) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)
        has_test_gst_links = self.db.execute(
            text("select to_regclass('public.test_purchase_gst_links')")
        ).scalar() is not None

        query = f"""
            select
                p.id,
                p.company_id,
                p.store_id,
                s.code as store_code,
                p.voucher_number,
                p.vendor_party_id,
                v.legal_name as vendor_name,
                p.bill_number,
                p.purchase_date,
                p.subtotal,
                p.gst_total,
                p.total,
                p.amount_paid,
                greatest(p.total - p.amount_paid, 0) as balance_amount,
                p.payment_status,
                p.payment_mode,
                p.account_id,
                p.reference,
                p.due_date,
                p.notes,
                p.receipt_type,
                p.receipt_status,
                p.received_at,
                p.received_notes,
                p.status,
                {self._gst_review_select()}
                {"(select l.voucher_id from public.test_purchase_gst_links l where l.company_id=p.company_id and l.purchase_id=p.id) as test_purchase_gst_voucher_id," if has_test_gst_links else ""}
                {"p.line_items," if not summary_only else ""}
                p.created_at
            from purchases p
            join parties v on v.id = p.vendor_party_id
            left join stores s on s.id = p.store_id
            where p.company_id = :company_id
        """
        params: dict[str, object] = {"company_id": resolved_company_id}

        if vendor_party_id:
            query += " and p.vendor_party_id = :vendor_party_id"
            params["vendor_party_id"] = vendor_party_id
        if store_id:
            query += " and p.store_id = :store_id"
            params["store_id"] = store_id
        permitted = allowed_stores(self.db.info.get("tenant_context"))
        if permitted is not None:
            query += " and p.store_id = any(cast(:permitted as uuid[]))"
            params["permitted"] = permitted

        normalized_status: str | None = None
        if payment_status:
            normalized_status = payment_status.strip().upper()
            if normalized_status not in {"UNPAID", "PARTIAL", "PAID"}:
                raise HTTPException(status_code=422, detail="payment_status must be UNPAID, PARTIAL, or PAID")
            query += " and p.payment_status = :payment_status"
            params["payment_status"] = normalized_status

        query += """ and (:search='' or strpos(lower(coalesce(p.bill_number,'')),lower(:search))>0
            or strpos(lower(coalesce(p.voucher_number,'')),lower(:search))>0
            or strpos(lower(v.legal_name),lower(:search))>0)
            and (cast(:from_date as date) is null or p.purchase_date>=cast(:from_date as date))
            and (cast(:to_date as date) is null or p.purchase_date<=cast(:to_date as date))
            and (not :cancelled or p.status='CANCELLED')"""
        params.update(search=search, limit=limit, from_date=from_date, to_date=to_date, cancelled=cancelled_only)

        if page_size is not None:
            from app.services.pagination import cursor_page, decode_cursor
            boundary = decode_cursor(cursor, ("purchase_date", "created_at", "id"))
            if boundary:
                query += """ and (p.purchase_date,p.created_at,p.id) <
                    (cast(:cursor_date as date),cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))"""
                params.update(cursor_date=boundary["purchase_date"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])
            params["limit"] = page_size + 1
            query += " order by p.purchase_date desc,p.created_at desc,p.id desc limit :limit"
        else:
            query += " order by p.purchase_date desc,p.created_at desc,p.id limit :limit"
        rows = self.db.execute(text(query), params).mappings().all()
        if page_size is not None:
            return cursor_page(rows, page_size, ("purchase_date", "created_at", "id"))
        return {"items": [dict(row) for row in rows]}

    def create_purchase(self, company_id: str | None, payload: PurchaseCreate, *, commit: bool = True,
                        new_product_selling_prices: dict[str, Decimal] | None = None) -> dict:
        payload = payload.model_copy(deep=True)
        if payload.gst_review is not None and not self.gst_review_enabled:
            raise HTTPException(422, "Purchase GST review is disabled")
        resolved_company_id = self._resolve_company_id(company_id)
        lock_period_for_write(self.db, resolved_company_id, "Purchase posting")
        policy = policy_for_purchase(self.db, resolved_company_id, payload)
        if policy and self.db.execute(text("select to_regclass('purchase_service_retry_links')")).scalar() is None:
            raise HTTPException(503, "Purchase ledger retry protection requires migration 091")
        self._ensure_tables()
        original_hash=request_hash(payload)
        original_body=request_body(payload)
        cached=replay_posting(self.db,resolved_company_id,"purchase",payload)
        if cached is not None:
            if policy:
                linked = self.db.execute(text("""
                    select p.purchase_gl_voucher_id from purchases p
                    join purchase_service_retry_links l on l.company_id=p.company_id and l.purchase_id=p.id
                    join posting_requests q on q.company_id=l.company_id and q.operation=l.operation
                      and q.request_key=l.request_key and q.payload_hash=l.payload_hash and q.response=l.response
                    join gl_vouchers v
                      on v.company_id=p.company_id and v.id=p.purchase_gl_voucher_id
                    where p.company_id=:company and l.request_key=:key and p.purchase_gl_service_attested
                      and v.posted and v.source_type='purchase_service' and v.source_id=p.id::text
                """), {"company": resolved_company_id, "key": payload.idempotency_key}).scalar_one_or_none()
                if linked is None:
                    raise HTTPException(409, "Replayed purchase has no valid service ledger linkage")
            return cached

        if not payload.bill_number or not payload.bill_number.strip():
            raise HTTPException(422, "Supplier invoice or reference number is required")
        purchase_date = payload.purchase_date or date.today()
        self.db.execute(text("""select pg_advisory_xact_lock(
            hashtextextended('purchase-duplicate:' || cast(cast(:company as uuid) as text),0))"""),
            {"company": resolved_company_id})
        receipt_type = self._normalize_receipt_type(payload.receipt_type)
        if payload.received_now and receipt_type != "SERVICE":
            assert_period_open(self.db, resolved_company_id, date.today(), "Receiving stock")

        vendor = self.db.execute(
            text(
                """
                select id, legal_name, party_type
                from parties
                where id = :vendor_party_id and company_id = :company_id and is_active = true
                """
            ),
            {"vendor_party_id": str(payload.vendor_party_id), "company_id": resolved_company_id},
        ).mappings().first()
        if not vendor:
            raise HTTPException(status_code=404, detail="Vendor party not found")
        if policy and vendor["party_type"] not in ("vendor", "customer_vendor"):
            raise HTTPException(422, "Service purchase ledger requires a vendor party")
        store = stock_store(self.db, resolved_company_id, str(payload.store_id) if payload.store_id else None)

        if any(line.new_product for line in payload.lines):
            preview = payload.model_copy(deep=True)
            resolve_product_lines(self.db, resolved_company_id, preview.lines, str(payload.vendor_party_id),
                                  allow_drafts=True, persist_hsn=False)
            MastersService(self.db).apply_hsn_rates(preview.lines, resolved_company_id)
            from app.services.commerce_stock import purchase_line_totals, supplier_has_gstin
            purchase_line_totals(preview, supplier_has_gstin(self.db, resolved_company_id, payload.vendor_party_id))
            preview_total = document_total(preview.subtotal, preview.gst_total, preview.total)
            self._reject_duplicate(resolved_company_id, str(payload.vendor_party_id), payload.bill_number, preview_total, purchase_date)

        with self.db.begin_nested() if payload.lines else nullcontext():
            line_items = []
            if payload.lines:
                create_draft_products(self.db,resolved_company_id,payload.lines,str(payload.vendor_party_id),new_product_selling_prices)
                resolve_product_lines(self.db,resolved_company_id,payload.lines,str(payload.vendor_party_id),allow_drafts=True)
                MastersService(self.db).apply_hsn_rates(payload.lines, resolved_company_id)
                from app.services.commerce_stock import purchase_line_totals, supplier_has_gstin
                line_items = purchase_line_totals(
                    payload, supplier_has_gstin(self.db, resolved_company_id, payload.vendor_party_id))
                if payload.gst_total == 0 and any("gst_in_cost" in item for item in line_items):
                    payload.gst_review = None

            if payload.subtotal < 0 or payload.gst_total < 0:
                raise HTTPException(status_code=422, detail="subtotal and gst_total must be non-negative")

            total_amount = document_total(payload.subtotal, payload.gst_total, payload.total)
            validate_purchase_gst_review(payload)
            self._reject_duplicate(resolved_company_id, str(payload.vendor_party_id), payload.bill_number, total_amount, purchase_date)
        total = total_amount
        amount_paid = payload.amount_paid
        if amount_paid < 0:
            raise HTTPException(status_code=422, detail="amount_paid cannot be negative")
        if amount_paid > total_amount:
            raise HTTPException(status_code=422, detail="amount_paid cannot exceed total")
        if amount_paid > 0 and not payload.account_id:
            raise HTTPException(
                status_code=422,
                detail="account_id is required when amount_paid > 0",
            )

        if amount_paid > 0 and not (payload.payment_mode or "").strip():
            raise HTTPException(status_code=422, detail="payment_mode required when amount_paid > 0")

        if payload.account_id:
            account = self.db.execute(
                text(
                    """
                    select id
                    from accounts
                    where id = :account_id and company_id = :company_id and is_active = true
                    """
                ),
                {"account_id": str(payload.account_id), "company_id": resolved_company_id},
            ).scalar_one_or_none()
            if not account:
                raise HTTPException(status_code=404, detail="Account not found")
            if amount_paid > 0:
                assert_pay_out_account(self.db, resolved_company_id, payload.account_id)

        payment_status = self._derive_payment_status(total=total_amount, amount_paid=amount_paid)
        assert_period_open(
            db=self.db,
            company_id=resolved_company_id,
            transaction_date=purchase_date,
            action_label="Posting purchase",
        )

        row = self.db.execute(
            text(
                f"""
                insert into purchases (
                    company_id,
                    store_id,
                    voucher_number,
                    vendor_party_id,
                    bill_number,
                    purchase_date,
                    subtotal,
                    gst_total,
                    total,
                    amount_paid,
                    payment_status,
                    payment_mode,
                    account_id,
                    reference,
                    due_date,
                    notes,
                    receipt_type,
                    receipt_status,
                    received_at,
                    received_notes,
                    status,
                    line_items
                    {", gst_review" if self.gst_review_enabled else ""}
                    {", purchase_gl_service_attested, purchase_gl_reviewed_by" if policy else ""}
                ) values (
                    :company_id,
                    :store_id,
                    :voucher_number,
                    :vendor_party_id,
                    :bill_number,
                    :purchase_date,
                    :subtotal,
                    :gst_total,
                    :total,
                    :amount_paid,
                    :payment_status,
                    :payment_mode,
                    :account_id,
                    :reference,
                    :due_date,
                    :notes,
                    :receipt_type,
                    'PENDING',
                    null,
                    null,
                    'POSTED',
                    cast(:line_items as jsonb)
                    {", cast(:gst_review as jsonb)" if self.gst_review_enabled else ""}
                    {", true, :purchase_gl_reviewer" if policy else ""}
                )
                returning id, company_id, store_id, voucher_number, vendor_party_id, bill_number, purchase_date, subtotal, gst_total, total, amount_paid, payment_status, payment_mode, account_id, reference, due_date, notes, receipt_type, receipt_status, received_at, received_notes, status, line_items, { "gst_review," if self.gst_review_enabled else ""} created_at
                """
            ),
            {
                "company_id": resolved_company_id,
                "store_id": str(store["id"]),
                "voucher_number": next_document_number(self.db, resolved_company_id, store, "purchase", purchase_date),
                "vendor_party_id": str(payload.vendor_party_id),
                "bill_number": payload.bill_number,
                "purchase_date": purchase_date,
                "subtotal": payload.subtotal,
                "gst_total": payload.gst_total,
                "total": total,
                "amount_paid": amount_paid,
                "payment_status": payment_status,
                "payment_mode": payload.payment_mode.strip() if payload.payment_mode else None,
                "account_id": str(payload.account_id) if payload.account_id else None,
                "reference": payload.reference,
                "due_date": payload.due_date,
                "notes": payload.notes,
                "receipt_type": receipt_type,
                "line_items": json.dumps(line_items),
                **({"gst_review": payload.gst_review.model_dump_json() if payload.gst_review else None} if self.gst_review_enabled else {}),
                **({"purchase_gl_reviewer": self.db.info["tenant_context"]["user_id"]} if policy else {}),
            },
        ).mappings().first()

        if not row:
            raise HTTPException(status_code=500, detail="Failed to create purchase")

        purchase = dict(row)
        if policy:
            purchase["purchase_gl_voucher_id"] = post_purchase(self.db, resolved_company_id, purchase, line_items, policy)

        if payload.received_now and receipt_type != "SERVICE":
            book_stock(self.db,resolved_company_id,line_items,"IN","purchase_receipt",str(purchase["id"]),str(store["id"]))
            received = self.db.execute(text("""update purchases set receipt_status='RECEIVED', received_at=now()
                where id=:id and company_id=:company returning receipt_status, received_at"""),
                {"id": str(purchase["id"]), "company": resolved_company_id}).mappings().one()
            purchase.update(received)

        if amount_paid > Decimal("0"):
            payment_mode = (payload.payment_mode or "").strip()
            if not payment_mode:
                raise HTTPException(status_code=422, detail="payment_mode required when amount_paid > 0")

            payment_row = self.db.execute(
                text(
                    """
                    insert into purchase_payments (
                        purchase_id,
                        company_id,
                        account_id,
                        amount,
                        payment_mode,
                        idempotency_key,
                        reference,
                        payment_date,
                        notes
                    ) values (
                        :purchase_id,
                        :company_id,
                        :account_id,
                        :amount,
                        :payment_mode,
                        :idempotency_key,
                        :reference,
                        :payment_date,
                        :notes
                    )
                    returning id
                    """
                ),
                {
                    "purchase_id": str(purchase["id"]),
                    "company_id": resolved_company_id,
                    "account_id": str(payload.account_id),
                    "amount": amount_paid,
                    "payment_mode": payment_mode,
                    "idempotency_key": f"purchase-create:{purchase['id']}",
                    "reference": payload.reference,
                    "payment_date": purchase_date,
                    "notes": payload.notes,
                },
            ).mappings().first()

            if not payment_row:
                raise HTTPException(status_code=500, detail="Failed to create purchase payment")

            self.db.execute(
                text(
                    """
                    insert into account_transactions (
                        company_id,
                        from_account_id,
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
                        :from_account_id,
                        :amount,
                        :payment_mode,
                        :reference,
                        'purchase_payment',
                        :description,
                        :transaction_date,
                        'purchase_payment',
                        :source_id
                    )
                    """
                ),
                {
                    "company_id": resolved_company_id,
                    "from_account_id": str(payload.account_id),
                    "amount": amount_paid,
                    "payment_mode": payment_mode,
                    "reference": payload.reference,
                    "description": payload.notes or "Vendor purchase payment",
                    "transaction_date": purchase_date,
                    "source_id": str(payment_row["id"]),
                },
            )

        if policy is None:
            self._sync_purchase_payment_summary(
                purchase_id=str(purchase["id"]),
                company_id=resolved_company_id,
            )

        DocumentsService(self.db).add_attachments(
            "purchase", str(purchase["id"]), resolved_company_id, payload.attachments
        )
        finish_posting(self.db,resolved_company_id,"purchase",payload,{**purchase,"vendor_name":vendor["legal_name"],"store_code":store["code"],"balance_amount":float(total_amount-amount_paid)},original_hash)
        if policy:
            self.db.execute(text("""insert into purchase_service_retry_links
                (company_id,purchase_id,request_key,payload_hash,request_body,response)
                select company_id,:purchase,request_key,payload_hash,:body,response from posting_requests
                where company_id=:company and operation='purchase' and request_key=:key"""),
                {"company": resolved_company_id, "purchase": purchase["id"], "key": payload.idempotency_key,
                 "body": original_body})
        if commit:
            self.db.commit()

        result = self.db.execute(
            text(
                f"""
                select
                    p.id,
                    p.company_id,
                    p.store_id,
                    s.code as store_code,
                    p.voucher_number,
                    p.vendor_party_id,
                    v.legal_name as vendor_name,
                    p.bill_number,
                    p.purchase_date,
                    p.subtotal,
                    p.gst_total,
                    p.total,
                    p.amount_paid,
                    greatest(p.total - p.amount_paid, 0) as balance_amount,
                    p.payment_status,
                    p.payment_mode,
                    p.account_id,
                    p.reference,
                    p.due_date,
                    p.notes,
                    p.receipt_type,
                    p.receipt_status,
                    p.received_at,
                    p.received_notes,
                    p.status,
                    p.line_items,
                    {self._gst_review_select()}
                    p.created_at
                from purchases p
                join parties v on v.id = p.vendor_party_id
                left join stores s on s.id = p.store_id
                where p.id = :purchase_id and p.company_id = :company_id
                """
            ),
            {"purchase_id": str(purchase["id"]), "company_id": resolved_company_id},
        ).mappings().first()

        if not result:
            raise HTTPException(status_code=500, detail="Failed to load created purchase")

        result = dict(result)
        if policy:
            result["purchase_gl_voucher_id"] = purchase["purchase_gl_voucher_id"]
        return result

    def add_purchase_payment(
        self,
        purchase_id: str,
        company_id: str | None,
        payload: PurchasePaymentCreate,
        *,
        commit: bool = True,
    ) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        if payload.amount <= 0:
            raise HTTPException(status_code=422, detail="amount must be greater than zero")

        payment_mode = payload.payment_mode.strip()
        if not payment_mode:
            raise HTTPException(status_code=422, detail="payment_mode is required")

        lock_period_for_write(self.db, resolved_company_id, "Purchase payment")
        purchase = self.db.execute(
            text(
                """
                select *
                from purchases
                where id = :purchase_id and company_id = :company_id
                for update
                """
            ),
            {"purchase_id": purchase_id, "company_id": resolved_company_id},
        ).mappings().first()
        if not purchase:
            raise HTTPException(status_code=404, detail="Purchase not found")
        test_gst_payment = purchase_gst_test_guard.linked_voucher(
            self.db, resolved_company_id, purchase_id) is not None
        payment_posting = bool(purchase.get("purchase_gl_voucher_id")) or test_gst_payment
        if test_gst_payment:
            purchase_gst_test_guard.require_payment_authorized(self.db, resolved_company_id)
        elif payment_posting:
            purchase_payment_gl.require_authorized(self.db, resolved_company_id)
        if purchase["status"]=="CANCELLED":
            raise HTTPException(422,"A cancelled purchase cannot receive payments")

        operation = f"purchase_payment:{purchase['id']}"
        cached = replay_posting(self.db, resolved_company_id, operation, payload)
        if cached is not None:
            payment = self.db.execute(text("""
                select p.id,p.reversed_at,p.reversed_by_transaction_id,
                       (select count(*) from account_transactions t
                        where t.company_id=p.company_id and t.source_type='purchase_payment'
                          and t.source_id=p.id) as transaction_count,
                       exists(select 1 from account_transactions t
                         where t.company_id=p.company_id and t.source_type='purchase_payment'
                           and t.source_id=p.id and t.from_account_id=p.account_id
                           and t.to_account_id is null and t.amount=p.amount
                           and t.transaction_date=p.payment_date
                           and t.payment_mode=p.payment_mode and t.reference is not distinct from p.reference
                           and not exists(select 1 from account_transactions r
                             where r.company_id=t.company_id and r.reversal_of_transaction_id=t.id)) as active_transaction
                from purchase_payments p
                where p.company_id=:company and p.purchase_id=:purchase and p.idempotency_key=:key
            """), {"company": resolved_company_id, "purchase": purchase["id"],
                    "key": payload.idempotency_key}).mappings().first()
            if (not isinstance(cached, dict) or not isinstance(cached.get("purchase"), dict)
                    or not payment or str(payment["id"]) != str(cached.get("payment_id"))
                    or str(cached["purchase"].get("id")) != str(purchase["id"])
                    or payment["reversed_at"] is not None or payment["reversed_by_transaction_id"] is not None
                    or payment["transaction_count"] != 1 or not payment["active_transaction"]):
                raise HTTPException(409, "Purchase payment retry cannot be confirmed; refresh payment history")
            return cached["purchase"]

        account = self.db.execute(
            text(
                """
                select id
                from accounts
                where id = :account_id and company_id = :company_id and is_active = true
                """
            ),
            {"account_id": str(payload.account_id), "company_id": resolved_company_id},
        ).scalar_one_or_none()
        if not account:
            raise HTTPException(status_code=404, detail="Account not found")
        assert_pay_out_account(self.db, resolved_company_id, payload.account_id)

        current_paid, _ = purchase_payment_totals(self.db, resolved_company_id, dict(purchase))
        total = Decimal(str(purchase["total"]))
        new_amount_paid = current_paid + Decimal(str(payload.amount))
        if new_amount_paid > total:
            raise HTTPException(status_code=422, detail="payment exceeds remaining balance")

        existing = self.db.execute(
            text(
                """
                select id
                from purchase_payments
                where company_id = :company_id
                  and idempotency_key = :idempotency_key
                limit 1
                """
            ),
            {
                "company_id": resolved_company_id,
                "idempotency_key": payload.idempotency_key,
            },
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(status_code=409, detail="Duplicate payment submission detected")

        payment_date = payload.payment_date or date.today()
        if payment_date < purchase["purchase_date"]:
            raise HTTPException(422, "Payment date cannot precede the purchase date")
        assert_period_open(
            db=self.db,
            company_id=resolved_company_id,
            transaction_date=payment_date,
            action_label="Posting purchase payment",
        )
        payment = self.db.execute(
            text(
                """
                insert into purchase_payments (
                    purchase_id,
                    company_id,
                    account_id,
                    amount,
                    payment_mode,
                    idempotency_key,
                    reference,
                    payment_date,
                    notes
                ) values (
                    :purchase_id,
                    :company_id,
                    :account_id,
                    :amount,
                    :payment_mode,
                    :idempotency_key,
                    :reference,
                    :payment_date,
                    :notes
                )
                on conflict (company_id, idempotency_key)
                    where idempotency_key is not null do nothing
                returning id
                """
            ),
            {
                "purchase_id": purchase_id,
                "company_id": resolved_company_id,
                "account_id": str(payload.account_id),
                "amount": payload.amount,
                "payment_mode": payment_mode,
                "idempotency_key": payload.idempotency_key,
                "reference": payload.reference,
                "payment_date": payment_date,
                "notes": payload.notes,
            },
        ).mappings().first()

        if not payment:
            raise HTTPException(status_code=409, detail="Duplicate payment submission detected")

        if not payment_posting:
            self.db.execute(
                text(
                    """
                    update purchases
                    set
                        payment_mode = :payment_mode,
                        account_id = :account_id,
                        reference = coalesce(:reference, reference),
                        notes = coalesce(:notes, notes)
                    where id = :purchase_id and company_id = :company_id
                    """
                ),
                {
                    "payment_mode": payment_mode,
                    "account_id": str(payload.account_id),
                    "reference": payload.reference,
                    "notes": payload.notes,
                    "purchase_id": purchase_id,
                    "company_id": resolved_company_id,
                },
            )

        self._sync_purchase_payment_summary(
            purchase_id=purchase_id,
            company_id=resolved_company_id,
        )

        transaction = self.db.execute(
            text(
                """
                insert into account_transactions (
                    company_id,
                    from_account_id,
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
                    :from_account_id,
                    :amount,
                    :payment_mode,
                    :reference,
                    'purchase_payment',
                    :description,
                    :transaction_date,
                    'purchase_payment',
                    :source_id
                )
                returning id,from_account_id,to_account_id,amount,transaction_date,description
                """
            ),
            {
                "company_id": resolved_company_id,
                "from_account_id": str(payload.account_id),
                "amount": payload.amount,
                    "payment_mode": payment_mode,
                "reference": payload.reference,
                "description": payload.notes or "Purchase payment",
                    "transaction_date": payment_date,
                    "source_id": str(payment["id"]),
            },
        ).mappings().one()

        if test_gst_payment:
            purchase_gst_test_guard.post_payment(self.db, resolved_company_id, purchase_id, payment, transaction)
        elif payment_posting:
            purchase_payment_gl.post(self.db, resolved_company_id, payment, transaction)
        else:
            from app.services import books_setup
            books_setup.post_old_due(self.db, resolved_company_id, transaction, "purchase_payment", payment["id"])

        result = self.db.execute(
            text(
                f"""
                select
                    p.id,
                    p.company_id,
                    p.store_id,
                    s.code as store_code,
                    p.voucher_number,
                    p.vendor_party_id,
                    v.legal_name as vendor_name,
                    p.bill_number,
                    p.purchase_date,
                    p.subtotal,
                    p.gst_total,
                    p.total,
                    p.amount_paid,
                    greatest(p.total - p.amount_paid, 0) as balance_amount,
                    p.payment_status,
                    p.payment_mode,
                    p.account_id,
                    p.reference,
                    p.due_date,
                    p.notes,
                    p.receipt_type,
                    p.receipt_status,
                    p.received_at,
                    p.received_notes,
                    p.status,
                    p.line_items,
                    {self._gst_review_select()}
                    p.created_at
                from purchases p
                join parties v on v.id = p.vendor_party_id
                left join stores s on s.id = p.store_id
                where p.id = :purchase_id and p.company_id = :company_id
                """
            ),
            {"purchase_id": purchase_id, "company_id": resolved_company_id},
        ).mappings().first()

        if not result:
            raise HTTPException(status_code=500, detail="Failed to load updated purchase")
        finish_posting(self.db, resolved_company_id, operation, payload,
                       {"payment_id": payment["id"], "purchase": dict(result)})
        if commit:
            self.db.commit()
        return dict(result)

    def list_purchase_payments(self, purchase_id: str, company_id: str | None,
                               *, page_size: int | None = None, cursor: str | None = None) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        permitted = allowed_stores(self.db.info.get("tenant_context"))
        purchase = self.db.execute(
            text(
                """
                select id
                from purchases
                where id = :purchase_id and company_id = :company_id
                  and (cast(:permitted as uuid[]) is null or store_id=any(cast(:permitted as uuid[])))
                """
            ),
            {
                "purchase_id": purchase_id,
                "company_id": resolved_company_id,
                "permitted": permitted,
            },
        ).scalar_one_or_none()
        if not purchase:
            raise HTTPException(status_code=404, detail="Purchase not found")

        test_gst_links_available = self.db.execute(
            text("select to_regclass('public.test_purchase_gst_payment_links')")
        ).scalar() is not None
        test_gst_transaction = """(select l.transaction_id from public.test_purchase_gst_payment_links l
                    where l.company_id=p.company_id and l.payment_id=p.id)""" if test_gst_links_available else "null::uuid"
        query = f"""
                select
                    id,
                    purchase_id,
                    company_id,
                    account_id,
                    amount,
                    payment_mode,
                    idempotency_key,
                    reference,
                    payment_date,
                    notes,
                    reversed_at,
                    reversed_by_transaction_id,
                    created_at,
                    (select r.transaction_date from account_transactions r
                     where r.company_id=p.company_id and r.id=p.reversed_by_transaction_id) as reversal_date,
                    (select a.nickname from accounts a
                     where a.company_id=p.company_id and a.id=p.account_id) as account_name,
                    {test_gst_transaction} as test_gst_transaction_id
                from purchase_payments p
                where purchase_id = :purchase_id and company_id = :company_id
                """
        params = {"purchase_id": purchase_id, "company_id": resolved_company_id}
        if page_size is not None:
            from app.services.pagination import cursor_page, decode_cursor
            boundary = decode_cursor(cursor, ("payment_date", "created_at", "id"))
            if boundary:
                query += """ and (payment_date,created_at,id) <
                    (cast(:cursor_date as date),cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))"""
                params.update(cursor_date=boundary["payment_date"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])
            params["limit"] = page_size + 1
            query += " order by payment_date desc,created_at desc,id desc limit :limit"
        else:
            query += " order by payment_date desc,created_at desc"
        rows = self.db.execute(text(query), params).mappings().all()
        if page_size is not None:
            return cursor_page(rows, page_size, ("payment_date", "created_at", "id"))
        return {"items": [dict(row) for row in rows]}

    def confirm_purchase_receipt(
        self,
        purchase_id: str,
        company_id: str | None,
        payload: PurchaseReceiptConfirm,
        *,
        commit: bool = True,
    ) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        lock_period_for_write(self.db, resolved_company_id, "Purchase receipt")
        self._ensure_tables()

        purchase = self.db.execute(
            text(
                """
                select *
                from purchases
                where id = :purchase_id and company_id = :company_id
                for update
                """
            ),
            {"purchase_id": purchase_id, "company_id": resolved_company_id},
        ).mappings().first()
        if not purchase:
            raise HTTPException(status_code=404, detail="Purchase not found")
        purchase_gst_test_guard.require_unlinked(self.db, resolved_company_id, purchase_id)
        if purchase.get("purchase_gl_voucher_id"):
            raise HTTPException(422, "Receipt mutations on ledger-linked service purchases are not supported")
        if purchase["status"]=="CANCELLED":
            raise HTTPException(422,"A cancelled purchase cannot be received")

        receipt_type = self._normalize_receipt_type(payload.receipt_type or purchase["receipt_type"])
        if purchase["receipt_status"] != "RECEIVED" and receipt_type != "SERVICE":
            assert_period_open(self.db, resolved_company_id, date.today(), "Receiving stock")
            book_stock(self.db,resolved_company_id,purchase["line_items"],"IN","purchase_receipt",purchase_id,str(purchase["store_id"]))

        self.db.execute(
            text(
                """
                update purchases
                set
                    receipt_type = :receipt_type,
                    receipt_status = 'RECEIVED',
                    received_at = coalesce(:received_at, now()),
                    received_notes = :received_notes
                where id = :purchase_id and company_id = :company_id
                                    and receipt_status <> 'RECEIVED'
                """
            ),
            {
                "receipt_type": receipt_type,
                "received_at": payload.received_at,
                "received_notes": payload.received_notes,
                "purchase_id": purchase_id,
                "company_id": resolved_company_id,
            },
        )
        if commit:
            self.db.commit()

        result = self.db.execute(
            text(
                f"""
                select
                    p.id,
                    p.company_id,
                    p.store_id,
                    s.code as store_code,
                    p.voucher_number,
                    p.vendor_party_id,
                    v.legal_name as vendor_name,
                    p.bill_number,
                    p.purchase_date,
                    p.subtotal,
                    p.gst_total,
                    p.total,
                    p.amount_paid,
                    greatest(p.total - p.amount_paid, 0) as balance_amount,
                    p.payment_status,
                    p.payment_mode,
                    p.account_id,
                    p.reference,
                    p.due_date,
                    p.notes,
                    p.receipt_type,
                    p.receipt_status,
                    p.received_at,
                    p.received_notes,
                    p.status,
                    p.line_items,
                    {self._gst_review_select()}
                    p.created_at
                from purchases p
                join parties v on v.id = p.vendor_party_id
                left join stores s on s.id = p.store_id
                where p.id = :purchase_id and p.company_id = :company_id
                """
            ),
            {"purchase_id": purchase_id, "company_id": resolved_company_id},
        ).mappings().first()
        if not result:
            raise HTTPException(status_code=500, detail="Failed to load updated purchase")
        return dict(result)

    def export_purchase_register_csv(
        self,
        company_id: str | None,
        from_date: str | None = None,
        to_date: str | None = None,
        *, all_dates: bool = False, payment_status: str | None = None, store_id: str | None = None,
        entered_gst_only: bool = False,
    ) -> str:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)
        if entered_gst_only and not self.gst_review_enabled:
            raise HTTPException(503, "User-entered purchase GST classification is unavailable")

        try:
            from_value = date.fromisoformat(from_date) if from_date else (None if all_dates else date.today().replace(day=1))
            to_value = date.fromisoformat(to_date) if to_date else (None if all_dates else date.today())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="from_date/to_date must be YYYY-MM-DD") from exc
        if from_value and to_value and from_value > to_value:
            raise HTTPException(status_code=422, detail="from_date cannot be after to_date")
        normalized_status = payment_status.strip().upper() if payment_status else None
        if normalized_status and normalized_status not in {"UNPAID", "PARTIAL", "PAID"}:
            raise HTTPException(status_code=422, detail="payment_status must be UNPAID, PARTIAL, or PAID")
        permitted = allowed_stores(self.db.info.get("tenant_context"))

        company_gst = self.db.execute(
            text("select gst_number from companies where id = :company_id"),
            {"company_id": resolved_company_id},
        ).scalar_one_or_none()
        company_state = (str(company_gst)[:2] if company_gst else "")

        rows = self.db.execute(
            text(
                f"""
                select
                    p.bill_number,
                    p.purchase_date,
                    v.legal_name as vendor_name,
                    v.gst_number as vendor_gst,
                    p.subtotal,
                    p.gst_total,
                    p.total,
                    p.amount_paid,
                    greatest(p.total - p.amount_paid, 0) as balance_amount,
                    p.payment_status,
                    {self._gst_review_select()}
                    p.reference,p.status,p.cancelled_at
                from purchases p
                join parties v on v.id = p.vendor_party_id
                left join stores s on s.id = p.store_id
                where p.company_id = :company_id
                  and (cast(:from_date as date) is null or p.purchase_date >= cast(:from_date as date))
                  and (cast(:to_date as date) is null or p.purchase_date <= cast(:to_date as date))
                  and (cast(:payment_status as text) is null or p.payment_status = :payment_status)
                  and (cast(:store_id as uuid) is null or p.store_id = cast(:store_id as uuid))
                  and (cast(:permitted as uuid[]) is null or p.store_id = any(cast(:permitted as uuid[])))
                order by p.purchase_date asc, p.created_at asc
                """
            ),
            {
                "company_id": resolved_company_id,
                "from_date": from_value,
                "to_date": to_value,
                "payment_status": normalized_status,
                "store_id": store_id,
                "permitted": permitted,
            },
        ).mappings().all()

        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "bill_number",
                "purchase_date",
                "vendor_name",
                "vendor_gst",
                "taxable_value",
                "gst_total",
                "cgst",
                "sgst",
                "igst",
                "bill_total",
                "amount_paid",
                "balance_amount",
                "payment_status",
                "reference",
                "supply_type",
                "document_status","cancelled_at",
            ] + (["gst_treatment"] if entered_gst_only else [])
        )

        for row in rows:
            gst_total = Decimal(str(row["gst_total"] or 0))
            vendor_gst = str(row["vendor_gst"] or "")
            vendor_state = vendor_gst[:2] if vendor_gst else ""
            is_intra = bool(company_state and vendor_state and company_state == vendor_state)
            treatment = ""

            if self.gst_review_enabled and row.get("gst_review") is not None:
                try:
                    review = PurchaseGstReview.model_validate(row["gst_review"])
                except ValidationError as error:
                    raise HTTPException(422, f"Purchase {row['bill_number'] or '(unnumbered)'} has invalid GST review") from error
                cgst, sgst, igst = review.cgst, review.sgst, review.igst
                treatment = review.treatment
                with localcontext() as context:
                    context.prec = max(context.prec, 32)
                    if gst_total <= 0 or cgst + sgst + igst != gst_total:
                        raise HTTPException(422, f"Purchase {row['bill_number'] or '(unnumbered)'} has inconsistent GST review")
                supply_type = "USER_ENTERED_COMPONENTS"
            elif entered_gst_only:
                cgst = sgst = igst = ""
                supply_type = "UNCLASSIFIED"
            elif is_intra:
                cgst = (gst_total / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                sgst = (gst_total - cgst).quantize(Decimal("0.01"))
                igst = Decimal("0.00")
                supply_type = "INTRA_STATE"
            else:
                cgst = Decimal("0.00")
                sgst = Decimal("0.00")
                igst = gst_total.quantize(Decimal("0.01"))
                supply_type = "INTER_STATE_OR_UNKNOWN"

            writer.writerow(
                [
                    row["bill_number"] or "",
                    row["purchase_date"],
                    row["vendor_name"],
                    row["vendor_gst"] or "",
                    row["subtotal"],
                    row["gst_total"],
                    cgst,
                    sgst,
                    igst,
                    row["total"],
                    row["amount_paid"],
                    row["balance_amount"],
                    row["payment_status"],
                    row["reference"] or "",
                    supply_type,
                    row["status"],row["cancelled_at"] or "",
                ] + ([treatment] if entered_gst_only else [])
            )
        return output.getvalue()

    def export_ap_aging_csv(self, company_id: str | None, as_of: str | None = None) -> str:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        try:
            as_of_value = date.fromisoformat(as_of) if as_of else date.today()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="as_of must be YYYY-MM-DD") from exc

        rows = self.db.execute(
            text(
                """
                with balances as (select
                    p.id,
                    v.legal_name as vendor_name,
                    p.bill_number,
                    p.purchase_date,
                    p.due_date,
                    p.total,
                                        greatest(p.total - coalesce(paid.amount,0), 0) as balance_amount
                from purchases p
                join parties v on v.id = p.vendor_party_id
                                left join lateral (
                                        select sum(payment.amount) as amount from purchase_payments payment
                                        left join account_transactions reversal on reversal.id=payment.reversed_by_transaction_id
                                        where payment.purchase_id=p.id and payment.company_id=p.company_id and payment.payment_date<=:as_of
                                            and (payment.reversed_at is null or coalesce(reversal.transaction_date,payment.reversed_at::date)>:as_of)
                                ) paid on true
                where p.company_id = :company_id
                                      and p.purchase_date<=:as_of
                                      and (p.cancelled_at is null or p.cancelled_at>:as_of))
                                select * from balances where balance_amount>0 order by coalesce(due_date,purchase_date),id
                """
            ),
            {"company_id": resolved_company_id,"as_of":as_of_value},
        ).mappings().all()

        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "vendor_name",
                "bill_number",
                "purchase_date",
                "due_date",
                "balance_amount",
                "age_days",
                "bucket",
            ]
        )

        for row in rows:
            due_base = row["due_date"] or row["purchase_date"]
            age_days = max((as_of_value - due_base).days, 0)
            if age_days <= 30:
                bucket = "0-30"
            elif age_days <= 60:
                bucket = "31-60"
            elif age_days <= 90:
                bucket = "61-90"
            elif age_days <= 180:
                bucket = "91-180"
            else:
                bucket = "180+"

            writer.writerow(
                [
                    row["vendor_name"],
                    row["bill_number"] or "",
                    row["purchase_date"],
                    row["due_date"] or "",
                    row["balance_amount"],
                    age_days,
                    bucket,
                ]
            )
        return output.getvalue()
