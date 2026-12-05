from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
from io import StringIO

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.collections import (
    ReceivableCreate,
    ReceivablePaymentCreate,
    ReceivableReminderUpdate,
    ReceivableStatusUpdate,
)
from app.services.collection_ledger import (
    lock_invoice_receivables,
    lock_receivable,
    payment_status,
    receipt_totals,
    sync_receivable,
)
from app.services import sales_gst_test_guard, test_goods_sale
from app.services.period_lock_service import assert_period_open, lock_period_for_write
from app.services.runtime_schema import managed_schema
from app.services.access import allowed_stores
from app.services.pagination import cursor_page, decode_cursor
from app.services.posting_service import finish_posting, replay_posting
from app.services.payment_accounts import deposit_account
from app.services import sales_collection_gl

ALLOWED_RECEIVABLE_STATUS = {"UNPAID", "PARTIAL", "SETTLED", "BAD_DEBT"}


class CollectionsService:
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
                create table if not exists receivable_payments (
                    id uuid primary key default gen_random_uuid(),
                    receivable_id uuid not null references receivables(id) on delete cascade,
                    company_id uuid not null references companies(id),
                    account_id uuid references accounts(id),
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
        self.db.execute(text("alter table receivable_payments add column if not exists idempotency_key text"))
        self.db.execute(text("alter table receivable_payments add column if not exists reversed_at timestamptz"))
        self.db.execute(
            text(
                """
                alter table receivable_payments
                add column if not exists reversed_by_transaction_id uuid references account_transactions(id)
                """
            )
        )
        self.db.execute(
            text(
                "create index if not exists idx_receivables_company_status_due on receivables(company_id, status, due_date)"
            )
        )
        self.db.execute(text("create index if not exists idx_receivables_party on receivables(party_id)"))
        self.db.execute(
            text(
                "create index if not exists idx_receivable_payments_receivable on receivable_payments(receivable_id)"
            )
        )
        self.db.execute(
            text(
                """
                create unique index if not exists uq_receivable_payments_idempotency
                on receivable_payments(company_id, idempotency_key)
                where idempotency_key is not null
                """
            )
        )
        self.db.execute(
            text(
                """
                create table if not exists receivable_reminders (
                    id uuid primary key default gen_random_uuid(),
                    receivable_id uuid not null references receivables(id) on delete cascade,
                    company_id uuid not null references companies(id),
                    reminder_date date,
                    next_reminder_date date,
                    reminded_at timestamptz not null default now(),
                    reminded_by text,
                    notes text
                )
                """
            )
        )
        self.db.execute(
            text(
                "create index if not exists idx_receivable_reminders_receivable on receivable_reminders(receivable_id, reminded_at desc)"
            )
        )

    def create_receivable(self, company_id: str | None, payload: ReceivableCreate, *, commit: bool = True) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        if payload.amount_due <= 0:
            raise HTTPException(status_code=422, detail="amount_due must be greater than zero")

        party = self.db.execute(
            text(
                """
                select id, legal_name
                from parties
                where id = :party_id and company_id = :company_id
                """
            ),
            {"party_id": str(payload.party_id), "company_id": resolved_company_id},
        ).mappings().first()
        if not party:
            raise HTTPException(status_code=404, detail="Party not found")

        if payload.invoice_id:
            invoice, existing = lock_invoice_receivables(
                self.db, resolved_company_id, str(payload.invoice_id)
            )
            if existing:
                raise HTTPException(409, "Invoice already has a receivable")
            if invoice["status"] == "CANCELLED":
                raise HTTPException(422, "A cancelled invoice cannot have a receivable")
            if str(invoice["customer_party_id"]) != str(payload.party_id):
                raise HTTPException(422, "Receivable party must match the invoice customer")
            if Decimal(str(payload.amount_due)) != invoice["total"]:
                raise HTTPException(422, "Receivable amount must match the invoice total")

        row = self.db.execute(
            text(
                """
                insert into receivables (
                    company_id,
                    party_id,
                    invoice_id,
                    reference,
                    amount_due,
                    due_date,
                    reminder_date,
                    notes
                ) values (
                    :company_id,
                    :party_id,
                    :invoice_id,
                    :reference,
                    :amount_due,
                    :due_date,
                    :reminder_date,
                    :notes
                )
                returning
                    id,
                    company_id,
                    party_id,
                    invoice_id,
                    reference,
                    amount_due,
                    amount_received,
                    status,
                    due_date,
                    reminder_date,
                    bad_debt_reason,
                    notes,
                    created_at
                """
            ),
            {
                "company_id": resolved_company_id,
                "party_id": str(payload.party_id),
                "invoice_id": str(payload.invoice_id) if payload.invoice_id else None,
                "reference": payload.reference,
                "amount_due": payload.amount_due,
                "due_date": payload.due_date,
                "reminder_date": payload.reminder_date,
                "notes": payload.notes,
            },
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=500, detail="Failed to create receivable")
        if payload.invoice_id:
            receivable, invoice = lock_receivable(self.db, resolved_company_id, str(row["id"]))
            sync_receivable(self.db, resolved_company_id, receivable, invoice)
        if commit:
            self.db.commit()
        return self._get_receivable(company_id=resolved_company_id, receivable_id=str(row["id"]))

    def list_receivables(self, company_id: str | None, status: str | None = None,
                         *, search: str = "", limit: int | None = None, store_id: str | None = None,
                         from_date: date | None = None, to_date: date | None = None,
                         permitted_stores: list[str] | None = None, open_only: bool = False,
                         page_size: int | None = None, cursor: str | None = None,
                         invoice_id: str | None = None, receivable_id: str | None = None) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        query = """
            select
                r.id,
                r.company_id,
                r.party_id,
                p.legal_name as party_name,
                r.invoice_id,
                r.reference,
                r.amount_due,
                r.amount_received,
                (r.amount_due - r.amount_received) as balance_amount,
                r.status,
                r.due_date,
                r.reminder_date,
                r.bad_debt_reason,
                r.notes,
                r.created_at,
                coalesce(r.reminder_date,r.due_date,r.created_at::date) as sort_date
            from receivables r
            join parties p on p.id = r.party_id
            left join invoices i on i.id=r.invoice_id and i.company_id=r.company_id
            where r.company_id = :company_id
        """
        params: dict[str, object] = {"company_id": resolved_company_id}
        if from_date and to_date and from_date > to_date:
            raise HTTPException(422, "from_date cannot be after to_date")
        identity_stores = allowed_stores(getattr(self.db, "info", {}).get("tenant_context"))
        if identity_stores is not None:
            permitted_stores = identity_stores if permitted_stores is None else [store for store in permitted_stores if store in identity_stores]
        if status:
            normalized = status.strip().upper()
            if normalized not in ALLOWED_RECEIVABLE_STATUS:
                raise HTTPException(status_code=422, detail="Invalid status filter")
            query += " and r.status = :status"
            params["status"] = normalized
        if open_only:
            query += " and r.status in ('UNPAID','PARTIAL')"
        if invoice_id:
            query += " and r.invoice_id = cast(:invoice_id as uuid)"
            params["invoice_id"] = invoice_id
        if receivable_id:
            query += " and r.id = cast(:receivable_id as uuid)"
            params["receivable_id"] = receivable_id

        query += """ and (:search='' or strpos(lower(p.legal_name),lower(:search))>0
            or strpos(lower(coalesce(r.reference,'')),lower(:search))>0)
            and (cast(:store as uuid) is null or i.store_id=cast(:store as uuid))
            and (cast(:permitted as uuid[]) is null or i.store_id=any(cast(:permitted as uuid[])))
            and (cast(:from_date as date) is null or r.due_date>=cast(:from_date as date))
            and (cast(:to_date as date) is null or r.due_date<=cast(:to_date as date))"""
        params.update(search=search, limit=limit, store=store_id, permitted=permitted_stores,
                      from_date=from_date, to_date=to_date)
        if page_size is not None:
            from app.services.pagination import cursor_page, decode_cursor
            boundary = decode_cursor(cursor, ("sort_date", "created_at", "id"))
            if boundary:
                query += """ and (coalesce(r.reminder_date,r.due_date,r.created_at::date) > cast(:cursor_date as date)
                    or (coalesce(r.reminder_date,r.due_date,r.created_at::date) = cast(:cursor_date as date)
                        and (r.created_at,r.id) < (cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))))"""
                params.update(cursor_date=boundary["sort_date"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])
            params["limit"] = page_size + 1
            query += " order by coalesce(r.reminder_date,r.due_date,r.created_at::date) asc,r.created_at desc,r.id desc limit :limit"
        else:
            query += " order by coalesce(r.reminder_date,r.due_date,r.created_at::date) asc,r.created_at desc,r.id limit :limit"
        rows = self.db.execute(text(query), params).mappings().all()
        if page_size is not None:
            page = cursor_page(rows, page_size, ("sort_date", "created_at", "id"))
            for item in page["items"]:
                del item["sort_date"]
            return page
        return {"items": [{key: value for key, value in dict(row).items() if key != "sort_date"} for row in rows]}

    def export_ar_aging_csv(self, company_id: str | None, as_of: str | None = None) -> str:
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
                    r.id,
                    p.legal_name as party_name,
                    r.reference,
                    r.invoice_id,
                    r.due_date,
                    r.created_at::date as created_date,
                    r.amount_due,
                                        r.amount_due - coalesce(paid.amount,0) - coalesce(initial.amount,0) as balance_amount,
                                        case when r.status='BAD_DEBT' and r.updated_at::date<=:as_of then 'BAD_DEBT'
                                                 when coalesce(paid.amount,0)+coalesce(initial.amount,0)>0 then 'PARTIAL' else 'UNPAID' end as status
                from receivables r
                join parties p on p.id = r.party_id
                                left join invoices invoice on invoice.id=r.invoice_id and invoice.company_id=r.company_id
                                left join lateral (
                                        select sum(payment.amount) as amount from receivable_payments payment
                                        left join account_transactions reversal on reversal.id=payment.reversed_by_transaction_id
                                        where payment.receivable_id=r.id and payment.company_id=r.company_id and payment.payment_date<=:as_of
                                            and (payment.reversed_at is null or coalesce(reversal.transaction_date,payment.reversed_at::date)>:as_of)
                                ) paid on true
                                left join lateral (
                                        select sum(case when movement.to_account_id is not null then movement.amount else -movement.amount end) as amount
                                        from account_transactions movement
                                        left join account_transactions original on original.id=movement.reversal_of_transaction_id and original.company_id=movement.company_id
                                        where movement.company_id=r.company_id and movement.transaction_date<=:as_of
                                            and ((movement.source_type='invoice' and movement.source_id=r.invoice_id)
                                                or (original.source_type='invoice' and original.source_id=r.invoice_id))
                                ) initial on true
                where r.company_id = :company_id
                                      and coalesce(invoice.invoice_date,r.created_at::date)<=:as_of
                                      and (invoice.cancelled_at is null or invoice.cancelled_at>:as_of))
                                select * from balances where balance_amount>0
                                order by coalesce(due_date,created_date),id
                """
            ),
            {"company_id": resolved_company_id,"as_of":as_of_value},
        ).mappings().all()

        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "party_name",
                "reference",
                "invoice_id",
                "due_date",
                "balance_amount",
                "age_days",
                "bucket",
                "status",
            ]
        )

        for row in rows:
            due_base = row["due_date"] or row["created_date"]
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
                    row["party_name"],
                    row["reference"] or "",
                    row["invoice_id"] or "",
                    row["due_date"] or "",
                    row["balance_amount"],
                    age_days,
                    bucket,
                    row["status"],
                ]
            )
        return output.getvalue()

    def list_test_gst_collections(self, receivable_id: str, company_id: str,
                                  page_size: int, cursor: str | None = None) -> dict:
        sales_gst_test_guard.require_collection_authorized(self.db, company_id)
        permitted = allowed_stores((self.db.info or {}).get("tenant_context"))
        eligible = self.db.execute(text("""
            select r.id from receivables r
            join invoices i on i.company_id=r.company_id and i.id=r.invoice_id
            join test_sales_gst_links x on x.company_id=i.company_id and x.invoice_id=i.id
            where r.company_id=:company and r.id=:receivable
              and (cast(:stores as uuid[]) is null or i.store_id=any(cast(:stores as uuid[])))
        """), {"company": company_id, "receivable": receivable_id, "stores": permitted}).scalar_one_or_none()
        if not eligible:
            raise HTTPException(404, "Test GST receivable not found")
        boundary = decode_cursor(cursor, ("payment_date", "id"))
        params = {"company": company_id, "receivable": receivable_id, "limit": page_size + 1}
        condition = ""
        if boundary:
            condition = "and (p.payment_date,p.id) < (cast(:cursor_date as date),cast(:cursor_id as uuid))"
            params.update(cursor_date=boundary["payment_date"], cursor_id=boundary["id"])
        rows = self.db.execute(text(f"""
            select p.id,p.payment_date,p.payment_mode,p.reference,p.amount,p.reversed_at,
                   a.nickname as account_name,l.transaction_id,rev.transaction_date as reversal_date
            from receivable_payments p
            join test_gst_collection_links l on l.company_id=p.company_id and l.payment_id=p.id
            join accounts a on a.company_id=p.company_id and a.id=p.account_id
            left join account_transactions rev on rev.company_id=p.company_id
                and rev.id=p.reversed_by_transaction_id
            where p.company_id=:company and p.receivable_id=:receivable {condition}
            order by p.payment_date desc,p.id desc limit :limit
        """), params).mappings().all()
        page = cursor_page(rows, page_size, ("payment_date", "id"))
        for item in page["items"]:
            item["amount"] = format(item["amount"], ".2f")
        return page

    def collect_receivable(
        self, receivable_id: str, company_id: str | None, payload: ReceivablePaymentCreate, *, commit: bool = True
    ) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        if payload.amount <= 0:
            raise HTTPException(status_code=422, detail="amount must be greater than zero")
        if not payload.payment_mode.strip():
            raise HTTPException(status_code=422, detail="payment_mode is required")
        if not payload.account_id:
            raise HTTPException(status_code=422, detail="account_id is required for collection payments")

        lock_period_for_write(self.db, resolved_company_id, "Collection payment")
        receivable, invoice = lock_receivable(self.db, resolved_company_id, receivable_id)
        if invoice:
            test_goods_sale.require_unlinked(self.db, resolved_company_id, invoice["id"])
        gst_collection_posting = bool(invoice and sales_gst_test_guard.linked_voucher(
            self.db, resolved_company_id, invoice["id"]))
        if invoice and invoice["status"] == "CANCELLED":
            raise HTTPException(422, "A cancelled invoice cannot receive collections")
        if gst_collection_posting:
            sales_gst_test_guard.require_collection_authorized(self.db, resolved_company_id)
        collection_posting = bool(invoice and invoice.get("sales_gl_voucher_id"))
        if collection_posting:
            sales_collection_gl.require_authorized(self.db, resolved_company_id)
        operation = f"receivable_collection:{receivable['id']}"
        cached = replay_posting(self.db, resolved_company_id, operation, payload)
        if cached is not None:
            payment = self.db.execute(text("""
                select p.id,p.receivable_id,p.company_id,p.account_id,p.amount,p.payment_mode,
                       p.idempotency_key,p.reference,p.payment_date,p.notes,p.created_at,
                       p.reversed_at,p.reversed_by_transaction_id,
                       (select count(*) from account_transactions t
                        where t.company_id=p.company_id and t.source_type='receivable_payment'
                          and t.source_id=p.id) as transaction_count,
                       exists(select 1 from account_transactions t
                         where t.company_id=p.company_id and t.source_type='receivable_payment'
                           and t.source_id=p.id and t.from_account_id is null
                           and t.to_account_id=p.account_id and t.amount=p.amount
                           and t.transaction_date=p.payment_date
                           and t.payment_mode=p.payment_mode and t.reference is not distinct from p.reference
                           and not exists(select 1 from account_transactions r
                             where r.company_id=t.company_id and r.reversal_of_transaction_id=t.id)) as active_transaction
                from receivable_payments p
                where p.company_id=:company and p.receivable_id=:receivable
                  and p.idempotency_key=:key
            """), {"company": resolved_company_id, "receivable": receivable["id"],
                    "key": payload.idempotency_key}).mappings().first()
            if (not payment or str(payment["id"]) != str(cached.get("id"))
                    or payment["reversed_at"] is not None or payment["reversed_by_transaction_id"] is not None
                    or payment["transaction_count"] != 1 or not payment["active_transaction"]):
                raise HTTPException(409, "Collection retry cannot be confirmed; refresh payment history")
            return {key: payment[key] for key in ("id", "receivable_id", "company_id", "account_id", "amount",
                    "payment_mode", "idempotency_key", "reference", "payment_date", "notes", "created_at")}
        if receivable["status"] == "BAD_DEBT":
            raise HTTPException(status_code=422, detail="Cannot collect payment on bad debt")

        account_id = str(payload.account_id)
        account = self.db.execute(
            text(
                """
                select id
                from accounts
                where id = :account_id and company_id = :company_id and is_active = true
                """
            ),
            {"account_id": account_id, "company_id": resolved_company_id},
        ).scalar_one_or_none()
        if not account:
            raise HTTPException(status_code=404, detail="Collection account not found")
        account_id = deposit_account(self.db, resolved_company_id, account_id)

        current_received, _ = receipt_totals(self.db, resolved_company_id, receivable, invoice)
        amount_due = Decimal(str(receivable["amount_due"]))
        new_received = current_received + Decimal(str(payload.amount))
        if new_received > amount_due:
            raise HTTPException(status_code=422, detail="Collected amount exceeds due amount")

        existing = self.db.execute(
            text(
                """
                select id
                from receivable_payments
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
            raise HTTPException(status_code=409, detail="Duplicate collection submission detected")

        payment_date = payload.payment_date or date.today()
        if invoice and payment_date < invoice["invoice_date"]:
            raise HTTPException(422, "Collection date cannot precede the invoice date")
        assert_period_open(
            db=self.db,
            company_id=resolved_company_id,
            transaction_date=payment_date,
            action_label="Posting collection payment",
        )
        payment = self.db.execute(
            text(
                """
                insert into receivable_payments (
                    receivable_id,
                    company_id,
                    account_id,
                    amount,
                    payment_mode,
                    idempotency_key,
                    reference,
                    payment_date,
                    notes
                ) values (
                    :receivable_id,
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
                returning id, receivable_id, company_id, account_id, amount, payment_mode, idempotency_key, reference, payment_date, notes, created_at
                """
            ),
            {
                "receivable_id": receivable_id,
                "company_id": resolved_company_id,
                "account_id": account_id,
                "amount": payload.amount,
                "payment_mode": payload.payment_mode.strip(),
                "idempotency_key": payload.idempotency_key,
                "reference": payload.reference,
                "payment_date": payment_date,
                "notes": payload.notes,
            },
        ).mappings().first()

        if not payment:
            raise HTTPException(status_code=409, detail="Duplicate collection submission detected")

        transaction = self.db.execute(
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
                    :category,
                    :description,
                    :transaction_date,
                    :source_type,
                    :source_id
                )
                returning id,from_account_id,to_account_id,amount,transaction_date,description
                """
            ),
            {
                "company_id": resolved_company_id,
                "to_account_id": account_id,
                "amount": payload.amount,
                "payment_mode": payload.payment_mode.strip(),
                "reference": payload.reference,
                "category": "sales_collection",
                "description": payload.notes or "Sales collection",
                "transaction_date": payment_date,
                "source_type": "receivable_payment",
                "source_id": str(payment["id"]),
            },
        ).mappings().one()

        if collection_posting:
            sales_collection_gl.post(self.db, resolved_company_id, payment, transaction)
        elif gst_collection_posting:
            sales_gst_test_guard.post_collection(self.db, resolved_company_id, invoice["id"], payment, transaction)
        else:
            from app.services import books_setup
            books_setup.post_old_due(self.db, resolved_company_id, transaction, "receivable_payment", payment["id"])

        sync_receivable(self.db, resolved_company_id, receivable, invoice)
        finish_posting(self.db, resolved_company_id, operation, payload, dict(payment))

        if commit:
            self.db.commit()
        return dict(payment)

    def update_receivable_status(
        self, receivable_id: str, company_id: str | None, payload: ReceivableStatusUpdate, *, commit: bool = True
    ) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        status = payload.status.strip().upper()
        if status not in ALLOWED_RECEIVABLE_STATUS:
            raise HTTPException(status_code=422, detail="Invalid status")

        lock_period_for_write(self.db, resolved_company_id, "Receivable status change")
        receivable, invoice = lock_receivable(self.db, resolved_company_id, receivable_id)
        if invoice:
            test_goods_sale.require_unlinked(self.db, resolved_company_id, invoice["id"])
            sales_gst_test_guard.require_unlinked(self.db, resolved_company_id, invoice["id"])
        if invoice and invoice["status"] == "CANCELLED":
            raise HTTPException(422, "A cancelled invoice cannot change collection status")
        assert_period_open(self.db, resolved_company_id, date.today(), "Changing receivable status")
        received, _ = receipt_totals(self.db, resolved_company_id, receivable, invoice)
        derived_status = payment_status(Decimal(receivable["amount_due"]), received)
        reason = (payload.bad_debt_reason or "").strip()
        if status == "BAD_DEBT":
            if invoice and invoice.get("sales_gl_voucher_id"):
                raise HTTPException(422, "Bad debt on ledger-linked service invoices is not supported")
            if not reason:
                raise HTTPException(422, "A bad debt reason is required")
            if derived_status == "SETTLED":
                raise HTTPException(422, "A fully paid receivable cannot be marked bad debt")
        elif status != derived_status:
            raise HTTPException(422, f"Status must match the payment ledger: {derived_status}")

        row = self.db.execute(
            text(
                """
                update receivables
                set
                    status = :status,
                    amount_received = :amount_received,
                    bad_debt_reason = :bad_debt_reason,
                    reminder_date = :reminder_date,
                    updated_at = now()
                where id = :receivable_id and company_id = :company_id
                returning id
                """
            ),
            {
                "status": status,
                "amount_received": received,
                "bad_debt_reason": reason if status == "BAD_DEBT" else None,
                "reminder_date": payload.reminder_date,
                "receivable_id": receivable_id,
                "company_id": resolved_company_id,
            },
        ).mappings().first()

        if not row:
            raise HTTPException(status_code=404, detail="Receivable not found")
        self._sync_invoice_from_receivable(
            receivable_id=receivable_id,
            company_id=resolved_company_id,
        )
        if commit:
            self.db.commit()
        return self._get_receivable(company_id=resolved_company_id, receivable_id=receivable_id)

    def list_due_reminders(self, company_id: str | None, as_of: date | None = None, *,
                          store_id: str | None = None, page_size: int | None = None,
                          cursor: str | None = None) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)
        reference_date = as_of or date.today()

        query = """
                select
                    r.id,
                    r.company_id,
                    r.party_id,
                    p.legal_name as party_name,
                    r.invoice_id,
                    r.reference,
                    r.amount_due,
                    r.amount_received,
                    (r.amount_due - r.amount_received) as balance_amount,
                    r.status,
                    r.due_date,
                    r.reminder_date,
                    r.bad_debt_reason,
                    r.notes,
                    r.created_at,
                    coalesce(r.reminder_date, r.due_date) as sort_date
                from receivables r
                join parties p on p.id = r.party_id
                left join invoices i on i.id = r.invoice_id and i.company_id = r.company_id
                where r.company_id = :company_id
                  and r.status in ('UNPAID','PARTIAL')
                  and coalesce(r.reminder_date, r.due_date) <= :as_of
                  and (cast(:store as uuid) is null or i.store_id = cast(:store as uuid))
                  and (cast(:permitted as uuid[]) is null or i.store_id = any(cast(:permitted as uuid[])))
                """
        params = {"company_id": resolved_company_id, "as_of": reference_date, "store": store_id,
                  "permitted": allowed_stores(getattr(self.db, "info", {}).get("tenant_context"))}
        if page_size is not None:
            boundary = decode_cursor(cursor, ("sort_date", "created_at", "id"))
            if boundary:
                query += """ and (coalesce(r.reminder_date,r.due_date),r.created_at,r.id) >
                    (cast(:cursor_date as date),cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))"""
                params.update(cursor_date=boundary["sort_date"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])
            params["limit"] = page_size + 1
        query += " order by coalesce(r.reminder_date,r.due_date) asc,r.created_at asc,r.id asc"
        if page_size is not None:
            query += " limit :limit"
        rows = self.db.execute(text(query), params).mappings().all()
        page = cursor_page(rows, page_size, ("sort_date", "created_at", "id")) if page_size is not None else {"items": [dict(row) for row in rows]}
        for item in page["items"]:
            item.pop("sort_date", None)
        return page

    def mark_reminder(
        self, receivable_id: str, company_id: str | None, payload: ReceivableReminderUpdate, *, commit: bool = True
    ) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        current, invoice = lock_receivable(self.db, resolved_company_id, receivable_id)
        _, status, _ = sync_receivable(self.db, resolved_company_id, current, invoice)
        if status not in {"UNPAID", "PARTIAL"} or (invoice and invoice["status"] == "CANCELLED"):
            raise HTTPException(status_code=404, detail="Receivable not found or not collectible")

        row = self.db.execute(
            text(
                """
                update receivables
                set
                    last_reminded_at = now(),
                    reminder_date = :next_reminder_date,
                    notes = case
                        when cast(:notes as text) is null or cast(:notes as text) = '' then notes
                        when notes is null or notes = '' then cast(:notes as text)
                        else notes || E'\\n' || cast(:notes as text)
                    end,
                    updated_at = now()
                where id = :receivable_id
                  and company_id = :company_id
                  and status in ('UNPAID','PARTIAL')
                returning id
                """
            ),
            {
                "next_reminder_date": payload.next_reminder_date,
                "notes": payload.notes,
                "receivable_id": receivable_id,
                "company_id": resolved_company_id,
            },
        ).mappings().first()

        self.db.execute(
            text(
                """
                insert into receivable_reminders (
                    receivable_id,
                    company_id,
                    reminder_date,
                    next_reminder_date,
                    reminded_by,
                    notes
                ) values (
                    :receivable_id,
                    :company_id,
                    :reminder_date,
                    :next_reminder_date,
                    :reminded_by,
                    :notes
                )
                """
            ),
            {
                "receivable_id": receivable_id,
                "company_id": resolved_company_id,
                "reminder_date": current["reminder_date"],
                "next_reminder_date": payload.next_reminder_date,
                "reminded_by": payload.reminded_by or "operations_user",
                "notes": payload.notes,
            },
        )
        self._sync_invoice_from_receivable(
            receivable_id=receivable_id,
            company_id=resolved_company_id,
        )
        if commit:
            self.db.commit()

        if not row:
            raise HTTPException(status_code=404, detail="Receivable not found or not collectible")
        return self._get_receivable(company_id=resolved_company_id, receivable_id=receivable_id)

    def list_reminder_history(
        self,
        receivable_id: str,
        company_id: str | None,
        from_date: date | None = None,
        to_date: date | None = None,
        reminded_by: str | None = None,
        *,
        store_id: str | None = None,
        page_size: int | None = None,
        cursor: str | None = None,
    ) -> dict:
        self._ensure_tables()
        resolved_company_id = self._resolve_company_id(company_id)

        if from_date and to_date and from_date > to_date:
            raise HTTPException(status_code=422, detail="from_date cannot be after to_date")

        receivable_exists = self.db.execute(
            text(
                """
                select r.id
                from receivables r
                left join invoices i on i.id = r.invoice_id and i.company_id = r.company_id
                where r.id = :receivable_id and r.company_id = :company_id
                  and (cast(:store as uuid) is null or i.store_id = cast(:store as uuid))
                  and (cast(:permitted as uuid[]) is null or i.store_id = any(cast(:permitted as uuid[])))
                """
            ),
            {
                "receivable_id": receivable_id,
                "company_id": resolved_company_id,
                "store": store_id,
                "permitted": allowed_stores(getattr(self.db, "info", {}).get("tenant_context")),
            },
        ).scalar_one_or_none()
        if not receivable_exists:
            raise HTTPException(status_code=404, detail="Receivable not found")

        query = """
            select
                id,
                receivable_id,
                company_id,
                reminder_date,
                next_reminder_date,
                reminded_at,
                reminded_by,
                notes
            from receivable_reminders
            where receivable_id = :receivable_id
              and company_id = :company_id
        """
        params: dict[str, object] = {
            "receivable_id": receivable_id,
            "company_id": resolved_company_id,
        }

        if from_date:
            query += " and reminded_at >= (cast(:from_date as timestamp) at time zone 'Asia/Kolkata')"
            params["from_date"] = from_date
        if to_date:
            query += " and reminded_at < (cast((cast(:to_date as date) + 1) as timestamp) at time zone 'Asia/Kolkata')"
            params["to_date"] = to_date
        if reminded_by and reminded_by.strip():
            query += " and coalesce(reminded_by, '') ilike :reminded_by"
            params["reminded_by"] = f"%{reminded_by.strip()}%"

        if page_size is not None:
            boundary = decode_cursor(cursor, ("reminded_at", "id"))
            if boundary:
                query += " and (reminded_at,id) < (cast(:cursor_reminded as timestamptz),cast(:cursor_id as uuid))"
                params.update(cursor_reminded=boundary["reminded_at"], cursor_id=boundary["id"])
            params["limit"] = page_size + 1
        query += " order by reminded_at desc,id desc"
        if page_size is not None:
            query += " limit :limit"
        rows = self.db.execute(text(query), params).mappings().all()
        return cursor_page(rows, page_size, ("reminded_at", "id")) if page_size is not None else {"items": [dict(row) for row in rows]}

    def _sync_invoice_from_receivable(self, receivable_id: str, company_id: str) -> None:
        receivable = self.db.execute(
            text(
                """
                select invoice_id, amount_received, status, reminder_date, bad_debt_reason
                from receivables
                where id = :receivable_id and company_id = :company_id
                """
            ),
            {
                "receivable_id": receivable_id,
                "company_id": company_id,
            },
        ).mappings().first()

        if not receivable or not receivable["invoice_id"]:
            return

        self.db.execute(
            text(
                """
                update invoices
                set
                    collection_status = :collection_status,
                    amount_received = :amount_received,
                    reminder_date = :reminder_date,
                    bad_debt_reason = :bad_debt_reason
                where id = :invoice_id and company_id = :company_id
                """
            ),
            {
                "invoice_id": str(receivable["invoice_id"]),
                "company_id": company_id,
                "collection_status": receivable["status"],
                "amount_received": receivable["amount_received"],
                "reminder_date": receivable["reminder_date"],
                "bad_debt_reason": (
                    receivable["bad_debt_reason"] if receivable["status"] == "BAD_DEBT" else None
                ),
            },
        )

    def _get_receivable(self, company_id: str, receivable_id: str) -> dict:
        row = self.db.execute(
            text(
                """
                select
                    r.id,
                    r.company_id,
                    r.party_id,
                    p.legal_name as party_name,
                    r.invoice_id,
                    r.reference,
                    r.amount_due,
                    r.amount_received,
                    (r.amount_due - r.amount_received) as balance_amount,
                    r.status,
                    r.due_date,
                    r.reminder_date,
                    r.bad_debt_reason,
                    r.notes,
                    r.created_at
                from receivables r
                join parties p on p.id = r.party_id
                where r.id = :receivable_id and r.company_id = :company_id
                """
            ),
            {"receivable_id": receivable_id, "company_id": company_id},
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Receivable not found")
        return dict(row)
