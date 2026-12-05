"""Link product purchases to inventory valuation, input tax and vendor payable."""

from alembic import op

revision = "112_product_purchase_ledger"
down_revision = "111_accountant_store_day_close"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create function public.ledger_accountant_authorized(tenant uuid) returns boolean
        language sql security definer set search_path=pg_catalog,public,pg_temp as $$
            select tenant=public.tenali_current_company() and exists(
                select 1 from public.tenant_memberships m
                join public.tenant_users u on u.id=m.user_id
                join public.companies c on c.id=m.company_id
                where m.company_id=tenant and m.user_id=
                    nullif(current_setting('app.actor_user_id',true),'')::uuid
                  and m.role in ('owner','admin','accountant') and m.is_active
                  and u.is_active and c.is_active)
        $$;
        revoke all on function public.ledger_accountant_authorized(uuid) from public;
        grant execute on function public.ledger_accountant_authorized(uuid) to tenali_runtime;

        create table public.product_purchase_postings (
            company_id uuid not null,
            purchase_id uuid not null,
            request_hash text not null check(length(request_hash)=64),
            voucher_id uuid not null,
            created_at timestamptz not null default clock_timestamp(),
            primary key(company_id,purchase_id),
            unique(company_id,voucher_id),
            foreign key(company_id,purchase_id) references public.purchases(company_id,id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.product_purchase_postings enable row level security;
        create policy product_purchase_scope on public.product_purchase_postings to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.product_purchase_postings from public,tenali_runtime;
        grant select on public.product_purchase_postings to tenali_runtime;
        create trigger product_purchase_posting_immutable before update or delete
            on public.product_purchase_postings for each row
            execute function public.test_inventory_receipt_link_immutable();

        create table public.product_purchase_authorizations (
            company_id uuid not null,
            purchase_id uuid not null,
            transaction_id bigint not null,
            primary key(company_id,transaction_id)
        );
        revoke all on public.product_purchase_authorizations from public,tenali_runtime;
        create function public.product_purchase_authorized(tenant uuid) returns boolean
        language sql security definer set search_path=pg_catalog,public,pg_temp as $$
            select exists(select 1 from public.product_purchase_authorizations
                where company_id=tenant and transaction_id=txid_current())
        $$;
        revoke all on function public.product_purchase_authorized(uuid) from public,tenali_runtime;

        do $$ declare definition text; needle text; begin
            select pg_get_functiondef('public.test_inventory_writer_statement()'::regprocedure) into definition;
            needle := 'and not public.test_goods_sale_authorized(tenant) then';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory statement guard';
            end if;
            execute replace(definition,needle,
                'and not public.test_goods_sale_authorized(tenant) and not public.product_purchase_authorized(tenant) then');
            select pg_get_functiondef('public.test_inventory_transfer_row_guard()'::regprocedure) into definition;
            needle := 'or public.test_goods_sale_authorized(tenant) then';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory row guard';
            end if;
            execute replace(definition,needle,
                'or public.test_goods_sale_authorized(tenant) or public.product_purchase_authorized(tenant) then');
            select pg_get_functiondef('public.test_inventory_ledger_row()'::regprocedure) into definition;
            needle := 'or public.test_goods_sale_authorized(tenant)) and TG_TABLE_NAME';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory ledger guard';
            end if;
            execute replace(definition,needle,
                'or public.test_goods_sale_authorized(tenant) or public.product_purchase_authorized(tenant)) and TG_TABLE_NAME');
        end $$;

        create function public.product_purchase_return_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_TABLE_NAME='purchases' then
                if exists(select 1 from public.product_purchase_postings
                    where company_id=OLD.company_id and purchase_id=OLD.id)
                   and (TG_OP='DELETE' or NEW.status is distinct from OLD.status) then
                    raise exception 'Ledger goods require a valued goods return, not document cancellation'
                        using errcode='23514';
                end if;
            elsif NEW.reversal_of is not null and exists(
                select 1 from public.product_purchase_postings
                where company_id=NEW.company_id and voucher_id=NEW.reversal_of) then
                raise exception 'Ledger goods require a valued goods return, not a journal-only reversal'
                    using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger product_purchase_return_guard before update or delete on public.purchases
            for each row execute function public.product_purchase_return_guard();
        create trigger product_purchase_return_guard before insert or update on public.gl_vouchers
            for each row execute function public.product_purchase_return_guard();
    """)
    op.execute("""
        create function public.post_product_purchase(
            tenant uuid, purchase uuid, payable uuid, inventory uuid,
            cgst_account uuid, sgst_account uuid, igst_account uuid, digest text
        ) returns table(voucher_id uuid,replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare p public.purchases%rowtype; existing public.product_purchase_postings%rowtype;
                accounts uuid[]; taxes numeric[]; treatment text; item jsonb; component text;
                base_sum numeric:=0; tax_sum numeric:=0; qty numeric; cost numeric;
                product uuid; variant uuid; stock_id uuid; physical numeric;
                latest public.inventory_valuation_events%rowtype;
                request uuid; voucher uuid; actor uuid; n integer:=0; line_number integer;
        begin
            actor := nullif(current_setting('app.actor_user_id',true),'')::uuid;
            if public.ledger_accountant_authorized(tenant) is distinct from true
               or current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Current tenant accountant and READ COMMITTED required' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:'||tenant::text,0));
            if public.ledger_accountant_authorized(tenant) is distinct from true
               or not exists(select 1 from public.service_gl_policy_test_allowlist where company_id=tenant) then
                raise exception 'Allowlisted test workspace required' using errcode='42501';
            end if;
            select * into existing from public.product_purchase_postings
                where company_id=tenant and purchase_id=purchase;
            if found then
                if existing.request_hash is distinct from digest then
                    raise exception 'Purchase request differs from original posting' using errcode='23505';
                end if;
                return query select existing.voucher_id,true;
                return;
            end if;
            select * into p from public.purchases where company_id=tenant and id=purchase for update;
            if p.id is null or not exists(select 1 from public.purchases x
                where x.company_id=tenant and x.id=purchase
                  and x.xmin::text::bigint=mod(txid_current(),4294967296))
               or p.status<>'POSTED' or p.receipt_type not in ('PRODUCT','STOCK')
               or p.receipt_status<>'PENDING' or p.amount_paid<>0
               or p.purchase_gl_voucher_id is not null or p.purchase_gl_service_attested
               or p.account_id is not null or nullif(p.payment_mode,'') is not null
               or p.purchase_date<>current_date or digest !~ '^[0-9a-f]{64}$'
               or jsonb_typeof(p.line_items) is distinct from 'array'
               or jsonb_array_length(p.line_items) not between 1 and 200
               or (select count(*) from public.posting_requests where company_id=tenant
                   and operation='purchase' and response->>'id'=purchase::text)<>1
               or exists(select 1 from public.purchase_gl_policies where company_id=tenant and active)
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                   and p.purchase_date between period_start and period_end)
               or not exists(select 1 from public.parties where company_id=tenant and id=p.vendor_party_id
                   and is_active and party_type in ('vendor','customer_vendor'))
               or not exists(select 1 from public.stores where company_id=tenant and id=p.store_id
                   and holds_stock and is_active)
               or not exists(select 1 from public.test_inventory_writer_fences
                   where company_id=tenant and inventory_account_id=inventory)
               or exists(select 1 from public.stock_movements where company_id=tenant
                   and reference_id=purchase and reference_type in ('purchase_receipt','purchase_cancellation')) then
                raise exception 'A new current-day unpaid goods purchase and reconciled inventory are required'
                    using errcode='23514';
            end if;
            treatment := coalesce(p.gst_review->>'treatment','nonrecoverable_cost');
            if treatment not in ('recoverable_input_tax','nonrecoverable_cost')
               or (p.gst_total>0 and p.gst_review is null)
               or (treatment='recoverable_input_tax' and not exists(
                   select 1 from public.companies where id=tenant and gst_registered)) then
                raise exception 'Explicit eligible input GST or nonrecoverable cost classification required'
                    using errcode='23514';
            end if;
            taxes := array[]::numeric[];
            foreach component in array array['cgst','sgst','igst'] loop
                if coalesce(p.gst_review->>component,'0') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$' then
                    raise exception 'Invalid GST component' using errcode='23514';
                end if;
                taxes := array_append(taxes,coalesce(p.gst_review->>component,'0')::numeric);
            end loop;
            accounts := array[payable,inventory,cgst_account,sgst_account,igst_account];
            perform 1 from public.gl_accounts where company_id=tenant and id=any(accounts) order by id for share;
            if payable is null or inventory is null
               or (select count(distinct id) from unnest(accounts) id where id is not null)
                   <>(select count(*) from unnest(accounts) id where id is not null)
               or not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=payable and is_active and account_type='liability')
               or not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=inventory and is_active and account_type='asset')
               or exists(select 1 from generate_series(3,5) k where
                   (treatment='recoverable_input_tax' and taxes[k-2]>0 and accounts[k] is null)
                   or (accounts[k] is not null and not exists(select 1 from public.gl_accounts
                       where company_id=tenant and id=accounts[k] and is_active and account_type='asset'))) then
                raise exception 'Distinct active inventory, payable and input GST accounts required' using errcode='23514';
            end if;
            for item in select value from jsonb_array_elements(p.line_items) loop
                if coalesce(item->>'product_id','') !~ '^[0-9a-fA-F-]{36}$'
                   or coalesce(item->>'quantity','') !~ '^[0-9]{1,11}([.][0-9]{1,3})?$'
                   or coalesce(item->>'taxable','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or coalesce(item->>'gst_amount','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or (item->>'quantity')::numeric<=0
                   or (item->>'total')::numeric is distinct from
                       (item->>'taxable')::numeric+(item->>'gst_amount')::numeric then
                    raise exception 'Every goods line must have an exact product, quantity and cost' using errcode='23514';
                end if;
                base_sum := base_sum+(item->>'taxable')::numeric;
                tax_sum := tax_sum+(item->>'gst_amount')::numeric;
            end loop;
            if p.subtotal<=0 or p.total<>p.subtotal+p.gst_total or p.subtotal<>base_sum
               or p.gst_total<>tax_sum or taxes[1]+taxes[2]+taxes[3]<>p.gst_total then
                raise exception 'Goods purchase and GST totals do not reconcile' using errcode='23514';
            end if;
            insert into public.product_purchase_authorizations(company_id,purchase_id,transaction_id)
                values(tenant,purchase,txid_current());
            for item in select value from jsonb_array_elements(p.line_items) loop
                n := n+1;
                product := (item->>'product_id')::uuid;
                variant := nullif(item->>'variant_id','')::uuid;
                qty := (item->>'quantity')::numeric;
                cost := (item->>'taxable')::numeric+
                    case when treatment='nonrecoverable_cost' then (item->>'gst_amount')::numeric else 0 end;
                perform 1 from public.products where company_id=tenant and id=product for share;
                if not exists(select 1 from public.products where company_id=tenant and id=product and is_active)
                   or (variant is not null and not exists(select 1 from public.product_variants
                       where id=variant and product_id=product and is_active))
                   or (variant is null and exists(select 1 from public.product_variants
                       where product_id=product and is_active)) then
                    raise exception 'Active tenant product and variant required' using errcode='23514';
                end if;
                perform pg_advisory_xact_lock(hashtextextended('inventory-pool:'||tenant::text||':'||
                    product::text||':'||coalesce(variant::text,'-')||':'||p.store_id::text,0));
                select * into latest from public.inventory_valuation_events where company_id=tenant
                    and store_id=p.store_id and product_id=product and variant_id is not distinct from variant
                    order by pool_sequence desc limit 1;
                select id,stock_balances.quantity into stock_id,physical from public.stock_balances
                    where company_id=tenant and store_id=p.store_id and product_id=product
                      and variant_id is not distinct from variant for update;
                physical := coalesce(physical,0);
                if latest.id is null then
                    if physical<>0 or exists(select 1 from public.stock_movements where company_id=tenant
                        and store_id=p.store_id and product_id=product and variant_id is not distinct from variant) then
                        raise exception 'Existing stock needs an explicitly reviewed opening valuation' using errcode='23514';
                    end if;
                    request := gen_random_uuid();
                    insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                        operation,payload_hash,event_count,created_by)
                        values(request,tenant,'product_purchase_opening',purchase::text,n::text,'OPENING',digest,1,actor);
                    insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                        effective_date,kind,request_id,pool_sequence,quantity,value,before_quantity,before_value,
                        after_quantity,after_value,created_by)
                        values(gen_random_uuid(),tenant,p.store_id,product,variant,p.purchase_date,'OPENING',request,1,0,0,0,0,0,0,actor)
                        returning * into latest;
                end if;
                if latest.after_quantity<>physical or latest.effective_date>p.purchase_date then
                    raise exception 'Stock and valuation must reconcile before receiving goods' using errcode='23514';
                end if;
                if stock_id is null then
                    insert into public.stock_balances(company_id,store_id,product_id,variant_id,quantity)
                        values(tenant,p.store_id,product,variant,qty);
                else
                    update public.stock_balances set quantity=physical+qty where id=stock_id;
                end if;
                insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                    quantity,notes,reference_type,reference_id)
                    values(tenant,p.store_id,product,variant,'PURCHASE',qty,
                        'Ledger product purchase line '||n::text,'purchase_receipt',purchase);
                request := gen_random_uuid();
                insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                    operation,payload_hash,event_count,created_by)
                    values(request,tenant,'product_purchase',purchase::text,n::text,'RECEIPT',digest,1,actor);
                insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                    effective_date,kind,request_id,pool_sequence,previous_event_id,quantity,value,
                    before_quantity,before_value,after_quantity,after_value,created_by)
                    values(gen_random_uuid(),tenant,p.store_id,product,variant,p.purchase_date,'RECEIPT',request,
                        latest.pool_sequence+1,latest.id,qty,cost,latest.after_quantity,latest.after_value,
                        latest.after_quantity+qty,latest.after_value+cost,actor);
            end loop;
            update public.purchases set receipt_status='RECEIVED',received_at=clock_timestamp()
                where company_id=tenant and id=purchase;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,p.purchase_date,'Product purchase '||coalesce(p.bill_number,purchase::text),
                    'product_purchase',purchase::text,digest,actor) returning id into voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,1,inventory,
                    case when treatment='nonrecoverable_cost' then p.total else p.subtotal end,0),
                      (tenant,voucher,2,payable,0,p.total);
            if treatment='recoverable_input_tax' then
                for line_number in 1..3 loop
                    if taxes[line_number]>0 then
                        insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                            values(tenant,voucher,line_number+2,accounts[line_number+2],taxes[line_number],0);
                    end if;
                end loop;
            end if;
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            insert into public.test_purchase_gst_links(company_id,purchase_id,voucher_id,payable_account_id,
                expense_account_id,cgst_account_id,sgst_account_id,igst_account_id,reviewer_id)
                values(tenant,purchase,voucher,payable,inventory,cgst_account,sgst_account,igst_account,actor);
            insert into public.product_purchase_postings(company_id,purchase_id,request_hash,voucher_id)
                values(tenant,purchase,digest,voucher);
            delete from public.product_purchase_authorizations where company_id=tenant and transaction_id=txid_current();
            return query select voucher,false;
        end $$;
        revoke all on function public.post_product_purchase(uuid,uuid,uuid,uuid,uuid,uuid,uuid,text) from public;
        grant execute on function public.post_product_purchase(uuid,uuid,uuid,uuid,uuid,uuid,uuid,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Product purchase, valuation and payment evidence must be retained")
