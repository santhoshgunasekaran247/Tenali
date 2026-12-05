from __future__ import annotations

from datetime import date

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from app.services.runtime_schema import managed_schema

from app.schemas.settlements import BorrowingEntryCreate
from app.services import borrowing_gl
from app.services.borrowing_ledger import ACTIVE_BORROWING, LEDGER_SIDE, SETTLING_DIRECTIONS, available_repayment, lock_borrowing_party
from app.services.period_lock_service import assert_period_open, lock_period_for_write
from app.services.posting_service import replay_posting, request_hash

ALLOWED_DIRECTIONS = set(LEDGER_SIDE)
# Money enters our account for borrow/collect and leaves it for repay/lend.
INFLOW_DIRECTIONS = {"borrow", "collect"}
DESCRIPTIONS = {"borrow": "Borrowed from", "repay": "Repaid to", "lend": "Lent to", "collect": "Collected from"}


class SettlementsService:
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

    def _ensure_table(self) -> None:
        if managed_schema(self.db): return
        # Keeps environments operable while migrations are being formalized.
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
        self.db.execute(
            text(
                "create index if not exists idx_borrowings_company_date on borrowings(company_id, transaction_date desc)"
            )
        )
        self.db.execute(
            text(
                "create index if not exists idx_borrowings_party_date on borrowings(party_id, transaction_date desc)"
            )
        )

    def list_borrowings(
        self, company_id: str | None, party_id: str | None = None, limit: int = 200,
        *, page_size: int | None = None, cursor: str | None = None,
        from_date: date | None = None, to_date: date | None = None,
    ) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        self._ensure_table()

        query = f"""
            select
                b.id,
                b.company_id,
                b.party_id,
                p.legal_name as party_name,
                b.direction,
                b.amount,
                b.transaction_date,
                b.account_id,
                b.reference,
                b.notes,
                not ({ACTIVE_BORROWING}) as is_reversed,
                b.created_at
            from borrowings b
            join parties p on p.id = b.party_id
            where b.company_id = :company_id
        """
        params: dict[str, object] = {"company_id": resolved_company_id, "limit": limit}

        if party_id:
            query += " and b.party_id = :party_id"
            params["party_id"] = party_id
        if from_date and to_date and from_date > to_date:
            raise HTTPException(422, "from_date cannot be after to_date")
        if from_date:
            query += " and b.transaction_date >= :from_date"
            params["from_date"] = from_date
        if to_date:
            query += " and b.transaction_date <= :to_date"
            params["to_date"] = to_date

        if page_size is not None:
            from app.services.pagination import decode_cursor
            boundary = decode_cursor(cursor, ("transaction_date", "created_at", "id"))
            params["limit"] = page_size + 1
            if boundary:
                query += """ and (b.transaction_date,b.created_at,b.id) <
                    (cast(:cursor_date as date),cast(:cursor_created as timestamptz),cast(:cursor_id as uuid))"""
                params.update(cursor_date=boundary["transaction_date"], cursor_created=boundary["created_at"], cursor_id=boundary["id"])
        query += " order by b.transaction_date desc, b.created_at desc"
        if page_size is not None:
            query += ", b.id desc"
        query += " limit :limit"
        rows = self.db.execute(text(query), params).mappings().all()
        if page_size is not None:
            from app.services.pagination import cursor_page
            return cursor_page(rows, page_size, ("transaction_date", "created_at", "id"))
        return {"items": [dict(row) for row in rows]}

    def summarize_borrowings(self, company_id: str | None, *, search: str = "", limit: int | None = None) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        self._ensure_table()

        rows = self.db.execute(
            text(
                f"""
                select
                    b.party_id,
                    p.legal_name as party_name,
                    coalesce(sum(case when b.direction = 'borrow' then b.amount else 0 end), 0) as borrowed_amount,
                    coalesce(sum(case when b.direction = 'repay' then b.amount else 0 end), 0) as repaid_amount,
                    coalesce(sum(case when b.direction = 'borrow' then b.amount when b.direction = 'repay' then -b.amount else 0 end), 0) as net_outstanding,
                    coalesce(sum(case when b.direction = 'lend' then b.amount else 0 end), 0) as lent_amount,
                    coalesce(sum(case when b.direction = 'collect' then b.amount else 0 end), 0) as collected_amount,
                    coalesce(sum(case when b.direction = 'lend' then b.amount when b.direction = 'collect' then -b.amount else 0 end), 0) as net_receivable
                from borrowings b
                join parties p on p.id = b.party_id
                where b.company_id = :company_id and {ACTIVE_BORROWING}
                    and (:search='' or strpos(lower(p.legal_name),lower(:search))>0)
                group by b.party_id, p.legal_name
                order by net_outstanding desc,net_receivable desc,p.legal_name asc,b.party_id limit :limit
                """
            ),
            {"company_id": resolved_company_id, "search": search, "limit": limit},
        ).mappings().all()
        return {"items": [dict(row) for row in rows]}

    def _link_loan_party(self, company_id: str, party_id: str, direction: str) -> None:
        """With the books on, give each lender/borrower its own ledger the first time a loan is recorded."""
        from app.services import books_setup, cash_gl

        if direction not in LEDGER_SIDE or not borrowing_gl.available() or not cash_gl.active(self.db, company_id):
            return
        side = "liability" if LEDGER_SIDE[direction] == "borrow" else "asset"
        mapped = self.db.execute(text("""select 1 from borrowing_gl_mappings
            where company_id=:company and party_id=:party and side=:side"""),
            {"company": company_id, "party": party_id, "side": side}).first()
        if mapped and borrowing_gl.was_activated(self.db, company_id):
            return
        if (self.db.info.get("tenant_context") or {}).get("role") not in {"owner", "admin"}:
            raise HTTPException(403, "Ask the owner or an administrator to record the first loan with this person, "
                                     "so it gets its own account in the books")
        books_setup.ensure_loan_party(self.db, company_id, party_id, side)
        if not borrowing_gl.was_activated(self.db, company_id):
            borrowing_gl.activate(self.db, company_id, cash_gl.BOOKS_ON_CONFIRMATION)

    def create_borrowing(self, company_id: str | None, payload: BorrowingEntryCreate, *, commit: bool = True) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)
        self._ensure_table()
        lock_period_for_write(self.db, resolved_company_id, "Borrowing or settlement")
        self._link_loan_party(resolved_company_id, str(payload.party_id), payload.direction.strip().lower())
        gl_posting = borrowing_gl.locked_active(self.db, resolved_company_id)

        direction = payload.direction.strip().lower()
        if direction not in ALLOWED_DIRECTIONS:
            raise HTTPException(status_code=422, detail="direction must be borrow, repay, lend or collect")
        if payload.amount <= 0:
            raise HTTPException(status_code=422, detail="amount must be greater than zero")

        if gl_posting:
            if not payload.idempotency_key or payload.idempotency_key != payload.idempotency_key.strip():
                raise HTTPException(422, "A nonempty idempotency key is required for borrowing GL")
            if not payload.account_id or not payload.create_account_transaction:
                raise HTTPException(422, "Borrowing GL requires an explicitly mapped cash or bank account")
            replay = replay_posting(self.db, resolved_company_id, "borrowing_gl", payload)
            if replay is not None:
                return replay

        party = lock_borrowing_party(self.db, resolved_company_id, str(payload.party_id))

        if payload.account_id:
            account = self.db.execute(
                text("select id from accounts where id = :id and company_id = :company and is_active = true"),
                {"id": str(payload.account_id), "company": resolved_company_id},
            ).scalar_one_or_none()
            if not account:
                raise HTTPException(404, "Borrowing account not found")

        transaction_date = payload.transaction_date or date.today()
        assert_period_open(
            db=self.db,
            company_id=resolved_company_id,
            transaction_date=transaction_date,
            action_label="Posting borrowing/settlement entry",
        )
        if direction in SETTLING_DIRECTIONS:
            available = available_repayment(self.db, resolved_company_id, str(payload.party_id), transaction_date, direction)
            if payload.amount > available:
                if direction == "collect":
                    raise HTTPException(422, f"Collection exceeds the amount this party still owes you ({available:.2f})")
                raise HTTPException(422, f"Repayment exceeds the available outstanding balance ({available:.2f})")
        extra_columns = ", borrowing_gl_key, borrowing_gl_hash" if gl_posting else ""
        extra_values = ", :borrowing_gl_key, :borrowing_gl_hash" if gl_posting else ""
        try:
            row = self.db.execute(
                text(f"""
                insert into borrowings (
                    company_id,
                    party_id,
                    direction,
                    amount,
                    transaction_date,
                    account_id,
                    reference,
                    notes{extra_columns}
                ) values (
                    :company_id,
                    :party_id,
                    :direction,
                    :amount,
                    :transaction_date,
                    :account_id,
                    :reference,
                    :notes{extra_values}
                )
                returning id, company_id, party_id, direction, amount, transaction_date, account_id, reference, notes, created_at
                """),
                {
                    "company_id": resolved_company_id,
                    "party_id": str(payload.party_id),
                    "direction": direction,
                    "amount": payload.amount,
                    "transaction_date": transaction_date,
                    "account_id": str(payload.account_id) if payload.account_id else None,
                    "reference": payload.reference,
                    "notes": payload.notes,
                    "borrowing_gl_key": payload.idempotency_key if gl_posting else None,
                    "borrowing_gl_hash": request_hash(payload) if gl_posting else None,
                },
            ).mappings().first()
        except DBAPIError as exc:
            message = getattr(getattr(exc.orig, "diag", None), "message_primary", "")
            if not gl_posting and "Borrowing GL requires an explicit account and idempotent submission" in message:
                raise HTTPException(503, "Borrowing GL is active for this tenant but currently unavailable") from None
            if gl_posting and "not database-allowlisted" in message:
                raise HTTPException(503, "Borrowing GL is active but this tenant is not database-allowlisted") from None
            if gl_posting and ("Borrowing GL cap exceeded" in message or "Borrowing GL needs active explicit" in message):
                raise HTTPException(422, message) from None
            if getattr(getattr(exc.orig, "diag", None), "constraint_name", "") == "borrowing_gl_request_unique":
                raise HTTPException(409, "This borrowing submission key has already been used") from None
            raise

        if not row:
            raise HTTPException(status_code=500, detail="Failed to create borrowing record")

        if payload.create_account_transaction and payload.account_id:
            if direction in INFLOW_DIRECTIONS:
                from_account_id = None
                to_account_id = str(payload.account_id)
            else:
                from app.services.payment_accounts import assert_pay_out_account
                assert_pay_out_account(self.db, resolved_company_id, payload.account_id)
                from_account_id = str(payload.account_id)
                to_account_id = None
            description = f"{DESCRIPTIONS[direction]} {party['legal_name']}"

            if payload.notes:
                description += f" - {payload.notes}"

            transaction_id = self.db.execute(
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
                    returning id
                    """
                ),
                {
                    "company_id": resolved_company_id,
                    "from_account_id": from_account_id,
                    "to_account_id": to_account_id,
                    "amount": payload.amount,
                    "payment_mode": None,
                    "reference": payload.reference,
                    "category": "borrow_settlement",
                    "description": description,
                    "transaction_date": transaction_date,
                    "source_type": "borrowing",
                    "source_id": str(row["id"]),
                },
            ).scalar_one()
            self.db.execute(
                text("update borrowings set source_transaction_id = :transaction where id = :id and company_id = :company"),
                {"transaction": transaction_id, "id": row["id"], "company": resolved_company_id},
            )
            if gl_posting:
                borrowing_gl.post(self.db, resolved_company_id, dict(row), transaction_id)

        result = {**dict(row), "party_name": party["legal_name"]}
        if gl_posting:
            borrowing_gl.finish(self.db, resolved_company_id, payload, result)
        if commit:
            self.db.commit()

        return result
