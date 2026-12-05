"""Reviewed expenses may be paid from any explicitly mapped store cash or bank account.

081 required the paying account to be the tenant's single ``is_company_account``, so store cash drawers
and secondary bank accounts could never pay a reviewed expense. The cash GL mapping (plus no party
owner) already proves the account is a business cash/bank ledger account, so that flag is dropped.
"""

from alembic import op

revision = "118_store_expense_accounts"
down_revision = "117_fulfilment_store_sales"
branch_labels = None
depends_on = None

VERIFY = """
create or replace function public.expense_gl_verify_posting() returns trigger language plpgsql
    security definer set search_path=pg_catalog,public,pg_temp as $$
declare tenant uuid; transaction_id uuid; tx public.account_transactions%rowtype;
begin
    tenant := NEW.company_id;
    if TG_TABLE_NAME='account_transactions' then
        if NEW.category is distinct from 'business_expense' or NEW.reversal_of_transaction_id is not null then
            return null;
        end if;
        transaction_id := NEW.id;
    else
        transaction_id := NEW.transaction_id;
    end if;
    select * into tx from public.account_transactions
        where company_id=tenant and id=transaction_id;
    if not found then
        raise exception 'Expense posting requires a tenant cash transaction' using errcode='23514';
    end if;
    if not exists(select 1 from public.companies where id=tenant and cash_gl_active) then
        if TG_TABLE_NAME='expense_gl_postings' then
            raise exception 'Expense posting requires active cash GL' using errcode='23514';
        end if;
        return null;
    end if;
    if not exists(
        select 1 from public.expense_gl_postings p
        join public.expense_gl_draft_reviews d on d.id=p.draft_id and d.company_id=p.company_id
        join public.expense_gl_category_approvals a on a.company_id=d.company_id and a.category=d.category
        join public.gl_accounts g on g.company_id=a.company_id and g.id=a.ledger_account_id
        join public.cash_gl_mappings m on m.company_id=d.company_id and m.account_id=d.account_id
        join public.accounts cash on cash.company_id=m.company_id and cash.id=m.account_id
        join public.gl_vouchers v on v.company_id=tx.company_id and v.id=tx.cash_gl_voucher_id
        join public.gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id and l.account_id=g.id
        where p.company_id=tenant and p.transaction_id=tx.id
          and tx.category='business_expense' and tx.source_type is null and tx.source_id is null
          and tx.reversal_of_transaction_id is null and tx.from_account_id=d.account_id
          and tx.to_account_id is null and tx.amount=d.amount and tx.transaction_date=d.expense_date
          and tx.description=d.description and tx.payment_mode is null and tx.reference is null
          and d.zero_tax_confirmation='ZERO TAX'
          and cash.is_active and __COMPANY_ACCOUNT__ cash.party_id is null
          and cash.account_type in ('cash','bank') and cash.opening_balance=0
          and g.is_active and g.account_type='expense' and v.posted
          and v.source_type='account_transaction' and v.source_id=tx.id::text
          and v.voucher_date=tx.transaction_date and v.reversal_of is null
          and l.debit=tx.amount and l.credit=0
    ) then
        raise exception 'Expense requires its reviewed draft, approved ledger and exact linked cash voucher'
            using errcode='23514';
    end if;
    return null;
end $$;
"""


def upgrade():
    op.execute(VERIFY.replace("__COMPANY_ACCOUNT__", ""))


def downgrade():
    op.execute(VERIFY.replace("__COMPANY_ACCOUNT__", "cash.is_company_account and"))
