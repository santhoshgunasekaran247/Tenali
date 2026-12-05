"""Post a narrowly scoped test goods invoice with linked stock and ledger evidence."""
from alembic import op

revision = "108_test_goods_sale_posting"
down_revision = "107_test_gst_partial_refunds"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare name text; begin
            foreach name in array array['companies','invoices','receivables','receivable_payments',
                'account_transactions','posting_requests','gl_accounts','gl_vouchers','gl_lines',
                'stock_balances','stock_movements','inventory_valuation_requests',
                'inventory_valuation_events','test_goods_sales_mapping_reviews',
                'test_inventory_writer_fences'] loop
                if row_security_active(('public.' || name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', name;
                end if;
            end loop;
            if exists(select 1 from public.gl_vouchers where source_type='test_goods_sale')
               or exists(select 1 from public.inventory_valuation_requests where source_type='test_goods_sale') then
                raise exception 'Reserved goods-sale source already exists';
            end if;
        end $$;
        create table public.test_goods_sales_posting_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on public.test_goods_sales_posting_allowlist from public,tenali_runtime;

        create table public.test_goods_sales_links (
            company_id uuid not null,
            invoice_id uuid not null references public.invoices(id),
            mapping_id uuid not null,
            movement_id uuid not null references public.stock_movements(id),
            valuation_request_id uuid not null,
            voucher_id uuid not null,
            posted_by uuid not null references public.tenant_users(id),
            created_at timestamptz not null default clock_timestamp(),
            primary key(company_id,invoice_id),
            unique(company_id,movement_id), unique(company_id,valuation_request_id),
            unique(company_id,voucher_id),
            foreign key(company_id,mapping_id) references public.test_goods_sales_mapping_reviews(company_id,id),
            foreign key(company_id,valuation_request_id) references public.inventory_valuation_requests(company_id,id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.test_goods_sales_links enable row level security;
        create policy test_goods_sales_link_scope on public.test_goods_sales_links to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.test_goods_sales_links from public,tenali_runtime;
        grant select on public.test_goods_sales_links to tenali_runtime;

        create table public.test_goods_sales_authorizations (
            company_id uuid not null,
            invoice_id uuid not null,
            transaction_id bigint not null,
            primary key(company_id,transaction_id)
        );
        revoke all on public.test_goods_sales_authorizations from public,tenali_runtime;
        create function public.test_goods_sale_authorized(tenant uuid) returns boolean
        language sql security definer set search_path=pg_catalog,public,pg_temp as $$
            select exists(select 1 from public.test_goods_sales_authorizations
                where company_id=tenant and transaction_id=txid_current())
        $$;
        revoke all on function public.test_goods_sale_authorized(uuid) from public,tenali_runtime;

        do $$ declare definition text; revised text; needle text; begin
            select pg_get_functiondef('public.test_inventory_writer_statement()'::regprocedure) into definition;
            needle := 'and not public.test_inventory_receipt_authorized(tenant) then';
            if definition is null or length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory statement guard';
            end if;
            revised := replace(definition, needle,
                'and not public.test_inventory_receipt_authorized(tenant) and not public.test_goods_sale_authorized(tenant) then');
            execute revised;
            select pg_get_functiondef('public.test_inventory_transfer_row_guard()'::regprocedure) into definition;
            needle := 'if public.test_inventory_receipt_authorized(tenant) then';
            if definition is null or length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory row guard';
            end if;
            revised := replace(definition, needle,
                'if public.test_inventory_receipt_authorized(tenant) or public.test_goods_sale_authorized(tenant) then');
            execute revised;
            select pg_get_functiondef('public.test_inventory_ledger_row()'::regprocedure) into definition;
            needle := 'if public.test_inventory_receipt_authorized(tenant) and TG_TABLE_NAME';
            if definition is null or length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory ledger guard';
            end if;
            revised := replace(definition, needle,
                'if (public.test_inventory_receipt_authorized(tenant) or public.test_goods_sale_authorized(tenant)) and TG_TABLE_NAME');
            execute revised;
        end $$;

        create function public.test_goods_sale_link_immutable() returns trigger
        language plpgsql as $$ begin
            raise exception 'Goods sale links are immutable' using errcode='23514';
        end $$;
        create trigger test_goods_sale_link_immutable before update or delete on public.test_goods_sales_links
            for each row execute function public.test_goods_sale_link_immutable();

        create function public.test_goods_sale_invoice_immutable() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if exists(select 1 from public.test_goods_sales_links where company_id=OLD.company_id and invoice_id=OLD.id) then
                raise exception 'Goods sale invoice cancellation and changes are unsupported' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_goods_sale_invoice_immutable before update or delete on public.invoices
            for each row execute function public.test_goods_sale_invoice_immutable();

        create function public.test_goods_sale_related_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare item record; target uuid; tenant uuid;
        begin
            for item in select * from (
                select case when TG_OP<>'INSERT' then to_jsonb(OLD) else null end data
                union all select case when TG_OP<>'DELETE' then to_jsonb(NEW) else null end
            ) candidates where data is not null loop
                tenant := (item.data->>'company_id')::uuid;
                target := null;
                if TG_TABLE_NAME='receivables' then
                    target := nullif(item.data->>'invoice_id','')::uuid;
                elsif TG_TABLE_NAME='receivable_payments' then
                    select invoice_id into target from public.receivables
                        where company_id=tenant and id=(item.data->>'receivable_id')::uuid;
                elsif TG_TABLE_NAME='stock_movements' then
                    if item.data->>'reference_type' in ('invoice','invoice_cancellation') then
                        target := nullif(item.data->>'reference_id','')::uuid;
                    end if;
                elsif TG_TABLE_NAME='account_transactions' then
                    if item.data->>'source_type'='invoice' then
                        target := nullif(item.data->>'source_id','')::uuid;
                    elsif item.data->>'source_type'='receivable_payment' then
                        select r.invoice_id into target from public.receivable_payments p
                        join public.receivables r on r.company_id=p.company_id and r.id=p.receivable_id
                        where p.company_id=tenant and p.id=nullif(item.data->>'source_id','')::uuid;
                    end if;
                end if;
                if target is not null then
                    perform 1 from public.invoices where company_id=tenant and id=target for update;
                    if exists(select 1 from public.test_goods_sales_links where company_id=tenant and invoice_id=target) then
                        raise exception 'Goods sale payments, returns and receivable changes are unsupported' using errcode='23514';
                    end if;
                end if;
            end loop;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_goods_sale_receivable_guard before insert or update or delete on public.receivables
            for each row execute function public.test_goods_sale_related_guard();
        create trigger test_goods_sale_payment_guard before insert or update or delete on public.receivable_payments
            for each row execute function public.test_goods_sale_related_guard();
        create trigger test_goods_sale_transaction_guard before insert or update or delete on public.account_transactions
            for each row execute function public.test_goods_sale_related_guard();
        create trigger test_goods_sale_stock_guard before insert or update or delete on public.stock_movements
            for each row execute function public.test_goods_sale_related_guard();

        create function public.test_goods_sale_voucher_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if NEW.reversal_of is not null and exists(select 1 from public.test_goods_sales_links
                where company_id=NEW.company_id and voucher_id=NEW.reversal_of) then
                raise exception 'Goods sale voucher reversal is unsupported' using errcode='23514';
            end if;
            if NEW.source_type='test_goods_sale' and not public.test_goods_sale_authorized(NEW.company_id) then
                raise exception 'Goods sale voucher requires protected posting' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger test_goods_sale_voucher_guard before insert or update on public.gl_vouchers
            for each row execute function public.test_goods_sale_voucher_guard();

        create function public.test_goods_sale_retry_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare item jsonb; tenant uuid;
        begin
            item := case when TG_OP='DELETE' then to_jsonb(OLD) else to_jsonb(NEW) end;
            tenant := (item->>'company_id')::uuid;
            if item->>'operation'='invoice' and exists(select 1 from public.test_goods_sales_links
                where company_id=tenant and invoice_id::text=item->'response'->>'id') then
                raise exception 'Goods sale retry evidence is immutable' using errcode='23514';
            end if;
            if TG_OP='UPDATE' and OLD.operation='invoice' and exists(select 1 from public.test_goods_sales_links
                where company_id=OLD.company_id and invoice_id::text=OLD.response->>'id') then
                raise exception 'Goods sale retry evidence is immutable' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_goods_sale_retry_guard before insert or update or delete on public.posting_requests
            for each row execute function public.test_goods_sale_retry_guard();
    """)

    op.execute("""
        create function public.test_goods_sale_is_linked(tenant uuid, invoice uuid) returns boolean
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if tenant is null or tenant is distinct from public.tenali_current_company() then
                raise exception 'Tenant context required' using errcode='42501';
            end if;
            return exists(select 1 from public.test_goods_sales_links
                where company_id=tenant and invoice_id=invoice);
        end $$;
        revoke all on function public.test_goods_sale_is_linked(uuid,uuid) from public;
        grant execute on function public.test_goods_sale_is_linked(uuid,uuid) to tenali_runtime;

        create function public.test_goods_sale_valuation_source_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if NEW.source_type='test_goods_sale' and not public.test_goods_sale_authorized(NEW.company_id) then
                raise exception 'Goods sale valuation requires protected posting' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger test_goods_sale_valuation_source_guard before insert on public.inventory_valuation_requests
            for each row execute function public.test_goods_sale_valuation_source_guard();

        create function public.test_goods_sale_complete() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; m public.test_goods_sales_mapping_reviews%rowtype;
                l public.test_goods_sales_links%rowtype; e public.inventory_valuation_events%rowtype;
                line jsonb; physical numeric; latest public.inventory_valuation_events%rowtype;
        begin
            select * into i from public.invoices where company_id=NEW.company_id and id=NEW.invoice_id;
            select * into l from public.test_goods_sales_links where company_id=NEW.company_id and invoice_id=NEW.invoice_id;
            select * into m from public.test_goods_sales_mapping_reviews where company_id=NEW.company_id and id=l.mapping_id;
            select * into e from public.inventory_valuation_events where company_id=NEW.company_id and request_id=l.valuation_request_id;
            line := i.document_data->'lines'->0;
            if i.id is null or l.invoice_id is null or m.id is null or e.id is null
               or i.status<>'POSTED' or i.gst_total<>0 or i.total<=0 or i.total<>i.subtotal
               or i.amount_received<>0 or i.collection_status<>'UNPAID'
               or jsonb_typeof(i.document_data->'lines') is distinct from 'array'
               or jsonb_array_length(i.document_data->'lines')<>1
               or e.kind<>'ISSUE' or e.value<=0 or e.quantity<>(line->>'quantity')::numeric
               or e.effective_date<>i.invoice_date or e.store_id<>i.store_id
               or e.product_id<>(line->>'product_id')::uuid
               or e.variant_id is distinct from nullif(line->>'variant_id','')::uuid
               or not exists(select 1 from public.inventory_valuation_requests r
                   where r.company_id=i.company_id and r.id=l.valuation_request_id
                     and r.source_type='test_goods_sale' and r.source_id=i.id::text
                     and r.source_line='1' and r.operation='ISSUE' and r.event_count=1)
               or not exists(select 1 from public.stock_movements s where s.company_id=i.company_id
                   and s.id=l.movement_id and s.store_id=e.store_id and s.product_id=e.product_id
                   and s.variant_id is not distinct from e.variant_id and s.movement_type='SALE'
                   and s.quantity=e.quantity and s.reference_type='invoice' and s.reference_id=i.id)
               or (select count(*) from public.stock_movements where company_id=i.company_id
                   and reference_type='invoice' and reference_id=i.id)<>1
               or (select count(*) from public.receivables where company_id=i.company_id and invoice_id=i.id)<>1
               or not exists(select 1 from public.receivables r where r.company_id=i.company_id
                   and r.invoice_id=i.id and r.party_id=i.customer_party_id and r.amount_due=i.total
                   and r.amount_received=0 and r.status='UNPAID'
                   and not exists(select 1 from public.receivable_payments p
                       where p.company_id=i.company_id and p.receivable_id=r.id))
               or (select count(*) from public.posting_requests where company_id=i.company_id
                   and operation='invoice' and response->>'id'=i.id::text)<>1
               or not exists(select 1 from public.gl_vouchers v where v.company_id=i.company_id
                   and v.id=l.voucher_id and v.posted and v.reversal_of is null
                   and v.source_type='test_goods_sale' and v.source_id=i.id::text and v.voucher_date=i.invoice_date)
               or (select count(*) from public.gl_lines where company_id=i.company_id and voucher_id=l.voucher_id)<>4
               or not exists(select 1 from public.gl_lines where company_id=i.company_id and voucher_id=l.voucher_id
                   and line_no=1 and account_id=m.receivable_account_id and debit=i.total and credit=0)
               or not exists(select 1 from public.gl_lines where company_id=i.company_id and voucher_id=l.voucher_id
                   and line_no=2 and account_id=m.revenue_account_id and debit=0 and credit=i.total)
               or not exists(select 1 from public.gl_lines where company_id=i.company_id and voucher_id=l.voucher_id
                   and line_no=3 and account_id=m.cogs_account_id and debit=e.value and credit=0)
               or not exists(select 1 from public.gl_lines where company_id=i.company_id and voucher_id=l.voucher_id
                   and line_no=4 and account_id=m.inventory_account_id and debit=0 and credit=e.value) then
                raise exception 'Goods sale invoice, stock, valuation and ledger evidence is incomplete' using errcode='23514';
            end if;
            select * into latest from public.inventory_valuation_events where company_id=e.company_id
                and store_id=e.store_id and product_id=e.product_id and variant_id is not distinct from e.variant_id
                order by pool_sequence desc limit 1;
            select coalesce(sum(quantity),0) into physical from public.stock_balances
                where company_id=e.company_id and store_id=e.store_id and product_id=e.product_id
                  and variant_id is not distinct from e.variant_id;
            if latest.id is null or latest.after_quantity<>physical then
                raise exception 'Goods sale stock and valuation do not reconcile' using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger test_goods_sale_complete after insert on public.test_goods_sales_authorizations
            deferrable initially deferred for each row execute function public.test_goods_sale_complete();

        create function public.test_post_goods_sale(tenant uuid, invoice uuid, mapping uuid)
        returns table(invoice_id uuid,movement_id uuid,valuation_request_id uuid,voucher_id uuid,replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare actor uuid; i public.invoices%rowtype; m public.test_goods_sales_mapping_reviews%rowtype;
                existing public.test_goods_sales_links%rowtype; e public.inventory_valuation_events%rowtype;
                line jsonb; product uuid; variant uuid; qty numeric; cost numeric; stock_id uuid; stock_qty numeric;
                movement uuid; request uuid; voucher uuid;
        begin
            actor := nullif(current_setting('app.actor_user_id',true),'')::uuid;
            if tenant is null or invoice is null or mapping is null
               or tenant is distinct from public.tenali_current_company()
               or current_setting('transaction_isolation')<>'read committed'
               or public.borrowing_gl_review_authorized(tenant,actor) is distinct from true then
                raise exception 'Verified tenant reviewer required' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            if public.borrowing_gl_review_authorized(tenant,actor) is distinct from true then
                raise exception 'Current verified tenant reviewer required' using errcode='42501';
            end if;
            select * into existing from public.test_goods_sales_links where company_id=tenant and test_goods_sales_links.invoice_id=invoice;
            if found then
                if existing.mapping_id<>mapping then raise exception 'Goods sale mapping differs' using errcode='23514'; end if;
                return query select existing.invoice_id,existing.movement_id,existing.valuation_request_id,existing.voucher_id,true;
                return;
            end if;
            perform 1 from public.test_goods_sales_posting_allowlist where company_id=tenant for share;
            if not found then raise exception 'Goods sale test tenant allowlist required' using errcode='23514'; end if;
            select * into m from public.test_goods_sales_mapping_reviews where company_id=tenant and id=mapping for share;
            select * into i from public.invoices where company_id=tenant and id=invoice for update;
            if m.id is null or i.id is null or not exists(select 1 from public.invoices x
                    where x.company_id=tenant and x.id=invoice and x.xmin::text::bigint=mod(txid_current(),4294967296))
               or i.status<>'POSTED' or i.sales_gl_voucher_id is not null or i.invoice_date<>current_date
               or i.gst_total<>0 or i.total is null or i.total<=0 or i.total<>i.subtotal
               or i.amount_received<>0 or i.account_id is not null or nullif(i.payment_mode,'') is not null
               or i.collection_status<>'UNPAID'
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                   and i.invoice_date between period_start and period_end)
               or exists(select 1 from public.sales_gl_policies where company_id=tenant and active)
               or exists(select 1 from public.account_transactions where company_id=tenant and source_type='invoice' and source_id=invoice)
               or exists(select 1 from public.stock_movements where company_id=tenant and reference_type in ('invoice','invoice_cancellation') and reference_id=invoice)
               or (select count(*) from public.receivables r where r.company_id=tenant and r.invoice_id=invoice)<>1
               or not exists(select 1 from public.receivables r where r.company_id=tenant and r.invoice_id=invoice
                   and r.party_id=i.customer_party_id and r.amount_due=i.total and r.amount_received=0 and r.status='UNPAID'
                   and not exists(select 1 from public.receivable_payments p where p.company_id=tenant and p.receivable_id=r.id))
               or (select count(*) from public.posting_requests where company_id=tenant
                   and operation='invoice' and response->>'id'=invoice::text)<>1
               or jsonb_typeof(i.document_data->'lines') is distinct from 'array'
               or jsonb_array_length(i.document_data->'lines')<>1 then
                raise exception 'Only newly created unpaid single-item zero-tax goods invoices are supported' using errcode='23514';
            end if;
            line := i.document_data->'lines'->0;
            if jsonb_typeof(line)<>'object'
               or coalesce(line->>'product_id','') !~ '^[0-9a-fA-F-]{36}$'
               or (nullif(line->>'variant_id','') is not null and line->>'variant_id' !~ '^[0-9a-fA-F-]{36}$')
               or coalesce(line->>'quantity','') !~ '^[0-9]{1,11}([.][0-9]{1,3})?$'
               or coalesce(line->>'gst_rate','') !~ '^0([.]0+)?$'
               or coalesce(line->>'taxable','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
               or coalesce(line->>'total','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
               or coalesce(line->>'cgst','') !~ '^0([.]0{1,2})?$'
               or coalesce(line->>'sgst','') !~ '^0([.]0{1,2})?$'
               or coalesce(line->>'igst','') !~ '^0([.]0{1,2})?$'
               or (line->>'taxable')::numeric<>i.total or (line->>'total')::numeric<>i.total then
                raise exception 'Invalid zero-tax goods line' using errcode='23514';
            end if;
            product := (line->>'product_id')::uuid;
            variant := nullif(line->>'variant_id','')::uuid;
            qty := (line->>'quantity')::numeric;
            perform 1 from public.gl_accounts where company_id=tenant and id in
                (m.receivable_account_id,m.revenue_account_id,m.cogs_account_id,m.inventory_account_id)
                order by id for share;
            perform 1 from public.products where company_id=tenant and id=product for share;
            perform 1 from public.stores where company_id=tenant and id=i.store_id for share;
            if variant is not null then perform 1 from public.product_variants where id=variant for share; end if;
            if qty<=0
               or not exists(select 1 from public.test_inventory_writer_fences where company_id=tenant and inventory_account_id=m.inventory_account_id)
               or not exists(select 1 from public.gl_accounts where company_id=tenant and id=m.receivable_account_id and account_type='asset' and is_active)
               or not exists(select 1 from public.gl_accounts where company_id=tenant and id=m.revenue_account_id and account_type='income' and is_active)
               or not exists(select 1 from public.gl_accounts where company_id=tenant and id=m.cogs_account_id and account_type='expense' and is_active)
               or not exists(select 1 from public.gl_accounts where company_id=tenant and id=m.inventory_account_id and account_type='asset' and is_active)
               or not exists(select 1 from public.products p join public.stores s on s.company_id=p.company_id
                   where p.company_id=tenant and p.id=product and p.is_active and not p.is_draft
                     and s.id=i.store_id and s.holds_stock and s.is_active)
               or (variant is not null and not exists(select 1 from public.product_variants
                   where id=variant and product_id=product and is_active))
               or (variant is null and exists(select 1 from public.product_variants where product_id=product and is_active)) then
                raise exception 'Goods mapping, inventory fence or product is not postable' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('inventory-pool:' || tenant::text || ':' ||
                product::text || ':' || coalesce(variant::text,'-') || ':' || i.store_id::text,0));
            select * into e from public.inventory_valuation_events where company_id=tenant and store_id=i.store_id
                and product_id=product and variant_id is not distinct from variant order by pool_sequence desc limit 1;
            select id,quantity into stock_id,stock_qty from public.stock_balances where company_id=tenant
                and store_id=i.store_id and product_id=product and variant_id is not distinct from variant for update;
            if e.id is null or stock_id is null or e.after_quantity<>stock_qty or e.effective_date>i.invoice_date
               or qty>stock_qty then
                raise exception 'Reconciled opening and sufficient stock are required' using errcode='23514';
            end if;
            cost := case when qty=e.after_quantity then e.after_value else round(e.after_value*qty/e.after_quantity,2) end;
            if cost<=0 then raise exception 'A positive weighted-average issue cost is required' using errcode='23514'; end if;
            insert into public.test_goods_sales_authorizations(company_id,invoice_id,transaction_id)
                values(tenant,invoice,txid_current());
            update public.stock_balances set quantity=stock_qty-qty where id=stock_id;
            insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                quantity,notes,reference_type,reference_id)
                values(tenant,i.store_id,product,variant,'SALE',qty,'Test goods invoice','invoice',invoice)
                returning id into movement;
            request := gen_random_uuid();
            insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                operation,payload_hash,event_count,created_by)
                values(request,tenant,'test_goods_sale',invoice::text,'1','ISSUE',
                    md5(invoice::text||'|goods')||md5(invoice::text||'|valuation'),1,actor);
            insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,effective_date,
                kind,request_id,pool_sequence,previous_event_id,quantity,value,before_quantity,before_value,
                after_quantity,after_value,created_by)
                values(gen_random_uuid(),tenant,i.store_id,product,variant,i.invoice_date,'ISSUE',request,
                    e.pool_sequence+1,e.id,qty,cost,e.after_quantity,e.after_value,e.after_quantity-qty,e.after_value-cost,actor);
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,i.invoice_date,'Reviewed test goods invoice','test_goods_sale',invoice::text,
                    md5(invoice::text||'|goods')||md5(invoice::text||'|ledger'),actor) returning id into voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,1,m.receivable_account_id,i.total,0),
                      (tenant,voucher,2,m.revenue_account_id,0,i.total),
                      (tenant,voucher,3,m.cogs_account_id,cost,0),
                      (tenant,voucher,4,m.inventory_account_id,0,cost);
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            insert into public.test_goods_sales_links(company_id,invoice_id,mapping_id,movement_id,valuation_request_id,voucher_id,posted_by)
                values(tenant,invoice,mapping,movement,request,voucher,actor);
            delete from public.test_goods_sales_authorizations where company_id=tenant and transaction_id=txid_current();
            return query select invoice,movement,request,voucher,false;
        end $$;
        revoke all on function public.test_post_goods_sale(uuid,uuid,uuid) from public;
        grant execute on function public.test_post_goods_sale(uuid,uuid,uuid) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Goods sale evidence cannot be removed")
