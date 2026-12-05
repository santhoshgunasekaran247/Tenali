"""Valued goods returns (credit notes) with a cash/bank refund for ledger product sales.

Ledger goods sales (114/117) cannot be cancelled or journal-reversed. ``post_product_sale_return`` records a
partial or full return of a fully collected sale as one atomic, idempotent posting:

* returned goods go back into the pool they were issued from at their original issue cost (RECEIPT);
* a credit-note voucher (``product_sale_return``) reverses revenue, output GST and the receivable, and moves
  the cost back from COGS to inventory;
* the customer is refunded from a mapped cash/bank account through the cash ledger (Dr receivable,
  Cr cash/bank), so the operational account balance and the ledger agree.

Return and refund vouchers and refund transactions cannot be reversed; a mistaken return is corrected by a
new sale.
"""

from alembic import op

revision = "120_product_sale_returns"
down_revision = "119_ledger_account_groups"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.product_sale_returns (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null,
            invoice_id uuid not null,
            request_key text not null check(length(request_key) between 8 and 120),
            request_hash text not null check(length(request_hash)=64),
            return_date date not null,
            stock_store_id uuid not null,
            lines jsonb not null check(jsonb_typeof(lines)='array'),
            subtotal numeric(14,2) not null check(subtotal>=0),
            gst_total numeric(14,2) not null check(gst_total>=0),
            total numeric(14,2) not null check(total>0),
            cost_of_goods numeric(14,2) not null check(cost_of_goods>=0),
            voucher_id uuid not null,
            refund_account_id uuid not null,
            refund_transaction_id uuid not null,
            refund_voucher_id uuid not null,
            reason text not null check(length(trim(reason)) between 3 and 500),
            created_by uuid,
            created_at timestamptz not null default clock_timestamp(),
            unique(company_id,request_key),
            check(total=subtotal+gst_total),
            foreign key(invoice_id) references public.invoices(id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id),
            foreign key(company_id,refund_voucher_id) references public.gl_vouchers(company_id,id)
        );
        create index product_sale_returns_invoice on public.product_sale_returns(company_id,invoice_id);
        alter table public.product_sale_returns enable row level security;
        create policy product_sale_returns_scope on public.product_sale_returns to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.product_sale_returns from public,tenali_runtime;
        grant select on public.product_sale_returns to tenali_runtime;
        create trigger product_sale_returns_immutable before update or delete
            on public.product_sale_returns for each row
            execute function public.test_inventory_receipt_link_immutable();

        create function public.product_sale_return_reversal_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_TABLE_NAME='gl_vouchers' then
                if NEW.reversal_of is not null and exists(select 1 from public.product_sale_returns r
                    where r.company_id=NEW.company_id and NEW.reversal_of in (r.voucher_id,r.refund_voucher_id)) then
                    raise exception 'Sales return and refund vouchers cannot be reversed' using errcode='23514';
                end if;
            elsif NEW.reversal_of_transaction_id is not null and exists(select 1 from public.product_sale_returns r
                where r.company_id=NEW.company_id and r.refund_transaction_id=NEW.reversal_of_transaction_id) then
                raise exception 'Sales return refunds cannot be reversed' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger product_sale_return_reversal_guard before insert on public.gl_vouchers
            for each row execute function public.product_sale_return_reversal_guard();
        create trigger product_sale_return_reversal_guard before insert on public.account_transactions
            for each row execute function public.product_sale_return_reversal_guard();

        create function public.post_product_sale_return(
            tenant uuid, invoice uuid, return_lines jsonb, refund_account uuid, reason text,
            request_key text, digest text
        ) returns table(return_id uuid, voucher_id uuid, refund_transaction_id uuid, total numeric,
                        cost_of_goods numeric, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; m public.sales_gst_mapping_reviews%rowtype;
                existing public.product_sale_returns%rowtype; sale public.product_sale_postings%rowtype;
                item jsonb; req jsonb; line_no integer; qty numeric; sold numeric; done_qty numeric;
                r_taxable numeric; r_cgst numeric; r_sgst numeric; r_igst numeric; r_cost numeric;
                d_taxable numeric; d_cgst numeric; d_sgst numeric; d_igst numeric; d_cost numeric;
                issue public.inventory_valuation_events%rowtype; latest public.inventory_valuation_events%rowtype;
                stock_id uuid; physical numeric; stock_store uuid; inventory uuid; cogs uuid;
                base_sum numeric:=0; cgst_sum numeric:=0; sgst_sum numeric:=0; igst_sum numeric:=0; cost_sum numeric:=0;
                stored jsonb:='[]'::jsonb; posting uuid; request uuid; voucher uuid; refund_voucher uuid; tx uuid;
                cash_ledger uuid; refund_type text; actor uuid; n integer:=0; seen integer[]:='{}';
        begin
            actor := nullif(current_setting('app.actor_user_id',true),'')::uuid;
            if public.ledger_accountant_authorized(tenant) is distinct from true
               or current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Current tenant accountant and READ COMMITTED required' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:'||tenant::text,0));
            if not exists(select 1 from public.service_gl_policy_test_allowlist where company_id=tenant) then
                raise exception 'Allowlisted workspace required' using errcode='42501';
            end if;
            select * into existing from public.product_sale_returns
                where company_id=tenant and product_sale_returns.request_key=post_product_sale_return.request_key;
            if found then
                if existing.request_hash is distinct from digest then
                    raise exception 'Return request differs from original posting' using errcode='23505';
                end if;
                return query select existing.id,existing.voucher_id,existing.refund_transaction_id,
                    existing.total,existing.cost_of_goods,true;
                return;
            end if;
            select * into sale from public.product_sale_postings where company_id=tenant and invoice_id=invoice;
            select * into i from public.invoices where company_id=tenant and id=invoice for update;
            select * into m from public.sales_gst_mapping_reviews where company_id=tenant and id=(
                select mapping_id from public.test_sales_gst_links where company_id=tenant and invoice_id=invoice);
            if sale.invoice_id is null or i.id is null or m.id is null or digest !~ '^[0-9a-f]{64}$'
               or i.status<>'POSTED' or i.amount_received<>i.total
               or length(trim(coalesce(reason,''))) not between 3 and 500
               or jsonb_typeof(return_lines) is distinct from 'array'
               or jsonb_array_length(return_lines) not between 1 and 200
               or not exists(select 1 from public.receivables r where r.company_id=tenant and r.invoice_id=invoice
                   and r.status='SETTLED' and r.amount_received=r.amount_due)
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                   and current_date between period_start and period_end) then
                raise exception 'Only a fully collected ledger goods sale can be returned in an open period'
                    using errcode='23514';
            end if;
            select l.account_id into inventory from public.gl_lines l
                join public.test_inventory_writer_fences f on f.company_id=l.company_id and f.inventory_account_id=l.account_id
                where l.company_id=tenant and l.voucher_id=sale.voucher_id and l.credit>0 limit 1;
            select l.account_id into cogs from public.gl_lines l join public.gl_accounts a
                on a.company_id=l.company_id and a.id=l.account_id
                where l.company_id=tenant and l.voucher_id=sale.voucher_id and l.debit>0 and a.account_type='expense' limit 1;
            select g.id, a.account_type into cash_ledger, refund_type from public.accounts a
                join public.cash_gl_mappings c on c.company_id=a.company_id and c.account_id=a.id
                join public.gl_accounts g on g.company_id=c.company_id and g.id=c.ledger_account_id
                where a.company_id=tenant and a.id=refund_account and a.is_active and a.party_id is null
                  and a.account_type in ('cash','bank') and a.opening_balance=0
                  and g.is_active and g.account_type='asset';
            if cash_ledger is null or not exists(select 1 from public.companies where id=tenant and cash_gl_active) then
                raise exception 'Refund needs an active cash or bank account mapped in the cash ledger' using errcode='23514';
            end if;
            posting := gen_random_uuid();
            insert into public.inventory_adjustment_authorizations(company_id,transaction_id)
                values(tenant,txid_current()) on conflict do nothing;
            for req in select value from jsonb_array_elements(return_lines) loop
                n := n+1;
                if jsonb_typeof(req)<>'object' or coalesce(req->>'line','') !~ '^[0-9]{1,3}$'
                   or coalesce(req->>'quantity','') !~ '^[0-9]{1,11}([.][0-9]{1,6})?$'
                   or (req->>'quantity')::numeric<=0 then
                    raise exception 'Each returned line needs a sale line number and quantity' using errcode='23514';
                end if;
                line_no := (req->>'line')::integer;
                qty := (req->>'quantity')::numeric;
                item := i.document_data->'lines'->(line_no-1);
                if line_no<1 or item is null or nullif(item->>'product_id','') is null or line_no=any(seen) then
                    raise exception 'Returned lines must be distinct goods lines of the sale' using errcode='23514';
                end if;
                seen := seen||line_no;
                sold := (item->>'quantity')::numeric;
                select coalesce(sum((x->>'quantity')::numeric),0), coalesce(sum((x->>'taxable')::numeric),0),
                       coalesce(sum((x->>'cgst')::numeric),0), coalesce(sum((x->>'sgst')::numeric),0),
                       coalesce(sum((x->>'igst')::numeric),0), coalesce(sum((x->>'cost')::numeric),0)
                  into done_qty,d_taxable,d_cgst,d_sgst,d_igst,d_cost
                  from public.product_sale_returns r, jsonb_array_elements(r.lines) x
                  where r.company_id=tenant and r.invoice_id=invoice and (x->>'line')::integer=line_no;
                if qty>sold-done_qty then
                    raise exception 'Return quantity exceeds the quantity still returnable' using errcode='23514';
                end if;
                select e.* into issue from public.inventory_valuation_events e
                    join public.inventory_valuation_requests q on q.company_id=e.company_id and q.id=e.request_id
                    where e.company_id=tenant and q.source_type='product_sale' and q.source_id=invoice::text
                      and q.source_line=line_no::text and e.kind='ISSUE';
                if issue.id is null then
                    raise exception 'Original valued issue for the sale line was not found' using errcode='23514';
                end if;
                if qty=sold-done_qty then
                    r_taxable := (item->>'taxable')::numeric-d_taxable; r_cgst := (item->>'cgst')::numeric-d_cgst;
                    r_sgst := (item->>'sgst')::numeric-d_sgst; r_igst := (item->>'igst')::numeric-d_igst;
                    r_cost := issue.value-d_cost;
                else
                    r_taxable := round((item->>'taxable')::numeric*qty/sold,2);
                    r_cgst := round((item->>'cgst')::numeric*qty/sold,2);
                    r_sgst := round((item->>'sgst')::numeric*qty/sold,2);
                    r_igst := round((item->>'igst')::numeric*qty/sold,2);
                    r_cost := round(issue.value*qty/sold,2);
                end if;
                stock_store := issue.store_id;
                perform pg_advisory_xact_lock(hashtextextended('inventory-pool:'||tenant::text||':'||
                    issue.product_id::text||':'||coalesce(issue.variant_id::text,'-')||':'||stock_store::text,0));
                select * into latest from public.inventory_valuation_events where company_id=tenant
                    and store_id=stock_store and product_id=issue.product_id
                    and variant_id is not distinct from issue.variant_id
                    order by pool_sequence desc limit 1;
                select id,stock_balances.quantity into stock_id,physical from public.stock_balances
                    where company_id=tenant and store_id=stock_store and product_id=issue.product_id
                      and variant_id is not distinct from issue.variant_id for update;
                if latest.id is null or stock_id is null or latest.after_quantity<>physical
                   or latest.effective_date>current_date then
                    raise exception 'The stock pool must be reconciled before goods can be returned' using errcode='23514';
                end if;
                update public.stock_balances set quantity=physical+qty where id=stock_id;
                insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                    quantity,notes,reference_type,reference_id)
                    values(tenant,stock_store,issue.product_id,issue.variant_id,'ADJUSTMENT_IN',qty,
                        'Sales return of '||i.invoice_number||' line '||line_no::text,'sale_return',posting);
                request := gen_random_uuid();
                insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                    operation,payload_hash,event_count,created_by)
                    values(request,tenant,'product_sale_return',posting::text,line_no::text,'RECEIPT',digest,1,actor);
                insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                    effective_date,kind,request_id,pool_sequence,previous_event_id,quantity,value,
                    before_quantity,before_value,after_quantity,after_value,created_by)
                    values(gen_random_uuid(),tenant,stock_store,issue.product_id,issue.variant_id,current_date,
                        'RECEIPT',request,latest.pool_sequence+1,latest.id,qty,r_cost,latest.after_quantity,
                        latest.after_value,latest.after_quantity+qty,latest.after_value+r_cost,actor);
                base_sum := base_sum+r_taxable; cgst_sum := cgst_sum+r_cgst; sgst_sum := sgst_sum+r_sgst;
                igst_sum := igst_sum+r_igst; cost_sum := cost_sum+r_cost;
                stored := stored||jsonb_build_object('line',line_no,'product_id',issue.product_id,
                    'variant_id',issue.variant_id,'name',coalesce(item->>'description',item->>'name'),'quantity',qty,'taxable',r_taxable,
                    'cgst',r_cgst,'sgst',r_sgst,'igst',r_igst,'total',r_taxable+r_cgst+r_sgst+r_igst,'cost',r_cost);
            end loop;
            if base_sum+cgst_sum+sgst_sum+igst_sum<=0 or (cost_sum>0 and (inventory is null or cogs is null)) then
                raise exception 'Return value must be positive and use the sale ledgers' using errcode='23514';
            end if;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,current_date,'Sales return '||i.invoice_number||': '||trim(reason),
                    'product_sale_return',posting::text,digest,actor) returning id into voucher;
            n := 0;
            if base_sum>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,m.revenue_account_id,base_sum,0); end if;
            if cgst_sum>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,m.cgst_account_id,cgst_sum,0); end if;
            if sgst_sum>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,m.sgst_account_id,sgst_sum,0); end if;
            if igst_sum>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,m.igst_account_id,igst_sum,0); end if;
            n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,m.receivable_account_id,0,base_sum+cgst_sum+sgst_sum+igst_sum);
            if cost_sum>0 then
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,n+1,inventory,cost_sum,0),(tenant,voucher,n+2,cogs,0,cost_sum);
            end if;
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;

            tx := gen_random_uuid();
            insert into public.account_transactions(id,company_id,from_account_id,to_account_id,amount,payment_mode,
                category,description,transaction_date,store_id)
                values(tx,tenant,refund_account,null,base_sum+cgst_sum+sgst_sum+igst_sum,
                    case when refund_type='cash' then 'cash' else 'bank' end,'sales_refund',
                    'Refund for sales return of '||i.invoice_number,current_date,i.store_id);
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,current_date,'Refund for sales return of '||i.invoice_number,'account_transaction',
                    tx::text,digest,actor) returning id into refund_voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,refund_voucher,1,m.receivable_account_id,base_sum+cgst_sum+sgst_sum+igst_sum,0),
                      (tenant,refund_voucher,2,cash_ledger,0,base_sum+cgst_sum+sgst_sum+igst_sum);
            update public.gl_vouchers set posted=true where company_id=tenant and id=refund_voucher;
            update public.account_transactions set cash_gl_voucher_id=refund_voucher where company_id=tenant and id=tx;

            insert into public.product_sale_returns(id,company_id,invoice_id,request_key,request_hash,return_date,
                stock_store_id,lines,subtotal,gst_total,total,cost_of_goods,voucher_id,refund_account_id,
                refund_transaction_id,refund_voucher_id,reason,created_by)
                values(posting,tenant,invoice,post_product_sale_return.request_key,digest,current_date,stock_store,
                    stored,base_sum,cgst_sum+sgst_sum+igst_sum,base_sum+cgst_sum+sgst_sum+igst_sum,cost_sum,voucher,
                    refund_account,tx,refund_voucher,trim(reason),actor);
            delete from public.inventory_adjustment_authorizations where company_id=tenant and transaction_id=txid_current();
            return query select posting,voucher,tx,base_sum+cgst_sum+sgst_sum+igst_sum,cost_sum,false;
        end $$;
        revoke all on function public.post_product_sale_return(uuid,uuid,jsonb,uuid,text,text,text) from public;
        grant execute on function public.post_product_sale_return(uuid,uuid,jsonb,uuid,text,text,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Sales return, valuation and refund evidence must be retained")
