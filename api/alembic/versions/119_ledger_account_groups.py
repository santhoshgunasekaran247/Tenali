"""Tally-style groups for ledger accounts.

``gl_accounts.account_type`` (asset, liability, equity, income, expense) is too coarse for a chart of
accounts that owners can read. Each ledger now carries an ``account_group`` such as Bank Accounts,
Cash-in-Hand, Sundry Debtors or Unsecured Loans. The group must belong to the account type and may be
changed later (the type and code stay immutable). Existing ledgers are classified from the cash,
borrowing, sales and purchase mappings first and by name otherwise; new ledgers get a default group
when the caller does not supply one.
"""

from alembic import op

revision = "119_ledger_account_groups"
down_revision = "118_store_expense_accounts"
branch_labels = None
depends_on = None

GROUPS = {
    "asset": ["bank_accounts", "cash_in_hand", "sundry_debtors", "stock_in_hand", "loans_and_advances",
              "tax_receivable", "fixed_assets", "investments", "deposits", "current_assets"],
    "liability": ["sundry_creditors", "secured_loans", "unsecured_loans", "duties_and_taxes",
                  "provisions", "current_liabilities"],
    "equity": ["capital_account", "reserves_and_surplus"],
    "income": ["sales_accounts", "direct_incomes", "indirect_incomes"],
    "expense": ["purchase_accounts", "direct_expenses", "indirect_expenses"],
}


def _check() -> str:
    parts = []
    for kind, groups in GROUPS.items():
        values = ",".join(f"'{group}'" for group in groups)
        parts.append(f"(account_type='{kind}' and account_group in ({values}))")
    return " or ".join(parts)


DEFAULT_FN = """
create or replace function public.gl_default_account_group(kind text, code text, label text)
returns text language sql immutable set search_path=pg_catalog,public,pg_temp as $$
    select case
        when kind='asset' then case
            when lower(code||' '||label) ~ '(gst|tax).*(in|input|credit)|input (c|s|i)gst|(c|s|i)gst.?in' then 'tax_receivable'
            when lower(code||' '||label) ~ 'cash' then 'cash_in_hand'
            when lower(code||' '||label) ~ 'bank|upi' then 'bank_accounts'
            when lower(code||' '||label) ~ 'receivable|debtor|(^|[^a-z])ar([^a-z]|$)' and lower(label) !~ 'loan' then 'sundry_debtors'
            when lower(code||' '||label) ~ 'inventory|stock' then 'stock_in_hand'
            when lower(code||' '||label) ~ 'loan|advance' then 'loans_and_advances'
            when lower(code||' '||label) ~ 'furniture|fixture|equipment|machinery|vehicle|building|land|computer|fixed|(^|[^a-z])fa([^a-z]|$)' then 'fixed_assets'
            when lower(code||' '||label) ~ 'investment' then 'investments'
            when lower(code||' '||label) ~ 'deposit' then 'deposits'
            else 'current_assets' end
        when kind='liability' then case
            when lower(code||' '||label) ~ 'gst|tax|tds|duty|duties' then 'duties_and_taxes'
            when lower(code||' '||label) ~ 'secured' and lower(code||' '||label) !~ 'unsecured' then 'secured_loans'
            when lower(code||' '||label) ~ 'loan|borrow' then 'unsecured_loans'
            when lower(code||' '||label) ~ 'payable|creditor|supplier|vendor|(^|[^a-z])ap([^a-z]|$)' then 'sundry_creditors'
            when lower(code||' '||label) ~ 'provision' then 'provisions'
            else 'current_liabilities' end
        when kind='equity' then case
            when lower(code||' '||label) ~ 'reserve|surplus|retained' then 'reserves_and_surplus'
            else 'capital_account' end
        when kind='income' then case
            when lower(code||' '||label) ~ 'sale|revenue|service income' then 'sales_accounts'
            else 'indirect_incomes' end
        when kind='expense' then case
            when lower(code||' '||label) ~ 'cogs|cost of goods|purchase' then 'direct_expenses'
            else 'indirect_expenses' end
    end
$$;
"""

DEFAULT_TRIGGER = """
create or replace function public.gl_account_group_default() returns trigger language plpgsql
    set search_path=pg_catalog,public,pg_temp as $$
begin
    if NEW.account_group is null then
        NEW.account_group := public.gl_default_account_group(NEW.account_type, NEW.code, NEW.name);
    end if;
    return NEW;
end $$;
drop trigger if exists gl_account_group_default on public.gl_accounts;
create trigger gl_account_group_default before insert on public.gl_accounts
    for each row execute function public.gl_account_group_default();
"""

BACKFILL = """
update public.gl_accounts a set account_group = case when t.account_type='cash' then 'cash_in_hand' else 'bank_accounts' end
    from public.cash_gl_mappings m join public.accounts t on t.company_id=m.company_id and t.id=m.account_id
    where a.company_id=m.company_id and a.id=m.ledger_account_id and a.account_type='asset' and a.account_group is null;
update public.gl_accounts a set account_group = case when m.side='liability' then 'unsecured_loans' else 'loans_and_advances' end
    from public.borrowing_gl_mappings m
    where a.company_id=m.company_id and a.id=m.ledger_account_id and a.account_group is null
      and a.account_type = case when m.side='liability' then 'liability' else 'asset' end;
update public.gl_accounts a set account_group = case
        when a.id=r.receivable_account_id and a.account_type='asset' then 'sundry_debtors'
        when a.id=r.revenue_account_id and a.account_type='income' then 'sales_accounts'
        when a.account_type='liability' then 'duties_and_taxes'
        when a.account_type='asset' then 'tax_receivable' end
    from public.sales_gst_mapping_reviews r
    where a.company_id=r.company_id and a.account_group is null
      and a.id in (r.receivable_account_id, r.revenue_account_id, r.cgst_account_id, r.sgst_account_id, r.igst_account_id)
      and a.account_type in ('asset','income','liability');
update public.gl_accounts a set account_group = case when a.account_type='asset' then 'stock_in_hand' else 'direct_expenses' end
    from public.ledger_sale_defaults d
    where a.company_id=d.company_id and a.account_group is null
      and ((a.id=d.inventory_account_id and a.account_type='asset') or (a.id=d.cogs_account_id and a.account_type='expense'));
update public.gl_accounts a set account_group = 'sundry_creditors'
    from public.purchase_gl_policies p
    where a.company_id=p.company_id and a.id=p.payable_account_id and a.account_type='liability' and a.account_group is null;
update public.gl_accounts set account_group = public.gl_default_account_group(account_type, code, name)
    where account_group is null;
"""


def upgrade() -> None:
    op.execute("alter table public.gl_accounts add column if not exists account_group text")
    op.execute(DEFAULT_FN)
    # Guard triggers allow group changes; only identity, type and code are immutable.
    op.execute(BACKFILL)
    op.execute("alter table public.gl_accounts alter column account_group set not null")
    op.execute(f"alter table public.gl_accounts add constraint gl_accounts_group_matches_type check ({_check()})")
    op.execute(DEFAULT_TRIGGER)


def downgrade() -> None:
    op.execute("drop trigger if exists gl_account_group_default on public.gl_accounts")
    op.execute("drop function if exists public.gl_account_group_default()")
    op.execute("alter table public.gl_accounts drop constraint if exists gl_accounts_group_matches_type")
    op.execute("alter table public.gl_accounts drop column if exists account_group")
    op.execute("drop function if exists public.gl_default_account_group(text,text,text)")
