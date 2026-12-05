"""Record non-posting reviewed goods-sales account mappings for test tenants."""
from alembic import op

revision = "106_test_goods_sale_cogs"
down_revision = "105_test_gst_refunds"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare relation_name text; begin
            foreach relation_name in array array['companies','gl_accounts',
                'tenant_users','tenant_memberships','tenant_sessions',
                'test_inventory_writer_fences'] loop
                if row_security_active(('public.' || relation_name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', relation_name;
                end if;
            end loop;
        end $$;

        create table public.test_goods_sales_review_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on public.test_goods_sales_review_allowlist from public,tenali_runtime;

        create table public.test_goods_sales_mapping_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            review_reference text not null check(length(review_reference) between 1 and 200
                and review_reference=btrim(review_reference)),
            receivable_account_id uuid not null,
            revenue_account_id uuid not null,
            cogs_account_id uuid not null,
            inventory_account_id uuid not null,
            reviewed_by uuid not null references public.tenant_users(id),
            notes text not null check(length(notes) between 1 and 1000 and notes=btrim(notes)),
            state text not null default 'review_only' check(state='review_only'),
            created_at timestamptz not null default clock_timestamp(),
            unique(company_id,id),
            foreign key(company_id,receivable_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,revenue_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,cogs_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,inventory_account_id) references public.gl_accounts(company_id,id),
            check(receivable_account_id<>revenue_account_id and receivable_account_id<>cogs_account_id
                and receivable_account_id<>inventory_account_id and revenue_account_id<>cogs_account_id
                and revenue_account_id<>inventory_account_id and cogs_account_id<>inventory_account_id)
        );
        create unique index test_goods_sales_review_reference
            on public.test_goods_sales_mapping_reviews(company_id,lower(review_reference));
        alter table public.test_goods_sales_mapping_reviews enable row level security;
        create policy test_goods_sales_mapping_review_scope on public.test_goods_sales_mapping_reviews
            to tenali_runtime using (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            ) with check (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            );
        revoke all on public.test_goods_sales_mapping_reviews from public,tenali_runtime;
        grant select,insert on public.test_goods_sales_mapping_reviews to tenali_runtime;

        create function public.test_goods_sales_mapping_review_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare fenced_account uuid;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Goods sales mapping reviews are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed'
               or public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Goods sales mapping requires a verified tenant reviewer' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            if public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Goods sales mapping requires a current verified tenant reviewer' using errcode='23514';
            end if;
            perform 1 from public.test_goods_sales_review_allowlist
                where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Goods sales mapping requires an allowlisted test tenant' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts where company_id=NEW.company_id and id in (
                NEW.receivable_account_id,NEW.revenue_account_id,NEW.cogs_account_id,NEW.inventory_account_id)
                order by id for share;
            if not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                    and id=NEW.receivable_account_id and account_type='asset' and is_active)
               or not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                    and id=NEW.revenue_account_id and account_type='income' and is_active)
               or not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                    and id=NEW.cogs_account_id and account_type='expense' and is_active)
               or not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                    and id=NEW.inventory_account_id and account_type='asset' and is_active) then
                raise exception 'Distinct active tenant receivable, revenue, COGS and inventory accounts required'
                    using errcode='23514';
            end if;
            select inventory_account_id into fenced_account from public.test_inventory_writer_fences
                where company_id=NEW.company_id;
            if fenced_account is not null and fenced_account<>NEW.inventory_account_id then
                raise exception 'Inventory account must match the existing inventory fence' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        revoke all on function public.test_goods_sales_mapping_review_guard() from public,tenali_runtime;
        create trigger test_goods_sales_mapping_review_guard before insert or update or delete
            on public.test_goods_sales_mapping_reviews for each row
            execute function public.test_goods_sales_mapping_review_guard();
    """)


def downgrade():
    raise NotImplementedError("Goods sales mapping review evidence must not be discarded")
