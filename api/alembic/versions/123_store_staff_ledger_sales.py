"""Let store staff post ledger goods sales (billing) for their stores.

Sales posting used the accountant gate, so store counters could not bill once stock was ledger-valued.
A separate sale gate also admits active staff; the API limits staff to their own stores and to the
company's saved sale ledgers. Returns, purchases, write-offs and store closes keep the accountant gate.

Revision ID: 123_store_staff_ledger_sales
Revises: 122_store_purchase_requests
"""

from alembic import op

revision = "123_store_staff_ledger_sales"
down_revision = "122_store_purchase_requests"
branch_labels = None
depends_on = None

SALE_FUNCTIONS = (
    "public.post_product_sale(uuid,uuid,uuid,uuid,uuid,text)",
    "public.post_product_sale_from(uuid,uuid,uuid,uuid,uuid,uuid,text)",
)
ACCOUNTANT_GATE = "public.ledger_accountant_authorized(tenant)"
SALE_GATE = "public.ledger_sale_authorized(tenant)"


def _swap_gate(old: str, new: str) -> None:
    for signature in SALE_FUNCTIONS:
        op.execute(f"""
            do $$
            declare definition text;
            begin
                select pg_get_functiondef('{signature}'::regprocedure) into definition;
                if definition is null or position('{old}' in definition)=0 then
                    raise exception 'Unexpected authorization gate in {signature}';
                end if;
                execute replace(definition, '{old}', '{new}');
            end $$;
        """)


def upgrade() -> None:
    op.execute("""
        create function public.ledger_sale_authorized(tenant uuid) returns boolean
        language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
            select tenant=public.tenali_current_company() and exists(
                select 1 from public.tenant_memberships m
                join public.tenant_users u on u.id=m.user_id
                join public.companies c on c.id=m.company_id
                where m.company_id=tenant and m.user_id=
                    nullif(current_setting('app.actor_user_id',true),'')::uuid
                  and m.role in ('owner','admin','accountant','staff') and m.is_active
                  and u.is_active and c.is_active)
        $$;
        revoke all on function public.ledger_sale_authorized(uuid) from public;
        grant execute on function public.ledger_sale_authorized(uuid) to tenali_runtime;
    """)
    _swap_gate(ACCOUNTANT_GATE, SALE_GATE)


def downgrade() -> None:
    _swap_gate(SALE_GATE, ACCOUNTANT_GATE)
    op.execute("drop function public.ledger_sale_authorized(uuid)")
