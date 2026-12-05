"""Bind reviewed service purchases to the current tenant actor."""
from alembic import op

revision = "082_purchase_gl_reviewer_actor"
down_revision = "081_expense_gl_posting"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create or replace function purchase_gl_reviewer_allowed(tenant uuid, reviewer uuid) returns boolean
            language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
                select tenant=public.tenali_current_company()
                    and reviewer=nullif(current_setting('app.actor_user_id',true),'')::uuid
                    and exists(
                        select 1 from public.tenant_memberships m join public.tenant_users u on u.id=m.user_id
                        where m.company_id=tenant and m.user_id=reviewer
                          and m.is_active and u.is_active and m.role in ('owner','admin')
                    )
            $$;
    """)


def downgrade():
    raise NotImplementedError("Purchase reviewer identity protection cannot be downgraded")
