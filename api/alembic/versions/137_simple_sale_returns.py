"""Sales returns while the books are off (simple accounting).

``sale_returns`` records goods a customer brought back from a paid sale: which lines and quantities, their value,
and the refund paid out of a cash or bank account. The goods go back into stock and the refund is an ordinary
money-out entry (category ``sales_refund``) linked back to the return. Workspaces using the full books keep using
the credit-note flow in ``product_sale_returns``.
"""
from alembic import op

revision = "137_simple_sale_returns"
down_revision = "136_accounting_mode"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.sale_returns (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            invoice_id uuid not null references public.invoices(id),
            store_id uuid,
            request_key text not null,
            return_date date not null default current_date,
            lines jsonb not null check(jsonb_typeof(lines)='array' and jsonb_array_length(lines)>0),
            total numeric(14,2) not null check(total>0),
            refund_account_id uuid not null references public.accounts(id),
            refund_transaction_id uuid not null,
            reason text not null check(length(trim(reason)) between 1 and 1000),
            created_by uuid,
            created_at timestamptz not null default now(),
            unique(company_id,request_key)
        );
        create index sale_returns_invoice on public.sale_returns(company_id,invoice_id);
        create index sale_returns_date on public.sale_returns(company_id,return_date);
        alter table public.sale_returns enable row level security;
        create policy sale_returns_scope on public.sale_returns to tenali_runtime
            using(company_id=public.tenali_current_company())
            with check(company_id=public.tenali_current_company());
        revoke all on public.sale_returns from public,tenali_runtime;
        grant select,insert on public.sale_returns to tenali_runtime;
    """)


def downgrade():
    op.execute("drop table if exists public.sale_returns")
