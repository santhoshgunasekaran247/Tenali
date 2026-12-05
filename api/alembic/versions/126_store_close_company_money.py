"""Closing a store day freezes only that store's own money, not the whole company's bank.

Every money entry carries a store (company-level entries default to the main store), so the 113 guard refused
rent, salary or any company bank payment dated on a day the main store had closed. The close only reconciles
the store's sales receipts and reports the store's own money accounts, so only those stay frozen:
* receipts for sales (``invoice`` / ``receivable_payment``) and reversals of them, tagged to the closed store;
* any movement into or out of a money account that belongs to the closed store (cash counter, UPI, card).
"""
from alembic import op

revision = "126_store_close_company_money"
down_revision = "125_books_setup_loan_interest"
branch_labels = None
depends_on = None

GUARD = """
create or replace function public.store_close_tender_guard() returns trigger
language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
declare item jsonb; company uuid; store uuid; day date; sales_receipt boolean;
begin
    for item in select data from (
        select case when TG_OP<>'INSERT' then to_jsonb(OLD) else null end data
        union all select case when TG_OP<>'DELETE' then to_jsonb(NEW) else null end
    ) candidates where data is not null loop
        company := (item->>'company_id')::uuid;
        store := nullif(item->>'store_id','')::uuid;
        day := (item->>'transaction_date')::date;
        perform pg_advisory_xact_lock(hashtextextended('gl-period:'||company::text,0));
        if exists(select 1 from public.store_daily_closes c where c.company_id=company
            and c.store_id=store and c.business_date=day and c.status='closed') then
            sales_receipt := item->>'source_type' in ('invoice','receivable_payment')
                or (item->>'source_type'='reversal' and exists(select 1 from public.account_transactions o
                    where o.company_id=company and o.id=nullif(item->>'reversal_of_transaction_id','')::uuid
                      and o.source_type in ('invoice','receivable_payment')));
            if sales_receipt or exists(select 1 from public.accounts a where a.company_id=company and a.store_id=store
                and a.id in (nullif(item->>'from_account_id','')::uuid, nullif(item->>'to_account_id','')::uuid)) then
                raise exception 'This store day is closed; record the payment on an open day or reverse the close'
                    using errcode='23514';
            end if;
        end if;
    end loop;
    if TG_OP='DELETE' then return OLD; end if;
    return NEW;
end $$;
"""

OLD_GUARD = """
create or replace function public.store_close_tender_guard() returns trigger
language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
declare item jsonb; company uuid; store uuid; day date;
begin
    for item in select data from (
        select case when TG_OP<>'INSERT' then to_jsonb(OLD) else null end data
        union all select case when TG_OP<>'DELETE' then to_jsonb(NEW) else null end
    ) candidates where data is not null loop
        company := (item->>'company_id')::uuid;
        store := nullif(item->>'store_id','')::uuid;
        day := (item->>'transaction_date')::date;
        perform pg_advisory_xact_lock(hashtextextended('gl-period:'||company::text,0));
        if exists(select 1 from public.store_daily_closes c where c.company_id=company
            and c.store_id=store and c.business_date=day and c.status='closed') then
            raise exception 'This store day is closed; record the payment on an open day or reverse the close'
                using errcode='23514';
        end if;
    end loop;
    if TG_OP='DELETE' then return OLD; end if;
    return NEW;
end $$;
"""


def upgrade() -> None:
    if op.get_bind().exec_driver_sql("select to_regprocedure('public.store_close_tender_guard()') is not null").scalar():
        op.execute(GUARD)


def downgrade() -> None:
    if op.get_bind().exec_driver_sql("select to_regprocedure('public.store_close_tender_guard()') is not null").scalar():
        op.execute(OLD_GUARD)
