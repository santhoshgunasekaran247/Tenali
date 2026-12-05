"""Self-serve books setup, starting the books for an existing company, and loan interest terms.

* ``companies.books_self_serve_at``: set when an owner/admin opens the books from Company setup. The
  database enrolment function adds the company to the same protected allow-lists the demo uses, so the
  existing ledger guards keep doing all the checking.
* ``companies.books_started_at`` / ``books_start_date``: set when an existing company with history starts its
  books from a date. Old money accounts are closed into fresh linked accounts, and old customer/supplier
  dues, stock and loans are carried in one opening voucher (source_type ``books_start``). The history guards
  that would otherwise block switching on are relaxed only for such companies, and payments against
  pre-start bills are allowed through a narrow "old dues" check.
* ``loan_terms``: yearly interest rate and monthly instalment per loan party and side.
"""
import re

from alembic import op

revision = "125_books_setup_loan_interest"
down_revision = "124_service_only_ledger_sales"
branch_labels = None
depends_on = None

OLD_DUE_BRANCH = """if new.source_type in ('receivable_payment','purchase_payment') and new.reversal_of_transaction_id is null
                  and current_setting('transaction_isolation')='read committed'
                  and public.books_start_old_due(new.company_id,new.source_type,new.source_id,new.amount,
                        new.transaction_date,new.from_account_id,new.to_account_id) then return new; end if;
            """

PATCHES = (
    ("cash_gl_activation_guard",
     "if not old.cash_gl_active and new.cash_gl_active and exists(",
     "if not old.cash_gl_active and new.cash_gl_active and new.books_started_at is null and exists("),
    ("expense_cash_gl_activation_fence",
     "if exists(select 1 from public.expenses where company_id=NEW.id) "
     "or exists(select 1 from public.deleted_records where company_id=NEW.id and entity_type='expenses') then",
     "if NEW.books_started_at is null and (exists(select 1 from public.expenses where company_id=NEW.id) "
     "or exists(select 1 from public.deleted_records where company_id=NEW.id and entity_type='expenses')) then"),
    ("borrowing_gl_activation_guard",
     "or exists(select 1 from public.borrowings where company_id=NEW.company_id) "
     "or exists(select 1 from public.deleted_records where company_id=NEW.company_id and entity_type='borrowings') "
     "or exists(select 1 from public.accounts where company_id=NEW.company_id and opening_balance<>0)",
     "or (not public.books_started(NEW.company_id) and (exists(select 1 from public.borrowings where company_id=NEW.company_id) "
     "or exists(select 1 from public.deleted_records where company_id=NEW.company_id and entity_type='borrowings'))) "
     "or exists(select 1 from public.accounts where company_id=NEW.company_id and opening_balance<>0 "
     "and (is_active or not public.books_started(NEW.company_id)))"),
    ("borrowing_gl_activation_guard",
     "where l.company_id=m.company_id and l.account_id=m.ledger_account_id and v.posted)))",
     "where l.company_id=m.company_id and l.account_id=m.ledger_account_id and v.posted "
     "and v.source_type<>'books_start')))"),
    ("borrowing_gl_review_guard",
     "if exists(select 1 from borrowings where company_id=NEW.company_id and party_id=NEW.party_id)",
     "if (exists(select 1 from borrowings where company_id=NEW.company_id and party_id=NEW.party_id) "
     "and not public.books_started(NEW.company_id))"),
    ("borrowing_gl_mapping_guard",
     "or exists(select 1 from public.borrowings b where b.company_id=NEW.company_id and b.party_id=NEW.party_id)",
     "or (exists(select 1 from public.borrowings b where b.company_id=NEW.company_id and b.party_id=NEW.party_id) "
     "and not public.books_started(NEW.company_id))"),
    ("cash_gl_source_guard",
     "raise exception 'This account transaction source is unsupported while cash ledger is active'",
     OLD_DUE_BRANCH + "raise exception 'This account transaction source is unsupported while cash ledger is active'"),
)


def _pattern(snippet: str) -> str:
    return r"\s+".join(re.escape(token) for token in snippet.split())


