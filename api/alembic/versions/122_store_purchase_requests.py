"""Store purchase requests: a store asks the company before buying.

Purchases are a company-level activity. A store raises a request (what, roughly how much, why); an owner,
administrator or accountant approves or rejects it; once approved the store records the actual purchase bill
and links it to the request, which then shows as bought. The table is tenant-scoped through RLS and the
runtime role may only insert and update it (no deletes) so the approval trail is kept.
"""

from alembic import op

revision = "122_store_purchase_requests"
down_revision = "121_money_account_classification"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.purchase_requests (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            store_id uuid not null references public.stores(id),
            title text not null check(length(btrim(title)) between 2 and 200),
            items jsonb not null default '[]'::jsonb check(jsonb_typeof(items)='array'),
            estimated_amount numeric(14,2) not null default 0 check(estimated_amount>=0),
            needed_by date,
            notes text,
            status text not null default 'requested'
                check(status in ('requested','approved','rejected','purchased','cancelled')),
            requested_by uuid,
            decided_by uuid,
            decided_at timestamptz,
            decision_note text,
            purchase_id uuid references public.purchases(id),
            created_at timestamptz not null default now(),
            updated_at timestamptz not null default now(),
            constraint purchase_requests_purchase_linked check((status='purchased')=(purchase_id is not null)),
            constraint purchase_requests_decision check(status in ('requested','cancelled') or decided_at is not null)
        );
        create unique index purchase_requests_purchase_once on public.purchase_requests(purchase_id)
            where purchase_id is not null;
        create index purchase_requests_store_status on public.purchase_requests(company_id,store_id,status,created_at desc);
        alter table public.purchase_requests enable row level security;
        create policy purchase_requests_scope on public.purchase_requests to tenali_runtime
            using(company_id=public.tenali_current_company())
            with check(company_id=public.tenali_current_company());
        revoke all on public.purchase_requests from public,tenali_runtime;
        grant select,insert,update on public.purchase_requests to tenali_runtime;
    """)


def downgrade():
    op.execute("drop table if exists public.purchase_requests")
