"""Post unpaid, non-stock GST service purchases for allowlisted test tenants."""
from alembic import op

revision = "096_test_purchase_gst"
down_revision = "095_test_gst_collections"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ begin
            if row_security_active('public.gl_vouchers'::regclass) then
                raise exception 'Purchase GST migration requires visibility of all vouchers';
            end if;
            if exists(select 1 from public.gl_vouchers where source_type in
                      ('test_purchase_gst','test_purchase_gst_cancellation')) then
                raise exception 'Reserved purchase GST voucher source already exists';
            end if;
        end $$;

        create table public.test_purchase_gst_links (
            company_id uuid not null references public.companies(id),
            purchase_id uuid not null references public.purchases(id),
            voucher_id uuid not null,
            payable_account_id uuid not null,
            expense_account_id uuid not null,
            cgst_account_id uuid,
            sgst_account_id uuid,
            igst_account_id uuid,
            reviewer_id uuid not null references public.tenant_users(id),
            primary key(company_id,purchase_id),
            unique(company_id,voucher_id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id),
            foreign key(company_id,payable_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,expense_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,cgst_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,sgst_account_id) references public.gl_accounts(company_id,id),
            foreign key(company_id,igst_account_id) references public.gl_accounts(company_id,id)
        );
        alter table public.test_purchase_gst_links enable row level security;
        create policy test_purchase_gst_scope on public.test_purchase_gst_links to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.test_purchase_gst_links from public,tenali_runtime;
        grant select on public.test_purchase_gst_links to tenali_runtime;

        create function public.test_purchase_gst_immutable() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_TABLE_NAME='test_purchase_gst_links' then
                raise exception 'Test purchase GST links are immutable' using errcode='23514';
            end if;
            if TG_TABLE_NAME='purchases' then
              if exists(
                select 1 from public.test_purchase_gst_links where company_id=OLD.company_id and purchase_id=OLD.id
              ) then
                if TG_OP='UPDATE' and OLD.status='POSTED' and NEW.status='CANCELLED'
                   and NEW.cancelled_at>=OLD.purchase_date and nullif(btrim(NEW.cancellation_reason),'') is not null
                   and (to_jsonb(NEW)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(OLD)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from public.test_purchase_gst_links l join public.gl_vouchers v
                       on v.company_id=l.company_id and v.reversal_of=l.voucher_id
                       where l.company_id=OLD.company_id and l.purchase_id=OLD.id and v.posted
                         and v.source_type='test_purchase_gst_cancellation' and v.source_id=OLD.id::text
                         and v.voucher_date=NEW.cancelled_at) then return NEW; end if;
                raise exception 'Test GST purchases require a linked cancellation' using errcode='23514';
              end if;
            end if;
            if TG_TABLE_NAME='posting_requests' then
                if OLD.operation='purchase' and exists(
                    select 1 from public.test_purchase_gst_links where company_id=OLD.company_id
                      and purchase_id::text=OLD.response->>'id'
                ) then raise exception 'Test GST purchase retry history is immutable' using errcode='23514'; end if;
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_purchase_gst_link_immutable before update or delete on public.test_purchase_gst_links
            for each row execute function public.test_purchase_gst_immutable();
        create trigger test_purchase_gst_purchase_immutable before update or delete on public.purchases
            for each row execute function public.test_purchase_gst_immutable();
        create trigger test_purchase_gst_retry_immutable before update or delete on public.posting_requests
            for each row execute function public.test_purchase_gst_immutable();

        create function public.test_purchase_gst_related_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare item record; tenant uuid; target uuid;
        begin
            for item in select * from (
                select case when TG_OP<>'INSERT' then to_jsonb(OLD) else null end data
                union all select case when TG_OP<>'DELETE' then to_jsonb(NEW) else null end
            ) rows where data is not null loop
                tenant := (item.data->>'company_id')::uuid;
                target := null;
                if TG_TABLE_NAME='purchase_payments' then
                    target := nullif(item.data->>'purchase_id','')::uuid;
                elsif TG_TABLE_NAME='stock_movements' then
                    if item.data->>'reference_type' in ('purchase_receipt','purchase_cancellation') then
                        target := nullif(item.data->>'reference_id','')::uuid;
                    end if;
                elsif TG_TABLE_NAME='account_transactions' then
                    if item.data->>'source_type'='purchase' then
                        target := nullif(item.data->>'source_id','')::uuid;
                    elsif item.data->>'source_type'='purchase_payment' then
                        select purchase_id into target from public.purchase_payments
                            where company_id=tenant and id=nullif(item.data->>'source_id','')::uuid;
                    end if;
                end if;
                if target is not null then
                    perform 1 from public.purchases where company_id=tenant and id=target for update;
                    if exists(select 1 from public.test_purchase_gst_links
                              where company_id=tenant and purchase_id=target) then
                        raise exception 'Payments and stock are unsupported for test GST purchases' using errcode='23514';
                    end if;
                end if;
            end loop;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_purchase_gst_payment_guard before insert or update or delete on public.purchase_payments
            for each row execute function public.test_purchase_gst_related_guard();
        create trigger test_purchase_gst_stock_guard before insert or update or delete on public.stock_movements
            for each row execute function public.test_purchase_gst_related_guard();
        create trigger test_purchase_gst_transaction_guard before insert or update or delete on public.account_transactions
            for each row execute function public.test_purchase_gst_related_guard();
        create trigger test_purchase_gst_purchase_period_lock before insert or update or delete on public.purchases
            for each statement execute function public.gl_runtime_period_lock();
        create trigger test_purchase_gst_payment_period_lock before insert or update or delete on public.purchase_payments
            for each statement execute function public.gl_runtime_period_lock();

        create function public.test_purchase_gst_voucher_guard() returns trigger language plpgsql as $$
        begin
            if current_user='tenali_runtime' and (NEW.source_type='test_purchase_gst'
                or (TG_OP='UPDATE' and OLD.source_type='test_purchase_gst')) then
                raise exception 'Test purchase GST vouchers require the protected posting function' using errcode='42501';
            end if;
            return NEW;
        end $$;
        create trigger test_purchase_gst_voucher_guard before insert or update on public.gl_vouchers
            for each row execute function public.test_purchase_gst_voucher_guard();

        create function public.test_purchase_gst_verify_voucher() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare v public.gl_vouchers%rowtype;
        begin
            select * into v from public.gl_vouchers where company_id=NEW.company_id and id=NEW.id;
            if not found or not v.posted then return null; end if;
            if v.source_type='test_purchase_gst' and not exists(
                select 1 from public.test_purchase_gst_links
                where company_id=v.company_id and voucher_id=v.id and purchase_id::text=v.source_id
            ) then raise exception 'Test purchase GST voucher requires its purchase' using errcode='23514'; end if;
            if v.source_type='test_purchase_gst_cancellation' and not exists(
                select 1 from public.test_purchase_gst_links l join public.purchases p
                  on p.company_id=l.company_id and p.id=l.purchase_id
                where l.company_id=v.company_id and l.voucher_id=v.reversal_of
                  and p.id::text=v.source_id and p.status='CANCELLED' and p.cancelled_at=v.voucher_date
                  and nullif(btrim(p.cancellation_reason),'') is not null
            ) then raise exception 'Test purchase GST reversal requires its cancelled purchase' using errcode='23514'; end if;
            if v.reversal_of is not null and exists(select 1 from public.test_purchase_gst_links
                where company_id=v.company_id and voucher_id=v.reversal_of)
               and (v.source_type<>'test_purchase_gst_cancellation' or not exists(
                select 1 from public.test_purchase_gst_links l join public.purchases p
                  on p.company_id=l.company_id and p.id=l.purchase_id
                where l.company_id=v.company_id and l.voucher_id=v.reversal_of
                  and p.id::text=v.source_id and p.status='CANCELLED' and p.cancelled_at=v.voucher_date
                  and nullif(btrim(p.cancellation_reason),'') is not null
            )) then
                raise exception 'Test purchase GST reversal requires its cancelled purchase' using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger test_purchase_gst_verify_voucher after update of posted on public.gl_vouchers
            deferrable initially deferred for each row execute function public.test_purchase_gst_verify_voucher();
    """)

    op.execute("""
        create function public.test_post_purchase_gst(
            tenant uuid, reviewer uuid, purchase uuid, payable uuid, expense uuid,
            cgst_account uuid, sgst_account uuid, igst_account uuid, confirmation text
        ) returns table(voucher_id uuid,replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare p public.purchases%rowtype; existing public.test_purchase_gst_links%rowtype;
                ids uuid[]; amounts numeric[]; treatment text; component text; line jsonb;
                taxable numeric := 0; tax numeric := 0; n integer; created uuid; request_count integer;
        begin
            if tenant is null or reviewer is null or purchase is null or payable is null or expense is null
               or current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Test purchase GST requires tenant, reviewer, accounts and READ COMMITTED' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            if public.tenali_reviewer_gate_proof(tenant,reviewer) is distinct from true
               or not exists(select 1 from public.service_gl_policy_test_allowlist where company_id=tenant) then
                raise exception 'Verified allowlisted tenant reviewer required' using errcode='42501';
            end if;
            if confirmation is distinct from 'POST TEST GST PURCHASE ONLY' then
                raise exception 'Explicit test GST purchase confirmation required' using errcode='23514';
            end if;
            select * into existing from public.test_purchase_gst_links where company_id=tenant and purchase_id=purchase;
            if found then
                if not exists(select 1 from public.purchases where company_id=tenant and id=purchase and status='POSTED') then
                    raise exception 'Cancelled test GST purchase cannot be replayed as a posting' using errcode='23505';
                end if;
                if (existing.payable_account_id,existing.expense_account_id,existing.cgst_account_id,
                    existing.sgst_account_id,existing.igst_account_id)
                    is distinct from (payable,expense,cgst_account,sgst_account,igst_account) then
                    raise exception 'Purchase already posted with different accounts' using errcode='23505';
                end if;
                return query select existing.voucher_id,true;
                return;
            end if;
            select * into p from public.purchases where company_id=tenant and id=purchase for update;
            if not found or not exists(select 1 from public.purchases x where x.company_id=tenant and x.id=purchase
                    and x.xmin::text::bigint=mod(txid_current(),4294967296)) then
                raise exception 'Purchase must be created in this transaction' using errcode='23514';
            end if;
            select count(*) into request_count from public.posting_requests q where q.company_id=tenant
                and q.operation='purchase' and q.response->>'id'=purchase::text;
            if p.status<>'POSTED' or p.purchase_gl_voucher_id is not null or p.purchase_gl_service_attested
               or p.amount_paid<>0 or p.payment_status<>'UNPAID' or p.account_id is not null
               or nullif(p.payment_mode,'') is not null or p.receipt_type<>'SERVICE'
               or p.receipt_status<>'PENDING' or p.received_at is not null or p.purchase_date>current_date
               or request_count<>1 or exists(select 1 from public.purchase_gl_policies where company_id=tenant and active)
               or not exists(select 1 from public.parties where company_id=tenant and id=p.vendor_party_id
                             and is_active and party_type in ('vendor','customer_vendor'))
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                         and p.purchase_date between period_start and period_end)
               or exists(select 1 from public.purchase_payments where company_id=tenant and purchase_id=purchase)
               or exists(select 1 from public.account_transactions where company_id=tenant
                         and source_type='purchase' and source_id=purchase)
               or exists(select 1 from public.stock_movements where company_id=tenant
                         and reference_type in ('purchase_receipt','purchase_cancellation') and reference_id=purchase)
               or jsonb_typeof(p.line_items) is distinct from 'array' or jsonb_array_length(p.line_items) not between 1 and 200
               or jsonb_typeof(p.gst_review) is distinct from 'object' then
                raise exception 'Only new unpaid non-stock test service purchases are supported' using errcode='23514';
            end if;
            treatment := p.gst_review->>'treatment';
            if treatment not in ('recoverable_input_tax','nonrecoverable_cost') or treatment is null then
                raise exception 'Explicit GST treatment required' using errcode='23514';
            end if;
            amounts := array[]::numeric[];
            foreach component in array array['cgst','sgst','igst'] loop
                if coalesce(p.gst_review->>component,'') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$' then
                    raise exception 'Invalid purchase GST component' using errcode='23514';
                end if;
                amounts := array_append(amounts,(p.gst_review->>component)::numeric);
            end loop;
            for line in select value from jsonb_array_elements(p.line_items) loop
                if jsonb_typeof(line)<>'object' or nullif(line->>'product_id','') is not null
                   or nullif(line->>'variant_id','') is not null
                   or coalesce(line->>'taxable','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or coalesce(line->>'gst_amount','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$'
                   or coalesce(line->>'total','') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$' then
                    raise exception 'Invalid non-stock purchase line' using errcode='23514';
                end if;
                if (line->>'total')::numeric <> (line->>'taxable')::numeric+(line->>'gst_amount')::numeric then
                    raise exception 'Purchase line totals do not reconcile' using errcode='23514';
                end if;
                taxable := taxable+(line->>'taxable')::numeric;
                tax := tax+(line->>'gst_amount')::numeric;
            end loop;
            if p.subtotal<=0 or p.gst_total<=0 or p.total<>p.subtotal+p.gst_total
               or taxable<>p.subtotal or tax<>p.gst_total or amounts[1]+amounts[2]+amounts[3]<>p.gst_total
               or (treatment='recoverable_input_tax' and not exists(
                   select 1 from public.companies where id=tenant and gst_registered)) then
                raise exception 'Purchase GST totals or treatment do not reconcile' using errcode='23514';
            end if;
            ids := array[payable,expense,cgst_account,sgst_account,igst_account];
            if (select count(distinct id) from unnest(ids) id where id is not null)
               <> (select count(*) from unnest(ids) id where id is not null) then
                raise exception 'Purchase GST accounts must be distinct' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts where company_id=tenant and id=any(ids) order by id for share;
            if not exists(select 1 from public.gl_accounts where company_id=tenant and id=payable and is_active and account_type='liability')
               or not exists(select 1 from public.gl_accounts where company_id=tenant and id=expense and is_active and account_type='expense')
               or exists(select 1 from generate_series(3,5) k where
                    ((treatment='recoverable_input_tax' and amounts[k-2]>0 and ids[k] is null)
                     or (ids[k] is not null and not exists(select 1 from public.gl_accounts
                         where company_id=tenant and id=ids[k] and is_active and account_type='asset')))) then
                raise exception 'Active tenant purchase GST accounts are required' using errcode='23514';
            end if;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
            values(tenant,p.purchase_date,'Test GST service purchase ' || purchase::text,'test_purchase_gst',
                purchase::text,md5(purchase::text)||md5(array_to_string(ids,',','-')),reviewer) returning id into created;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,created,1,expense,case when treatment='nonrecoverable_cost' then p.total else p.subtotal end,0),
                      (tenant,created,2,payable,0,p.total);
            if treatment='recoverable_input_tax' then
                for n in 1..3 loop
                    if amounts[n]>0 then
                        insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                        values(tenant,created,n+2,ids[n+2],amounts[n],0);
                    end if;
                end loop;
            end if;
            insert into public.test_purchase_gst_links(company_id,purchase_id,voucher_id,payable_account_id,
                expense_account_id,cgst_account_id,sgst_account_id,igst_account_id,reviewer_id)
                values(tenant,purchase,created,payable,expense,cgst_account,sgst_account,igst_account,reviewer);
            update public.gl_vouchers set posted=true where company_id=tenant and id=created;
            return query select created,false;
        end $$;
        revoke all on function public.test_post_purchase_gst(uuid,uuid,uuid,uuid,uuid,uuid,uuid,uuid,text) from public;
        grant execute on function public.test_post_purchase_gst(uuid,uuid,uuid,uuid,uuid,uuid,uuid,uuid,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Test purchase GST evidence must not be discarded")
