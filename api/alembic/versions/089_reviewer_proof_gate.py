"""Require a transaction-bound proof for three existing reviewer gates.

This migration does not enable any accounting feature or supply proofs. Until
the application supplies a parameter-bound, transaction-local app.reviewer_proof
on a protected restricted connection, these gates deny access. The GUC itself
is untrusted; the 088 verifier checks it on every call against the current
backend, transaction, tenant, actor and live authority.

Use protected parameterized statements and logging settings when setting the
GUC; SQL literals, client logging, or statement/error logging can disclose a
proof. This does not protect unrelated reviewer paths, including sales and
purchase policy activation, or privileged database owners that can bypass
triggers/RLS. Downgrade is refused because it would remove this prerequisite.
"""
from alembic import op

revision = "089_reviewer_proof_gate"
down_revision = "088_reviewer_session_proof"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create function public.tenali_reviewer_gate_proof(
            target_company uuid, target_user uuid
        ) returns boolean language plpgsql volatile
        set search_path=pg_catalog,pg_temp as $$
        declare supplied text;
        begin
            if target_company is null or target_user is null
               or target_company is distinct from public.tenali_current_company()
               or target_user is distinct from
                   nullif(current_setting('app.actor_user_id',true),'')::uuid then
                return false;
            end if;
            supplied := current_setting('app.reviewer_proof',true);
            if supplied is null or octet_length(supplied) <> 64
               or supplied !~ '^[0-9a-fA-F]{64}$' then
                return false;
            end if;
            return coalesce(public.tenali_verify_reviewer_proof(
                target_company,target_user,decode(supplied,'hex')),false);
        exception when invalid_text_representation then
            return false;
        end $$;
        revoke all on function public.tenali_reviewer_gate_proof(uuid,uuid) from public;
        grant execute on function public.tenali_reviewer_gate_proof(uuid,uuid) to tenali_runtime;

        create or replace function public.borrowing_gl_review_authorized(target_company uuid, target_user uuid)
        returns boolean language sql volatile security definer set search_path=pg_catalog,public,pg_temp as $$
            select public.tenali_reviewer_gate_proof(target_company,target_user)
               and exists(select 1 from public.tenant_memberships m
                   join public.tenant_users u on u.id=m.user_id
                   where m.company_id=target_company and m.user_id=target_user
                     and m.is_active and u.is_active and m.role in ('owner','admin'))
        $$;
        create or replace function public.inventory_transfer_review_authorized(target_company uuid, target_user uuid)
        returns boolean language sql volatile security definer set search_path=pg_catalog,public,pg_temp as $$
            select public.tenali_reviewer_gate_proof(target_company,target_user)
               and exists(select 1 from public.tenant_memberships m
                   join public.tenant_users u on u.id=m.user_id
                   where m.company_id=target_company and m.user_id=target_user
                     and m.is_active and u.is_active and m.role in ('owner','admin'))
        $$;
        create or replace function public.purchase_gl_reviewer_allowed(tenant uuid, reviewer uuid)
        returns boolean language sql volatile security definer set search_path=pg_catalog,public,pg_temp as $$
            select public.tenali_reviewer_gate_proof(tenant,reviewer)
               and exists(select 1 from public.tenant_memberships m
                   join public.tenant_users u on u.id=m.user_id
                   where m.company_id=tenant and m.user_id=reviewer
                     and m.is_active and u.is_active and m.role in ('owner','admin'))
        $$;
    """)


def downgrade():
    raise NotImplementedError("Removing reviewer proof enforcement is unsafe")
