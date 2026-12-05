"""Run accounting reviews on the single application database login.

Reviewer authority is decided by the API (signed-in session plus owner/admin
role). The database gate confirms that the reviewer is the actor the API bound to
this transaction, inside the current tenant, holds an active owner/admin
membership, and that the user and company are active (rows are share-locked
so role changes wait for the review). Only the session-token proof is dropped;
ledger integrity rules (balanced vouchers, posted-entry immutability, period locks)
are unchanged. The 088 session-proof functions remain but are no longer used.
"""
from alembic import op

revision = "110_single_login_reviewer_gate"
down_revision = "109_test_vendor_refund_review"
branch_labels = None
depends_on = None


SINGLE_LOGIN_GATE_SQL = """
        create or replace function public.tenali_reviewer_gate_proof(
            target_company uuid, target_user uuid
        ) returns boolean language plpgsql volatile security definer
        set search_path=pg_catalog,public,pg_temp as $$
        begin
            if target_company is null or target_user is null
               or target_company is distinct from public.tenali_current_company()
               or target_user is distinct from
                   nullif(current_setting('app.actor_user_id',true),'')::uuid then
                return false;
            end if;
            perform 1 from public.tenant_memberships m
                where m.company_id=target_company and m.user_id=target_user
                  and m.is_active and m.role in ('owner','admin') for share;
            if not found then return false; end if;
            perform 1 from public.tenant_users u
                where u.id=target_user and u.is_active for share;
            if not found then return false; end if;
            perform 1 from public.companies c
                where c.id=target_company and c.is_active for share;
            return found;
        exception when invalid_text_representation then
            return false;
        end $$;
        revoke all on function public.tenali_reviewer_gate_proof(uuid,uuid) from public;
        grant execute on function public.tenali_reviewer_gate_proof(uuid,uuid) to tenali_runtime;
"""


def upgrade():
    op.execute(SINGLE_LOGIN_GATE_SQL)


def downgrade():
    op.execute("""
        create or replace function public.tenali_reviewer_gate_proof(
            target_company uuid, target_user uuid
        ) returns boolean language plpgsql volatile security invoker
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
    """)
