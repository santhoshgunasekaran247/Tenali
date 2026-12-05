"""Post itemized goods sales with weighted-average COGS, output GST and a collectable receivable."""

from alembic import op

revision = "114_product_sale_ledger"
down_revision = "113_reconciled_store_close"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.product_sale_postings (
            company_id uuid not null,
            invoice_id uuid not null,
            request_hash text not null check(length(request_hash)=64),
            voucher_id uuid not null,
            cost_of_goods numeric(14,2) not null check(cost_of_goods>=0),
            created_at timestamptz not null default clock_timestamp(),
            primary key(company_id,invoice_id),
            unique(company_id,voucher_id),
            foreign key(invoice_id) references public.invoices(id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.product_sale_postings enable row level security;
        create policy product_sale_scope on public.product_sale_postings to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.product_sale_postings from public,tenali_runtime;
        grant select on public.product_sale_postings to tenali_runtime;
        create trigger product_sale_posting_immutable before update or delete
            on public.product_sale_postings for each row
            execute function public.test_inventory_receipt_link_immutable();

        create table public.product_sale_authorizations (
            company_id uuid not null,
            invoice_id uuid not null,
            transaction_id bigint not null,
            primary key(company_id,transaction_id)
        );
        revoke all on public.product_sale_authorizations from public,tenali_runtime;
        create function public.product_sale_authorized(tenant uuid) returns boolean
        language sql security definer set search_path=pg_catalog,public,pg_temp as $$
            select exists(select 1 from public.product_sale_authorizations
                where company_id=tenant and transaction_id=txid_current())
        $$;
        revoke all on function public.product_sale_authorized(uuid) from public,tenali_runtime;

        do $$ declare definition text; needle text; begin
            select pg_get_functiondef('public.test_inventory_writer_statement()'::regprocedure) into definition;
            needle := 'and not public.product_purchase_authorized(tenant) then';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory statement guard';
            end if;
            execute replace(definition,needle,
                'and not public.product_purchase_authorized(tenant) and not public.product_sale_authorized(tenant) then');
            select pg_get_functiondef('public.test_inventory_transfer_row_guard()'::regprocedure) into definition;
            needle := 'or public.product_purchase_authorized(tenant) then';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory row guard';
            end if;
            execute replace(definition,needle,
                'or public.product_purchase_authorized(tenant) or public.product_sale_authorized(tenant) then');
            select pg_get_functiondef('public.test_inventory_ledger_row()'::regprocedure) into definition;
            needle := 'or public.product_purchase_authorized(tenant)) and TG_TABLE_NAME';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory ledger guard';
            end if;
            execute replace(definition,needle,
                'or public.product_purchase_authorized(tenant) or public.product_sale_authorized(tenant)) and TG_TABLE_NAME');
        end $$;

        create function public.product_sale_return_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_TABLE_NAME='invoices' then
                if exists(select 1 from public.product_sale_postings
                    where company_id=OLD.company_id and invoice_id=OLD.id)
                   and (TG_OP='DELETE' or NEW.status is distinct from OLD.status) then
                    raise exception 'Ledger goods sales require a valued goods return, not invoice cancellation'
                        using errcode='23514';
                end if;
            elsif NEW.reversal_of is not null and exists(
                select 1 from public.product_sale_postings
                where company_id=NEW.company_id and voucher_id=NEW.reversal_of) then
                raise exception 'Ledger goods sales require a valued goods return, not a journal-only reversal'
                    using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger product_sale_return_guard before update or delete on public.invoices
            for each row execute function public.product_sale_return_guard();
        create trigger product_sale_return_guard before insert or update on public.gl_vouchers
            for each row execute function public.product_sale_return_guard();
    """)
    op.execute("""
        create function public.post_product_sale(
            tenant uuid, invoice uuid, mapping uuid, inventory uuid, cogs uuid, digest text
        ) returns table(voucher_id uuid,cost_of_goods numeric,replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; m public.sales_gst_mapping_reviews%rowtype;
                existing public.product_sale_postings%rowtype; item jsonb;
                base_sum numeric:=0; cgst_sum numeric:=0; sgst_sum numeric:=0; igst_sum numeric:=0;
                qty numeric; cost numeric; total_cost numeric:=0;
                product uuid; variant uuid; stock_id uuid; physical numeric;
                latest public.inventory_valuation_events%rowtype;
                request uuid; voucher uuid; actor uuid; n integer:=0; line_no integer;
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
            select * into existing from public.product_sale_postings
                where company_id=tenant and invoice_id=invoice;
            if found then
                if existing.request_hash is distinct from digest then
                    raise exception 'Sale request differs from original posting' using errcode='23505';
                end if;
                return query select existing.voucher_id,existing.cost_of_goods,true;
                return;
            end if;
            select * into m from public.sales_gst_mapping_reviews where company_id=tenant and id=mapping for share;
            select * into i from public.invoices where company_id=tenant and id=invoice for update;
            if m.id is null or i.id is null or not exists(select 1 from public.invoices x
                    where x.company_id=tenant and x.id=invoice
                      and x.xmin::text::bigint=mod(txid_current(),4294967296))
               or i.status<>'POSTED' or i.sales_gl_voucher_id is not null or i.invoice_date<>current_date
               or i.total is null or i.total<=0 or i.total<>i.subtotal+i.gst_total
               or i.amount_received<>0 or i.account_id is not null or nullif(i.payment_mode,'') is not null
               or i.collection_status<>'UNPAID' or digest !~ '^[0-9a-f]{64}$'
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                   and i.invoice_date between period_start and period_end)
               or exists(select 1 from public.sales_gl_policies where company_id=tenant and active)
               or exists(select 1 from public.test_sales_gst_links where company_id=tenant and invoice_id=invoice)
               or exists(select 1 from public.account_transactions where company_id=tenant
                   and source_type='invoice' and source_id=invoice)
               or exists(select 1 from public.stock_movements where company_id=tenant
                   and reference_type in ('invoice','invoice_cancellation') and reference_id=invoice)
               or (select count(*) from public.receivables r where r.company_id=tenant and r.invoice_id=invoice)<>1
               or not exists(select 1 from public.receivables r where r.company_id=tenant and r.invoice_id=invoice
                   and r.party_id=i.customer_party_id and r.amount_due=i.total and r.amount_received=0
                   and r.status='UNPAID' and not exists(select 1 from public.receivable_payments p
                       where p.company_id=tenant and p.receivable_id=r.id))
               or (select count(*) from public.posting_requests where company_id=tenant
                   and operation='invoice' and response->>'id'=invoice::text)<>1
               or not exists(select 1 from public.stores where company_id=tenant and id=i.store_id
                   and holds_stock and is_active)
               or jsonb_typeof(i.document_data->'lines') is distinct from 'array'
               or jsonb_array_length(i.document_data->'lines') not between 1 and 200 then
                raise exception 'A new current-day unpaid itemized goods invoice is required' using errcode='23514';
            end if;
            for item in select value from jsonb_array_elements(i.document_data->'lines') loop
                if jsonb_typeof(item)<>'object'
                   or coalesce(item->>'product_id','') !~ '^[0-9a-fA-F-]{36}$'
                   or (nullif(item->>'variant_id','') is not null and item->>'variant_id' !~ '^[0-9a-fA-F-]{36}$')
                   or coalesce(item->>'quantity','') !~ '^[0-9]{1,11}([.][0-9]{1,6})?$'
                   or coalesce(item->>'taxable','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or coalesce(item->>'cgst','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or coalesce(item->>'sgst','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or coalesce(item->>'igst','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or coalesce(item->>'total','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or (item->>'quantity')::numeric<=0
                   or (item->>'total')::numeric<>(item->>'taxable')::numeric+(item->>'cgst')::numeric
                       +(item->>'sgst')::numeric+(item->>'igst')::numeric then
                    raise exception 'Every goods line must have an exact product, quantity, value and GST'
                        using errcode='23514';
                end if;
                base_sum := base_sum+(item->>'taxable')::numeric;
                cgst_sum := cgst_sum+(item->>'cgst')::numeric;
                sgst_sum := sgst_sum+(item->>'sgst')::numeric;
                igst_sum := igst_sum+(item->>'igst')::numeric;
            end loop;
            if i.subtotal<>base_sum or i.gst_total<>cgst_sum+sgst_sum+igst_sum
               or i.subtotal<>(i.document_data->>'subtotal')::numeric
               or i.gst_total<>(i.document_data->>'gst_total')::numeric
               or i.total<>(i.document_data->>'total')::numeric then
                raise exception 'Goods sale and GST totals do not reconcile' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts where company_id=tenant and id in
                (m.receivable_account_id,m.revenue_account_id,m.cgst_account_id,m.sgst_account_id,
                 m.igst_account_id,inventory,cogs) order by id for share;
            if inventory is null or cogs is null
               or inventory in (m.receivable_account_id,m.revenue_account_id,cogs)
               or cogs in (m.receivable_account_id,m.revenue_account_id)
               or coalesce(inventory=any(array[m.cgst_account_id,m.sgst_account_id,m.igst_account_id]),false)
               or coalesce(cogs=any(array[m.cgst_account_id,m.sgst_account_id,m.igst_account_id]),false)
               or not exists(select 1 from public.test_inventory_writer_fences
                   where company_id=tenant and inventory_account_id=inventory)
               or not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=m.receivable_account_id and is_active and account_type='asset')
               or not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=m.revenue_account_id and is_active and account_type='income')
               or not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=inventory and is_active and account_type='asset')
               or not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=cogs and is_active and account_type='expense')
               or (cgst_sum>0 and not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=m.cgst_account_id and is_active and account_type='liability'))
               or (sgst_sum>0 and not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=m.sgst_account_id and is_active and account_type='liability'))
               or (igst_sum>0 and not exists(select 1 from public.gl_accounts where company_id=tenant
                   and id=m.igst_account_id and is_active and account_type='liability')) then
                raise exception 'Distinct active receivable, revenue, output GST, inventory and COGS accounts required'
                    using errcode='23514';
            end if;
            insert into public.product_sale_authorizations(company_id,invoice_id,transaction_id)
                values(tenant,invoice,txid_current());
            for item in select value from jsonb_array_elements(i.document_data->'lines') loop
                n := n+1;
                product := (item->>'product_id')::uuid;
                variant := nullif(item->>'variant_id','')::uuid;
                qty := (item->>'quantity')::numeric;
                perform 1 from public.products where company_id=tenant and id=product for share;
                if not exists(select 1 from public.products where company_id=tenant and id=product
                       and is_active and not is_draft)
                   or (variant is not null and not exists(select 1 from public.product_variants
                       where id=variant and product_id=product and is_active))
                   or (variant is null and exists(select 1 from public.product_variants
                       where product_id=product and is_active)) then
                    raise exception 'Active tenant product and variant required' using errcode='23514';
                end if;
                perform pg_advisory_xact_lock(hashtextextended('inventory-pool:'||tenant::text||':'||
                    product::text||':'||coalesce(variant::text,'-')||':'||i.store_id::text,0));
                select * into latest from public.inventory_valuation_events where company_id=tenant
                    and store_id=i.store_id and product_id=product and variant_id is not distinct from variant
                    order by pool_sequence desc limit 1;
                select id,stock_balances.quantity into stock_id,physical from public.stock_balances
                    where company_id=tenant and store_id=i.store_id and product_id=product
                      and variant_id is not distinct from variant for update;
                if latest.id is null or stock_id is null or latest.after_quantity<>physical
                   or latest.effective_date>i.invoice_date or qty>physical then
                    raise exception 'Reconciled valued stock is insufficient for this sale' using errcode='23514';
                end if;
                cost := case when qty=latest.after_quantity then latest.after_value
                             else round(latest.after_value*qty/latest.after_quantity,2) end;
                total_cost := total_cost+cost;
                update public.stock_balances set quantity=physical-qty where id=stock_id;
                insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                    quantity,notes,reference_type,reference_id)
                    values(tenant,i.store_id,product,variant,'SALE',qty,
                        'Ledger product sale line '||n::text,'invoice',invoice);
                request := gen_random_uuid();
                insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                    operation,payload_hash,event_count,created_by)
                    values(request,tenant,'product_sale',invoice::text,n::text,'ISSUE',digest,1,actor);
                insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                    effective_date,kind,request_id,pool_sequence,previous_event_id,quantity,value,
                    before_quantity,before_value,after_quantity,after_value,created_by)
                    values(gen_random_uuid(),tenant,i.store_id,product,variant,i.invoice_date,'ISSUE',request,
                        latest.pool_sequence+1,latest.id,qty,cost,latest.after_quantity,latest.after_value,
                        latest.after_quantity-qty,latest.after_value-cost,actor);
            end loop;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,i.invoice_date,'Product sale '||i.invoice_number,'product_sale',invoice::text,digest,actor)
                returning id into voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,1,m.receivable_account_id,i.total,0),
                      (tenant,voucher,2,m.revenue_account_id,0,i.subtotal);
            line_no := 2;
            if cgst_sum>0 then
                line_no := line_no+1;
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,line_no,m.cgst_account_id,0,cgst_sum);
            end if;
            if sgst_sum>0 then
                line_no := line_no+1;
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,line_no,m.sgst_account_id,0,sgst_sum);
            end if;
            if igst_sum>0 then
                line_no := line_no+1;
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,line_no,m.igst_account_id,0,igst_sum);
            end if;
            if total_cost>0 then
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,line_no+1,cogs,total_cost,0),
                          (tenant,voucher,line_no+2,inventory,0,total_cost);
            end if;
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            insert into public.test_sales_gst_links(company_id,invoice_id,voucher_id,mapping_id,reviewer_id)
                values(tenant,invoice,voucher,mapping,actor);
            insert into public.product_sale_postings(company_id,invoice_id,request_hash,voucher_id,cost_of_goods)
                values(tenant,invoice,digest,voucher,total_cost);
            delete from public.product_sale_authorizations where company_id=tenant and transaction_id=txid_current();
            return query select voucher,total_cost,false;
        end $$;
        revoke all on function public.post_product_sale(uuid,uuid,uuid,uuid,uuid,text) from public;
        grant execute on function public.post_product_sale(uuid,uuid,uuid,uuid,uuid,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Product sale, valuation and collection evidence must be retained")