def _patch(function: str, old: str, new: str) -> None:
    connection = op.get_bind()
    body = connection.exec_driver_sql(
        f"select pg_get_functiondef('public.{function}'::regproc)").scalar_one()
    patched, count = re.subn(_pattern(old), lambda _match: new, body)
    if count != 1:
        raise RuntimeError(f"{function}: expected exactly one match for the guard patch, found {count}")
    # The driver treats % as a placeholder marker even without parameters.
    connection.exec_driver_sql(patched.replace("%", "%%"))


def upgrade():
    op.execute("""
        alter table public.companies
            add column books_self_serve_at timestamptz,
            add column books_started_at timestamptz,
            add column books_start_date date;

        create or replace function public.books_started(p_company uuid) returns boolean
            language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
            select exists(select 1 from public.companies where id=p_company and books_started_at is not null)
        $$;

        create or replace function public.books_start_old_due(
            p_company uuid, p_type text, p_source uuid, p_amount numeric, p_date date, p_from uuid, p_to uuid)
            returns boolean language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
            select exists(select 1 from public.companies c where c.id=p_company and c.books_started_at is not null and (
                (p_type='receivable_payment' and p_from is null and exists(
                    select 1 from public.receivable_payments p join public.receivables r
                      on r.company_id=p.company_id and r.id=p.receivable_id
                    where p.company_id=p_company and p.id=p_source and r.created_at<c.books_started_at
                      and p.amount=p_amount and p.payment_date=p_date and p.account_id=p_to))
                or (p_type='purchase_payment' and p_to is null and exists(
                    select 1 from public.purchase_payments p join public.purchases i
                      on i.company_id=p.company_id and i.id=p.purchase_id
                    where p.company_id=p_company and p.id=p_source and i.created_at<c.books_started_at
                      and p.amount=p_amount and p.payment_date=p_date and p.account_id=p_from))))
        $$;

        create or replace function public.books_self_serve_enrol(p_company uuid) returns void
            language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare actor uuid;
        begin
            actor := nullif(current_setting('app.actor_user_id',true),'')::uuid;
            if p_company is null or p_company is distinct from public.tenali_current_company()
               or public.borrowing_gl_review_authorized(p_company,actor) is distinct from true then
                raise exception 'Opening the books needs the workspace owner or an administrator' using errcode='42501';
            end if;
            insert into public.borrowing_gl_test_allowlist(company_id,reason) values(p_company,'Books opened from Company setup') on conflict do nothing;
            insert into public.expense_gl_test_allowlist(company_id,reason) values(p_company,'Books opened from Company setup') on conflict do nothing;
            insert into public.service_gl_policy_test_allowlist(company_id,reason) values(p_company,'Books opened from Company setup') on conflict do nothing;
            insert into public.test_goods_sales_posting_allowlist(company_id,reason) values(p_company,'Books opened from Company setup') on conflict do nothing;
            insert into public.test_goods_sales_review_allowlist(company_id,reason) values(p_company,'Books opened from Company setup') on conflict do nothing;
            insert into public.test_gst_collection_allowlist(company_id,reason) values(p_company,'Books opened from Company setup') on conflict do nothing;
            insert into public.test_inventory_fence_allowlist(company_id,reason) values(p_company,'Books opened from Company setup') on conflict do nothing;
            insert into public.test_purchase_gst_payment_allowlist(company_id,reason) values(p_company,'Books opened from Company setup') on conflict do nothing;
            update public.companies set books_self_serve_at=coalesce(books_self_serve_at,clock_timestamp()) where id=p_company;
        end $$;

        create or replace function public.books_self_serve_inventory_fence(p_company uuid, p_review uuid, p_inventory uuid)
            returns void language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if p_company is null or p_company is distinct from public.tenali_current_company()
               or not exists(select 1 from public.companies where id=p_company and books_self_serve_at is not null) then
                raise exception 'Open the books from Company setup first' using errcode='42501';
            end if;
            insert into public.test_inventory_writer_fences(company_id,review_id,inventory_account_id,reason)
                values(p_company,p_review,p_inventory,'Stock is valued in the books from Company setup')
                on conflict do nothing;
        end $$;

        create or replace function public.books_start_mark(p_company uuid, p_date date) returns void
            language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if p_company is null or p_company is distinct from public.tenali_current_company()
               or not exists(select 1 from public.companies where id=p_company and books_self_serve_at is not null
                             and not cash_gl_active and books_started_at is null) then
                raise exception 'The books can only be started once, before they are switched on' using errcode='23514';
            end if;
            update public.companies set books_started_at=clock_timestamp(), books_start_date=p_date where id=p_company;
        end $$;

        create or replace function public.books_start_seed_loan(
            p_company uuid, p_party uuid, p_side text, p_amount numeric, p_date date) returns void
            language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare changed integer;
        begin
            if p_company is null or p_company is distinct from public.tenali_current_company()
               or p_amount is null or p_amount<0
               or not exists(select 1 from public.companies where id=p_company and books_started_at is not null
                             and not borrowing_gl_active) then
                raise exception 'Loan balances can only be carried in while starting the books' using errcode='23514';
            end if;
            update public.borrowing_gl_balances set balance=p_amount,last_date=p_date
                where company_id=p_company and party_id=p_party and side=p_side and balance=0;
            get diagnostics changed = row_count;
            if changed<>1 then
                raise exception 'Loan party must be linked to a ledger before its balance is carried in' using errcode='23514';
            end if;
        end $$;

        revoke all on function public.books_self_serve_enrol(uuid) from public;
        revoke all on function public.books_self_serve_inventory_fence(uuid,uuid,uuid) from public;
        revoke all on function public.books_start_mark(uuid,date) from public;
        revoke all on function public.books_start_seed_loan(uuid,uuid,text,numeric,date) from public;
        grant execute on function public.books_self_serve_enrol(uuid) to tenali_runtime;
        grant execute on function public.books_self_serve_inventory_fence(uuid,uuid,uuid) to tenali_runtime;
        grant execute on function public.books_start_mark(uuid,date) to tenali_runtime;
        grant execute on function public.books_start_seed_loan(uuid,uuid,text,numeric,date) to tenali_runtime;
        grant execute on function public.books_started(uuid) to tenali_runtime;
        grant execute on function public.books_start_old_due(uuid,text,uuid,numeric,date,uuid,uuid) to tenali_runtime;

        create table public.loan_terms (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            party_id uuid not null references public.parties(id),
            side text not null check(side in ('borrow','lend')),
            annual_rate numeric(7,3) not null default 0 check(annual_rate between 0 and 100),
            monthly_instalment numeric(14,2) check(monthly_instalment is null or monthly_instalment>0),
            start_date date,
            notes text check(notes is null or length(notes)<=500),
            updated_at timestamptz not null default now(),
            unique(company_id,party_id,side)
        );
        alter table public.loan_terms enable row level security;
        create policy loan_terms_scope on public.loan_terms to tenali_runtime
            using(company_id=public.tenali_current_company())
            with check(company_id=public.tenali_current_company());
        revoke all on public.loan_terms from public,tenali_runtime;
        grant select,insert,update on public.loan_terms to tenali_runtime;
    """)
    for function, old, new in PATCHES:
        _patch(function, old, new)


def downgrade():
    for function, old, new in reversed(PATCHES):
        _patch(function, new, old)
    op.execute("""
        drop table if exists public.loan_terms;
        drop function if exists public.books_start_seed_loan(uuid,uuid,text,numeric,date);
        drop function if exists public.books_start_mark(uuid,date);
        drop function if exists public.books_self_serve_inventory_fence(uuid,uuid,uuid);
        drop function if exists public.books_self_serve_enrol(uuid);
        drop function if exists public.books_start_old_due(uuid,text,uuid,numeric,date,uuid,uuid);
        drop function if exists public.books_started(uuid);
        alter table public.companies drop column if exists books_start_date,
            drop column if exists books_started_at, drop column if exists books_self_serve_at;
    """)
