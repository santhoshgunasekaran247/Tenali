"""Post explicitly attested test-only GST service invoices atomically."""
from alembic import op

revision = "094_test_gst_service"
down_revision = "093_test_opening_balances"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ begin
            if row_security_active('public.gl_vouchers'::regclass) then
                raise exception 'GST migration requires visibility of all vouchers';
            end if;
            if exists(select 1 from public.gl_vouchers where source_type in
                      ('test_sales_gst_invoice','test_sales_gst_cancellation')) then
                raise exception 'Reserved test GST voucher source already exists';
            end if;
        end $$;

        create table public.test_sales_gst_links (
            company_id uuid not null references public.companies(id),
            invoice_id uuid not null references public.invoices(id),
            voucher_id uuid not null,
            mapping_id uuid not null references public.sales_gst_mapping_reviews(id),
            reviewer_id uuid not null references public.tenant_users(id),
            created_at timestamptz not null default now(),
            primary key(company_id,invoice_id),
            unique(company_id,voucher_id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.test_sales_gst_links enable row level security;
        create policy test_sales_gst_scope on public.test_sales_gst_links to tenali_runtime
            using(company_id=public.tenali_current_company());
        revoke all on public.test_sales_gst_links from public,tenali_runtime;
        grant select on public.test_sales_gst_links to tenali_runtime;

        create function public.test_sales_gst_link_immutable() returns trigger
        language plpgsql as $$
        begin
            raise exception 'Test GST links are immutable' using errcode='23514';
        end $$;
        create trigger test_sales_gst_link_immutable before update or delete
            on public.test_sales_gst_links for each row
            execute function public.test_sales_gst_link_immutable();

        create function public.test_sales_gst_reserved_source() returns trigger
        language plpgsql as $$
        begin
            if current_user='tenali_runtime' and
               (NEW.source_type='test_sales_gst_invoice' or
                (TG_OP='UPDATE' and OLD.source_type='test_sales_gst_invoice')) then
                raise exception 'Test GST vouchers can only be created by the protected posting function'
                    using errcode='42501';
            end if;
            return NEW;
        end $$;
        create trigger test_sales_gst_reserved_source before insert or update on public.gl_vouchers
            for each row execute function public.test_sales_gst_reserved_source();

        create function public.test_sales_gst_verify_voucher() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare v public.gl_vouchers%rowtype;
        begin
            select * into v from public.gl_vouchers where company_id=NEW.company_id and id=NEW.id;
            if not found or not v.posted then return null; end if;
            if v.source_type='test_sales_gst_invoice' and not exists(
                select 1 from public.test_sales_gst_links l
                where l.company_id=v.company_id and l.voucher_id=v.id and l.invoice_id::text=v.source_id
            ) then raise exception 'Test GST voucher requires its invoice link' using errcode='23514'; end if;
            if v.source_type='test_sales_gst_cancellation' and not exists(
                select 1 from public.test_sales_gst_links l join public.invoices i
                  on i.company_id=l.company_id and i.id=l.invoice_id
                where l.company_id=v.company_id and l.voucher_id=v.reversal_of
                  and i.id::text=v.source_id and i.status='CANCELLED' and i.cancelled_at=v.voucher_date
                  and nullif(btrim(i.cancellation_reason),'') is not null
                  and exists(select 1 from public.receivables r
                      where r.company_id=i.company_id and r.invoice_id=i.id and r.status='SETTLED')
            ) then raise exception 'Test GST cancellation requires its cancelled invoice' using errcode='23514'; end if;
            if v.reversal_of is not null and exists(
                select 1 from public.test_sales_gst_links l
                where l.company_id=v.company_id and l.voucher_id=v.reversal_of
            ) and (v.source_type <> 'test_sales_gst_cancellation' or not exists(
                select 1 from public.test_sales_gst_links l join public.invoices i
                  on i.company_id=l.company_id and i.id=l.invoice_id
                where l.company_id=v.company_id and l.voucher_id=v.reversal_of
                  and i.id::text=v.source_id and i.status='CANCELLED' and i.cancelled_at=v.voucher_date
                  and nullif(btrim(i.cancellation_reason),'') is not null
                  and exists(select 1 from public.receivables r
                      where r.company_id=i.company_id and r.invoice_id=i.id and r.status='SETTLED')
            )) then raise exception 'Test GST voucher reversal requires its cancelled invoice' using errcode='23514'; end if;
            return null;
        end $$;
        create constraint trigger test_sales_gst_verify_voucher after update of posted on public.gl_vouchers
            deferrable initially deferred for each row execute function public.test_sales_gst_verify_voucher();

        create function public.test_sales_gst_invoice_immutable() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if exists(select 1 from public.test_sales_gst_links
                      where company_id=OLD.company_id and invoice_id=OLD.id) then
                if TG_OP='UPDATE' and OLD.status='POSTED' and NEW.status='CANCELLED'
                   and (to_jsonb(NEW)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(OLD)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from public.test_sales_gst_links l join public.gl_vouchers v
                       on v.company_id=l.company_id and v.reversal_of=l.voucher_id
                       where l.company_id=OLD.company_id and l.invoice_id=OLD.id and v.posted
                         and v.source_type='test_sales_gst_cancellation' and v.source_id=OLD.id::text
                         and v.voucher_date=NEW.cancelled_at) then return NEW; end if;
                raise exception 'Test GST invoices are immutable except for linked cancellation' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_sales_gst_invoice_immutable before update or delete on public.invoices
            for each row execute function public.test_sales_gst_invoice_immutable();

        create function public.test_sales_gst_related_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare item record; target uuid; tenant uuid;
        begin
            for item in select * from (
                select case when TG_OP <> 'INSERT' then to_jsonb(OLD) else null end data
                union all select case when TG_OP <> 'DELETE' then to_jsonb(NEW) else null end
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
                    elsif item.data->>'source_type'='reversal' then
                        select r.invoice_id into target from public.account_transactions t
                        join public.receivable_payments p on p.company_id=t.company_id and p.id=t.source_id
                        join public.receivables r on r.company_id=p.company_id and r.id=p.receivable_id
                        where t.company_id=tenant and t.id=nullif(item.data->>'reversal_of_transaction_id','')::uuid
                          and t.source_type='receivable_payment';
                    end if;
                end if;
                if target is not null then
                    perform 1 from public.invoices where company_id=tenant and id=target for update;
                    if exists(select 1 from public.test_sales_gst_links
                              where company_id=tenant and invoice_id=target) then
                        if TG_TABLE_NAME='receivables' and TG_OP='UPDATE' then
                            if NEW.status='SETTLED'
                               and (to_jsonb(NEW)-array['status','updated_at']) =
                                   (to_jsonb(OLD)-array['status','updated_at'])
                               and exists(select 1 from public.test_sales_gst_links l join public.gl_vouchers v
                                   on v.company_id=l.company_id and v.reversal_of=l.voucher_id
                                   where l.company_id=tenant and l.invoice_id=target and v.posted
                                     and v.source_type='test_sales_gst_cancellation' and v.source_id=target::text)
                               then continue; end if;
                        end if;
                        raise exception 'Payments, stock and receivable changes are unsupported for test GST invoices'
                            using errcode='23514';
                    end if;
                end if;
            end loop;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_sales_gst_receivable_guard before insert or update or delete on public.receivables
            for each row execute function public.test_sales_gst_related_guard();
        create trigger test_sales_gst_payment_guard before insert or update or delete on public.receivable_payments
            for each row execute function public.test_sales_gst_related_guard();
        create trigger test_sales_gst_transaction_guard before insert or update or delete on public.account_transactions
            for each row execute function public.test_sales_gst_related_guard();
        create trigger test_sales_gst_stock_guard before insert or update or delete on public.stock_movements
            for each row execute function public.test_sales_gst_related_guard();

        create trigger test_gst_transaction_period_lock before insert or update or delete on public.account_transactions
            for each statement execute function public.gl_runtime_period_lock();
        create trigger test_gst_payment_period_lock before insert or update or delete on public.receivable_payments
            for each statement execute function public.gl_runtime_period_lock();
        create trigger test_gst_receivable_period_lock before insert or update or delete on public.receivables
            for each statement execute function public.gl_runtime_period_lock();

        create function public.test_sales_gst_retry_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if OLD.operation='invoice' and exists(
                select 1 from public.test_sales_gst_links l
                where l.company_id=OLD.company_id and l.invoice_id::text=OLD.response->>'id'
            ) then raise exception 'Test GST invoice retry history is immutable' using errcode='23514'; end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_sales_gst_retry_guard before update or delete on public.posting_requests
            for each row execute function public.test_sales_gst_retry_guard();
    """)

    op.execute("""
        create function public.test_post_sales_gst_invoice(
            tenant uuid, reviewer uuid, invoice uuid, mapping uuid, confirmation text
        ) returns table(voucher_id uuid,replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; m public.sales_gst_mapping_reviews%rowtype;
                existing public.test_sales_gst_links%rowtype; created uuid; amounts numeric[];
                line jsonb; fields text[] := array['taxable','cgst','sgst','igst','total'];
                field text; n numeric; vals numeric[]; ids uuid[]; idx integer;
        begin
            if tenant is null or invoice is null or mapping is null then
                raise exception 'Tenant, invoice and mapping are required' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Test GST posting requires read committed' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            if public.tenali_reviewer_gate_proof(tenant,reviewer) is distinct from true then
                raise exception 'Verified tenant reviewer required' using errcode='42501';
            end if;
            if confirmation is distinct from 'POST TEST GST SERVICE ONLY' then
                raise exception 'Explicit test GST service confirmation required' using errcode='23514';
            end if;
            perform 1 from public.service_gl_policy_test_allowlist where company_id=tenant for share;
            if not found then raise exception 'Tenant is not allowlisted for testing' using errcode='42501'; end if;
            select * into existing from public.test_sales_gst_links
                where company_id=tenant and invoice_id=invoice;
            if found then
                if existing.mapping_id<>mapping then
                    raise exception 'Invoice already posted with a different mapping' using errcode='23505';
                end if;
                return query select existing.voucher_id,true;
                return;
            end if;
            select * into m from public.sales_gst_mapping_reviews where company_id=tenant and id=mapping;
            if not found then raise exception 'Reviewed tenant GST mapping required' using errcode='23514'; end if;
            select * into i from public.invoices where company_id=tenant and id=invoice for update;
            if not found or not exists(select 1 from public.invoices x where x.id=invoice and x.company_id=tenant
                and x.xmin::text::bigint = mod(txid_current(),4294967296)) then
                raise exception 'Only an invoice created in the current transaction can be posted'
                    using errcode='23514';
            end if;
            if i.status <> 'POSTED' or i.sales_gl_voucher_id is not null or i.amount_received<>0
               or i.account_id is not null or nullif(i.payment_mode,'') is not null
               or i.collection_status <> 'UNPAID' or i.invoice_date>current_date
               or not exists(select 1 from public.companies where id=tenant and gst_registered)
               or i.document_data->'gst_registered' is distinct from 'true'::jsonb
               or jsonb_typeof(i.document_data->'lines') is distinct from 'array'
               or jsonb_array_length(i.document_data->'lines') not between 1 and 200
               or exists(select 1 from public.accounting_period_locks where company_id=tenant and is_active
                         and i.invoice_date between period_start and period_end)
               or exists(select 1 from public.sales_gl_policies where company_id=tenant and active)
               or exists(select 1 from public.account_transactions where company_id=tenant
                         and source_type='invoice' and source_id=invoice)
               or exists(select 1 from public.stock_movements where company_id=tenant
                         and reference_type in ('invoice','invoice_cancellation') and reference_id=invoice)
               or (select count(*) from public.receivables where company_id=tenant and invoice_id=invoice)<>1
               or not exists(select 1 from public.receivables r where r.company_id=tenant and r.invoice_id=invoice
                   and r.party_id=i.customer_party_id and r.amount_due=i.total and r.amount_received=0 and r.status='UNPAID'
                   and not exists(select 1 from public.receivable_payments p
                                  where p.company_id=tenant and p.receivable_id=r.id))
               or not exists(select 1 from public.posting_requests q where q.company_id=tenant
                   and q.operation='invoice' and q.response->>'id'=invoice::text) then
                raise exception 'Only newly created unpaid non-stock test service invoices are supported'
                    using errcode='23514';
            end if;
            amounts := array[0::numeric,0::numeric,0::numeric,0::numeric,0::numeric];
            for line in select value from jsonb_array_elements(i.document_data->'lines') loop
                if jsonb_typeof(line) <> 'object' or nullif(line->>'product_id','') is not null
                   or nullif(line->>'variant_id','') is not null then
                    raise exception 'Test GST invoice requires non-stock service lines' using errcode='23514';
                end if;
                vals := array[]::numeric[];
                foreach field in array fields loop
                    if coalesce(line->>field,'') !~ '^[0-9]{1,12}([.][0-9]{1,2})?$' then
                        raise exception 'Invalid test GST line amount' using errcode='23514';
                    end if;
                    vals := array_append(vals,(line->>field)::numeric);
                end loop;
                if vals[5] <> vals[1]+vals[2]+vals[3]+vals[4] then
                    raise exception 'Test GST line totals do not reconcile' using errcode='23514';
                end if;
                for idx in 1..5 loop amounts[idx] := amounts[idx]+vals[idx]; end loop;
            end loop;
            if amounts[1]<>i.subtotal or amounts[2]+amounts[3]+amounts[4]<>i.gst_total
               or amounts[5]<>i.total or amounts[1]<=0 or i.gst_total<=0
               or i.subtotal+i.gst_total<>i.total
               or i.document_data->>'subtotal' is distinct from i.subtotal::text
               or i.document_data->>'gst_total' is distinct from i.gst_total::text
               or i.document_data->>'total' is distinct from i.total::text then
                raise exception 'Test GST invoice totals do not reconcile' using errcode='23514';
            end if;
            ids := array[m.receivable_account_id,m.revenue_account_id,m.cgst_account_id,m.sgst_account_id,m.igst_account_id];
            perform 1 from public.gl_accounts where company_id=tenant and id=any(ids) order by id for share;
            if not exists(select 1 from public.gl_accounts where company_id=tenant and id=ids[1] and is_active and account_type='asset')
               or not exists(select 1 from public.gl_accounts where company_id=tenant and id=ids[2] and is_active and account_type='income')
               or exists(select 1 from generate_series(3,5) k where amounts[k-1]>0 and not exists(
                    select 1 from public.gl_accounts where company_id=tenant and id=ids[k] and is_active and account_type='liability')) then
                raise exception 'Active tenant GST mapping accounts are required' using errcode='23514';
            end if;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
            values(tenant,i.invoice_date,'Test GST service invoice ' || invoice::text,
                   'test_sales_gst_invoice',invoice::text,md5(invoice::text)||md5(mapping::text),reviewer)
            returning id into created;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,created,1,ids[1],i.total,0),(tenant,created,2,ids[2],0,i.subtotal);
            for idx in 3..5 loop
                if amounts[idx-1]>0 then
                    insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,created,idx,ids[idx],0,amounts[idx-1]);
                end if;
            end loop;
            insert into public.test_sales_gst_links(company_id,invoice_id,voucher_id,mapping_id,reviewer_id)
                values(tenant,invoice,created,mapping,reviewer);
            update public.gl_vouchers set posted=true where company_id=tenant and id=created;
            return query select created,false;
        end $$;
        revoke all on function public.test_post_sales_gst_invoice(uuid,uuid,uuid,uuid,text) from public;
        grant execute on function public.test_post_sales_gst_invoice(uuid,uuid,uuid,uuid,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Test GST invoice links and vouchers must not be discarded")
