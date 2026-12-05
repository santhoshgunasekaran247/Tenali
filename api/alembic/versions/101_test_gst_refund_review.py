"""Record test-only refund-liability account reviews without enabling posting."""
from alembic import op

revision = "101_test_gst_refund_review"
down_revision = "100_purchase_retry_guard_fix"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare relation_name text; begin
            foreach relation_name in array array['companies','gl_accounts',
                'sales_gst_mapping_reviews','service_gl_policy_test_allowlist',
                'tenant_users','tenant_memberships','tenant_sessions'] loop
                if row_security_active(('public.' || relation_name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', relation_name;
                end if;
            end loop;
        end $$;
        create table public.test_gst_refund_review_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on public.test_gst_refund_review_allowlist from public,tenali_runtime;

        create table public.test_gst_refund_liability_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            sales_mapping_id uuid not null references public.sales_gst_mapping_reviews(id),
            liability_account_id uuid not null,
            reviewed_by uuid not null references public.tenant_users(id),
            notes text not null check(length(btrim(notes)) between 1 and 1000),
            state text not null default 'review_only' check(state='review_only'),
            created_at timestamptz not null default now(),
            foreign key(company_id,liability_account_id) references public.gl_accounts(company_id,id)
        );
        alter table public.test_gst_refund_liability_reviews enable row level security;
        create policy test_gst_refund_review_scope on public.test_gst_refund_liability_reviews
            to tenali_runtime using (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            ) with check (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            );
        revoke all on public.test_gst_refund_liability_reviews from public,tenali_runtime;
        grant select,insert on public.test_gst_refund_liability_reviews to tenali_runtime;

        create function public.test_gst_refund_liability_review_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare mapping public.sales_gst_mapping_reviews%rowtype;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Refund liability reviews are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed'
               or public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Refund liability review requires a verified tenant reviewer'
                    using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            if public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Refund liability review requires a current verified tenant reviewer'
                    using errcode='23514';
            end if;
            perform 1 from public.test_gst_refund_review_allowlist
                where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Refund liability review is restricted to allowlisted test tenants'
                    using errcode='23514';
            end if;
            perform 1 from public.service_gl_policy_test_allowlist
                where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Sales GST test tenant allowlist is required' using errcode='23514';
            end if;
            select * into mapping from public.sales_gst_mapping_reviews
                where company_id=NEW.company_id and id=NEW.sales_mapping_id for share;
            if not found then
                raise exception 'Tenant sales GST mapping review is required' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts where company_id=NEW.company_id
                and id=NEW.liability_account_id for share;
            if not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                          and id=NEW.liability_account_id and account_type='liability' and is_active)
               or NEW.liability_account_id=any(array_remove(array[
                   mapping.receivable_account_id,mapping.revenue_account_id,mapping.cgst_account_id,
                   mapping.sgst_account_id,mapping.igst_account_id],null)) then
                raise exception 'A distinct active tenant liability account is required' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        revoke all on function public.test_gst_refund_liability_review_guard() from public,tenali_runtime;
        create trigger test_gst_refund_liability_review_guard before insert or update or delete
            on public.test_gst_refund_liability_reviews for each row
            execute function public.test_gst_refund_liability_review_guard();
    """)


def downgrade():
    raise NotImplementedError("Refund liability reviews must not be discarded")
