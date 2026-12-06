"""Simple accounting or full books: the workspace's one-time choice, and online-store request tickets.

* ``company_accounting_mode`` records whether an owner/admin chose to keep simple accounting or to use the full books
  before the first sale, purchase or payment. Workspaces whose books are already on are recorded as ``books``.
* Tenant request tickets may also ask the Tenali team to switch the online store on (``enable_storefront``).
"""
from alembic import op

revision = "136_accounting_mode"
down_revision = "135_books_controls"
branch_labels = None
depends_on = None

OLD_KINDS = "('enable_books','enable_ai','remove_books','start_from_scratch','accounting_only')"
NEW_KINDS = "('enable_books','enable_ai','enable_storefront','remove_books','start_from_scratch','accounting_only')"


def _origin_check(kinds: str) -> str:
    return f"""
        alter table support_tickets drop constraint support_tickets_origin_check;
        alter table support_tickets add constraint support_tickets_origin_check check (
            (origin='platform_ticket' and created_by_admin_id is not null and request_kind is null)
            or (origin='tenant_request' and created_by_user_id is not null and request_kind in {kinds}));
    """


def upgrade():
    op.execute("""
        create table public.company_accounting_mode (
            company_id uuid primary key references public.companies(id),
            mode text not null check(mode in ('simple','books')),
            chosen_at timestamptz not null default now(),
            chosen_by uuid
        );
        alter table public.company_accounting_mode enable row level security;
        create policy company_accounting_mode_scope on public.company_accounting_mode to tenali_runtime
            using(company_id=public.tenali_current_company())
            with check(company_id=public.tenali_current_company());
        revoke all on public.company_accounting_mode from public,tenali_runtime;
        grant select,insert,update on public.company_accounting_mode to tenali_runtime;
        insert into public.company_accounting_mode(company_id,mode)
            select id,'books' from public.companies where cash_gl_active or books_started_at is not null;
    """)
    op.execute(_origin_check(NEW_KINDS))


def downgrade():
    op.execute("delete from support_tickets where request_kind='enable_storefront'")
    op.execute(_origin_check(OLD_KINDS))
    op.execute("drop table if exists public.company_accounting_mode")
