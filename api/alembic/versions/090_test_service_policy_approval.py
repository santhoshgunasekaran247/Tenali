"""Add proof-authorized service policy activation for allowlisted test tenants."""
from alembic import op

revision = "090_test_service_policy_approval"
down_revision = "089_reviewer_proof_gate"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.service_gl_policy_test_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(trim(reason)) between 1 and 500)
        );
        revoke all on public.service_gl_policy_test_allowlist from public,tenali_runtime;

        create function public.test_activate_sales_service_policy(
            tenant uuid, reviewer uuid, receivable uuid, revenue uuid, confirmation text
        ) returns void language plpgsql security definer
        set search_path=pg_catalog,public,pg_temp as $$
        begin
            if tenant is null then raise exception 'Tenant is required' using errcode='23514'; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            if public.tenali_reviewer_gate_proof(tenant,reviewer) is distinct from true then
                raise exception 'A verified tenant owner or administrator is required' using errcode='42501';
            end if;
            if confirmation is distinct from 'ENABLE TEST SERVICE ONLY' then
                raise exception 'Explicit test service confirmation is required' using errcode='23514';
            end if;
            perform 1 from public.service_gl_policy_test_allowlist where company_id=tenant for share;
            if not found then
                raise exception 'Tenant is not allowlisted for service policy testing' using errcode='42501';
            end if;
            perform 1 from public.companies where id=tenant for update;
            if exists(select 1 from public.invoices where company_id=tenant)
               or exists(select 1 from public.deleted_records
                         where company_id=tenant and entity_type='invoices')
               or exists(select 1 from public.posting_requests
                         where company_id=tenant and operation='invoice')
               or exists(select 1 from public.gl_lines l join public.gl_vouchers v
                         on v.company_id=l.company_id and v.id=l.voucher_id
                         where l.company_id=tenant and l.account_id in (receivable,revenue) and v.posted) then
                raise exception 'Test sales policy requires no invoice history or mapped ledger activity'
                    using errcode='23514';
            end if;
            insert into public.sales_gl_policies
                (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(tenant,receivable,revenue,reviewer,true,true,true);
        end $$;
        revoke all on function public.test_activate_sales_service_policy(uuid,uuid,uuid,uuid,text) from public;
        grant execute on function public.test_activate_sales_service_policy(uuid,uuid,uuid,uuid,text) to tenali_runtime;

        create function public.test_activate_purchase_service_policy(
            tenant uuid, reviewer uuid, payable uuid, expense uuid, confirmation text
        ) returns void language plpgsql security definer
        set search_path=pg_catalog,public,pg_temp as $$
        begin
            if tenant is null then raise exception 'Tenant is required' using errcode='23514'; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            if public.tenali_reviewer_gate_proof(tenant,reviewer) is distinct from true then
                raise exception 'A verified tenant owner or administrator is required' using errcode='42501';
            end if;
            if confirmation is distinct from 'ENABLE TEST SERVICE ONLY' then
                raise exception 'Explicit test service confirmation is required' using errcode='23514';
            end if;
            perform 1 from public.service_gl_policy_test_allowlist where company_id=tenant for share;
            if not found then
                raise exception 'Tenant is not allowlisted for service policy testing' using errcode='42501';
            end if;
            perform 1 from public.companies where id=tenant for update;
            if exists(select 1 from public.purchases where company_id=tenant)
               or exists(select 1 from public.deleted_records
                         where company_id=tenant and entity_type='purchases')
               or exists(select 1 from public.posting_requests
                         where company_id=tenant and operation='purchase')
               or exists(select 1 from public.gl_lines l join public.gl_vouchers v
                         on v.company_id=l.company_id and v.id=l.voucher_id
                         where l.company_id=tenant and l.account_id in (payable,expense) and v.posted) then
                raise exception 'Test purchase policy requires no purchase history or mapped ledger activity'
                    using errcode='23514';
            end if;
            insert into public.purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(tenant,payable,expense,reviewer,true);
        end $$;
        revoke all on function public.test_activate_purchase_service_policy(uuid,uuid,uuid,uuid,text) from public;
        grant execute on function public.test_activate_purchase_service_policy(uuid,uuid,uuid,uuid,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Test policy activation is irreversible; use a reviewed restore")
