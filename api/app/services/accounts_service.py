from __future__ import annotations

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from tempfile import TemporaryFile

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.schemas.accounts import (
    AccountCreate,
    BusinessPaymentCreate,
    AccountTransactionCreate,
    AccountUpdate,
    PeriodLockCreate,
    PeriodLockReopen,
    TransactionReverseCreate,
)
from app.services.access import allowed_stores, is_super
from app.services.payment_accounts import assert_pay_out_account, link_upi_to_only_bank
from app.services.borrowing_ledger import OPENING_DIRECTIONS, available_repayment, lock_borrowing_party, lock_transaction_borrowing
from app.services.purchase_ledger import sync_purchase_payments
from app.services.collection_ledger import (
    lock_invoice_receivables,
    lock_receivable,
    sync_invoice_without_receivable,
    sync_receivable,
)
from app.services.period_lock_service import assert_period_open, ensure_period_locks_table, lock_period_for_write
from app.services.documents_service import DocumentsService
from app.services.posting_service import replay_posting, finish_posting
from app.services.runtime_schema import managed_schema
from app.services.refund_settlements import PENDING_REFUND_SQL
from app.services import borrowing_gl, cash_gl, purchase_gst_test_guard, purchase_payment_gl, sales_collection_gl, sales_gst_test_guard

# Money the business spends: expenses, supplier payments, bank/card fees and loan interest paid. Older interest
# entries carry the single category 'loan_interest'; money going out of an account marks them as interest paid.
SPENDING_SQL = """(t.category in ('business_purchase','business_billing','business_expense','card_fees','loan_interest_paid')
    or (t.category='loan_interest' and t.from_account_id is not null))"""
SPENDING_TYPE_SQL = """case when t.category='business_expense' then 'expenses'
    when t.category in ('business_purchase','business_billing') then 'supplier_payments'
    when t.category='card_fees' then 'card_fees'
    when t.category='loan_interest_paid' or (t.category='loan_interest' and t.from_account_id is not null) then 'interest_paid'
    else 'interest_received' end"""
SPENDING_TYPES = (("expenses", "Running expenses"), ("supplier_payments", "Payments to suppliers"),
                  ("card_fees", "Bank & card fees"), ("interest_paid", "Loan interest paid"),
                  ("interest_received", "Loan interest received (income)"))


