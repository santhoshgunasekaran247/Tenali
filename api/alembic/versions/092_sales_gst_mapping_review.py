"""Store non-activating, authenticated sales GST mapping reviews."""
from alembic import op

revision = "092_sales_gst_mapping_review"
down_revision = "091_purchase_retry_integrity"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.sales_gst_mapping_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            receivable_account_id uuid not null,
            revenue_account_id uuid not null,
            cgst_account_id uuid,
            sgst_account_id uuid,
            igst_account_id uuid,
            reviewed_by uuid not null references public.tenant_users(id),
            notes text not null check(length(btrim(notes)) between 1 and 1000),
            state text not null default 'review_only' check(state='review_only'),
            created_at timestamptz not null default now(),
            foreign key(company_id,receivable_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,revenue_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,cgst_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,sgst_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,igst_account_id) references public.gl_accounts(company_id,id),
            check(cgst_account_id is not null or sgst_account_id is not null or igst_account_id is not null)
        );
        alter table public.sales_gst_mapping_reviews enable row level security;
        create policy sales_gst_mapping_review_scope on public.sales_gst_mapping_reviews
            to tenali_runtime using (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            ) with check (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            );
        revoke all on public.sales_gst_mapping_reviews from public,tenali_runtime;
        grant select,insert on public.sales_gst_mapping_reviews to tenali_runtime;

        create function public.sales_gst_mapping_review_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare mapping uuid[]; account_count integer;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Sales GST mapping reviews are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed'
               or public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Sales GST review requires read committed and a verified tenant reviewer'
                    using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            if public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Sales GST review requires a current verified tenant reviewer'
                    using errcode='23514';
            end if;
            perform 1 from public.service_gl_policy_test_allowlist where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Sales GST review is restricted to allowlisted test tenants' using errcode='23514';
            end if;
            mapping := array_remove(array[NEW.receivable_account_id,NEW.revenue_account_id,
                NEW.cgst_account_id,NEW.sgst_account_id,NEW.igst_account_id],null);
            select count(distinct item) into account_count from unnest(mapping) item;
            if account_count <> cardinality(mapping) then
                raise exception 'Sales GST mapping accounts must be distinct' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts
                where company_id=NEW.company_id and id=any(mapping)
                order by id for share;
            if not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                          and id=NEW.receivable_account_id and account_type='asset' and is_active)
               or not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                          and id=NEW.revenue_account_id and account_type='income' and is_active)
               or exists(select 1 from unnest(array[NEW.cgst_account_id,NEW.sgst_account_id,NEW.igst_account_id]) item
                   where item is not null and not exists(select 1 from public.gl_accounts a
                       where a.company_id=NEW.company_id and a.id=item
                         and a.account_type='liability' and a.is_active)) then
                raise exception 'Sales GST review requires active tenant accounts of the correct types'
                    using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger sales_gst_mapping_review_guard before insert or update or delete
            on public.sales_gst_mapping_reviews for each row
            execute function public.sales_gst_mapping_review_guard();
    """)


def downgrade():
    raise NotImplementedError("Sales GST mapping reviews must not be discarded")
