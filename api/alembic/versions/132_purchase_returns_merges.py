"""Goods returned to the supplier, books-on draft merges, and screens for returns and stock write-offs.

* ``post_product_purchase_return`` records a partial or full return of goods from a fully paid ledger goods bill
  as one atomic, idempotent posting:

  - the goods leave the bill's store at the pool's moving-average cost (ISSUE);
  - a debit-note voucher (``product_purchase_return``) debits the supplier payable for the bill value of the
    returned goods and credits inventory and, when input GST was claimed, the input GST ledgers. Any gap between
    the bill price and the average cost goes to the cost-of-goods ledger;
  - the supplier's refund comes into a mapped cash/bank account (Dr cash/bank, Cr supplier payable).

* ``merge_draft_product_stock`` moves a draft product's valued stock into the product it duplicates: each store
  pool is issued in full from the draft and received at the same value into the target, so the inventory ledger
  is unchanged. The draft stays as an inactive record because posted bills and stock history refer to it;
  ``product_stock_merges`` remembers where its stock went, so a later return of that bill takes the goods from
  the target product.

* Two new menu screens: Purchase Returns and Stock Write-offs.
"""

from alembic import op

revision = "132_purchase_returns_merges"
down_revision = "131_ledger_posting_savepoints"
branch_labels = None
depends_on = None

SEED_NEEDLE = "('accountant','sales_returns',True,True,True,True)"
SEED_EXTRA = ("('accountant','purchase_returns',True,True,True,True),"
              "('accountant','stock_writeoffs',True,True,True,True),"
              "('purchase','purchase_returns',True,True,False,False)")


