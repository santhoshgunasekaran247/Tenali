"""Open genuinely empty valuation pools at zero and post valued stock write-offs to the ledger."""

from alembic import op

revision = "115_pool_opening_writeoff"
down_revision = "114_product_sale_ledger"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.inventory_adjustment_authorizations (
            company_id uuid not null,
            transaction_id bigint not null,
            primary key(company_id,transaction_id)
        );
        revoke all on public.inventory_adjustment_authorizations from public,tenali_runtime;
        create function public.inventory_adjustment_authorized(tenant uuid) returns boolean
        language sql security definer set search_path=pg_catalog,public,pg_temp as $$
            select exists(select 1 from public.inventory_adjustment_authorizations
                where company_id=tenant and transaction_id=txid_current())
        $$;
        revoke all on function public.inventory_adjustment_authorized(uuid) from public,tenali_runtime;

        create table public.stock_writeoff_postings (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null,
            request_key text not null check(length(request_key) between 8 and 120),
            request_hash text not null check(length(request_hash)=64),
            store_id uuid not null,
            product_id uuid not null,
            variant_id uuid,
            quantity numeric(14,3) not null check(quantity>0),
            value numeric(14,2) not null check(value>=0),
            voucher_id uuid,
            notes text not null check(length(trim(notes)) between 3 and 500),
            created_by uuid,
            created_at timestamptz not null default clock_timestamp(),
            unique(company_id,request_key),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.stock_writeoff_postings enable row level security;
        create policy stock_writeoff_scope on public.stock_writeoff_postings to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.stock_writeoff_postings from public,tenali_runtime;
        grant select on public.stock_writeoff_postings to tenali_runtime;
        create trigger stock_writeoff_posting_immutable before update or delete
            on public.stock_writeoff_postings for each row
            execute function public.test_inventory_receipt_link_immutable();

        do $$ declare definition text; needle text; begin
            select pg_get_functiondef('public.test_inventory_writer_statement()'::regprocedure) into definition;
            needle := 'and not public.product_sale_authorized(tenant)';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory statement guard';
            end if;
            execute replace(definition,needle,needle||' and not public.inventory_adjustment_authorized(tenant)');
            select pg_get_functiondef('public.test_inventory_transfer_row_guard()'::regprocedure) into definition;
            needle := 'or public.product_sale_authorized(tenant) then';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory row guard';
            end if;
            execute replace(definition,needle,
                'or public.product_sale_authorized(tenant) or public.inventory_adjustment_authorized(tenant) then');
            select pg_get_functiondef('public.test_inventory_ledger_row()'::regprocedure) into definition;
            needle := 'or public.product_sale_authorized(tenant)) and TG_TABLE_NAME';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory ledger guard';
            end if;
            execute replace(definition,needle,
                'or public.product_sale_authorized(tenant) or public.inventory_adjustment_authorized(tenant)) and TG_TABLE_NAME');
        end $$;
    """)
    op.execute("""
        create function public.open_empty_inventory_pool(
            tenant uuid, store uuid, product uuid, variant uuid, effective date
        ) returns boolean
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare actor uuid; request uuid; physical numeric;
        begin
            actor := nullif(current_setting('app.actor_user_id',true),'')::uuid;
            if tenant is null or tenant is distinct from public.tenali_current_company()
               or current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Current tenant and READ COMMITTED required' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:'||tenant::text,0));
            perform pg_advisory_xact_lock(hashtextextended('inventory-pool:'||tenant::text||':'||
                product::text||':'||coalesce(variant::text,'-')||':'||store::text,0));
            if exists(select 1 from public.inventory_valuation_events where company_id=tenant
                    and store_id=store and product_id=product and variant_id is not distinct from variant) then
                return false;
            end if;
            if effective is null or effective>current_date
               or not exists(select 1 from public.stores where company_id=tenant and id=store
                   and holds_stock and is_active)
               or not exists(select 1 from public.products where company_id=tenant and id=product and is_active)
               or (variant is not null and not exists(select 1 from public.product_variants
                   where id=variant and product_id=product and is_active))
               or (variant is null and exists(select 1 from public.product_variants
                   where product_id=product and is_active)) then
                raise exception 'Active stock store, product and variant required' using errcode='23514';
            end if;
            select quantity into physical from public.stock_balances where company_id=tenant and store_id=store
                and product_id=product and variant_id is not distinct from variant for update;
            if coalesce(physical,0)<>0 or exists(select 1 from public.stock_movements where company_id=tenant
                    and store_id=store and product_id=product and variant_id is not distinct from variant) then
                raise exception 'Existing stock needs an explicitly reviewed opening valuation' using errcode='23514';
            end if;
            insert into public.inventory_adjustment_authorizations(company_id,transaction_id)
                values(tenant,txid_current()) on conflict do nothing;
            request := gen_random_uuid();
            insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                operation,payload_hash,event_count,created_by)
                values(request,tenant,'empty_pool_opening',store::text,product::text||':'||coalesce(variant::text,'-'),
                    'OPENING',encode(sha256(convert_to(tenant::text||store::text||product::text||
                        coalesce(variant::text,'-'),'UTF8')),'hex'),1,actor);
            insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                effective_date,kind,request_id,pool_sequence,quantity,value,before_quantity,before_value,
                after_quantity,after_value,created_by)
                values(gen_random_uuid(),tenant,store,product,variant,effective,'OPENING',request,1,0,0,0,0,0,0,actor);
            delete from public.inventory_adjustment_authorizations where company_id=tenant and transaction_id=txid_current();
            return true;
        end $$;
        revoke all on function public.open_empty_inventory_pool(uuid,uuid,uuid,uuid,date) from public;
        grant execute on function public.open_empty_inventory_pool(uuid,uuid,uuid,uuid,date) to tenali_runtime;

        create function public.post_stock_writeoff(
            tenant uuid, store uuid, product uuid, variant uuid, qty numeric, loss_account uuid,
            inventory uuid, reason text, request_key text, digest text
        ) returns table(writeoff_id uuid, voucher_id uuid, value numeric, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare actor uuid; existing public.stock_writeoff_postings%rowtype; latest public.inventory_valuation_events%rowtype;
                stock_id uuid; physical numeric; cost numeric; request uuid; voucher uuid; posting uuid;
        begin
            actor := nullif(current_setting('app.actor_user_id',true),'')::uuid;
            if public.ledger_accountant_authorized(tenant) is distinct from true
               or current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Current tenant accountant and READ COMMITTED required' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:'||tenant::text,0));
            select * into existing from public.stock_writeoff_postings
                where company_id=tenant and stock_writeoff_postings.request_key=post_stock_writeoff.request_key;
            if found then
                if existing.request_hash is distinct from digest then
                    raise exception 'Write-off request differs from original posting' using errcode='23505';
                end if;
                return query select existing.id,existing.voucher_id,existing.value,true;
                return;
            end if;
            if digest !~ '^[0-9a-f]{64}$' or qty is null or qty<=0 or qty<>round(qty,3)
               or length(trim(coalesce(reason,''))) not between 3 and 500
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                   and current_date between period_start and period_end)
               or not exists(select 1 from public.stores where company_id=tenant and id=store
                   and holds_stock and is_active)
               or not exists(select 1 from public.products where company_id=tenant and id=product and is_active)
               or (variant is not null and not exists(select 1 from public.product_variants
                   where id=variant and product_id=product and is_active))
               or (variant is null and exists(select 1 from public.product_variants
                   where product_id=product and is_active)) then
                raise exception 'A reasoned write-off of an active stocked product is required' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts where company_id=tenant and id in (loss_account,inventory)
                order by id for share;
            if loss_account is null or inventory is null or loss_account=inventory
               or not exists(select 1 from public.test_inventory_writer_fences
                   where company_id=tenant and inventory_account_id=inventory)
               or not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=inventory and is_active and account_type='asset')
               or not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=loss_account and is_active and account_type='expense') then
                raise exception 'Distinct active inventory and stock-loss expense ledgers required' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('inventory-pool:'||tenant::text||':'||
                product::text||':'||coalesce(variant::text,'-')||':'||store::text,0));
            select * into latest from public.inventory_valuation_events where company_id=tenant
                and store_id=store and product_id=product and variant_id is not distinct from variant
                order by pool_sequence desc limit 1;
            select id,stock_balances.quantity into stock_id,physical from public.stock_balances
                where company_id=tenant and store_id=store and product_id=product
                  and variant_id is not distinct from variant for update;
            if latest.id is null or stock_id is null or latest.after_quantity<>physical
               or latest.effective_date>current_date or qty>physical then
                raise exception 'Reconciled valued stock is insufficient for this write-off' using errcode='23514';
            end if;
            cost := case when qty=latest.after_quantity then latest.after_value
                         else round(latest.after_value*qty/latest.after_quantity,2) end;
            insert into public.inventory_adjustment_authorizations(company_id,transaction_id)
                values(tenant,txid_current()) on conflict do nothing;
            posting := gen_random_uuid();
            update public.stock_balances set quantity=physical-qty where id=stock_id;
            insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                quantity,notes,reference_type,reference_id)
                values(tenant,store,product,variant,'ADJUSTMENT_OUT',qty,trim(reason),'stock_writeoff',posting);
            request := gen_random_uuid();
            insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                operation,payload_hash,event_count,created_by)
                values(request,tenant,'stock_writeoff',posting::text,'1','ISSUE',digest,1,actor);
            insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                effective_date,kind,request_id,pool_sequence,previous_event_id,quantity,value,
                before_quantity,before_value,after_quantity,after_value,created_by)
                values(gen_random_uuid(),tenant,store,product,variant,current_date,'ISSUE',request,
                    latest.pool_sequence+1,latest.id,qty,cost,latest.after_quantity,latest.after_value,
                    latest.after_quantity-qty,latest.after_value-cost,actor);
            if cost>0 then
                insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                    values(tenant,current_date,'Stock write-off: '||trim(reason),'stock_writeoff',posting::text,digest,actor)
                    returning id into voucher;
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,1,loss_account,cost,0),(tenant,voucher,2,inventory,0,cost);
                update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            end if;
            insert into public.stock_writeoff_postings(id,company_id,request_key,request_hash,store_id,product_id,
                variant_id,quantity,value,voucher_id,notes,created_by)
                values(posting,tenant,post_stock_writeoff.request_key,digest,store,product,variant,qty,cost,voucher,
                    trim(reason),actor);
            delete from public.inventory_adjustment_authorizations where company_id=tenant and transaction_id=txid_current();
            return query select posting,voucher,cost,false;
        end $$;
        revoke all on function public.post_stock_writeoff(uuid,uuid,uuid,uuid,numeric,uuid,uuid,text,text,text) from public;
        grant execute on function public.post_stock_writeoff(uuid,uuid,uuid,uuid,numeric,uuid,uuid,text,text,text)
            to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Inventory valuation and write-off evidence must be retained")
