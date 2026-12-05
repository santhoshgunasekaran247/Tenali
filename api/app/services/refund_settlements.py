"""Refunds owed after a paid invoice or purchase bill is cancelled.

Cancellation never deletes money records. Each active receipt (invoice) or vendor payment (purchase) is
reversed with a normal reversal transaction, and a PENDING refund settlement is opened for it. Confirming the
settlement records how the money actually moved: the account, mode, date and reference of the reversal are
corrected in place while it is still pending, and the settlement becomes SETTLED (final).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.accounts import TransactionReverseCreate
from app.services.access import allowed_stores, is_super
from app.services.collection_ledger import lock_invoice_receivables, receipt_totals, sync_invoice_without_receivable, sync_receivable
from app.services.period_lock_service import assert_period_open, lock_period_for_write
from app.services.purchase_ledger import purchase_payment_totals, sync_purchase_payments

DIRECTIONS = {"invoice": "PAY_CUSTOMER", "purchase": "RECEIVE_VENDOR"}
PENDING_REFUND_SQL = """exists(select 1 from refund_settlements pending_refund
    where pending_refund.company_id=t.company_id and pending_refund.reversal_transaction_id=t.id
      and pending_refund.status='PENDING')"""


class RefundSettle(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    account_id: str = Field(min_length=1)
    settled_on: date | None = None
    payment_mode: str | None = Field(default=None, max_length=50)
    reference: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=1000)


def _require_accounts_access(db: Session) -> None:
    identity = db.info.get("tenant_context")
    if identity and not is_super(identity) and identity.get("modules") is not None and "accounts" not in identity["modules"]:
        raise HTTPException(403, "Reversing payments needs the accounts module. Ask an owner or administrator to cancel this document.")


def _payment_transactions(db: Session, company_id: str, kind: str, document_id: str) -> list[dict]:
    """Active (not yet reversed) money-in/out transactions recorded against the document."""
    if kind == "invoice":
        sql = """
            select t.* from account_transactions t
            where t.company_id=:company and t.reversal_of_transaction_id is null
              and not exists (select 1 from account_transactions r where r.company_id=t.company_id and r.reversal_of_transaction_id=t.id)
              and ((t.source_type='invoice' and t.source_id=cast(:id as uuid) and t.from_account_id is null and t.to_account_id is not null)
                or (t.source_type='receivable_payment' and t.source_id in (
                    select p.id from receivable_payments p join receivables r on r.id=p.receivable_id
                    where p.company_id=:company and r.invoice_id=cast(:id as uuid) and p.reversed_at is null)))
            order by t.transaction_date, t.created_at"""
    else:
        sql = """
            select t.* from account_transactions t
            where t.company_id=:company and t.reversal_of_transaction_id is null
              and not exists (select 1 from account_transactions r where r.company_id=t.company_id and r.reversal_of_transaction_id=t.id)
              and ((t.source_type='purchase_payment' and t.source_id in (
                    select id from purchase_payments where company_id=:company and purchase_id=cast(:id as uuid) and reversed_at is null))
                or (t.source_type='purchase' and t.source_id=cast(:id as uuid) and t.from_account_id is not null and t.to_account_id is null))
            order by t.transaction_date, t.created_at"""
    return [dict(row) for row in db.execute(text(sql), {"company": company_id, "id": document_id}).mappings().all()]


def _paid(db: Session, company_id: str, kind: str, document_id: str) -> Decimal:
    if kind == "invoice":
        invoice, receivable = lock_invoice_receivables(db, company_id, document_id)
        return receipt_totals(db, company_id, receivable, invoice)[0]
    purchase = db.execute(text("select id, amount_paid from purchases where id=:id and company_id=:company"),
                          {"id": document_id, "company": company_id}).mappings().one()
    return purchase_payment_totals(db, company_id, dict(purchase))[0]


def _refund_source_matches(db: Session, company_id: str, settlement, original, reversal) -> bool:
    kind = settlement["document_type"]
    table, party_column = ("invoices", "customer_party_id") if kind == "invoice" else ("purchases", "vendor_party_id")
    document = db.execute(text(f"""select {party_column} as party_id, status, cancelled_at from {table}
        where id=:id and company_id=:company for share"""),
        {"id": settlement["document_id"], "company": company_id}).mappings().first()
    if not document or document["status"] != "CANCELLED" or document["party_id"] != settlement["party_id"]:
        return False
    cancelled_on = document["cancelled_at"]
    if cancelled_on and (reversal["transaction_date"] != cancelled_on or original["transaction_date"] > cancelled_on):
        return False
    source_type, source_id = original["source_type"], original["source_id"]
    if source_type == kind:
        return source_id == settlement["document_id"]
    params = {"company": company_id, "payment": source_id, "document": settlement["document_id"],
              "reversal": reversal["id"], "amount": original["amount"],
              "account": original["to_account_id"] if kind == "invoice" else original["from_account_id"]}
    if kind == "invoice" and source_type == "receivable_payment":
        sql = """select p.id from receivable_payments p
            join receivables r on r.id=p.receivable_id and r.company_id=p.company_id
            where p.id=:payment and p.company_id=:company and r.invoice_id=:document
              and p.reversed_at is not null and p.reversed_by_transaction_id=:reversal
              and p.amount=:amount and p.account_id=:account for share of p,r"""
    elif kind == "purchase" and source_type == "purchase_payment":
        sql = """select p.id from purchase_payments p
            where p.id=:payment and p.company_id=:company and p.purchase_id=:document
              and p.reversed_at is not null and p.reversed_by_transaction_id=:reversal
              and p.amount=:amount and p.account_id=:account for share of p"""
    else:
        return False
    return db.execute(text(sql), params).scalar_one_or_none() is not None


def reverse_document_payments(db: Session, company_id: str, kind: str, document: dict, reason: str, when: date) -> list[dict]:
    """Reverse every active payment on a document being cancelled and open a pending refund for each."""
    from app.services.accounts_service import AccountsService

    _require_accounts_access(db)
    document_id = str(document["id"])
    accounts = AccountsService(db)
    created = []
    number = document.get("invoice_number") if kind == "invoice" else (document.get("bill_number") or document.get("voucher_number"))
    for tx in _payment_transactions(db, company_id, kind, document_id):
        if when < tx["transaction_date"]:
            raise HTTPException(422, "Cancellation cannot precede a payment recorded on this document")
        result = accounts.reverse_transaction(str(tx["id"]), company_id, TransactionReverseCreate(
            transaction_date=when, reference=tx["reference"],
            notes=f"Refund pending - {'invoice' if kind == 'invoice' else 'bill'} {number or ''} cancelled: {reason}"[:1000]), commit=False)
        reversal = result["reversal_transaction"]
        created.append(dict(db.execute(text("""
            insert into refund_settlements(company_id, direction, document_type, document_id, document_number, party_id,
                original_transaction_id, reversal_transaction_id, amount, reason)
            values (:company, :direction, :kind, :document, :number, :party, :original, :reversal, :amount, :reason)
            returning id, amount"""), {
            "company": company_id, "direction": DIRECTIONS[kind], "kind": kind, "document": document_id, "number": number,
            "party": str(document["customer_party_id" if kind == "invoice" else "vendor_party_id"] or "") or None,
            "original": str(tx["id"]), "reversal": str(reversal["id"]), "amount": tx["amount"], "reason": reason,
        }).mappings().one()))
    # Business-category payments skip the generic source effects, so resync the document totals explicitly.
    if kind == "invoice":
        invoice, receivable = lock_invoice_receivables(db, company_id, document_id)
        if receivable:
            sync_receivable(db, company_id, receivable, invoice)
        else:
            sync_invoice_without_receivable(db, company_id, invoice)
    else:
        sync_purchase_payments(db, company_id, document_id)
    if _paid(db, company_id, kind, document_id):
        raise HTTPException(409, "Some payments on this document have no linked account transaction. Reverse them from Accounts first.")
    return created


class RefundSettlementsService:
    def __init__(self, db: Session):
        self.db = db
        self.company_id = str(db.info["tenant_context"]["company_id"])

    def list(self, status: str | None = None, *, search: str = "", limit: int = 300,
             store_id: str | None = None, permitted_stores: list[str] | None = None,
             from_date: date | None = None, to_date: date | None = None,
             include_summary: bool = True, page_size: int | None = None, cursor: str | None = None) -> dict:
        if status and status not in {"PENDING", "SETTLED"}:
            raise HTTPException(422, "Status must be PENDING or SETTLED")
        if from_date and to_date and from_date > to_date:
            raise HTTPException(422, "from_date cannot be after to_date")
        identity_stores = allowed_stores(self.db.info.get("tenant_context"))
        if identity_stores is not None:
            permitted_stores = (identity_stores if permitted_stores is None else
                                [store for store in permitted_stores if store in identity_stores])
        query = """
            select s.id, s.direction, s.document_type, s.document_id, s.document_number, s.amount, s.status, s.reason,
                   s.settled_on, s.payment_mode, s.reference, s.notes, s.settled_at, s.created_at,
                   s.party_id, coalesce(p.nickname, p.legal_name) as party_name,
                   o.transaction_date as paid_on, o.payment_mode as original_payment_mode,
                   coalesce(o.to_account_id, o.from_account_id) as original_account_id, oa.nickname as original_account_name,
                   coalesce(r.from_account_id, r.to_account_id) as account_id, ra.nickname as account_name,
                   r.transaction_date as reversal_date, r.payment_mode as reversal_payment_mode
            from refund_settlements s
            join account_transactions o on o.id=s.original_transaction_id
            join account_transactions r on r.id=s.reversal_transaction_id
            left join parties p on p.id=s.party_id
            left join accounts oa on oa.id=coalesce(o.to_account_id, o.from_account_id)
            left join accounts ra on ra.id=coalesce(r.from_account_id, r.to_account_id)
            left join invoices i on s.document_type='invoice' and i.id=s.document_id and i.company_id=s.company_id
            left join purchases purchase on s.document_type='purchase' and purchase.id=s.document_id and purchase.company_id=s.company_id
            where s.company_id=:company and (cast(:status as text) is null or s.status=:status)
                and (:search='' or strpos(lower(coalesce(s.document_number,'')),lower(:search))>0
                    or strpos(lower(coalesce(p.legal_name,'')),lower(:search))>0)
                and (cast(:store as uuid) is null or coalesce(i.store_id,purchase.store_id)=cast(:store as uuid))
                and (cast(:permitted as uuid[]) is null or coalesce(i.store_id,purchase.store_id)=any(cast(:permitted as uuid[])))
                and (cast(:from_date as date) is null or s.created_at >= (cast(:from_date as timestamp) at time zone 'Asia/Kolkata'))
                and (cast(:to_date as date) is null or s.created_at < (cast((cast(:to_date as date) + 1) as timestamp) at time zone 'Asia/Kolkata'))"""
        params = {"company": self.company_id, "status": status, "search": search, "limit": limit,
                  "store": store_id, "permitted": permitted_stores, "from_date": from_date, "to_date": to_date}
        if page_size is not None:
            from app.services.pagination import cursor_page, decode_cursor
            boundary = decode_cursor(cursor, ("status", "created_at", "id"))
            if boundary:
                if boundary["status"] not in {"PENDING", "SETTLED"}:
                    raise HTTPException(422, "Invalid page cursor")
                query += """ and (s.status > :cursor_status or
                    (s.status = :cursor_status and (s.created_at,s.id) <
                    (cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))))"""
                params.update(cursor_status=boundary["status"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])
            params["limit"] = page_size + 1
            query += " order by s.status,s.created_at desc,s.id desc limit :limit"
        else:
            query += " order by s.status,s.created_at desc,s.id limit :limit"
        rows = self.db.execute(text(query), params).mappings().all()
        if page_size is not None:
            result = jsonable_encoder(cursor_page(rows, page_size, ("status", "created_at", "id")))
        else:
            result = {"items": jsonable_encoder([dict(row) for row in rows])}
        if include_summary:
            result["summary"] = self.summary(store_id=store_id, permitted_stores=permitted_stores)
        return result

    def summary(self, *, store_id: str | None = None, permitted_stores: list[str] | None = None) -> dict:
        identity_stores = allowed_stores(self.db.info.get("tenant_context"))
        if identity_stores is not None:
            permitted_stores = (identity_stores if permitted_stores is None else
                                [store for store in permitted_stores if store in identity_stores])
        row = self.db.execute(text("""
            select count(*) filter (where s.direction='PAY_CUSTOMER') as customer_count,
                   coalesce(sum(s.amount) filter (where s.direction='PAY_CUSTOMER'), 0) as customer_amount,
                   count(*) filter (where s.direction='RECEIVE_VENDOR') as vendor_count,
                   coalesce(sum(s.amount) filter (where s.direction='RECEIVE_VENDOR'), 0) as vendor_amount
            from refund_settlements s
            left join invoices i on s.document_type='invoice' and i.id=s.document_id and i.company_id=s.company_id
            left join purchases p on s.document_type='purchase' and p.id=s.document_id and p.company_id=s.company_id
            where s.company_id=:company and s.status='PENDING'
              and (cast(:store as uuid) is null or coalesce(i.store_id,p.store_id)=cast(:store as uuid))
              and (cast(:permitted as uuid[]) is null or coalesce(i.store_id,p.store_id)=any(cast(:permitted as uuid[])))"""),
            {"company": self.company_id, "store": store_id, "permitted": permitted_stores}).mappings().one()
        return jsonable_encoder(dict(row))

    def summary_as_of(self, as_of: date) -> dict:
        if as_of > date.today():
            raise HTTPException(422, "Refund report date cannot be in the future")
        stores = allowed_stores(self.db.info.get("tenant_context"))
        row = self.db.execute(text("""
            with scoped as (
                select s.direction, s.document_type, s.amount, s.status, s.settled_on,
                       coalesce(i.cancelled_at,p.cancelled_at) as cancelled_on,
                       coalesce(i.status,p.status) as document_status,
                       not coalesce(
                         o.id is not null and r.id is not null
                         and o.reversal_of_transaction_id is null
                         and r.reversal_of_transaction_id=o.id
                         and o.amount=s.amount and r.amount=s.amount
                         and o.transaction_date<=coalesce(i.cancelled_at,p.cancelled_at)
                         and r.transaction_date=case when s.status='SETTLED'
                             then s.settled_on else coalesce(i.cancelled_at,p.cancelled_at) end
                         and s.party_id is not distinct from coalesce(i.customer_party_id,p.vendor_party_id)
                         and (
                           (s.document_type='invoice' and s.direction='PAY_CUSTOMER'
                            and o.from_account_id is null and o.to_account_id is not null
                            and r.to_account_id is null and r.from_account_id=
                                case when s.status='SETTLED' then s.account_id else o.to_account_id end
                            and ((o.source_type='invoice' and o.source_id=s.document_id)
                              or (o.source_type='receivable_payment' and exists(
                                  select 1 from receivable_payments rp
                                  join receivables rec on rec.company_id=rp.company_id and rec.id=rp.receivable_id
                                  where rp.company_id=s.company_id and rp.id=o.source_id
                                    and rec.invoice_id=s.document_id and rp.reversed_at is not null
                                    and rp.reversed_by_transaction_id=r.id and rp.amount=o.amount
                                    and rp.account_id=o.to_account_id))))
                           or
                           (s.document_type='purchase' and s.direction='RECEIVE_VENDOR'
                            and o.to_account_id is null and o.from_account_id is not null
                            and r.from_account_id is null and r.to_account_id=
                                case when s.status='SETTLED' then s.account_id else o.from_account_id end
                            and ((o.source_type='purchase' and o.source_id=s.document_id)
                              or (o.source_type='purchase_payment' and exists(
                                  select 1 from purchase_payments pp
                                  where pp.company_id=s.company_id and pp.id=o.source_id
                                    and pp.purchase_id=s.document_id and pp.reversed_at is not null
                                    and pp.reversed_by_transaction_id=r.id and pp.amount=o.amount
                                    and pp.account_id=o.from_account_id))))
                         ), false) as invalid_evidence
                from refund_settlements s
                left join invoices i on s.document_type='invoice'
                    and i.id=s.document_id and i.company_id=s.company_id
                left join purchases p on s.document_type='purchase'
                    and p.id=s.document_id and p.company_id=s.company_id
                left join account_transactions o on o.id=s.original_transaction_id and o.company_id=s.company_id
                left join account_transactions r on r.id=s.reversal_transaction_id and r.company_id=s.company_id
                where s.company_id=:company
                  and (cast(:stores as uuid[]) is null
                       or coalesce(i.store_id,p.store_id)=any(cast(:stores as uuid[])))
            ), classified as (
                select *, (invalid_evidence or document_status is distinct from 'CANCELLED' or cancelled_on is null
                    or (document_type='invoice' and direction<>'PAY_CUSTOMER')
                    or (document_type='purchase' and direction<>'RECEIVE_VENDOR')
                    or (status='PENDING' and settled_on is not null)
                    or (status='SETTLED' and (settled_on is null or settled_on < cancelled_on))
                    or status not in ('PENDING','SETTLED')) as invalid
                from scoped
            )
            select count(*) filter (where not invalid and cancelled_on<=:as_of
                       and (status='PENDING' or settled_on>:as_of)
                       and direction='PAY_CUSTOMER') as customer_count,
                   coalesce(sum(amount) filter (where not invalid and cancelled_on<=:as_of
                       and (status='PENDING' or settled_on>:as_of)
                       and direction='PAY_CUSTOMER'),0) as customer_amount,
                   count(*) filter (where not invalid and cancelled_on<=:as_of
                       and (status='PENDING' or settled_on>:as_of)
                       and direction='RECEIVE_VENDOR') as vendor_count,
                   coalesce(sum(amount) filter (where not invalid and cancelled_on<=:as_of
                       and (status='PENDING' or settled_on>:as_of)
                       and direction='RECEIVE_VENDOR'),0) as vendor_amount,
                   count(*) filter (where invalid) as excluded_invalid_count
            from classified
        """), {"company": self.company_id, "stores": stores, "as_of": as_of}).mappings().one()
        return jsonable_encoder({
            "as_of": as_of, **dict(row),
            "limitation": "Effective-date view of recorded full legacy refunds, not a general-ledger balance. "
                          "It excludes unsupported refunds and records with missing or inconsistent details. "
                          "Backdated entries are included; this is not a historical audit of what was known then.",
        })

    def settle(self, settlement_id: str, payload: RefundSettle, *, commit: bool = True) -> dict:
        _require_accounts_access(self.db)
        lock_period_for_write(self.db, self.company_id, "Refund settlement")
        settlement = self.db.execute(text("""select s.* from refund_settlements s
            where s.id=cast(:id as uuid) and s.company_id=:company
              and (cast(:stores as uuid[]) is null or exists(
                select 1 from invoices i where s.document_type='invoice'
                  and i.company_id=s.company_id and i.id=s.document_id and i.store_id=any(cast(:stores as uuid[]))
                union all
                select 1 from purchases p where s.document_type='purchase'
                  and p.company_id=s.company_id and p.id=s.document_id and p.store_id=any(cast(:stores as uuid[]))
              )) for update of s"""),
            {"id": settlement_id, "company": self.company_id,
             "stores": allowed_stores(self.db.info.get("tenant_context"))}).mappings().first()
        if not settlement:
            raise HTTPException(404, "Refund settlement not found")
        if settlement["status"] != "PENDING":
            raise HTTPException(409, "This refund is already settled")
        reversal = self.db.execute(text("select * from account_transactions where id=:id and company_id=:company for update"),
                                   {"id": settlement["reversal_transaction_id"], "company": self.company_id}).mappings().first()
        original = self.db.execute(text("""select * from account_transactions
                where id=:id and company_id=:company for update"""),
                                   {"id": settlement["original_transaction_id"], "company": self.company_id}).mappings().first()
        if not original or not reversal:
            raise HTTPException(409, "Refund payment evidence is missing; reconcile before settling")
        if reversal.get("cash_gl_voucher_id") is not None:
            raise HTTPException(422, "Settlement of a ledger-linked refund reversal is unsupported")
        if original.get("cash_gl_voucher_id") is not None:
            raise HTTPException(422, "Settlement of a ledger-linked original payment is unsupported")
        direction = settlement["direction"]
        is_customer = direction == "PAY_CUSTOMER" and settlement["document_type"] == "invoice"
        is_vendor = direction == "RECEIVE_VENDOR" and settlement["document_type"] == "purchase"
        if (not (is_customer or is_vendor)
                or original["reversal_of_transaction_id"] is not None
                or reversal["reversal_of_transaction_id"] != original["id"]
                or reversal["amount"] != settlement["amount"]
                or original["amount"] != settlement["amount"]
                or reversal["from_account_id"] != original["to_account_id"]
                or reversal["to_account_id"] != original["from_account_id"]
                or (is_customer and (original["from_account_id"] is not None or original["to_account_id"] is None))
                or (is_vendor and (original["from_account_id"] is None or original["to_account_id"] is not None))):
            raise HTTPException(409, "Refund payment evidence is inconsistent; reconcile before settling")
        if not _refund_source_matches(self.db, self.company_id, settlement, original, reversal):
            raise HTTPException(409, "Refund source evidence is inconsistent; reconcile before settling")
        account = self.db.execute(text("select id from accounts where id=cast(:id as uuid) and company_id=:company and is_active"),
                                  {"id": payload.account_id, "company": self.company_id}).scalar_one_or_none()
        if not account:
            raise HTTPException(404, "Account not found or inactive")
        settled_on = payload.settled_on or date.today()
        if settled_on < original["transaction_date"]:
            raise HTTPException(422, "The refund cannot be dated before the original payment")
        if settled_on < reversal["transaction_date"]:
            raise HTTPException(422, "The refund cannot be dated before the cancellation")
        if settled_on > date.today():
            raise HTTPException(422, "The refund date cannot be in the future")
        assert_period_open(self.db, self.company_id, reversal["transaction_date"], "Settling a refund")
        assert_period_open(self.db, self.company_id, settled_on, "Settling a refund")
        column = "from_account_id" if settlement["direction"] == "PAY_CUSTOMER" else "to_account_id"
        mode = payload.payment_mode or reversal["payment_mode"]
        reference = payload.reference or reversal["reference"]
        self.db.execute(text(f"""update account_transactions set {column}=cast(:account as uuid), payment_mode=:mode, reference=:reference,
                transaction_date=:settled_on, description=:description where id=:id and company_id=:company"""), {
            "account": payload.account_id, "mode": mode, "reference": reference, "settled_on": settled_on, "id": reversal["id"],
            "company": self.company_id,
            "description": ((reversal["description"] or "").replace("Refund pending", "Refund settled", 1) or "Refund settled")[:1000],
        })
        identity = self.db.info.get("tenant_context") or {}
        row = self.db.execute(text("""update refund_settlements set status='SETTLED', settled_on=:settled_on, account_id=cast(:account as uuid),
                payment_mode=:mode, reference=:reference, notes=:notes, settled_by=cast(:actor as uuid), settled_at=now()
            where id=:id returning id, status"""), {
            "settled_on": settled_on, "account": payload.account_id, "mode": mode, "reference": reference, "notes": payload.notes,
            "actor": identity.get("user_id"), "id": settlement["id"]}).mappings().one()
        if commit:
            self.db.commit()
        return jsonable_encoder(dict(row))
