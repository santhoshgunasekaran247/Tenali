"""Quarantine explicitly allowlisted inventory tenants; do not activate valuation."""
from alembic import op

revision = "099_test_inventory_writer_fence"
down_revision = "098_test_purchase_gst_payments"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare relation_name text; begin
            foreach relation_name in array array['inventory_transfer_reviews','inventory_valuation_events',
                'stock_balances','gl_accounts','gl_vouchers','gl_lines'] loop
                if row_security_active(('public.' || relation_name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', relation_name;
                end if;
            end loop;
        end $$;

        create table public.test_inventory_fence_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        create table public.test_inventory_writer_fences (
            company_id uuid primary key references public.companies(id),
            review_id uuid not null,
            inventory_account_id uuid not null,
            reason text not null check(length(btrim(reason)) between 1 and 500),
            state text not null default 'quarantined' check(state='quarantined'),
            created_at timestamptz not null default clock_timestamp(),
            foreign key(company_id,review_id) references public.inventory_transfer_reviews(company_id,id),
            foreign key(company_id,inventory_account_id) references public.gl_accounts(company_id,id)
        );
        revoke all on public.test_inventory_fence_allowlist,public.test_inventory_writer_fences
            from public,tenali_runtime;

        create function public.test_inventory_fence_insert_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare r public.inventory_transfer_reviews%rowtype;
                value_sum numeric; opening_ids jsonb; ledger_sum numeric; ledger_ids jsonb;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Inventory writer fences are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Inventory fence requires READ COMMITTED isolation' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            if not exists(select 1 from public.test_inventory_fence_allowlist where company_id=NEW.company_id) then
                raise exception 'Inventory fence requires a protected test allowlist' using errcode='42501';
            end if;
            select * into r from public.inventory_transfer_reviews
                where company_id=NEW.company_id and id=NEW.review_id;
            if not found or r.review_date<>current_date or r.state<>'review_only'
               or NEW.inventory_account_id is distinct from r.inventory_account_id
               or NEW.state<>'quarantined'
               or not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                   and id=NEW.inventory_account_id and account_type='asset' and is_active) then
                raise exception 'Current reviewed inventory opening and active account required' using errcode='23514';
            end if;
            if exists(
                with latest as (
                    select distinct on (store_id,product_id,variant_id)
                        id,company_id,store_id,product_id,variant_id,kind,effective_date,after_quantity
                    from public.inventory_valuation_events where company_id=NEW.company_id
                    order by store_id,product_id,variant_id,pool_sequence desc
                )
                select 1 from (select * from public.stock_balances where company_id=NEW.company_id) b
                full join latest v on b.company_id=v.company_id and b.store_id=v.store_id
                    and b.product_id=v.product_id and b.variant_id is not distinct from v.variant_id
                where v.id is null or v.kind<>'OPENING' or v.effective_date>current_date
                    or coalesce(b.quantity,0)<>v.after_quantity
            ) then
                raise exception 'Stock requires explicit matching opening events' using errcode='23514';
            end if;
            with latest as (
                select distinct on (store_id,product_id,variant_id) id,after_value
                from public.inventory_valuation_events where company_id=NEW.company_id
                order by store_id,product_id,variant_id,pool_sequence desc
            )
            select coalesce(sum(after_value),0),coalesce(jsonb_agg(id order by id),'[]'::jsonb)
                into value_sum,opening_ids from latest;
            select coalesce(sum(l.debit-l.credit),0),coalesce(jsonb_agg(l.id order by l.id),'[]'::jsonb)
                into ledger_sum,ledger_ids from public.gl_lines l
                join public.gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
                where l.company_id=NEW.company_id and l.account_id=NEW.inventory_account_id
                  and v.posted and v.voucher_date<=current_date;
            if value_sum<>r.reviewed_value or ledger_sum<>r.reviewed_value
               or opening_ids is distinct from r.evidence->'opening_event_ids'
               or ledger_ids is distinct from r.evidence->'ledger_line_ids'
               or exists(select 1 from public.gl_lines l join public.gl_vouchers v
                   on v.company_id=l.company_id and v.id=l.voucher_id
                   where l.company_id=NEW.company_id and l.account_id=NEW.inventory_account_id
                     and v.posted and v.voucher_date>current_date) then
                raise exception 'Inventory review snapshot is stale' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger test_inventory_fence_insert_guard before insert or update or delete
            on public.test_inventory_writer_fences for each row
            execute function public.test_inventory_fence_insert_guard();

        create function public.test_inventory_fenced_account(tenant uuid) returns uuid
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare account uuid;
        begin
            if tenant is null or tenant is distinct from public.tenali_current_company() then
                raise exception 'Tenant context required for inventory fence' using errcode='42501';
            end if;
            select inventory_account_id into account from public.test_inventory_writer_fences
                where company_id=tenant;
            return account;
        end $$;
        revoke all on function public.test_inventory_fenced_account(uuid) from public;
        grant execute on function public.test_inventory_fenced_account(uuid) to tenali_runtime;

        create function public.test_inventory_writer_statement() returns trigger
        language plpgsql as $$
        declare tenant uuid; account uuid;
        begin
            if (session_user='tenali_runtime' or current_user='tenali_runtime'
                or current_setting('role',true)='tenali_runtime') is not true then
                return null;
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Inventory fence requires READ COMMITTED isolation' using errcode='23514';
            end if;
            tenant := public.tenali_current_company();
            if tenant is null then raise exception 'Tenant context required for inventory fence' using errcode='42501'; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            account := public.test_inventory_fenced_account(tenant);
            if account is not null and TG_TABLE_NAME in
                ('stock_balances','stock_movements','inventory_valuation_requests','inventory_valuation_events') then
                raise exception 'Test inventory is quarantined: stock and valuation writes are unavailable'
                    using errcode='23514';
            end if;
            return null;
        end $$;
        do $$ declare name text; begin
            foreach name in array array['stock_balances','stock_movements','inventory_valuation_requests',
                'inventory_valuation_events','gl_accounts','gl_lines','gl_vouchers'] loop
                execute format('create trigger test_inventory_writer_statement before insert or update or delete on public.%I for each statement execute function public.test_inventory_writer_statement()',name);
            end loop;
        end $$;

        create function public.test_inventory_tenant_row() returns trigger language plpgsql as $$
        declare tenant uuid;
        begin
            if (session_user='tenali_runtime' or current_user='tenali_runtime'
                or current_setting('role',true)='tenali_runtime') is not true then
                if TG_OP='DELETE' then return OLD; end if;
                return NEW;
            end if;
            tenant := public.tenali_current_company();
            if tenant is null
               or (TG_OP<>'INSERT' and OLD.company_id is distinct from tenant)
               or (TG_OP<>'DELETE' and NEW.company_id is distinct from tenant) then
                raise exception 'Inventory writer tenant context mismatch' using errcode='42501';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        do $$ declare name text; begin
            foreach name in array array['stock_balances','stock_movements','inventory_valuation_requests',
                'inventory_valuation_events','gl_accounts','gl_lines','gl_vouchers'] loop
                execute format('create trigger test_inventory_tenant_row before insert or update or delete on public.%I for each row execute function public.test_inventory_tenant_row()',name);
            end loop;
        end $$;

        create function public.test_inventory_ledger_row() returns trigger language plpgsql as $$
        declare tenant uuid; account uuid; item jsonb; voucher uuid;
        begin
            if (session_user='tenali_runtime' or current_user='tenali_runtime'
                or current_setting('role',true)='tenali_runtime') is not true then
                if TG_OP='DELETE' then return OLD; end if;
                return NEW;
            end if;
            tenant := public.tenali_current_company();
            account := public.test_inventory_fenced_account(tenant);
            if account is null then
                if TG_OP='DELETE' then return OLD; end if;
                return NEW;
            end if;
            if TG_TABLE_NAME='gl_accounts' then
                if TG_OP<>'INSERT' and OLD.company_id=tenant and OLD.id=account then
                    raise exception 'Quarantined inventory account cannot be changed' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='gl_lines' then
                item := case when TG_OP='DELETE' then to_jsonb(OLD) else to_jsonb(NEW) end;
                if (item->>'company_id')::uuid=tenant and (item->>'account_id')::uuid=account
                   or (TG_OP='UPDATE' and OLD.company_id=tenant and OLD.account_id=account) then
                    raise exception 'Quarantined inventory account cannot receive ledger lines' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='gl_vouchers' and TG_OP<>'INSERT' then
                voucher := OLD.id;
                if OLD.company_id=tenant and exists(select 1 from public.gl_lines
                    where company_id=tenant and voucher_id=voucher and account_id=account) then
                    raise exception 'Quarantined inventory voucher cannot be changed' using errcode='23514';
                end if;
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        do $$ declare name text; begin
            foreach name in array array['gl_accounts','gl_lines','gl_vouchers'] loop
                execute format('create trigger test_inventory_ledger_row before insert or update or delete on public.%I for each row execute function public.test_inventory_ledger_row()',name);
            end loop;
        end $$;
    """)


def downgrade():
    raise NotImplementedError("Inventory quarantine cannot be removed by downgrade")
