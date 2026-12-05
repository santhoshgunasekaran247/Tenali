"""Post individually reviewed, non-taxable test inventory receipts."""
from alembic import op

revision = "104_test_inventory_receipt"
down_revision = "103_inventory_definer_fence"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare n text; begin
            foreach n in array array['test_inventory_writer_fences','gl_accounts',
                'stock_balances','stock_movements','inventory_valuation_requests',
                'inventory_valuation_events','gl_vouchers','gl_lines'] loop
                if row_security_active(('public.' || n)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %',n;
                end if;
            end loop;
        end $$;
        create table public.test_inventory_receipt_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on public.test_inventory_receipt_allowlist from public,tenali_runtime;

        create table public.test_inventory_receipt_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            external_reference text not null check(external_reference=btrim(external_reference)
                and length(external_reference) between 1 and 200),
            store_id uuid not null,
            product_id uuid not null,
            variant_id uuid references public.product_variants(id),
            receipt_date date not null,
            quantity numeric not null check(quantity <> 'NaN'::numeric and quantity > 0
                and quantity <= 99999999999.999 and quantity=round(quantity,3)),
            total_cost numeric not null check(total_cost <> 'NaN'::numeric and total_cost > 0
                and total_cost <= 999999999999.99 and total_cost=round(total_cost,2)),
            tax_treatment text not null check(tax_treatment='non_taxable_no_landed_cost'),
            source_kind text not null check(source_kind='standalone_no_purchase'),
            liability_account_id uuid not null,
            reviewed_by uuid not null references public.tenant_users(id),
            notes text not null check(length(btrim(notes)) between 1 and 1000),
            created_at timestamptz not null default clock_timestamp(),
            unique(company_id,id),
            unique(company_id,external_reference),
            foreign key(company_id,store_id) references public.stores(company_id,id),
            foreign key(company_id,product_id) references public.products(company_id,id),
            foreign key(company_id,liability_account_id) references public.gl_accounts(company_id,id)
        );
        alter table public.test_inventory_receipt_reviews enable row level security;
        create policy test_inventory_receipt_review_scope on public.test_inventory_receipt_reviews
            to tenali_runtime using (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            ) with check (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,reviewed_by)
            );
        revoke all on public.test_inventory_receipt_reviews from public,tenali_runtime;
        grant select,insert on public.test_inventory_receipt_reviews to tenali_runtime;
        create unique index test_inventory_receipt_reference_folded
            on public.test_inventory_receipt_reviews(company_id,lower(external_reference));

        create function public.test_inventory_receipt_review_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare inventory_account uuid;
        begin
            if TG_OP<>'INSERT' then
                raise exception 'Receipt reviews are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation')<>'read committed'
               or public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Verified test receipt reviewer required' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            if public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Verified test receipt reviewer required' using errcode='23514';
            end if;
            if not exists(select 1 from public.test_inventory_receipt_allowlist where company_id=NEW.company_id) then
                raise exception 'Test receipt tenant is not allowlisted' using errcode='23514';
            end if;
            select inventory_account_id into inventory_account from public.test_inventory_writer_fences
                where company_id=NEW.company_id;
            if inventory_account is null or NEW.receipt_date<>current_date
               or exists(select 1 from public.accounting_period_locks where company_id=NEW.company_id
                   and is_active and NEW.receipt_date between period_start and period_end)
               or not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                   and id=NEW.liability_account_id and account_type='liability' and is_active)
               or NEW.liability_account_id=inventory_account
               or not exists(select 1 from public.products p join public.stores s
                   on s.company_id=p.company_id where p.company_id=NEW.company_id
                     and p.id=NEW.product_id and p.is_active and s.id=NEW.store_id and s.holds_stock)
               or (NEW.variant_id is not null and not exists(select 1 from public.product_variants
                   where id=NEW.variant_id and product_id=NEW.product_id and is_active))
               or (NEW.variant_id is null and exists(select 1 from public.product_variants
                   where product_id=NEW.product_id and is_active)) then
                raise exception 'Receipt requires current open date, fenced inventory and active tenant mappings'
                    using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        revoke all on function public.test_inventory_receipt_review_guard() from public,tenali_runtime;
        create trigger test_inventory_receipt_review_guard before insert or update or delete
            on public.test_inventory_receipt_reviews for each row
            execute function public.test_inventory_receipt_review_guard();

        create table public.test_inventory_receipt_links (
            company_id uuid not null,
            review_id uuid not null,
            movement_id uuid not null references public.stock_movements(id),
            valuation_request_id uuid not null,
            voucher_id uuid not null,
            primary key(company_id,review_id),
            unique(company_id,movement_id),
            unique(company_id,valuation_request_id),
            unique(company_id,voucher_id),
            foreign key(company_id,review_id) references public.test_inventory_receipt_reviews(company_id,id),
            foreign key(company_id,valuation_request_id) references public.inventory_valuation_requests(company_id,id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.test_inventory_receipt_links enable row level security;
        create policy test_inventory_receipt_link_scope on public.test_inventory_receipt_links
            to tenali_runtime using (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid));
        revoke all on public.test_inventory_receipt_links from public,tenali_runtime;
        grant select on public.test_inventory_receipt_links to tenali_runtime;

        create table public.test_inventory_receipt_authorizations (
            company_id uuid not null,
            review_id uuid not null,
            transaction_id bigint not null,
            primary key(company_id,transaction_id),
            foreign key(company_id,review_id) references public.test_inventory_receipt_reviews(company_id,id)
        );
        revoke all on public.test_inventory_receipt_authorizations from public,tenali_runtime;

        create function public.test_inventory_receipt_authorized(tenant uuid) returns boolean
        language sql security definer set search_path=pg_catalog,public,pg_temp as $$
            select exists(select 1 from public.test_inventory_receipt_authorizations
                where company_id=tenant and transaction_id=txid_current())
        $$;
        revoke all on function public.test_inventory_receipt_authorized(uuid) from public,tenali_runtime;

        -- The authorization exists only inside the private, fixed posting function.
        do $$
        declare definition text; revised text; needle text;
        begin
            select pg_get_functiondef('public.test_inventory_writer_statement()'::regprocedure) into definition;
            needle := 'and not public.test_inventory_transfer_authorized(tenant) then';
            if definition is null or length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory statement guard';
            end if;
            revised := replace(definition, needle,
                'and not public.test_inventory_transfer_authorized(tenant) and not public.test_inventory_receipt_authorized(tenant) then');
            execute revised;
            select pg_get_functiondef('public.test_inventory_transfer_row_guard()'::regprocedure) into definition;
            needle := 'transfer_id := nullif(current_setting(''app.test_inventory_transfer_id'',true),'''')::uuid;';
            if definition is null or length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory transfer row guard';
            end if;
            revised := replace(definition, needle,
                'if public.test_inventory_receipt_authorized(tenant) then '
                || 'if TG_OP=''DELETE'' then raise exception ''Receipt cannot delete stock evidence''; end if; '
                || 'return NEW; end if; '
                || 'transfer_id := nullif(current_setting(''app.test_inventory_transfer_id'',true),'''')::uuid;');
            execute revised;
            select pg_get_functiondef('public.test_inventory_ledger_row()'::regprocedure) into definition;
            needle := 'account := public.test_inventory_fenced_account(tenant);';
            if definition is null or length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected inventory ledger guard';
            end if;
            revised := replace(definition, needle,
                'if public.test_inventory_receipt_authorized(tenant) and TG_TABLE_NAME in (''gl_lines'',''gl_vouchers'') then '
                || 'if TG_OP=''DELETE'' then raise exception ''Receipt cannot delete ledger evidence''; end if; '
                || 'return NEW; end if; '
                || 'account := public.test_inventory_fenced_account(tenant);');
            execute revised;
        end $$;

        create function public.test_inventory_receipt_reversal_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if NEW.reversal_of is not null and exists(select 1 from public.test_inventory_receipt_links
                where company_id=NEW.company_id and voucher_id=NEW.reversal_of) then
                raise exception 'Receipt voucher reversal is unsupported' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger test_inventory_receipt_reversal_guard before insert or update on public.gl_vouchers
            for each row execute function public.test_inventory_receipt_reversal_guard();

        create function public.test_inventory_receipt_link_immutable() returns trigger
        language plpgsql as $$
        begin
            raise exception 'Receipt links are immutable' using errcode='23514';
        end $$;
        create trigger test_inventory_receipt_link_immutable before update or delete
            on public.test_inventory_receipt_links for each row
            execute function public.test_inventory_receipt_link_immutable();
    """)

    op.execute("""
        create function public.test_inventory_receipt_complete() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare r public.test_inventory_receipt_reviews%rowtype;
                l public.test_inventory_receipt_links%rowtype;
                inventory_account uuid; latest public.inventory_valuation_events%rowtype;
                physical numeric;
        begin
            select * into r from public.test_inventory_receipt_reviews
                where company_id=NEW.company_id and id=NEW.review_id;
            select * into l from public.test_inventory_receipt_links
                where company_id=NEW.company_id and review_id=NEW.review_id;
            select inventory_account_id into inventory_account from public.test_inventory_writer_fences
                where company_id=NEW.company_id;
            if l.review_id is null or inventory_account is null
               or not exists(select 1 from public.stock_movements m
                    where m.id=l.movement_id and m.company_id=r.company_id and m.store_id=r.store_id
                      and m.product_id=r.product_id and m.variant_id is not distinct from r.variant_id
                      and m.movement_type='PURCHASE' and m.quantity=r.quantity
                      and m.reference_type='test_inventory_receipt' and m.reference_id=r.id)
               or (select count(*) from public.stock_movements m
                    where m.company_id=r.company_id and m.reference_type='test_inventory_receipt'
                      and m.reference_id=r.id)<>1
               or not exists(select 1 from public.inventory_valuation_requests q
                    join public.inventory_valuation_events e on e.company_id=q.company_id and e.request_id=q.id
                    where q.company_id=r.company_id and q.id=l.valuation_request_id
                      and q.source_type='test_inventory_receipt' and q.source_id=r.id::text
                      and q.source_line='1' and q.operation='RECEIPT' and q.event_count=1
                      and e.store_id=r.store_id and e.product_id=r.product_id
                      and e.variant_id is not distinct from r.variant_id
                      and e.effective_date=r.receipt_date and e.kind='RECEIPT'
                      and e.quantity=r.quantity and e.value=r.total_cost)
               or not exists(select 1 from public.gl_vouchers v where v.company_id=r.company_id
                    and v.id=l.voucher_id and v.posted and v.reversal_of is null
                    and v.source_type='test_inventory_receipt' and v.source_id=r.id::text
                    and v.voucher_date=r.receipt_date)
               or (select count(*) from public.gl_lines where company_id=r.company_id and voucher_id=l.voucher_id)<>2
               or not exists(select 1 from public.gl_lines where company_id=r.company_id and voucher_id=l.voucher_id
                    and line_no=1 and account_id=inventory_account and debit=r.total_cost and credit=0)
               or not exists(select 1 from public.gl_lines where company_id=r.company_id and voucher_id=l.voucher_id
                    and line_no=2 and account_id=r.liability_account_id and debit=0 and credit=r.total_cost) then
                raise exception 'Receipt stock, valuation and ledger evidence is incomplete' using errcode='23514';
            end if;
            select * into latest from public.inventory_valuation_events
                where company_id=r.company_id and store_id=r.store_id and product_id=r.product_id
                  and variant_id is not distinct from r.variant_id order by pool_sequence desc limit 1;
            select coalesce(sum(quantity),0) into physical from public.stock_balances
                where company_id=r.company_id and store_id=r.store_id and product_id=r.product_id
                  and variant_id is not distinct from r.variant_id;
            if latest.id is null or latest.after_quantity<>physical then
                raise exception 'Receipt stock and valuation do not reconcile' using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger test_inventory_receipt_complete
            after insert on public.test_inventory_receipt_authorizations
            deferrable initially deferred for each row execute function public.test_inventory_receipt_complete();

        create function public.test_inventory_post_receipt(tenant uuid, receipt uuid)
        returns table(review_id uuid,movement_id uuid,valuation_request_id uuid,voucher_id uuid,replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare r public.test_inventory_receipt_reviews%rowtype;
                l public.test_inventory_receipt_links%rowtype;
                latest public.inventory_valuation_events%rowtype;
                stock_id uuid; stock_quantity numeric; inventory_account uuid;
                movement uuid; request uuid; voucher uuid; actor uuid;
        begin
            actor := nullif(current_setting('app.actor_user_id',true),'')::uuid;
            if tenant is null or tenant is distinct from public.tenali_current_company()
               or current_setting('transaction_isolation')<>'read committed'
               or public.borrowing_gl_review_authorized(tenant,actor) is distinct from true then
                raise exception 'Verified tenant receipt reviewer required' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            if public.borrowing_gl_review_authorized(tenant,actor) is distinct from true then
                raise exception 'Verified tenant receipt reviewer required' using errcode='42501';
            end if;
            select * into r from public.test_inventory_receipt_reviews
                where company_id=tenant and id=receipt for share;
            if not found then raise exception 'Receipt review not found' using errcode='23514'; end if;
            select * into l from public.test_inventory_receipt_links
                where company_id=tenant and test_inventory_receipt_links.review_id=receipt;
            if found then
                return query select l.review_id,l.movement_id,l.valuation_request_id,l.voucher_id,true;
                return;
            end if;
            select inventory_account_id into inventory_account from public.test_inventory_writer_fences
                where company_id=tenant;
            perform 1 from public.gl_accounts where company_id=tenant
                and id in (inventory_account,r.liability_account_id) order by id for share;
            perform 1 from public.products where company_id=tenant and id=r.product_id for share;
            perform 1 from public.stores where company_id=tenant and id=r.store_id for share;
            if r.variant_id is not null then
                perform 1 from public.product_variants where id=r.variant_id for share;
            end if;
            if inventory_account is null
               or not exists(select 1 from public.test_inventory_receipt_allowlist where company_id=tenant)
               or r.receipt_date<>current_date
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                    and r.receipt_date between period_start and period_end)
               or not exists(select 1 from public.gl_accounts where company_id=tenant and id=inventory_account
                    and account_type='asset' and is_active)
               or not exists(select 1 from public.gl_accounts where company_id=tenant and id=r.liability_account_id
                    and account_type='liability' and is_active)
               or not exists(select 1 from public.products p join public.stores s on s.company_id=p.company_id
                    where p.company_id=tenant and p.id=r.product_id and p.is_active
                      and s.id=r.store_id and s.holds_stock)
               or (r.variant_id is not null and not exists(select 1 from public.product_variants
                    where id=r.variant_id and product_id=r.product_id and is_active))
               or (r.variant_id is null and exists(select 1 from public.product_variants
                    where product_id=r.product_id and is_active)) then
                raise exception 'Receipt review is no longer postable' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('inventory-pool:' || tenant::text || ':' ||
                r.product_id::text || ':' || coalesce(r.variant_id::text,'-') || ':' || r.store_id::text,0));
            select * into latest from public.inventory_valuation_events
                where company_id=tenant and store_id=r.store_id and product_id=r.product_id
                  and variant_id is not distinct from r.variant_id order by pool_sequence desc limit 1;
            select id,quantity into stock_id,stock_quantity from public.stock_balances
                where company_id=tenant and store_id=r.store_id and product_id=r.product_id
                  and variant_id is not distinct from r.variant_id for update;
            stock_quantity := coalesce(stock_quantity,0);
            if latest.id is null or latest.after_quantity<>stock_quantity
               or latest.effective_date>r.receipt_date then
                raise exception 'Explicit reconciled opening and non-backdated receipt required' using errcode='23514';
            end if;
            insert into public.test_inventory_receipt_authorizations(company_id,review_id,transaction_id)
                values(tenant,receipt,txid_current());
            if stock_id is null then
                insert into public.stock_balances(company_id,store_id,product_id,variant_id,quantity)
                    values(tenant,r.store_id,r.product_id,r.variant_id,r.quantity);
            else
                update public.stock_balances set quantity=stock_quantity+r.quantity where id=stock_id;
            end if;
            insert into public.stock_movements(company_id,store_id,product_id,variant_id,movement_type,
                quantity,notes,reference_type,reference_id)
                values(tenant,r.store_id,r.product_id,r.variant_id,'PURCHASE',r.quantity,
                    'Reviewed standalone test receipt','test_inventory_receipt',r.id) returning id into movement;
            request := gen_random_uuid();
            insert into public.inventory_valuation_requests(id,company_id,source_type,source_id,source_line,
                operation,payload_hash,event_count,created_by)
                values(request,tenant,'test_inventory_receipt',r.id::text,'1','RECEIPT',
                    md5(r.id::text || '|receipt') || md5(r.id::text || '|valuation'),1,actor);
            insert into public.inventory_valuation_events(id,company_id,store_id,product_id,variant_id,
                effective_date,kind,request_id,pool_sequence,previous_event_id,quantity,value,
                before_quantity,before_value,after_quantity,after_value,created_by)
                values(gen_random_uuid(),tenant,r.store_id,r.product_id,r.variant_id,r.receipt_date,'RECEIPT',
                    request,latest.pool_sequence+1,latest.id,r.quantity,r.total_cost,
                    latest.after_quantity,latest.after_value,latest.after_quantity+r.quantity,
                    latest.after_value+r.total_cost,actor);
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,
                payload_hash,created_by)
                values(tenant,r.receipt_date,'Reviewed standalone test goods receipt',
                    'test_inventory_receipt',r.id::text,md5(r.id::text || '|receipt') || md5(r.id::text || '|ledger'),
                    actor) returning id into voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,1,inventory_account,r.total_cost,0),
                      (tenant,voucher,2,r.liability_account_id,0,r.total_cost);
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            insert into public.test_inventory_receipt_links(company_id,review_id,movement_id,valuation_request_id,voucher_id)
                values(tenant,receipt,movement,request,voucher);
            delete from public.test_inventory_receipt_authorizations
                where company_id=tenant and transaction_id=txid_current();
            return query select receipt,movement,request,voucher,false;
        end $$;
        revoke all on function public.test_inventory_post_receipt(uuid,uuid) from public;
        grant execute on function public.test_inventory_post_receipt(uuid,uuid) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Reviewed inventory receipt evidence cannot be removed")