class AccountsService:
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

    def _ensure_account_extensions(self) -> None:
        if managed_schema(self.db): return
        self.db.execute(
            text("alter table accounts add column if not exists party_id uuid references parties(id)")
        )
        self.db.execute(
            text(
                "alter table accounts add column if not exists is_company_account boolean not null default false"
            )
        )
        self.db.execute(
            text(
                "create unique index if not exists uq_accounts_one_company_account on accounts(company_id) where is_company_account = true"
            )
        )

    def _ensure_borrowings_table(self) -> None:
        if managed_schema(self.db): return
        self.db.execute(
            text(
                """
                create table if not exists borrowings (
                    id uuid primary key default gen_random_uuid(),
                    company_id uuid not null references companies(id),
                    party_id uuid not null references parties(id),
                    direction text not null check (direction in ('borrow', 'repay', 'lend', 'collect')),
                    amount numeric(14,2) not null check (amount > 0),
                    transaction_date date not null default current_date,
                    account_id uuid references accounts(id),
                    source_transaction_id uuid references account_transactions(id),
                    reference text,
                    notes text,
                    created_at timestamptz not null default now()
                )
                """
            )
        )
        self.db.execute(
            text("alter table borrowings add column if not exists source_transaction_id uuid references account_transactions(id)")
        )
        self.db.execute(
            text(
                """
                create unique index if not exists uq_borrowings_source_transaction
                on borrowings(company_id, source_transaction_id) where source_transaction_id is not null
                """
            )
        )

    def _sync_purchase_payment_summary(self, purchase_id: str, company_id: str) -> None:
        sync_purchase_payments(self.db, company_id, purchase_id)

    def _apply_source_reversal_effects(
        self,
        company_id: str,
        original_source_type: str | None,
        original_source_id: str | None,
        reversal_transaction_id: str,
        original_transaction: dict[str, object] | None = None,
    ) -> None:
        if not original_source_type or not original_source_id:
            return

        normalized_source_type = original_source_type.strip().lower()
        if normalized_source_type == "purchase_payment":
            payment = self.db.execute(
                text(
                    """
                    update purchase_payments
                    set
                        reversed_at = now(),
                        reversed_by_transaction_id = :reversal_transaction_id
                    where id = :payment_id
                      and company_id = :company_id
                      and reversed_at is null
                    returning purchase_id
                    """
                ),
                {
                    "payment_id": original_source_id,
                    "company_id": company_id,
                    "reversal_transaction_id": reversal_transaction_id,
                },
            ).mappings().first()
            if payment:
                self._sync_purchase_payment_summary(
                    purchase_id=str(payment["purchase_id"]),
                    company_id=company_id,
                )
            else:
                raise HTTPException(409, "Purchase payment is missing or already reversed")
            return

        if normalized_source_type == "purchase":
            if original_transaction and original_transaction.get("from_account_id"):
                payment = self.db.execute(
                    text(
                        """
                        with candidate as (
                            select id, purchase_id
                            from purchase_payments
                            where purchase_id = :purchase_id
                              and company_id = :company_id
                              and reversed_at is null
                              and account_id = :account_id
                              and amount = :amount
                              and payment_date = :payment_date
                            order by created_at asc
                            limit 1
                        )
                        update purchase_payments p
                        set
                            reversed_at = now(),
                            reversed_by_transaction_id = :reversal_transaction_id
                        from candidate c
                        where p.id = c.id
                        returning p.purchase_id
                        """
                    ),
                    {
                        "purchase_id": original_source_id,
                        "company_id": company_id,
                        "account_id": str(original_transaction["from_account_id"]),
                        "amount": original_transaction["amount"],
                        "payment_date": original_transaction["transaction_date"],
                        "reversal_transaction_id": reversal_transaction_id,
                    },
                ).mappings().first()
                if payment:
                    self._sync_purchase_payment_summary(
                        purchase_id=str(payment["purchase_id"]),
                        company_id=company_id,
                    )
                    return
                raise HTTPException(409, "Original purchase payment cannot be identified")
            self._sync_purchase_payment_summary(
                purchase_id=original_source_id,
                company_id=company_id,
            )
            return

        if normalized_source_type == "receivable_payment":
            payment = self.db.execute(
                text(
                    """
                    update receivable_payments
                    set
                        reversed_at = now(),
                        reversed_by_transaction_id = :reversal_transaction_id
                    where id = :payment_id
                      and company_id = :company_id
                      and reversed_at is null
                    returning receivable_id
                    """
                ),
                {
                    "payment_id": original_source_id,
                    "company_id": company_id,
                    "reversal_transaction_id": reversal_transaction_id,
                },
            ).mappings().first()
            if payment:
                receivable, invoice = lock_receivable(
                    self.db, company_id, str(payment["receivable_id"])
                )
                sync_receivable(self.db, company_id, receivable, invoice)
            else:
                raise HTTPException(409, "Collection payment is missing or already reversed")
            return

        if normalized_source_type == "invoice":
            invoice, receivable = lock_invoice_receivables(self.db, company_id, original_source_id)
            if receivable:
                sync_receivable(self.db, company_id, receivable, invoice)
            else:
                sync_invoice_without_receivable(self.db, company_id, invoice)
            return

    def _ensure_transaction_extensions(self) -> None:
        if managed_schema(self.db): return
        self.db.execute(
            text(
                """
                alter table account_transactions
                add column if not exists reversal_of_transaction_id uuid references account_transactions(id)
                """
            )
        )
        self.db.execute(
            text(
                """
                create unique index if not exists uq_account_transactions_reversal_once
                on account_transactions(company_id, reversal_of_transaction_id)
                where reversal_of_transaction_id is not null
                """
            )
        )

    def _assert_company_account_uniqueness(
        self, company_id: str, is_company_account: bool, excluding_account_id: str | None = None
    ) -> None:
        if not is_company_account:
            return

        query = """
            select id
            from accounts
            where company_id = :company_id and is_company_account = true
        """
        params: dict[str, object] = {"company_id": company_id}
        if excluding_account_id:
            query += " and id <> :excluding_account_id"
            params["excluding_account_id"] = excluding_account_id

        existing = self.db.execute(text(query), params).scalar_one_or_none()
        if existing:
            raise HTTPException(
                status_code=422,
                detail="Exactly one company account is allowed. Disable current company account first.",
            )

    def _resolve_journal_window(
        self,
        period: str,
        from_date: str | None,
        to_date: str | None,
    ) -> tuple[str, date, date, str]:
        normalized_period = period.strip().lower()
        period_sql_map = {
            "daily": "day",
            "weekly": "week",
            "monthly": "month",
            "quarterly": "quarter",
            "half_yearly": "half_year",
            "yearly": "year",
            "financial_yearly": "financial_year",
        }
        if normalized_period not in period_sql_map:
            raise HTTPException(
                status_code=422,
                detail="period must be daily, weekly, monthly, quarterly, half_yearly, yearly, or financial_yearly",
            )

        today = date.today()
        if to_date:
            try:
                to_value = date.fromisoformat(to_date)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="to_date must be YYYY-MM-DD") from exc
        else:
            to_value = today

        anchor = to_value
        if from_date:
            try:
                from_value = date.fromisoformat(from_date)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="from_date must be YYYY-MM-DD") from exc
        else:
            if normalized_period == "daily":
                from_value = anchor
            elif normalized_period == "weekly":
                from_value = anchor - timedelta(days=6)
            elif normalized_period == "monthly":
                from_value = anchor.replace(day=1)
            elif normalized_period == "quarterly":
                from_value = anchor.replace(month=((anchor.month - 1) // 3) * 3 + 1, day=1)
            elif normalized_period == "half_yearly":
                if anchor.month < 4:
                    from_value = date(anchor.year - 1, 10, 1)
                else:
                    from_value = date(anchor.year, 4 if anchor.month < 10 else 10, 1)
            elif normalized_period == "financial_yearly":
                from_value = date(anchor.year if anchor.month >= 4 else anchor.year - 1, 4, 1)
            else:
                from_value = anchor.replace(month=1, day=1)

        if from_value > to_value:
            raise HTTPException(status_code=422, detail="from_date cannot be greater than to_date")

        return normalized_period, from_value, to_value, period_sql_map[normalized_period]

    def _parse_iso_date(self, value: str | None, field_name: str) -> date | None:
        if not value:
            return None
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{field_name} must be YYYY-MM-DD") from exc

    _ACCOUNT_SELECT = """
        select a.id, a.company_id, a.nickname, a.account_type,
               coalesce(to_jsonb(a)->>'payment_channel', a.account_type) as payment_channel,
               a.store_id, s.name as store_name, m.ledger_account_id, g.name as ledger_name,
               to_jsonb(g)->>'account_group' as ledger_group,
               to_jsonb(a)->>'deposits_into_account_id' as deposits_into_account_id,
               a.party_id, a.holder_name, a.phone, a.email, a.opening_balance, a.is_company_account, a.is_active
        from accounts a
        left join stores s on s.company_id = a.company_id and s.id = a.store_id
        left join cash_gl_mappings m on m.company_id = a.company_id and m.account_id = a.id
        left join gl_accounts g on g.company_id = a.company_id and g.id = m.ledger_account_id
        where a.company_id = :company_id
    """

    def _account_row(self, company_id: str, account_id) -> dict:
        row = self.db.execute(text(self._ACCOUNT_SELECT + " and a.id = :account_id"),
                              {"company_id": company_id, "account_id": str(account_id)}).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Account not found")
        return dict(row)

    def _classification_installed(self) -> bool:
        return bool(self.db.execute(text(
            "select to_regprocedure('public.link_money_account_ledger(uuid,uuid)') is not null")).scalar_one())

    def _assert_store(self, company_id: str, store_id) -> None:
        if store_id is None:
            return
        if not self.db.execute(text("select 1 from stores where company_id=:company and id=:store and is_active"),
                               {"company": company_id, "store": str(store_id)}).first():
            raise HTTPException(status_code=422, detail="Choose an active store of this business")

    def _opening_balance_ledger(self, company_id: str) -> str:
        """Owner's capital ledger that balances money already in an account when it is first added."""
        found = self.db.execute(text("select id from gl_accounts where company_id=:company and code='OPENING-BALANCES'"),
                                {"company": company_id}).scalar_one_or_none()
        if found:
            return str(found)
        return str(self.db.execute(text("""insert into gl_accounts(company_id,code,name,account_type,account_group)
            values(:company,'OPENING-BALANCES','Opening balances (money already in accounts at start)','equity','capital_account')
            returning id"""), {"company": company_id}).scalar_one())

    def list_accounts(self, company_id: str | None, active_only: bool = True, store_id: str | None = None) -> dict:
        self._ensure_account_extensions()
        resolved_company_id = self._resolve_company_id(company_id)
        query = self._ACCOUNT_SELECT
        params: dict[str, object] = {"company_id": resolved_company_id}
        if active_only:
            query += " and a.is_active = true"
        if store_id:
            query += " and (a.store_id = :store_id or a.store_id is null)"
            params["store_id"] = store_id
        identity = self.db.info.get("tenant_context") or {}
        if identity and not is_super(identity) and identity.get("modules") is not None \
                and "accounts" not in identity["modules"]:
            # Billing-only members see company accounts and their own stores' accounts, never personal ones.
            stores = allowed_stores(identity)
            query += " and a.party_id is null"
            if stores is not None:
                query += " and (a.store_id is null or cast(a.store_id as text) = any(:allowed_stores))"
                params["allowed_stores"] = stores
        query += " order by a.nickname asc"

        rows = self.db.execute(text(query), params).mappings().all()
        return {"items": [dict(r) for r in rows]}

    def create_account(self, company_id: str | None, payload: AccountCreate, *, commit: bool = True,
                       link_ledger: bool = True) -> dict:
        self._ensure_account_extensions()
        resolved_company_id = self._resolve_company_id(company_id)
        self._assert_company_account_uniqueness(
            company_id=resolved_company_id,
            is_company_account=payload.is_company_account,
        )
        self._assert_store(resolved_company_id, payload.store_id)
        classified = self._classification_installed()
        if payload.store_id and payload.party_id:
            raise HTTPException(status_code=422, detail="A store account belongs to the business, not to a person")
        if not classified and (payload.store_id or payload.payment_channel):
            raise HTTPException(status_code=503, detail="Account classification migration is not installed")
        ledger_posting = (classified and payload.party_id is None and payload.opening_balance != 0
                          and cash_gl.locked_active(self.db, resolved_company_id))
        opening = Decimal("0") if ledger_posting else payload.opening_balance
        channel = payload.payment_channel or (payload.account_type if payload.account_type != "bank" else None)
        columns = "company_id, nickname, account_type, party_id, holder_name, phone, email, opening_balance, is_company_account"
        values = ":company_id, :nickname, :account_type, :party_id, :holder_name, :phone, :email, :opening_balance, :is_company_account"
        if classified:
            columns += ", store_id, payment_channel"
            values += ", :store_id, :payment_channel"

        account_id = self.db.execute(
            text(f"insert into accounts ({columns}) values ({values}) returning id"),
            {
                "company_id": resolved_company_id,
                "nickname": payload.nickname.strip(),
                "account_type": "cash" if channel == "cash" else payload.account_type.strip(),
                "payment_channel": channel or payload.account_type.strip(),
                "store_id": str(payload.store_id) if payload.store_id else None,
                "party_id": str(payload.party_id) if payload.party_id else None,
                "holder_name": payload.holder_name,
                "phone": payload.phone,
                "email": payload.email,
                "opening_balance": opening,
                "is_company_account": payload.is_company_account,
            },
        ).scalar_one_or_none()
        if not account_id:
            raise HTTPException(status_code=500, detail="Failed to create account")
        if classified and payload.party_id is None and cash_gl.available() and link_ledger:
            self.db.execute(text("select public.link_money_account_ledger(:company, :account)"),
                            {"company": resolved_company_id, "account": str(account_id)})
        if classified and payload.party_id is None and channel in (None, "bank") and payload.account_type.strip() == "bank":
            link_upi_to_only_bank(self.db, resolved_company_id)
        if ledger_posting:
            amount = abs(payload.opening_balance)
            self.create_transaction(resolved_company_id, AccountTransactionCreate(
                from_account_id=None if payload.opening_balance > 0 else account_id,
                to_account_id=account_id if payload.opening_balance > 0 else None,
                amount=amount, category="opening_balance",
                description=f"Opening balance of {payload.nickname.strip()}",
                counterpart_ledger_account_id=self._opening_balance_ledger(resolved_company_id),
            ), commit=False)
        row = self._account_row(resolved_company_id, account_id)
        if commit:
            self.db.commit()
        return row

    def update_account(self, account_id: str, company_id: str | None, payload: AccountUpdate, *, commit: bool = True) -> dict:
        self._ensure_account_extensions()
        resolved_company_id = self._resolve_company_id(company_id)
        current = self.db.execute(
            text(
                """
                select id, company_id, nickname, account_type, party_id, holder_name, phone, email, opening_balance, is_company_account, is_active
                from accounts
                where id = :account_id and company_id = :company_id
                """
            ),
            {"account_id": account_id, "company_id": resolved_company_id},
        ).mappings().first()

        if not current:
            raise HTTPException(status_code=404, detail="Account not found")

        values = dict(current)
        changes = payload.model_dump(exclude_unset=True)
        if "nickname" in changes and changes["nickname"] is not None:
            changes["nickname"] = str(changes["nickname"]).strip()
        if "account_type" in changes and changes["account_type"] is not None:
            changes["account_type"] = str(changes["account_type"]).strip()

        if "party_id" in changes and changes["party_id"] is not None:
            changes["party_id"] = str(changes["party_id"])

        if "opening_balance" in changes and changes["opening_balance"] is not None:
            current_opening = float(current["opening_balance"])
            next_opening = float(changes["opening_balance"])
            if abs(current_opening - next_opening) > 0.0001:
                has_transactions = self.db.execute(
                    text(
                        """
                        select 1
                        from account_transactions
                        where company_id = :company_id
                          and (from_account_id = :account_id or to_account_id = :account_id)
                        limit 1
                        """
                    ),
                    {
                        "company_id": resolved_company_id,
                        "account_id": account_id,
                    },
                ).scalar_one_or_none()
                if has_transactions:
                    raise HTTPException(
                        status_code=422,
                        detail="Cannot change opening balance after transactions exist. Post an adjustment entry instead.",
                    )

        values.update(changes)
        self._assert_company_account_uniqueness(
            company_id=resolved_company_id,
            is_company_account=bool(values["is_company_account"]),
            excluding_account_id=account_id,
        )
        classification = {key: changes[key] for key in ("store_id", "payment_channel") if key in changes}
        if classification:
            if not self._classification_installed():
                raise HTTPException(status_code=503, detail="Account classification migration is not installed")
            existing = self._account_row(resolved_company_id, account_id)
            store_changed = str(classification.get("store_id", existing["store_id"]) or "") != str(existing["store_id"] or "")
            channel_changed = classification.get("payment_channel", existing["payment_channel"]) != existing["payment_channel"]
            used = self.db.execute(text("""select 1 from account_transactions where company_id=:company
                and (from_account_id=:account or to_account_id=:account) limit 1"""),
                {"company": resolved_company_id, "account": account_id}).first()
            if store_changed and used:
                raise HTTPException(status_code=422, detail="This account already has money movements, so its store cannot change. Create a new account for the other store.")
            if channel_changed and existing["ledger_account_id"]:
                raise HTTPException(status_code=422, detail="This account is already linked to its ledger, so its kind cannot change. Create a new account instead.")
            if store_changed:
                self._assert_store(resolved_company_id, classification.get("store_id"))
            if "payment_channel" in classification and classification["payment_channel"]:
                values["account_type"] = "cash" if classification["payment_channel"] == "cash" else "bank"
            classification_update = {
                "company": resolved_company_id, "account": account_id,
                "store": str(classification.get("store_id", existing["store_id"]) or "") or None,
                "channel": classification.get("payment_channel")}
        else:
            classification_update = None
        row = self.db.execute(
            text(
                """
                update accounts
                set
                    nickname = :nickname,
                    account_type = :account_type,
                    party_id = :party_id,
                    holder_name = :holder_name,
                    phone = :phone,
                    email = :email,
                    opening_balance = :opening_balance,
                    is_company_account = :is_company_account,
                    is_active = :is_active,
                    updated_at = now()
                where id = :account_id and company_id = :company_id
                returning id, company_id, nickname, account_type, party_id, holder_name, phone, email, opening_balance, is_company_account, is_active
                """
            ),
            {
                "account_id": account_id,
                "company_id": resolved_company_id,
                "nickname": values["nickname"],
                "account_type": values["account_type"],
                "party_id": values["party_id"],
                "holder_name": values["holder_name"],
                "phone": values["phone"],
                "email": values["email"],
                "opening_balance": values["opening_balance"],
                "is_company_account": values["is_company_account"],
                "is_active": values["is_active"],
            },
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=500, detail="Failed to update account")
        if classification_update:
            self.db.execute(text("""update accounts set store_id=cast(:store as uuid),
                    payment_channel=coalesce(cast(:channel as text), payment_channel)
                where company_id=:company and id=:account"""), classification_update)
        if "deposits_into_account_id" in changes:
            self._set_deposits_into(resolved_company_id, account_id, changes["deposits_into_account_id"])
        if self._classification_installed() and cash_gl.available() and row["party_id"] is None:
            self.db.execute(text("select public.link_money_account_ledger(:company, :account)"),
                            {"company": resolved_company_id, "account": account_id})
        result = self._account_row(resolved_company_id, account_id) if self._classification_installed() else dict(row)
        if commit:
            self.db.commit()
        return result

    def _set_deposits_into(self, company_id: str, account_id: str, target) -> None:
        """Point a UPI account at the bank account its QR pays into, or clear it."""
        installed = self.db.execute(text("""select exists(select 1 from information_schema.columns
            where table_schema='public' and table_name='accounts' and column_name='deposits_into_account_id')""")).scalar_one()
        if not installed:
            raise HTTPException(status_code=503, detail="UPI bank linking migration is not installed")
        account = self._account_row(company_id, account_id)
        if target is not None:
            if account["payment_channel"] != "upi":
                raise HTTPException(status_code=422, detail="Only a UPI account can send its money into a bank account")
            bank = self.db.execute(text("""select coalesce(to_jsonb(a)->>'payment_channel', a.account_type) from accounts a
                where a.company_id=:company and a.id=cast(:id as uuid) and a.is_active and a.party_id is null"""),
                {"company": company_id, "id": str(target)}).scalar()
            if bank not in ("bank", "other") or str(target) == str(account_id):
                raise HTTPException(status_code=422, detail="Choose an active bank account of this business")
        self.db.execute(text("""update accounts set deposits_into_account_id=cast(:target as uuid)
            where company_id=:company and id=cast(:account as uuid)"""),
            {"company": company_id, "account": str(account_id), "target": str(target) if target else None})

    def list_transactions(
        self,
        company_id: str | None,
        limit: int = 100,
        account_id: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        category: str | None = None,
        source_type: str | None = None,
        business_only: bool = False,
        *, search: str = "", page_size: int | None = None, cursor: str | None = None,
    ) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        safe_limit = min(max(limit, 1), 5000)

        from_value = self._parse_iso_date(from_date, "from_date")
        to_value = self._parse_iso_date(to_date, "to_date")
        if from_value and to_value and from_value > to_value:
            raise HTTPException(status_code=422, detail="from_date cannot be greater than to_date")

        query = f"""
            select
                t.id,
                t.company_id,
                t.from_account_id,
                fa.nickname as from_account_name,
                t.to_account_id,
                ta.nickname as to_account_name,
                case
                    when t.from_account_id is not null and t.to_account_id is not null then 'TRANSFER'
                    when t.from_account_id is not null then 'OUTFLOW'
                    else 'INFLOW'
                end as direction,
                t.amount,
                t.payment_mode,
                t.reference,
                t.category,
                t.description,
                t.transaction_date,
                t.source_type,
                t.source_id,
                                t.reversal_of_transaction_id,
                                exists (
                                        select 1
                                        from account_transactions rev
                                        where rev.company_id = t.company_id
                                            and rev.reversal_of_transaction_id = t.id
                                ) as is_reversed,
                t.created_at,
                {PENDING_REFUND_SQL} as is_pending_refund
            from account_transactions t
            left join accounts fa on fa.id = t.from_account_id
            left join accounts ta on ta.id = t.to_account_id
            where t.company_id = :company_id
        """
        params: dict[str, object] = {"company_id": resolved_company_id, "limit": safe_limit}
        if page_size is not None:
            from app.services.pagination import decode_cursor
            boundary = decode_cursor(cursor, ("transaction_date", "created_at", "id"))
            params["limit"] = page_size + 1
            if boundary:
                query += """ and (t.transaction_date,t.created_at,t.id) <
                    (cast(:cursor_date as date),cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))"""
                params.update(cursor_date=boundary["transaction_date"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])

        if business_only:
            query += f" and {SPENDING_SQL} and t.reversal_of_transaction_id is null"
        if account_id:
            query += " and (t.from_account_id = :account_id or t.to_account_id = :account_id)"
            params["account_id"] = account_id
        if from_value:
            query += " and t.transaction_date >= :from_date"
            params["from_date"] = from_value
        if to_value:
            query += " and t.transaction_date <= :to_date"
            params["to_date"] = to_value
        if category and category.strip():
            query += " and coalesce(t.category, '') ilike :category"
            params["category"] = f"%{category.strip()}%"
        if source_type and source_type.strip():
            query += " and coalesce(t.source_type, '') ilike :source_type"
            params["source_type"] = f"%{source_type.strip()}%"

        query += """ and (:search='' or strpos(lower(coalesce(fa.nickname,'')),lower(:search))>0
            or strpos(lower(coalesce(ta.nickname,'')),lower(:search))>0
            or strpos(lower(coalesce(t.reference,'')),lower(:search))>0
            or strpos(lower(coalesce(t.category,'')),lower(:search))>0)
            order by t.transaction_date desc,t.created_at desc,t.id"""
        query += " desc" if page_size is not None else ""
        query += " limit :limit"
        params["search"] = search

        rows = self.db.execute(
            text(query),
            params,
        ).mappings().all()
        if page_size is not None:
            from app.services.pagination import cursor_page
            return cursor_page(rows, page_size, ("transaction_date", "created_at", "id"))
        return {"items": [dict(r) for r in rows]}

    def spending_summary(self, company_id: str | None, from_date: str | None = None, to_date: str | None = None) -> dict:
        """Money spent (and interest earned) in a period by type, ignoring reversed entries and pending refunds."""
        resolved_company_id = self._resolve_company_id(company_id)
        from_value = self._parse_iso_date(from_date, "from_date")
        to_value = self._parse_iso_date(to_date, "to_date")
        rows = self.db.execute(text(f"""
            select {SPENDING_TYPE_SQL} as kind, count(*) as entries, coalesce(sum(t.amount),0) as total
            from account_transactions t
            where t.company_id=:company and t.reversal_of_transaction_id is null
              and not exists(select 1 from account_transactions r where r.company_id=t.company_id
                             and r.reversal_of_transaction_id=t.id)
              and (cast(:from_date as date) is null or t.transaction_date>=cast(:from_date as date))
              and (cast(:to_date as date) is null or t.transaction_date<=cast(:to_date as date))
              and ({SPENDING_SQL} or t.category='loan_interest_received'
                   or (t.category='loan_interest' and t.to_account_id is not null))
            group by 1"""), {"company": resolved_company_id, "from_date": from_value, "to_date": to_value}).mappings().all()
        totals = {row["kind"]: {"entries": row["entries"], "total": Decimal(row["total"])} for row in rows}
        items = [{"kind": kind, "label": label, **totals.get(kind, {"entries": 0, "total": Decimal("0")})}
                 for kind, label in SPENDING_TYPES]
        spent = sum((item["total"] for item in items if item["kind"] != "interest_received"), Decimal("0"))
        return {"items": items, "total_spent": spent, "from_date": from_value, "to_date": to_value}

    def account_tally(
        self,
        company_id: str | None,
        as_of: str | None = None,
        include_inactive: bool = False,
        *, search: str = "", limit: int | None = None,
    ) -> dict:
        self._ensure_account_extensions()
        resolved_company_id = self._resolve_company_id(company_id)
        as_of_date = self._parse_iso_date(as_of, "as_of") or date.today()

        query = f"""
            select
                a.id as account_id,
                a.nickname as account_name,
                a.account_type,
                a.is_company_account,
                a.opening_balance,
                coalesce(totals.total_inflow, 0) as total_inflow,
                coalesce(totals.total_outflow, 0) as total_outflow,
                a.opening_balance
                    + coalesce(totals.total_inflow, 0)
                    - coalesce(totals.total_outflow, 0) as current_balance,
                coalesce(totals.transaction_count, 0) as transaction_count,
                totals.last_transaction_date
            from accounts a
            left join (
                select
                    account_id,
                    sum(inflow) as total_inflow,
                    sum(outflow) as total_outflow,
                    sum(entry_count) as transaction_count,
                    max(transaction_date) as last_transaction_date
                from (
                    select
                        to_account_id as account_id,
                        amount as inflow,
                        0::numeric as outflow,
                        1 as entry_count,
                        transaction_date
                    from account_transactions t
                    where t.company_id = :company_id
                      and t.to_account_id is not null
                      and t.transaction_date <= :as_of_date
                      and not {PENDING_REFUND_SQL}

                    union all

                    select
                        from_account_id as account_id,
                        0::numeric as inflow,
                        amount as outflow,
                        1 as entry_count,
                        transaction_date
                    from account_transactions t
                    where t.company_id = :company_id
                      and t.from_account_id is not null
                      and t.transaction_date <= :as_of_date
                      and not {PENDING_REFUND_SQL}
                ) ledger
                group by account_id
            ) totals on totals.account_id = a.id
            where a.company_id = :company_id
        """
        if not include_inactive:
            query += " and a.is_active = true"

        query += """ and (:search='' or strpos(lower(a.nickname),lower(:search))>0)
            order by a.nickname asc,a.id limit :limit"""

        rows = self.db.execute(
            text(query),
            {
                "company_id": resolved_company_id,
                "as_of_date": as_of_date,
                "search": search, "limit": limit,
            },
        ).mappings().all()

        items = [dict(r) for r in rows]
        total_opening = sum(float(item["opening_balance"]) for item in items)
        total_inflow = sum(float(item["total_inflow"]) for item in items)
        total_outflow = sum(float(item["total_outflow"]) for item in items)
        total_current = sum(float(item["current_balance"]) for item in items)

        return {
            "as_of": as_of_date,
            "total_opening_balance": total_opening,
            "total_inflow": total_inflow,
            "total_outflow": total_outflow,
            "total_current_balance": total_current,
            "items": items,
        }

    def list_audit_journal(
        self,
        company_id: str | None,
        period: str,
        from_date: str | None = None,
        to_date: str | None = None,
        category: str | None = None,
        source_type: str | None = None,
        limit: int = 2000,
        *, page_size: int | None = None, cursor: str | None = None, include_buckets: bool = True,
    ) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        normalized_period, from_value, to_value, period_sql = self._resolve_journal_window(
            period=period,
            from_date=from_date,
            to_date=to_date,
        )
        if period_sql == "half_year":
            period_expression = """date_trunc('year', t.transaction_date::timestamp - interval '3 months')
                + interval '3 months' + case when extract(month from t.transaction_date) < 4
                    or extract(month from t.transaction_date) >= 10
                    then interval '6 months' else interval '0 months' end"""
        elif period_sql == "financial_year":
            period_expression = """date_trunc('year', t.transaction_date::timestamp - interval '3 months')
                + interval '3 months'"""
        else:
            period_expression = f"date_trunc('{period_sql}', t.transaction_date::timestamp)"

        safe_limit = min(max(limit, 1), 10000)
        params: dict[str, object] = {
            "company_id": resolved_company_id,
            "from_date": from_value,
            "to_date": to_value,
            "limit": safe_limit,
        }

        query = f"""
            select
                t.id as transaction_id,
                t.transaction_date,
                to_char({period_expression}, 'YYYY-MM-DD') as period_key,
                case
                    when t.from_account_id is not null and t.to_account_id is not null then 'TRANSFER'
                    when t.from_account_id is not null then 'OUTFLOW'
                    else 'INFLOW'
                end as direction,
                t.amount,
                t.from_account_id,
                fa.nickname as from_account_name,
                t.to_account_id,
                ta.nickname as to_account_name,
                t.payment_mode,
                t.reference,
                t.category,
                t.description,
                t.source_type,
                t.source_id,
                                t.reversal_of_transaction_id,
                                exists (
                                        select 1
                                        from account_transactions rev
                                        where rev.company_id = t.company_id
                                            and rev.reversal_of_transaction_id = t.id
                                ) as is_reversed,
                t.created_at,
                {PENDING_REFUND_SQL} as is_pending_refund
            from account_transactions t
            left join accounts fa on fa.id = t.from_account_id
            left join accounts ta on ta.id = t.to_account_id
            where t.company_id = :company_id
              and t.transaction_date between :from_date and :to_date
        """

        if category:
            query += " and t.category = :category"
            params["category"] = category

        if source_type:
            query += " and t.source_type = :source_type"
            params["source_type"] = source_type

        if page_size is not None:
            from app.services.pagination import cursor_page, decode_cursor
            boundary = decode_cursor(cursor, ("transaction_date", "created_at", "id"))
            aggregate_query = f"""
                select to_char({period_expression}, 'YYYY-MM-DD') as period_key,
                    count(*) as entry_count,
                    coalesce(sum(t.amount) filter (where t.from_account_id is null), 0) as total_inflow,
                    coalesce(sum(t.amount) filter (where t.from_account_id is not null and t.to_account_id is null), 0) as total_outflow,
                    coalesce(sum(t.amount) filter (where t.from_account_id is not null and t.to_account_id is not null), 0) as total_transfer
                from account_transactions t
                where t.company_id = :company_id and t.transaction_date between :from_date and :to_date
                  and not {PENDING_REFUND_SQL}
            """
            if category:
                aggregate_query += " and t.category = :category"
            if source_type:
                aggregate_query += " and t.source_type = :source_type"
            aggregate_query += " group by 1 order by 1 desc"
            aggregate_rows = self.db.execute(text(aggregate_query), params).mappings().all() if include_buckets else []
            buckets = []
            for row in aggregate_rows:
                bucket = dict(row)
                bucket["net_flow"] = bucket["total_inflow"] - bucket["total_outflow"]
                buckets.append(bucket)
            if boundary:
                query += """ and (t.transaction_date,t.created_at,t.id) <
                    (cast(:cursor_date as date),cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))"""
                params.update(cursor_date=boundary["transaction_date"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])
            params["limit"] = page_size + 1
            rows = self.db.execute(text(query + " order by t.transaction_date desc, t.created_at desc, t.id desc limit :limit"), params).mappings().all()
            cursor_rows = [{**dict(row), "id": row["transaction_id"]} for row in rows]
            page = cursor_page(cursor_rows, page_size, ("transaction_date", "created_at", "id"))
            for item in page["items"]:
                del item["id"]
            return {"period": normalized_period, "from_date": from_value, "to_date": to_value,
                    "items": page["items"], "buckets": buckets, "next_cursor": page["next_cursor"]}

        query += " order by t.transaction_date desc, t.created_at desc limit :limit"

        rows = self.db.execute(text(query), params).mappings().all()
        items = [dict(r) for r in rows]

        bucket_map: dict[str, dict[str, float | int | str]] = {}
        for item in items:
            if item.get("is_pending_refund"):
                continue
            key = str(item["period_key"])
            if key not in bucket_map:
                bucket_map[key] = {
                    "period_key": key,
                    "entry_count": 0,
                    "total_inflow": 0.0,
                    "total_outflow": 0.0,
                    "total_transfer": 0.0,
                }

            bucket = bucket_map[key]
            amount = float(item["amount"])
            direction = str(item["direction"])

            bucket["entry_count"] = int(bucket["entry_count"]) + 1
            if direction == "INFLOW":
                bucket["total_inflow"] = float(bucket["total_inflow"]) + amount
            elif direction == "OUTFLOW":
                bucket["total_outflow"] = float(bucket["total_outflow"]) + amount
            else:
                bucket["total_transfer"] = float(bucket["total_transfer"]) + amount

        buckets = []
        for key in sorted(bucket_map.keys(), reverse=True):
            bucket = bucket_map[key]
            total_inflow = float(bucket["total_inflow"])
            total_outflow = float(bucket["total_outflow"])
            buckets.append(
                {
                    "period_key": bucket["period_key"],
                    "entry_count": int(bucket["entry_count"]),
                    "total_inflow": total_inflow,
                    "total_outflow": total_outflow,
                    "total_transfer": float(bucket["total_transfer"]),
                    "net_flow": total_inflow - total_outflow,
                }
            )

        return {
            "period": normalized_period,
            "from_date": from_value,
            "to_date": to_value,
            "items": items,
            "buckets": buckets,
        }

    def create_transaction(self, company_id: str | None, payload: AccountTransactionCreate, *,
                           commit: bool = True, reviewed_expense: bool = False) -> dict:
        self._ensure_transaction_extensions()
        resolved_company_id = self._resolve_company_id(company_id)
        lock_period_for_write(self.db, resolved_company_id, "Account transaction")
        cash_posting = cash_gl.locked_active(self.db, resolved_company_id)
        if not cash_posting and payload.counterpart_ledger_account_id is not None:
            raise HTTPException(422, "Cash ledger posting is not active for this workspace")
        if not payload.from_account_id and not payload.to_account_id:
            raise HTTPException(status_code=422, detail="Either from_account_id or to_account_id is required")
        if payload.amount <= 0:
            raise HTTPException(status_code=422, detail="Amount must be greater than zero")
        if payload.from_account_id and payload.to_account_id and payload.from_account_id == payload.to_account_id:
            raise HTTPException(status_code=422, detail="from_account_id and to_account_id cannot be the same")

        if payload.from_account_id:
            from_account = self.db.execute(
                text(
                    """
                    select id
                    from accounts
                    where id = :account_id and company_id = :company_id and is_active = true
                    """
                ),
                {
                    "account_id": str(payload.from_account_id),
                    "company_id": resolved_company_id,
                },
            ).scalar_one_or_none()
            if not from_account:
                raise HTTPException(status_code=404, detail="From account not found or inactive")

        if payload.to_account_id:
            to_account = self.db.execute(
                text(
                    """
                    select id
                    from accounts
                    where id = :account_id and company_id = :company_id and is_active = true
                    """
                ),
                {
                    "account_id": str(payload.to_account_id),
                    "company_id": resolved_company_id,
                },
            ).scalar_one_or_none()
            if not to_account:
                raise HTTPException(status_code=404, detail="To account not found or inactive")

        transaction_date = payload.transaction_date or date.today()
        assert_period_open(
            db=self.db,
            company_id=resolved_company_id,
            transaction_date=transaction_date,
            action_label="Posting account transaction",
        )
        # Money paid from (or received into) a store's own account belongs to that store; otherwise the
        # database default store applies and the movement counts as company-level.
        account_store = self.db.execute(text("""
            select coalesce((select store_id from accounts where company_id=:company_id and id=cast(:from_account_id as uuid)),
                            (select store_id from accounts where company_id=:company_id and id=cast(:to_account_id as uuid)))
        """), {"company_id": resolved_company_id,
               "from_account_id": str(payload.from_account_id) if payload.from_account_id else None,
               "to_account_id": str(payload.to_account_id) if payload.to_account_id else None}).scalar()
        row = self.db.execute(
            text(
                """
                insert into account_transactions (
                    company_id,
                    store_id,
                    from_account_id,
                    to_account_id,
                    amount,
                    payment_mode,
                    reference,
                    category,
                    description,
                    transaction_date
                ) values (
                    :company_id,
                    :store_id,
                    :from_account_id,
                    :to_account_id,
                    :amount,
                    :payment_mode,
                    :reference,
                    :category,
                    :description,
                    :transaction_date
                )
                returning
                    id,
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
                    source_id,
                    reversal_of_transaction_id,
                    created_at
                """
            ),
            {
                "company_id": resolved_company_id,
                "store_id": str(account_store) if account_store else None,
                "from_account_id": payload.from_account_id,
                "to_account_id": payload.to_account_id,
                "amount": payload.amount,
                "payment_mode": payload.payment_mode,
                "reference": payload.reference,
                "category": payload.category,
                "description": payload.description,
                "transaction_date": transaction_date,
            },
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=500, detail="Failed to create transaction")
        if cash_posting:
            cash_gl.post(self.db, resolved_company_id, row, payload.counterpart_ledger_account_id,
                         reviewed_expense=reviewed_expense)
        if commit:
            self.db.commit()
        return dict(row)

    def create_business_payment(self, company_id: str | None, payload: BusinessPaymentCreate, *, commit: bool = True) -> dict:
        self._ensure_account_extensions()
        self._ensure_borrowings_table()
        self._ensure_transaction_extensions()
        resolved_company_id = self._resolve_company_id(company_id)
        lock_period_for_write(self.db, resolved_company_id, "Business payment")
        assert_pay_out_account(self.db, resolved_company_id, payload.from_account_id)
        cash_posting = cash_gl.locked_active(self.db, resolved_company_id)
        if not cash_posting and payload.expense_ledger_account_id is not None:
            raise HTTPException(422, "Cash ledger posting is not active for this workspace")
        if cash_posting and (payload.purpose.strip().lower() != "expense" or payload.expense_ledger_account_id is None):
            raise HTTPException(422, "With ledger posting active, record store expenses with an expense ledger; "
                                     "pay vendors from Purchases and settle loans from Borrowings")
        if cash_posting:
            from app.services import expense_gl_review

            result = expense_gl_review.record_business_expense(self.db, payload)
            if commit:
                self.db.commit()
            return result
        if ((self.db.info.get("tenant_context") or {}).get("company_id")
                and borrowing_gl.was_activated(self.db, resolved_company_id)):
            raise HTTPException(503, "Business payments are unavailable for this borrowing GL tenant")
        cached=replay_posting(self.db,resolved_company_id,"business_payment",payload)
        if cached is not None:
            return cached

        purpose = payload.purpose.strip().lower()
        if purpose not in {"purchase", "billing", "expense"}:
            raise HTTPException(status_code=422, detail="purpose must be purchase, billing, or expense")

        if payload.amount <= 0:
            raise HTTPException(status_code=422, detail="amount must be greater than zero")

        related_party_id: str | None = str(payload.related_party_id) if payload.related_party_id else None
        related_party_name: str | None = None
        if purpose in {"purchase", "billing"} and not related_party_id:
            raise HTTPException(
                status_code=422,
                detail="related_party_id is required for purchase or billing payments",
            )
        if related_party_id:
            related_party = self.db.execute(
                text(
                    """
                    select id, legal_name
                    from parties
                    where id = :party_id and company_id = :company_id and is_active = true
                    """
                ),
                {
                    "party_id": related_party_id,
                    "company_id": resolved_company_id,
                },
            ).mappings().first()
            if not related_party:
                raise HTTPException(status_code=404, detail="Related party not found")
            related_party_name = str(related_party["legal_name"])

        account = self.db.execute(
            text(
                """
                select id, nickname, party_id, is_company_account
                from accounts
                where id = :account_id and company_id = :company_id and is_active = true
                """
            ),
            {"account_id": str(payload.from_account_id), "company_id": resolved_company_id},
        ).mappings().first()
        if not account:
            raise HTTPException(status_code=404, detail="Source account not found")

        create_borrowing = payload.create_borrowing and not cash_posting
        if not account["is_company_account"] and create_borrowing and not account["party_id"]:
            raise HTTPException(
                status_code=422,
                detail="Non-company account must be linked to a party to auto-record borrowing",
            )
        if not account["is_company_account"] and create_borrowing:
            lock_borrowing_party(self.db, resolved_company_id, str(account["party_id"]))

        transaction_date = payload.transaction_date or date.today()
        assert_period_open(
            db=self.db,
            company_id=resolved_company_id,
            transaction_date=transaction_date,
            action_label="Posting business payment",
        )
        tx = self.db.execute(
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
                    :from_account_id,
                    null,
                    :amount,
                    :payment_mode,
                    :reference,
                    :category,
                    :description,
                    :transaction_date,
                    :source_type,
                    :source_id
                )
                returning
                    id,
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
                    source_id,
                    reversal_of_transaction_id,
                    created_at
                """
            ),
            {
                "company_id": resolved_company_id,
                "from_account_id": str(payload.from_account_id),
                "amount": payload.amount,
                "payment_mode": payload.payment_mode,
                "reference": payload.reference,
                "category": f"business_{purpose}",
                "description": payload.notes
                or (
                    f"{purpose.title()} payment"
                    + (f" - {related_party_name}" if related_party_name else "")
                ),
                "transaction_date": transaction_date,
                "source_type": None if cash_posting else purpose,
                "source_id": None if cash_posting else related_party_id,
            },
        ).mappings().first()

        if not tx:
            raise HTTPException(status_code=500, detail="Failed to create business payment")
        if cash_posting:
            ledger_type = self.db.execute(text("""
                select account_type from gl_accounts where company_id=:company and id=:id and is_active
            """), {"company": resolved_company_id, "id": str(payload.expense_ledger_account_id)}).scalar()
            if ledger_type != "expense":
                raise HTTPException(422, "Select an active expense ledger for this payment")
            cash_gl.post(self.db, resolved_company_id, tx, payload.expense_ledger_account_id)

        borrowing_id: str | None = None
        if not account["is_company_account"] and create_borrowing:
            borrowing = self.db.execute(
                text(
                    """
                    insert into borrowings (
                        company_id,
                        party_id,
                        direction,
                        amount,
                        transaction_date,
                        account_id,
                        source_transaction_id,
                        reference,
                        notes
                    ) values (
                        :company_id,
                        :party_id,
                        'borrow',
                        :amount,
                        :transaction_date,
                        :account_id,
                        :source_transaction_id,
                        :reference,
                        :notes
                    )
                    returning id
                    """
                ),
                {
                    "company_id": resolved_company_id,
                    "party_id": str(account["party_id"]),
                    "amount": payload.amount,
                    "transaction_date": transaction_date,
                    "account_id": str(payload.from_account_id),
                    "source_transaction_id": str(tx["id"]),
                    "reference": payload.reference,
                    "notes": payload.notes or f"Auto-captured borrowing for {purpose} payment",
                },
            ).mappings().first()
            borrowing_id = str(borrowing["id"]) if borrowing else None

        DocumentsService(self.db).add_attachments(
            "business_payment", str(tx["id"]), resolved_company_id, payload.attachments
        )
        finish_posting(self.db,resolved_company_id,"business_payment",payload,{"account_transaction":dict(tx),"borrowing_id":borrowing_id})
        if commit:
            self.db.commit()
        return {
            "account_transaction": dict(tx),
            "borrowing_id": borrowing_id,
        }

    def _lock_reversal_source(self, company_id: str, transaction_id: str, source: dict) -> dict | None:
        source_type = str(source["source_type"]).strip().lower() if source["source_type"] else None
        source_id = str(source["source_id"]) if source["source_id"] else None
        business_payment = source["category"] in {"business_purchase", "business_billing", "business_expense"}
        if not business_payment and source_type == "invoice" and source_id:
            lock_invoice_receivables(self.db, company_id, source_id)
        elif not business_payment and source_type == "receivable_payment" and source_id:
            receivable_id = self.db.execute(
                text("select receivable_id from receivable_payments where id = :id and company_id = :company"),
                {"id": source_id, "company": company_id},
            ).scalar_one_or_none()
            if not receivable_id:
                raise HTTPException(409, "Collection payment is missing")
            lock_receivable(self.db, company_id, str(receivable_id))
        elif not business_payment and source_type in {"purchase", "purchase_payment"} and source_id:
            purchase_id = source_id
            if source_type == "purchase_payment":
                purchase_id = self.db.execute(
                    text("select purchase_id from purchase_payments where id = :id and company_id = :company"),
                    {"id": source_id, "company": company_id},
                ).scalar_one_or_none()
                if not purchase_id:
                    raise HTTPException(409, "Purchase payment is missing")
            purchase = self.db.execute(
                text("select id from purchases where id = :id and company_id = :company for update"),
                {"id": purchase_id, "company": company_id},
            ).scalar_one_or_none()
            if not purchase:
                raise HTTPException(409, "Purchase for this transaction is missing")
        borrowing = lock_transaction_borrowing(self.db, company_id, transaction_id, source_type, source_id)
        if business_payment and not borrowing and source["from_account_id"]:
            possible_legacy_borrowing = self.db.execute(
                text(
                    """
                    select b.id
                    from borrowings b
                    join accounts a on a.id = b.account_id and a.company_id = b.company_id
                    where b.company_id = :company and a.id = :account_id
                      and not a.is_company_account and b.party_id = a.party_id
                      and b.direction = 'borrow' and b.amount = :amount
                      and b.transaction_date = :transaction_date
                      and b.source_transaction_id is null
                      and not exists (
                          select 1 from account_transactions linked
                          where linked.company_id = b.company_id
                            and linked.source_type = 'borrowing' and linked.source_id = b.id
                      )
                    limit 1
                    """
                ),
                {"company": company_id, "account_id": source["from_account_id"],
                 "amount": source["amount"], "transaction_date": source["transaction_date"]},
            ).scalar_one_or_none()
            if possible_legacy_borrowing:
                raise HTTPException(
                    409,
                    "This legacy business payment may have an unlinked borrowing; resolve the link before reversal",
                )
        return borrowing

    def reverse_transaction(
        self,
        transaction_id: str,
        company_id: str | None,
        payload: TransactionReverseCreate,
        commit: bool = True,
    ) -> dict:
        self._ensure_transaction_extensions()
        self._ensure_borrowings_table()
        resolved_company_id = self._resolve_company_id(company_id)
        lock_period_for_write(self.db, resolved_company_id, "Transaction reversal")
        cash_posting = cash_gl.locked_active(self.db, resolved_company_id)

        source = self.db.execute(
            text(
                """
                select source_type, source_id, category, from_account_id, amount, transaction_date,
                       to_jsonb(account_transactions)->>'cash_gl_voucher_id' as linked_cash_voucher
                from account_transactions
                where id = :transaction_id and company_id = :company_id
                """
            ),
            {"transaction_id": transaction_id, "company_id": resolved_company_id},
        ).mappings().first()
        if not source:
            raise HTTPException(status_code=404, detail="Transaction not found")
        if not cash_posting and source.get("linked_cash_voucher"):
            raise HTTPException(503, "This transaction is linked to the cash ledger, which is currently unavailable")
        if (cash_posting and source["source_type"] is None
                and self.db.execute(text("select to_regclass('public.test_gst_refund_payouts')")).scalar_one() is not None
                and self.db.execute(text("""select 1 from public.test_gst_refund_payouts
                    where company_id=:company and transaction_id=:transaction"""),
                    {"company": resolved_company_id, "transaction": transaction_id}).scalar_one_or_none() is not None):
            raise HTTPException(422, "Test GST refund payouts cannot be reversed")
        if (cash_posting and source["source_type"] is None
                and self.db.execute(text("select to_regclass('public.test_gst_partial_refund_payouts')")).scalar_one() is not None
                and self.db.execute(text("""select 1 from public.test_gst_partial_refund_payouts
                    where company_id=:company and transaction_id=:transaction"""),
                    {"company": resolved_company_id, "transaction": transaction_id}).scalar_one_or_none() is not None):
            raise HTTPException(422, "Test GST partial refund payouts cannot be reversed")
        borrowing_posting = False
        if source["source_type"] == "borrowing":
            if cash_posting and borrowing_gl.available():
                borrowing_posting = borrowing_gl.active(self.db, resolved_company_id)
            elif (self.db.info.get("tenant_context") or {}).get("company_id"):
                if borrowing_gl.was_activated(self.db, resolved_company_id):
                    raise HTTPException(503, "Borrowing GL is active for this tenant but currently unavailable")
        collection_posting = False
        gst_collection_posting = False
        if cash_posting and source["source_type"] == "receivable_payment":
            gst_collection_posting = sales_gst_test_guard.is_linked_collection(
                self.db, resolved_company_id, transaction_id)
            if gst_collection_posting:
                sales_gst_test_guard.require_collection_authorized(self.db, resolved_company_id)
            else:
                sales_collection_gl.require_authorized(self.db, resolved_company_id)
                collection_posting = True
        purchase_posting = False
        gst_purchase_payment_posting = False
        if cash_posting and source["source_type"] == "purchase_payment":
            gst_purchase_payment_posting = purchase_gst_test_guard.is_linked_payment(
                self.db, resolved_company_id, transaction_id)
            if gst_purchase_payment_posting:
                purchase_gst_test_guard.require_payment_authorized(self.db, resolved_company_id)
            else:
                purchase_payment_gl.require_authorized(self.db, resolved_company_id)
                purchase_posting = True
        if cash_posting and source["source_type"] is not None and not borrowing_posting and not collection_posting and not gst_collection_posting and not purchase_posting and not gst_purchase_payment_posting:
            raise HTTPException(422, "Only linked manual transactions can be reversed while cash ledger is active")
        borrowing = self._lock_reversal_source(resolved_company_id, transaction_id, dict(source))

        original = self.db.execute(
            text(
                """
                select
                    id,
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
                    source_id,
                    reversal_of_transaction_id,
                    created_at
                from account_transactions
                where id = :transaction_id and company_id = :company_id
                for update
                """
            ),
            {
                "transaction_id": transaction_id,
                "company_id": resolved_company_id,
            },
        ).mappings().first()
        if not original:
            raise HTTPException(status_code=404, detail="Transaction not found")

        if original["reversal_of_transaction_id"]:
            raise HTTPException(status_code=422, detail="Reversal transactions cannot be reversed again")
        if cash_posting:
            linked = self.db.execute(text("""
                select cash_gl_voucher_id from account_transactions
                where company_id=:company and id=:id
            """), {"company": resolved_company_id, "id": transaction_id}).scalar_one()
            if not linked:
                raise HTTPException(422, "Only linked manual transactions can be reversed while cash ledger is active")

        already_reversed = self.db.execute(
            text(
                """
                select id
                from account_transactions
                where company_id = :company_id and reversal_of_transaction_id = :transaction_id
                limit 1
                """
            ),
            {
                "company_id": resolved_company_id,
                "transaction_id": transaction_id,
            },
        ).scalar_one_or_none()
        if already_reversed:
            if cash_posting:
                prior = self.db.execute(text("""
                    select id,company_id,from_account_id,to_account_id,amount,payment_mode,reference,
                           category,description,transaction_date,source_type,source_id,
                           reversal_of_transaction_id,created_at,cash_gl_voucher_id
                    from account_transactions where company_id=:company and id=:id
                """), {"company": resolved_company_id, "id": already_reversed}).mappings().one()
                if (not prior["cash_gl_voucher_id"]
                        or payload.transaction_date is not None and payload.transaction_date != prior["transaction_date"]
                        or payload.reference is not None and payload.reference != prior["reference"]
                        or payload.notes is not None and payload.notes != prior["description"]):
                    raise HTTPException(409, "Transaction already reversed with different details")
                original_out, reversal_out = dict(original), dict(prior)
                original_out["is_reversed"] = True
                for item in (original_out, reversal_out):
                    item["direction"] = ("TRANSFER" if item["from_account_id"] and item["to_account_id"]
                                         else "OUTFLOW" if item["from_account_id"] else "INFLOW")
                return {"original_transaction": original_out, "reversal_transaction": reversal_out}
            raise HTTPException(status_code=422, detail="Transaction already reversed")

        refund_today = self.db.execute(text("select current_date")).scalar_one() if (
            gst_collection_posting or gst_purchase_payment_posting) else None
        reversal_date = payload.transaction_date or refund_today or date.today()
        if reversal_date < original["transaction_date"]:
            raise HTTPException(422, "Reversal date cannot precede the original transaction")
        if refund_today is not None and reversal_date > refund_today:
            raise HTTPException(422, "An actual test GST refund cannot be dated in the future")
        if borrowing and borrowing["direction"] in OPENING_DIRECTIONS:
            available = available_repayment(
                self.db, resolved_company_id, str(borrowing["party_id"]), reversal_date, borrowing["direction"]
            )
            if borrowing["amount"] > available:
                raise HTTPException(422, "Reverse linked repayments or collections before reversing this entry")
        assert_period_open(
            db=self.db,
            company_id=resolved_company_id,
            transaction_date=reversal_date,
            action_label="Posting transaction reversal",
        )

        reverse_reference = payload.reference or original["reference"]
        reverse_description = payload.notes or f"Reversal of transaction {original['id']}"

        try:
            reversal = self.db.execute(
                text("""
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
                    source_id,
                    reversal_of_transaction_id
                ) values (
                    :company_id,
                    :from_account_id,
                    :to_account_id,
                    :amount,
                    :payment_mode,
                    :reference,
                    :category,
                    :description,
                    :transaction_date,
                    :source_type,
                    :source_id,
                    :reversal_of_transaction_id
                )
                returning
                    id,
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
                    source_id,
                    reversal_of_transaction_id,
                    created_at
                """),
                {
                    "company_id": resolved_company_id,
                    "from_account_id": original["to_account_id"],
                    "to_account_id": original["from_account_id"],
                    "amount": original["amount"],
                    "payment_mode": original["payment_mode"],
                    "reference": reverse_reference,
                    "category": original["category"],
                    "description": reverse_description,
                    "transaction_date": reversal_date,
                    "source_type": "reversal",
                    "source_id": original["id"],
                    "reversal_of_transaction_id": original["id"],
                },
            ).mappings().first()
        except DBAPIError as exc:
            message = getattr(getattr(exc.orig, "diag", None), "message_primary", "")
            if borrowing_posting and message.startswith("Reverse settlements first; reversal date"):
                raise HTTPException(422, message) from None
            if borrowing_posting and "not database-allowlisted" in message:
                raise HTTPException(503, "Borrowing GL is active but this tenant is not database-allowlisted") from None
            raise

        if not reversal:
            raise HTTPException(status_code=500, detail="Failed to create reversal transaction")
        if cash_posting:
            if borrowing_posting:
                borrowing_gl.reverse(self.db, resolved_company_id, original, reversal)
            elif collection_posting:
                sales_collection_gl.reverse(self.db, resolved_company_id, original, reversal)
            elif gst_collection_posting:
                sales_gst_test_guard.reverse_collection(self.db, resolved_company_id, original, reversal)
            elif gst_purchase_payment_posting:
                purchase_gst_test_guard.reverse_payment(self.db, resolved_company_id, original, reversal)
            elif purchase_posting:
                purchase_payment_gl.reverse(self.db, resolved_company_id, original, reversal)
            else:
                cash_gl.reverse(self.db, resolved_company_id, original, reversal)
        if reversal and original["category"] not in {"business_purchase", "business_billing", "business_expense"}:
            self._apply_source_reversal_effects(
                company_id=resolved_company_id,
                original_source_type=(str(original["source_type"]) if original["source_type"] else None),
                original_source_id=(str(original["source_id"]) if original["source_id"] else None),
                reversal_transaction_id=str(reversal["id"]),
                original_transaction=dict(original),
            )
        if commit:
            self.db.commit()

        if not reversal:
            raise HTTPException(status_code=500, detail="Failed to create reversal transaction")

        original_out = dict(original)
        original_out["direction"] = (
            "TRANSFER"
            if original["from_account_id"] and original["to_account_id"]
            else "OUTFLOW"
            if original["from_account_id"]
            else "INFLOW"
        )
        reversal_out = dict(reversal)
        reversal_out["direction"] = (
            "TRANSFER"
            if reversal["from_account_id"] and reversal["to_account_id"]
            else "OUTFLOW"
            if reversal["from_account_id"]
            else "INFLOW"
        )
        return {
            "original_transaction": original_out,
            "reversal_transaction": reversal_out,
        }

    def list_period_locks(self, company_id: str | None, include_inactive: bool = False,
                          *, search: str = "", limit: int | None = None, as_of: date | None = None,
                          from_date: date | None = None, to_date: date | None = None) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        ensure_period_locks_table(self.db)

        query = """
            select
                id,
                company_id,
                period_start,
                period_end,
                reason,
                closed_by,
                is_active,
                created_at,
                reopened_at,
                reopened_by,
                reopen_reason
            from accounting_period_locks
            where company_id = :company_id
        """
        params: dict[str, object] = {"company_id": resolved_company_id}
        if not include_inactive:
            query += " and is_active = true"
        query += """ and (:search='' or strpos(lower(coalesce(reason,'')),lower(:search))>0)
            and (cast(:as_of as date) is null or cast(:as_of as date) between period_start and period_end)
            and (cast(:from_date as date) is null or period_end>=cast(:from_date as date))
            and (cast(:to_date as date) is null or period_start<=cast(:to_date as date))
            order by period_start desc,created_at desc,id limit :limit"""
        params.update(search=search, limit=limit, as_of=as_of, from_date=from_date, to_date=to_date)

        rows = self.db.execute(text(query), params).mappings().all()
        return {"items": [dict(row) for row in rows]}

    def close_period(self, company_id: str | None, payload: PeriodLockCreate) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        from app.services.period_lock_service import lock_period_for_write
        lock_period_for_write(self.db, resolved_company_id, "Closing a period")
        ensure_period_locks_table(self.db)

        if payload.period_start > payload.period_end:
            raise HTTPException(status_code=422, detail="period_start cannot be after period_end")

        overlap = self.db.execute(
            text(
                """
                select id
                from accounting_period_locks
                where company_id = :company_id
                  and is_active = true
                  and daterange(period_start, period_end, '[]')
                      && daterange(:period_start, :period_end, '[]')
                limit 1
                """
            ),
            {
                "company_id": resolved_company_id,
                "period_start": payload.period_start,
                "period_end": payload.period_end,
            },
        ).scalar_one_or_none()
        if overlap:
            raise HTTPException(status_code=422, detail="An active period lock already overlaps this range")

        row = self.db.execute(
            text(
                """
                insert into accounting_period_locks (
                    company_id,
                    period_start,
                    period_end,
                    reason,
                    closed_by,
                    is_active
                ) values (
                    :company_id,
                    :period_start,
                    :period_end,
                    :reason,
                    :closed_by,
                    true
                )
                returning
                    id,
                    company_id,
                    period_start,
                    period_end,
                    reason,
                    closed_by,
                    is_active,
                    created_at,
                    reopened_at,
                    reopened_by,
                    reopen_reason
                """
            ),
            {
                "company_id": resolved_company_id,
                "period_start": payload.period_start,
                "period_end": payload.period_end,
                "reason": payload.reason,
                "closed_by": payload.closed_by,
            },
        ).mappings().first()
        self.db.commit()
        if not row:
            raise HTTPException(status_code=500, detail="Failed to close period")
        return dict(row)

    def reopen_period(self, lock_id: str, company_id: str | None, payload: PeriodLockReopen) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        from app.services.period_lock_service import lock_period_for_write
        lock_period_for_write(self.db, resolved_company_id, "Reopening a period")
        ensure_period_locks_table(self.db)

        row = self.db.execute(
            text(
                """
                update accounting_period_locks
                set
                    is_active = false,
                    reopened_at = now(),
                    reopened_by = :reopened_by,
                    reopen_reason = :reopen_reason
                where id = :lock_id and company_id = :company_id and is_active = true
                returning
                    id,
                    company_id,
                    period_start,
                    period_end,
                    reason,
                    closed_by,
                    is_active,
                    created_at,
                    reopened_at,
                    reopened_by,
                    reopen_reason
                """
            ),
            {
                "lock_id": lock_id,
                "company_id": resolved_company_id,
                "reopened_by": payload.reopened_by,
                "reopen_reason": payload.reopen_reason,
            },
        ).mappings().first()
        self.db.commit()

        if not row:
            raise HTTPException(status_code=404, detail="Active period lock not found")
        return dict(row)

    def export_full_csv(
        self, company_id: str | None, *, journal: bool, period: str = "daily",
        account_id: str | None = None, from_date: str | None = None, to_date: str | None = None,
        category: str | None = None, source_type: str | None = None,
    ):
        output = TemporaryFile(mode="w+", encoding="utf-8", newline="")
        try:
            writer = csv.writer(output)
            if journal:
                writer.writerow(["transaction_date", "period_key", "direction", "amount", "from_account",
                                 "to_account", "payment_mode", "reference", "category", "description",
                                 "source_type", "source_id", "created_at", "is_pending_refund"])
                period, from_value, to_value, _ = self._resolve_journal_window(period, from_date, to_date)
                from_date, to_date = from_value.isoformat(), to_value.isoformat()
            else:
                writer.writerow(["transaction_date", "direction", "amount", "from_account", "to_account",
                                 "payment_mode", "reference", "category", "source_type", "description", "created_at",
                                 "is_pending_refund"])
            cursor = None
            while True:
                if journal:
                    page = self.list_audit_journal(company_id, period, from_date, to_date, category, source_type,
                                                   page_size=100, cursor=cursor, include_buckets=False)
                else:
                    page = self.list_transactions(company_id, account_id=account_id, from_date=from_date,
                                                  to_date=to_date, category=category, source_type=source_type,
                                                  page_size=100, cursor=cursor)
                for item in page["items"]:
                    row = [item.get("transaction_date")]
                    if journal:
                        row.append(item.get("period_key"))
                    row.extend([item.get("direction"), item.get("amount"),
                                item.get("from_account_name") or item.get("from_account_id") or "",
                                item.get("to_account_name") or item.get("to_account_id") or "",
                                item.get("payment_mode") or "", item.get("reference") or "", item.get("category") or ""])
                    if journal:
                        row.extend([item.get("description") or "", item.get("source_type") or "", item.get("source_id") or ""])
                    else:
                        row.extend([item.get("source_type") or "", item.get("description") or ""])
                    row.append(item.get("created_at"))
                    row.append(bool(item.get("is_pending_refund")))
                    writer.writerow(row)
                next_cursor = page["next_cursor"]
                if not next_cursor:
                    break
                if next_cursor == cursor:
                    raise RuntimeError("Export cursor did not advance")
                cursor = next_cursor
            output.seek(0)
            return output
        except Exception:
            output.close()
            raise

    def export_transactions_csv(
        self,
        company_id: str | None,
        limit: int = 1000,
        account_id: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        category: str | None = None,
        source_type: str | None = None,
    ) -> str:
        data = self.list_transactions(
            company_id=company_id,
            limit=limit,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            category=category,
            source_type=source_type,
        )
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "transaction_date",
                "direction",
                "amount",
                "from_account",
                "to_account",
                "payment_mode",
                "reference",
                "category",
                "source_type",
                "description",
                "created_at",
                "is_pending_refund",
            ]
        )
        for item in data["items"]:
            writer.writerow(
                [
                    item.get("transaction_date"),
                    item.get("direction"),
                    item.get("amount"),
                    item.get("from_account_name") or item.get("from_account_id") or "",
                    item.get("to_account_name") or item.get("to_account_id") or "",
                    item.get("payment_mode") or "",
                    item.get("reference") or "",
                    item.get("category") or "",
                    item.get("source_type") or "",
                    item.get("description") or "",
                    item.get("created_at"),
                    bool(item.get("is_pending_refund")),
                ]
            )
        return output.getvalue()

    def export_journal_csv(
        self,
        company_id: str | None,
        period: str,
        from_date: str | None = None,
        to_date: str | None = None,
        category: str | None = None,
        source_type: str | None = None,
        limit: int = 5000,
    ) -> str:
        data = self.list_audit_journal(
            company_id=company_id,
            period=period,
            from_date=from_date,
            to_date=to_date,
            category=category,
            source_type=source_type,
            limit=limit,
        )

        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "transaction_date",
                "period_key",
                "direction",
                "amount",
                "from_account",
                "to_account",
                "payment_mode",
                "reference",
                "category",
                "description",
                "source_type",
                "source_id",
                "created_at",
                "is_pending_refund",
            ]
        )
        for item in data["items"]:
            writer.writerow(
                [
                    item.get("transaction_date"),
                    item.get("period_key"),
                    item.get("direction"),
                    item.get("amount"),
                    item.get("from_account_name") or item.get("from_account_id") or "",
                    item.get("to_account_name") or item.get("to_account_id") or "",
                    item.get("payment_mode") or "",
                    item.get("reference") or "",
                    item.get("category") or "",
                    item.get("description") or "",
                    item.get("source_type") or "",
                    item.get("source_id") or "",
                    item.get("created_at"),
                    bool(item.get("is_pending_refund")),
                ]
            )
        return output.getvalue()