def upgrade():
    op.execute("""
        create table public.product_purchase_returns (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null,
            purchase_id uuid not null,
            request_key text not null check(length(request_key) between 8 and 120),
            request_hash text not null check(length(request_hash)=64),
            return_date date not null,
            store_id uuid not null,
            lines jsonb not null check(jsonb_typeof(lines)='array'),
            subtotal numeric(14,2) not null check(subtotal>=0),
            gst_total numeric(14,2) not null check(gst_total>=0),
            total numeric(14,2) not null check(total>0),
            stock_value numeric(14,2) not null check(stock_value>=0),
            price_difference numeric(14,2) not null,
            voucher_id uuid not null,
            refund_account_id uuid not null,
            refund_transaction_id uuid not null,
            refund_voucher_id uuid not null,
            reason text not null check(length(trim(reason)) between 3 and 500),
            created_by uuid,
            created_at timestamptz not null default clock_timestamp(),
            unique(company_id,request_key),
            check(total=subtotal+gst_total),
            foreign key(company_id,purchase_id) references public.purchases(company_id,id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id),
            foreign key(company_id,refund_voucher_id) references public.gl_vouchers(company_id,id)
        );
        create index product_purchase_returns_purchase on public.product_purchase_returns(company_id,purchase_id);
        alter table public.product_purchase_returns enable row level security;
        create policy product_purchase_returns_scope on public.product_purchase_returns to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.product_purchase_returns from public,tenali_runtime;
        grant select on public.product_purchase_returns to tenali_runtime;
        create trigger product_purchase_returns_immutable before update or delete
            on public.product_purchase_returns for each row
            execute function public.test_inventory_receipt_link_immutable();

        create table public.product_stock_merges (
            id uuid primary key,
            company_id uuid not null,
            draft_product_id uuid not null,
            target_product_id uuid not null,
            target_variant_id uuid references public.product_variants(id),
            pools jsonb not null check(jsonb_typeof(pools)='array'),
            created_by uuid,
            created_at timestamptz not null default clock_timestamp(),
            unique(company_id,draft_product_id),
            check(draft_product_id<>target_product_id),
            foreign key(company_id,draft_product_id) references public.products(company_id,id),
            foreign key(company_id,target_product_id) references public.products(company_id,id)
        );
        alter table public.product_stock_merges enable row level security;
        create policy product_stock_merges_scope on public.product_stock_merges to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.product_stock_merges from public,tenali_runtime;
        grant select on public.product_stock_merges to tenali_runtime;
        create trigger product_stock_merges_immutable before update or delete
            on public.product_stock_merges for each row
            execute function public.test_inventory_receipt_link_immutable();

        create function public.product_purchase_return_reversal_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_TABLE_NAME='gl_vouchers' then
                if NEW.reversal_of is not null and exists(select 1 from public.product_purchase_returns r
                    where r.company_id=NEW.company_id and NEW.reversal_of in (r.voucher_id,r.refund_voucher_id)) then
                    raise exception 'Purchase return and supplier refund vouchers cannot be reversed' using errcode='23514';
                end if;
            elsif NEW.reversal_of_transaction_id is not null and exists(select 1 from public.product_purchase_returns r
                where r.company_id=NEW.company_id and r.refund_transaction_id=NEW.reversal_of_transaction_id) then
                raise exception 'Supplier refunds for purchase returns cannot be reversed' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger product_purchase_return_reversal_guard before insert on public.gl_vouchers
            for each row execute function public.product_purchase_return_reversal_guard();
        create trigger product_purchase_return_reversal_guard before insert on public.account_transactions
            for each row execute function public.product_purchase_return_reversal_guard();
    """)
    op.execute("""
        create function public.post_product_purchase_return(
            tenant uuid, purchase uuid, return_lines jsonb, refund_account uuid, price_ledger uuid, reason text,
            request_key text, digest text
        ) returns table(return_id uuid, voucher_id uuid, refund_transaction_id uuid, total numeric,
                        stock_value numeric, price_difference numeric, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare p public.purchases%rowtype; link public.test_purchase_gst_links%rowtype;
                existing public.product_purchase_returns%rowtype; treatment text;
                bill_cgst numeric; bill_sgst numeric; bill_igst numeric;
                item jsonb; req jsonb; line_no integer; qty numeric; bought numeric; done_qty numeric;
                d_taxable numeric; d_gst numeric; r_taxable numeric; r_gst numeric;
                r_cgst numeric; r_sgst numeric; r_igst numeric; r_cost numeric; r_bill numeric; gap numeric;
                product uuid; variant uuid; merged public.product_stock_merges%rowtype;
                latest public.inventory_valuation_events%rowtype; stock_id uuid; physical numeric;
                base_sum numeric:=0; gst_sum numeric:=0; cgst_sum numeric:=0; sgst_sum numeric:=0; igst_sum numeric:=0;
                cost_sum numeric:=0; bill_sum numeric:=0; amount numeric; difference numeric;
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
            select * into existing from public.product_purchase_returns
                where company_id=tenant and product_purchase_returns.request_key=post_product_purchase_return.request_key;
            if found then
                if existing.request_hash is distinct from digest then
                    raise exception 'Return request differs from original posting' using errcode='23505';
                end if;
                return query select existing.id,existing.voucher_id,existing.refund_transaction_id,
                    existing.total,existing.stock_value,existing.price_difference,true;
                return;
            end if;
            select * into p from public.purchases where company_id=tenant and id=purchase for update;
            select * into link from public.test_purchase_gst_links where company_id=tenant and purchase_id=purchase;
            if p.id is null or link.purchase_id is null or digest !~ '^[0-9a-f]{64}$'
               or not exists(select 1 from public.product_purchase_postings where company_id=tenant and purchase_id=purchase)
               or p.status<>'POSTED' or p.amount_paid<>p.total
               or length(trim(coalesce(reason,''))) not between 3 and 500
               or jsonb_typeof(return_lines) is distinct from 'array'
               or jsonb_array_length(return_lines) not between 1 and 200
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                   and current_date between period_start and period_end) then
                raise exception 'Only a fully paid goods bill can be returned, in an open period' using errcode='23514';
            end if;
            treatment := coalesce(p.gst_review->>'treatment','nonrecoverable_cost');
            bill_cgst := coalesce(nullif(p.gst_review->>'cgst',''),'0')::numeric;
            bill_sgst := coalesce(nullif(p.gst_review->>'sgst',''),'0')::numeric;
            bill_igst := coalesce(nullif(p.gst_review->>'igst',''),'0')::numeric;
            select g.id, a.account_type into cash_ledger, refund_type from public.accounts a
                join public.cash_gl_mappings c on c.company_id=a.company_id and c.account_id=a.id
                join public.gl_accounts g on g.company_id=c.company_id and g.id=c.ledger_account_id
                where a.company_id=tenant and a.id=refund_account and a.is_active and a.party_id is null
                  and a.account_type in ('cash','bank') and a.opening_balance=0
                  and g.is_active and g.account_type='asset';
            if cash_ledger is null or not exists(select 1 from public.companies where id=tenant and cash_gl_active) then
                raise exception 'The refund needs an active cash or bank account mapped in the cash ledger' using errcode='23514';
            end if;
            posting := gen_random_uuid();
            insert into public.inventory_adjustment_authorizations(company_id,transaction_id)
                values(tenant,txid_current()) on conflict do nothing;
            for req in select value from jsonb_array_elements(return_lines) loop
                if jsonb_typeof(req)<>'object' or coalesce(req->>'line','') !~ '^[0-9]{1,3}$'
                   or coalesce(req->>'quantity','') !~ '^[0-9]{1,11}([.][0-9]{1,3})?$'
                   or (req->>'quantity')::numeric<=0 then
                    raise exception 'Each returned line needs a bill line number and quantity' using errcode='23514';
                end if;
                line_no := (req->>'line')::integer;
                qty := (req->>'quantity')::numeric;
                item := p.line_items->(line_no-1);
                if line_no<1 or item is null or nullif(item->>'product_id','') is null or line_no=any(seen) then
                    raise exception 'Returned lines must be distinct goods lines of the bill' using errcode='23514';
                end if;
                seen := seen||line_no;
                bought := (item->>'quantity')::numeric;
                select coalesce(sum((x->>'quantity')::numeric),0), coalesce(sum((x->>'taxable')::numeric),0),
                       coalesce(sum((x->>'gst')::numeric),0)
                  into done_qty,d_taxable,d_gst
                  from public.product_purchase_returns r, jsonb_array_elements(r.lines) x
                  where r.company_id=tenant and r.purchase_id=purchase and (x->>'line')::integer=line_no;
                if qty>bought-done_qty then
                    raise exception 'Return quantity is more than is left on this bill line' using errcode='23514';
                end if;
                if qty=bought-done_qty then
                    r_taxable := (item->>'taxable')::numeric-d_taxable;
                    r_gst := (item->>'gst_amount')::numeric-d_gst;
                else
                    r_taxable := round((item->>'taxable')::numeric*qty/bought,2);
                    r_gst := round((item->>'gst_amount')::numeric*qty/bought,2);
                end if;
                r_cgst := 0; r_sgst := 0; r_igst := 0;
                if r_gst>0 and p.gst_total>0 then
                    r_cgst := round(r_gst*bill_cgst/p.gst_total,2);
                    r_sgst := round(r_gst*bill_sgst/p.gst_total,2);
                    r_igst := round(r_gst*bill_igst/p.gst_total,2);
                    gap := r_gst-r_cgst-r_sgst-r_igst;
                    if bill_igst>0 then r_igst := r_igst+gap;
                    elsif bill_sgst>0 then r_sgst := r_sgst+gap;
                    else r_cgst := r_cgst+gap; end if;
                end if;
                r_bill := r_taxable+case when treatment='nonrecoverable_cost' then r_gst else 0 end;
                product := (item->>'product_id')::uuid;
                variant := nullif(item->>'variant_id','')::uuid;
                select * into merged from public.product_stock_merges where company_id=tenant and draft_product_id=product;
                if merged.id is not null then
                    product := merged.target_product_id; variant := merged.target_variant_id;
                end if;
                perform pg_advisory_xact_lock(hashtextextended('inventory-pool:'||tenant::text||':'||
                    product::text||':'||coalesce(variant::text,'-')||':'||p.store_id::text,0));
                select * into latest from public.inventory_valuation_events where company_id=tenant
                    and store_id=p.store_id and product_id=product and variant_id is not distinct from variant
                    order by pool_sequence desc limit 1;
                select id,stock_balances.quantity into stock_id,physical from public.stock_balances
                    where company_id=tenant and store_id=p.store_id and product_id=product
                      and variant_id is not distinct from variant for update;
                if latest.id is null or stock_id is null or latest.after_quantity<>physical
                   or latest.effective_date>current_date then
                    raise exception 'The stock and its value must match before goods can be returned' using errcode='23514';
                end if;
                if qty>physical then
                    raise exception 'Not enough of this item is left at the bill''s store to return' using errcode='23514';
                end if;
                r_cost := case when qty=latest.after_quantity then latest.after_value
                               else round(latest.after_value*qty/latest.after_quantity,2) end;
                update public.stock_balances set quantity=physical-qty where id=stock_id;
                insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                    quantity,notes,reference_type,reference_id)
                    values(tenant,p.store_id,product,variant,'ADJUSTMENT_OUT',qty,
                        'Returned to supplier from bill '||coalesce(p.bill_number,p.id::text)||' line '||line_no::text,
                        'purchase_return',posting);
                request := gen_random_uuid();
                insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                    operation,payload_hash,event_count,created_by)
                    values(request,tenant,'product_purchase_return',posting::text,line_no::text,'ISSUE',digest,1,actor);
                insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                    effective_date,kind,request_id,pool_sequence,previous_event_id,quantity,value,
                    before_quantity,before_value,after_quantity,after_value,created_by)
                    values(gen_random_uuid(),tenant,p.store_id,product,variant,current_date,'ISSUE',request,
                        latest.pool_sequence+1,latest.id,qty,r_cost,latest.after_quantity,latest.after_value,
                        latest.after_quantity-qty,latest.after_value-r_cost,actor);
                base_sum := base_sum+r_taxable; gst_sum := gst_sum+r_gst;
                cgst_sum := cgst_sum+r_cgst; sgst_sum := sgst_sum+r_sgst; igst_sum := igst_sum+r_igst;
                cost_sum := cost_sum+r_cost; bill_sum := bill_sum+r_bill;
                stored := stored||jsonb_build_object('line',line_no,'product_id',item->>'product_id',
                    'stock_product_id',product,'variant_id',variant,
                    'name',coalesce(item->>'description',item->>'name'),'quantity',qty,'taxable',r_taxable,
                    'gst',r_gst,'cgst',r_cgst,'sgst',r_sgst,'igst',r_igst,'total',r_taxable+r_gst,
                    'stock_value',r_cost);
            end loop;
            amount := base_sum+gst_sum;
            difference := bill_sum-cost_sum;
            if amount<=0 then
                raise exception 'The returned goods must have a value' using errcode='23514';
            end if;
            if difference<>0 and (price_ledger is null or not exists(select 1 from public.gl_accounts
                    where company_id=tenant and id=price_ledger and is_active and account_type='expense')) then
                raise exception 'An active cost-of-goods ledger is needed for the price difference' using errcode='23514';
            end if;
            if treatment='recoverable_input_tax' and ((cgst_sum>0 and link.cgst_account_id is null)
                    or (sgst_sum>0 and link.sgst_account_id is null) or (igst_sum>0 and link.igst_account_id is null)) then
                raise exception 'The bill''s input GST ledgers are missing' using errcode='23514';
            end if;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,current_date,'Purchase return '||coalesce(p.bill_number,p.id::text)||': '||trim(reason),
                    'product_purchase_return',posting::text,digest,actor) returning id into voucher;
            n := 1;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,link.payable_account_id,amount,0);
            if cost_sum>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,link.expense_account_id,0,cost_sum); end if;
            if treatment='recoverable_input_tax' then
                if cgst_sum>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,n,link.cgst_account_id,0,cgst_sum); end if;
                if sgst_sum>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,n,link.sgst_account_id,0,sgst_sum); end if;
                if igst_sum>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,n,link.igst_account_id,0,igst_sum); end if;
            end if;
            if difference>0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,price_ledger,0,difference);
            elsif difference<0 then n:=n+1; insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,n,price_ledger,-difference,0); end if;
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;

            tx := gen_random_uuid();
            insert into public.account_transactions(id,company_id,from_account_id,to_account_id,amount,payment_mode,
                category,description,transaction_date,store_id)
                values(tx,tenant,null,refund_account,amount,
                    case when refund_type='cash' then 'cash' else 'bank' end,'purchase_refund',
                    'Supplier refund for return on bill '||coalesce(p.bill_number,p.id::text),current_date,p.store_id);
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,current_date,'Supplier refund for return on bill '||coalesce(p.bill_number,p.id::text),
                    'account_transaction',tx::text,digest,actor) returning id into refund_voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,refund_voucher,1,cash_ledger,amount,0),
                      (tenant,refund_voucher,2,link.payable_account_id,0,amount);
            update public.gl_vouchers set posted=true where company_id=tenant and id=refund_voucher;
            update public.account_transactions set cash_gl_voucher_id=refund_voucher where company_id=tenant and id=tx;

            insert into public.product_purchase_returns(id,company_id,purchase_id,request_key,request_hash,return_date,
                store_id,lines,subtotal,gst_total,total,stock_value,price_difference,voucher_id,refund_account_id,
                refund_transaction_id,refund_voucher_id,reason,created_by)
                values(posting,tenant,purchase,post_product_purchase_return.request_key,digest,current_date,p.store_id,
                    stored,base_sum,gst_sum,amount,cost_sum,difference,voucher,refund_account,tx,refund_voucher,
                    trim(reason),actor);
            delete from public.inventory_adjustment_authorizations where company_id=tenant and transaction_id=txid_current();
            return query select posting,voucher,tx,amount,cost_sum,difference,false;
        end $$;
        revoke all on function public.post_product_purchase_return(uuid,uuid,jsonb,uuid,uuid,text,text,text) from public;
        grant execute on function public.post_product_purchase_return(uuid,uuid,jsonb,uuid,uuid,text,text,text)
            to tenali_runtime;
    """)
    op.execute("""
        create function public.merge_draft_product_stock(tenant uuid, draft uuid, target uuid, variant uuid)
        returns table(merge_id uuid, quantity numeric, value numeric)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare actor uuid; merge uuid; store uuid; d_latest public.inventory_valuation_events%rowtype;
                t_latest public.inventory_valuation_events%rowtype; d_stock uuid; d_qty numeric;
                t_stock uuid; t_qty numeric; request uuid; pools jsonb:='[]'::jsonb;
                total_qty numeric:=0; total_value numeric:=0;
        begin
            actor := nullif(current_setting('app.actor_user_id',true),'')::uuid;
            if public.ledger_accountant_authorized(tenant) is distinct from true
               or current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Current tenant owner or admin and READ COMMITTED required' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:'||tenant::text,0));
            perform 1 from public.products where company_id=tenant and id in (draft,target) order by id for update;
            if draft=target
               or not exists(select 1 from public.products where company_id=tenant and id=draft and is_draft)
               or not exists(select 1 from public.products where company_id=tenant and id=target and is_active)
               or exists(select 1 from public.product_variants where product_id=draft)
               or (variant is not null and not exists(select 1 from public.product_variants
                   where id=variant and product_id=target and is_active))
               or (variant is null and exists(select 1 from public.product_variants
                   where product_id=target and is_active))
               or exists(select 1 from public.product_stock_merges where company_id=tenant and draft_product_id=draft)
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                   and current_date between period_start and period_end) then
                raise exception 'An unmerged draft and an active target product are required in an open period'
                    using errcode='23514';
            end if;
            merge := gen_random_uuid();
            insert into public.inventory_adjustment_authorizations(company_id,transaction_id)
                values(tenant,txid_current()) on conflict do nothing;
            for store in select s from (
                    select store_id as s from public.stock_balances where company_id=tenant and product_id=draft
                    union select store_id from public.inventory_valuation_events where company_id=tenant and product_id=draft
                ) pools_to_move order by s loop
                perform pg_advisory_xact_lock(hashtextextended('inventory-pool:'||tenant::text||':'||
                    draft::text||':-:'||store::text,0));
                perform pg_advisory_xact_lock(hashtextextended('inventory-pool:'||tenant::text||':'||
                    target::text||':'||coalesce(variant::text,'-')||':'||store::text,0));
                select * into d_latest from public.inventory_valuation_events where company_id=tenant
                    and store_id=store and product_id=draft and variant_id is null order by pool_sequence desc limit 1;
                select id,stock_balances.quantity into d_stock,d_qty from public.stock_balances
                    where company_id=tenant and store_id=store and product_id=draft and variant_id is null for update;
                d_qty := coalesce(d_qty,0);
                if d_qty=0 and coalesce(d_latest.after_quantity,0)=0 then
                    continue;
                end if;
                if d_latest.id is null or d_stock is null or d_latest.after_quantity<>d_qty
                   or d_latest.effective_date>current_date then
                    raise exception 'The draft''s stock and its value do not match at a store' using errcode='23514';
                end if;
                update public.stock_balances set quantity=0 where id=d_stock;
                insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                    quantity,notes,reference_type,reference_id)
                    values(tenant,store,draft,null,'ADJUSTMENT_OUT',d_qty,'Merged into another product',
                        'product_merge',merge);
                request := gen_random_uuid();
                insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                    operation,payload_hash,event_count,created_by)
                    values(request,tenant,'product_merge_out',merge::text,store::text,'ISSUE',
                        encode(sha256(convert_to(merge::text||store::text||'out','UTF8')),'hex'),1,actor);
                insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                    effective_date,kind,request_id,pool_sequence,previous_event_id,quantity,value,
                    before_quantity,before_value,after_quantity,after_value,created_by)
                    values(gen_random_uuid(),tenant,store,draft,null,current_date,'ISSUE',request,
                        d_latest.pool_sequence+1,d_latest.id,d_qty,d_latest.after_value,
                        d_latest.after_quantity,d_latest.after_value,0,0,actor);

                select * into t_latest from public.inventory_valuation_events where company_id=tenant
                    and store_id=store and product_id=target and variant_id is not distinct from variant
                    order by pool_sequence desc limit 1;
                select id,stock_balances.quantity into t_stock,t_qty from public.stock_balances
                    where company_id=tenant and store_id=store and product_id=target
                      and variant_id is not distinct from variant for update;
                t_qty := coalesce(t_qty,0);
                if t_latest.id is null then
                    if t_qty<>0 or exists(select 1 from public.stock_movements where company_id=tenant
                        and store_id=store and product_id=target and variant_id is not distinct from variant) then
                        raise exception 'The product being merged into has stock without a value at this store'
                            using errcode='23514';
                    end if;
                    request := gen_random_uuid();
                    insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                        operation,payload_hash,event_count,created_by)
                        values(request,tenant,'product_merge_opening',merge::text,store::text,'OPENING',
                            encode(sha256(convert_to(merge::text||store::text||'opening','UTF8')),'hex'),1,actor);
                    insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                        effective_date,kind,request_id,pool_sequence,quantity,value,before_quantity,before_value,
                        after_quantity,after_value,created_by)
                        values(gen_random_uuid(),tenant,store,target,variant,current_date,'OPENING',request,1,0,0,0,0,0,0,actor)
                        returning * into t_latest;
                end if;
                if t_latest.after_quantity<>t_qty or t_latest.effective_date>current_date then
                    raise exception 'The product being merged into has stock and value that do not match'
                        using errcode='23514';
                end if;
                if t_stock is null then
                    insert into public.stock_balances(company_id,store_id,product_id,variant_id,quantity)
                        values(tenant,store,target,variant,d_qty);
                else
                    update public.stock_balances set quantity=t_qty+d_qty where id=t_stock;
                end if;
                insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                    quantity,notes,reference_type,reference_id)
                    values(tenant,store,target,variant,'ADJUSTMENT_IN',d_qty,'Merged from a draft product',
                        'product_merge',merge);
                request := gen_random_uuid();
                insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                    operation,payload_hash,event_count,created_by)
                    values(request,tenant,'product_merge_in',merge::text,store::text,'RECEIPT',
                        encode(sha256(convert_to(merge::text||store::text||'in','UTF8')),'hex'),1,actor);
                insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                    effective_date,kind,request_id,pool_sequence,previous_event_id,quantity,value,
                    before_quantity,before_value,after_quantity,after_value,created_by)
                    values(gen_random_uuid(),tenant,store,target,variant,current_date,'RECEIPT',request,
                        t_latest.pool_sequence+1,t_latest.id,d_qty,d_latest.after_value,t_latest.after_quantity,
                        t_latest.after_value,t_latest.after_quantity+d_qty,t_latest.after_value+d_latest.after_value,actor);
                pools := pools||jsonb_build_object('store_id',store,'quantity',d_qty,'value',d_latest.after_value);
                total_qty := total_qty+d_qty; total_value := total_value+d_latest.after_value;
            end loop;
            insert into public.product_stock_merges(id,company_id,draft_product_id,target_product_id,target_variant_id,
                pools,created_by) values(merge,tenant,draft,target,variant,pools,actor);
            delete from public.inventory_adjustment_authorizations where company_id=tenant and transaction_id=txid_current();
            return query select merge,total_qty,total_value;
        end $$;
        revoke all on function public.merge_draft_product_stock(uuid,uuid,uuid,uuid) from public;
        grant execute on function public.merge_draft_product_stock(uuid,uuid,uuid,uuid) to tenali_runtime;
    """)
    op.execute("""
        insert into public.access_menus(menu_key,label,group_name,path,module,admin_only,operations,sort_order) values
            ('purchase_returns','Purchase Returns','Accounting','/portal/accounting/purchase-returns','accounts',false,
             '{view,create}',251),
            ('stock_writeoffs','Stock Write-offs','Accounting','/portal/accounting/stock-writeoffs','accounts',false,
             '{view,create}',252)
        on conflict (menu_key) do nothing;
        insert into public.access_role_permissions(company_id,role_id,menu_key,can_view,can_create,can_update,can_delete)
        select role.company_id, role.id, grant_row.menu_key, true, true, false, false
        from public.access_roles role
        join (values ('accountant','purchase_returns'),('accountant','stock_writeoffs'),('purchase','purchase_returns'))
            as grant_row(role_key,menu_key) on grant_row.role_key=role.role_key
        on conflict (role_id, menu_key) do nothing;
    """)
    op.execute(f"""
        do $migration$ declare definition text; needle text := $n${SEED_NEEDLE}$n$; begin
            select pg_get_functiondef('public.tenali_seed_access_roles(uuid)'::regprocedure) into definition;
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected role seed function';
            end if;
            execute replace(definition,needle,needle||$x$,{SEED_EXTRA}$x$);
        end $migration$;
    """)


def downgrade():
    raise NotImplementedError("Purchase return, merge, valuation and refund evidence must be retained")
