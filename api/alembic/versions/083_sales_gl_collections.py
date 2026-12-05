"""Restricted collection links for reviewed zero-tax service invoices."""
from alembic import op

revision = "083_sales_gl_collections"
down_revision = "082_purchase_gl_reviewer_actor"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table sales_collection_gl_test_allowlist (
            company_id uuid primary key references companies(id),
            reason text not null check(length(trim(reason)) between 1 and 500)
        );
        revoke all on sales_collection_gl_test_allowlist from public,tenali_runtime;
        create table sales_collection_gl_links (
            company_id uuid not null references companies(id),
            payment_id uuid not null references receivable_payments(id),
            transaction_id uuid not null references account_transactions(id),
            primary key(company_id,payment_id),
            unique(company_id,transaction_id)
        );
        alter table sales_collection_gl_links enable row level security;
        create policy sales_collection_scope on sales_collection_gl_links to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        grant select,insert on sales_collection_gl_links to tenali_runtime;

        create function sales_collection_gl_authorized(tenant uuid) returns boolean
            language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
                select tenant=public.tenali_current_company()
                  and exists(select 1 from public.sales_collection_gl_test_allowlist where company_id=tenant)
                  and exists(select 1 from public.companies where id=tenant and cash_gl_active)
                  and exists(select 1 from public.sales_gl_policies where company_id=tenant and active)
            $$;
        revoke all on function sales_collection_gl_authorized(uuid) from public;
        grant execute on function sales_collection_gl_authorized(uuid) to tenali_runtime;

        create function sales_collection_gl_link_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Collection ledger links are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed'
               or public.sales_collection_gl_authorized(NEW.company_id) is distinct from true then
                raise exception 'Collection GL requires an allowlisted test tenant and read committed isolation'
                    using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            return NEW;
        end $$;
        create trigger sales_collection_gl_link_guard before insert or update or delete on sales_collection_gl_links
            for each row execute function sales_collection_gl_link_guard();

        create or replace function sales_gl_payment_guard() returns trigger language plpgsql as $$
        declare item record; target uuid; permitted boolean;
        begin
            for item in select * from (
                select case when TG_OP <> 'INSERT' then to_jsonb(old) else null end as data
                union all select case when TG_OP <> 'DELETE' then to_jsonb(new) else null end
            ) candidates where data is not null loop
                target := null;
                if TG_TABLE_NAME='receivable_payments' then
                    select invoice_id into target from receivables
                        where id=(item.data->>'receivable_id')::uuid and company_id=(item.data->>'company_id')::uuid;
                elsif TG_TABLE_NAME='stock_movements' and item.data->>'reference_type' in ('invoice','invoice_cancellation') then
                    target := nullif(item.data->>'reference_id','')::uuid;
                elsif item.data->>'source_type'='invoice' then
                    target := nullif(item.data->>'source_id','')::uuid;
                elsif item.data->>'source_type'='receivable_payment' then
                    select r.invoice_id into target from receivable_payments p join receivables r on r.id=p.receivable_id
                        where p.id=nullif(item.data->>'source_id','')::uuid and p.company_id=(item.data->>'company_id')::uuid;
                elsif TG_TABLE_NAME='account_transactions' and item.data->>'source_type'='reversal' then
                    select r.invoice_id into target from account_transactions t
                        join receivable_payments p on p.company_id=t.company_id and p.id=t.source_id
                        join receivables r on r.company_id=p.company_id and r.id=p.receivable_id
                        where t.company_id=(item.data->>'company_id')::uuid
                          and t.id=nullif(item.data->>'reversal_of_transaction_id','')::uuid
                          and t.source_type='receivable_payment';
                end if;
                if target is not null then
                    if exists(select 1 from invoices where id=target and company_id=(item.data->>'company_id')::uuid
                              and sales_gl_voucher_id is not null) then
                        perform pg_advisory_xact_lock(hashtextextended('gl-period:' || (item.data->>'company_id'),0));
                    end if;
                    perform 1 from invoices where id=target and company_id=(item.data->>'company_id')::uuid for update;
                    if exists(select 1 from invoices where id=target and company_id=(item.data->>'company_id')::uuid
                              and sales_gl_voucher_id is not null) then
                        permitted := sales_collection_gl_authorized((item.data->>'company_id')::uuid)
                            and current_setting('transaction_isolation')='read committed'
                            and ((TG_TABLE_NAME='receivable_payments' and TG_OP='INSERT')
                              or (TG_TABLE_NAME='receivable_payments' and TG_OP='UPDATE'
                                  and to_jsonb(old)->>'reversed_at' is null and to_jsonb(old)->>'reversed_by_transaction_id' is null
                                  and to_jsonb(new)->>'reversed_at' is not null and to_jsonb(new)->>'reversed_by_transaction_id' is not null
                                  and (to_jsonb(new)-array['reversed_at','reversed_by_transaction_id'])=
                                      (to_jsonb(old)-array['reversed_at','reversed_by_transaction_id']))
                              or (TG_TABLE_NAME='account_transactions' and TG_OP='INSERT'
                                  and item.data->>'source_type' in ('receivable_payment','reversal'))
                              or (TG_TABLE_NAME='account_transactions' and TG_OP='UPDATE'
                                  and item.data->>'source_type' in ('receivable_payment','reversal')
                                  and to_jsonb(old)->>'cash_gl_voucher_id' is null
                                  and to_jsonb(new)->>'cash_gl_voucher_id' is not null
                                  and (to_jsonb(new)-'cash_gl_voucher_id')=(to_jsonb(old)-'cash_gl_voucher_id')));
                        if permitted is distinct from true then
                            raise exception 'Payments on ledger-linked invoices require reviewed collection GL' using errcode='23514';
                        end if;
                    end if;
                end if;
            end loop;
            if TG_OP='DELETE' then return old; end if;
            return new;
        end $$;

        create or replace function cash_gl_source_guard() returns trigger language plpgsql as $$
        declare enabled boolean; borrowing_enabled boolean; original account_transactions%rowtype;
        begin
            if TG_OP='DELETE' then
                if old.cash_gl_voucher_id is not null then
                    raise exception 'A ledger-posted transaction cannot be deleted; reverse it instead' using errcode='23514';
                end if;
                return old;
            end if;
            if TG_OP='UPDATE' then
                if old.cash_gl_voucher_id is not null then
                    raise exception 'A ledger-posted transaction cannot be modified' using errcode='23514';
                end if;
                select cash_gl_active into enabled from companies where id=new.company_id for share;
                if coalesce(enabled,false) and
                   (to_jsonb(new)-'cash_gl_voucher_id') is distinct from
                   (to_jsonb(old)-'cash_gl_voucher_id') then
                    raise exception 'A cash transaction cannot be modified; reverse it instead' using errcode='23514';
                end if;
                if not coalesce(enabled,false) and new.cash_gl_voucher_id is not null then
                    raise exception 'Cash ledger is not active' using errcode='23514';
                end if;
                return new;
            end if;
            select cash_gl_active,borrowing_gl_active into enabled,borrowing_enabled
                from companies where id=new.company_id for share;
            if not coalesce(enabled,false) then return new; end if;
            if new.source_type is null and new.source_id is null and new.reversal_of_transaction_id is null then
                return new;
            end if;
            if coalesce(borrowing_enabled,false) and new.source_type='borrowing'
               and new.reversal_of_transaction_id is null and exists(
                   select 1 from borrowings b where b.company_id=new.company_id and b.id=new.source_id
                     and b.source_transaction_id is null and b.amount=new.amount and b.transaction_date=new.transaction_date
                     and ((b.direction in ('borrow','collect') and new.from_account_id is null and new.to_account_id=b.account_id)
                       or (b.direction in ('repay','lend') and new.to_account_id is null and new.from_account_id=b.account_id))
               ) then return new; end if;
            if new.source_type='receivable_payment' and new.reversal_of_transaction_id is null
               and sales_collection_gl_authorized(new.company_id)
               and current_setting('transaction_isolation')='read committed'
               and exists(select 1 from receivable_payments p
                   join receivables r on r.company_id=p.company_id and r.id=p.receivable_id
                   join invoices i on i.company_id=r.company_id and i.id=r.invoice_id
                   where p.company_id=new.company_id and p.id=new.source_id and i.sales_gl_voucher_id is not null
                     and p.amount=new.amount and p.payment_date=new.transaction_date
                     and new.from_account_id is null and new.to_account_id=p.account_id) then return new; end if;
            if new.source_type='reversal' and new.reversal_of_transaction_id is not null then
                select * into original from account_transactions
                    where company_id=new.company_id and id=new.reversal_of_transaction_id for share;
                if original.cash_gl_voucher_id is not null
                   and (original.source_type is null or (coalesce(borrowing_enabled,false)
                       and original.source_type='borrowing' and exists(
                           select 1 from borrowings b where b.company_id=original.company_id
                             and b.id=original.source_id and b.source_transaction_id=original.id
                       )) or (original.source_type='receivable_payment'
                           and sales_collection_gl_authorized(new.company_id)
                           and current_setting('transaction_isolation')='read committed'
                           and exists(select 1 from sales_collection_gl_links l
                               where l.company_id=original.company_id and l.payment_id=original.source_id
                                 and l.transaction_id=original.id)))
                   and original.reversal_of_transaction_id is null and new.source_id=original.id
                   and new.amount=original.amount
                   and new.from_account_id is not distinct from original.to_account_id
                   and new.to_account_id is not distinct from original.from_account_id
                   and new.transaction_date>=original.transaction_date then return new; end if;
                raise exception 'Only linked manual, borrowing or reviewed collection transactions can be reversed while cash ledger is active'
                    using errcode='23514';
            end if;
            raise exception 'This account transaction source is unsupported while cash ledger is active' using errcode='23514';
        end $$;

        create or replace function sales_gl_invoice_guard() returns trigger language plpgsql as $$
        declare active_policy boolean;
        begin
            if TG_OP='DELETE' then
                if old.sales_gl_voucher_id is not null then raise exception 'Ledger-linked invoices cannot be deleted'; end if;
                return old;
            end if;
            if TG_OP='INSERT' then
                perform 1 from companies where id=new.company_id for share;
                return new;
            end if;
            if old.sales_gl_voucher_id is not null then
                if old.status='POSTED' and new.status='CANCELLED'
                   and (to_jsonb(new)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(old)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from gl_vouchers v where v.company_id=old.company_id
                       and v.reversal_of=old.sales_gl_voucher_id and v.posted
                       and v.source_type='sales_invoice_cancellation' and v.source_id=old.id::text
                       and v.voucher_date=new.cancelled_at) then return new; end if;
                if sales_collection_gl_authorized(new.company_id)
                   and current_setting('transaction_isolation')='read committed'
                   and old.status='POSTED' and new.status='POSTED'
                   and (to_jsonb(new)-array['amount_received','collection_status','reminder_date','bad_debt_reason']) =
                       (to_jsonb(old)-array['amount_received','collection_status','reminder_date','bad_debt_reason'])
                   then return new; end if;
                raise exception 'Ledger-linked invoice is immutable except for linked collections and cancellation';
            end if;
            if new.sales_gl_voucher_id is not null then
                select active into active_policy from sales_gl_policies where company_id=new.company_id;
                if not coalesce(active_policy,false) or old.status <> 'POSTED' or new.status <> 'POSTED' or
                   (to_jsonb(new)-array['sales_gl_voucher_id','sales_gl_service_attested']) <>
                   (to_jsonb(old)-array['sales_gl_voucher_id','sales_gl_service_attested']) then
                    raise exception 'Invalid sales voucher attachment';
                end if;
            end if;
            return new;
        end $$;

        create or replace function sales_gl_receivable_guard() returns trigger language plpgsql as $$
        declare target uuid; company uuid; collection_allowed boolean;
        begin
            if TG_OP='UPDATE' and new.invoice_id is distinct from old.invoice_id and new.invoice_id is not null then
                perform 1 from invoices where id=new.invoice_id and company_id=new.company_id for update;
                if exists(select 1 from invoices where id=new.invoice_id and company_id=new.company_id
                          and sales_gl_voucher_id is not null) then
                    raise exception 'Receivable cannot be attached to a ledger-linked invoice';
                end if;
            end if;
            if TG_OP='INSERT' then target := new.invoice_id; company := new.company_id;
            else target := old.invoice_id; company := old.company_id; end if;
            if target is not null then
                perform 1 from invoices where id=target and company_id=company for update;
                if exists(select 1 from invoices where id=target and company_id=company and sales_gl_voucher_id is not null) then
                    collection_allowed := sales_collection_gl_authorized(company)
                        and current_setting('transaction_isolation')='read committed';
                    if TG_OP in ('INSERT','DELETE') or new.invoice_id is distinct from old.invoice_id
                       or new.company_id is distinct from old.company_id or new.amount_due is distinct from old.amount_due
                       or (new.amount_received is distinct from old.amount_received and not collection_allowed)
                       or (new.status is distinct from old.status and not collection_allowed and not (
                           new.status='SETTLED' and exists(
                               select 1 from invoices i join gl_vouchers v
                                 on v.company_id=i.company_id and v.reversal_of=i.sales_gl_voucher_id
                               where i.id=target and i.company_id=company and v.posted
                                 and v.source_type='sales_invoice_cancellation' and v.source_id=i.id::text
                           ))) then
                        raise exception 'This receivable mutation is unsupported for a ledger-linked invoice';
                    end if;
                end if;
            end if;
            if TG_OP='DELETE' then return old; end if;
            return new;
        end $$;

        create function sales_collection_gl_assert_invoice(tenant uuid, invoice_id uuid) returns void
            language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; r public.receivables%rowtype; received numeric;
                expected_status text;
        begin
            select * into i from public.invoices where company_id=tenant and id=invoice_id;
            if not found or i.sales_gl_voucher_id is null then return; end if;
            select rr.* into r from public.receivables rr where rr.company_id=tenant and rr.invoice_id=i.id;
            if r.id is null then
                if i.amount_received<>0 then raise exception 'Linked invoice has no receivable'; end if;
                return;
            end if;
            if r.party_id is distinct from i.customer_party_id or r.amount_due is distinct from i.total then
                raise exception 'Collection receivable must match its linked invoice' using errcode='23514';
            end if;
            if exists(
                select 1 from public.receivable_payments p
                left join public.sales_collection_gl_links x on x.company_id=p.company_id and x.payment_id=p.id
                left join public.account_transactions t on t.company_id=x.company_id and t.id=x.transaction_id
                left join public.cash_gl_mappings m on m.company_id=p.company_id and m.account_id=p.account_id
                left join public.sales_gl_policies s on s.company_id=p.company_id
                left join public.gl_vouchers v on v.company_id=t.company_id and v.id=t.cash_gl_voucher_id
                left join public.account_transactions rev on rev.company_id=p.company_id
                    and rev.id=p.reversed_by_transaction_id
                left join public.gl_vouchers rv on rv.company_id=rev.company_id and rv.id=rev.cash_gl_voucher_id
                where p.company_id=tenant and p.receivable_id=r.id and (
                    x.payment_id is null or t.id is null or p.idempotency_key is null
                    or (select count(*) from public.account_transactions z where z.company_id=p.company_id
                        and z.source_type='receivable_payment' and z.source_id=p.id)<>1
                    or t.source_type is distinct from 'receivable_payment' or t.source_id is distinct from p.id
                    or t.reversal_of_transaction_id is not null or t.from_account_id is not null
                    or t.to_account_id is distinct from p.account_id or t.amount is distinct from p.amount
                    or t.transaction_date is distinct from p.payment_date or p.payment_date<i.invoice_date
                    or t.payment_mode is distinct from p.payment_mode or t.reference is distinct from p.reference
                    or (i.status='CANCELLED' and (p.payment_date>i.cancelled_at
                        or rev.transaction_date>i.cancelled_at))
                    or v.id is null or v.posted is distinct from true
                    or v.source_type is distinct from 'account_transaction' or v.source_id is distinct from t.id::text
                    or v.voucher_date is distinct from p.payment_date or v.reversal_of is not null
                    or m.ledger_account_id is null or s.receivable_account_id is null
                    or (select count(*) from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id)<>2
                    or not exists(select 1 from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id
                        and l.account_id=m.ledger_account_id and l.debit=p.amount and l.credit=0)
                    or not exists(select 1 from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id
                        and l.account_id=s.receivable_account_id and l.credit=p.amount and l.debit=0)
                    or not exists(select 1 from public.posting_requests q where q.company_id=p.company_id
                        and q.operation='receivable_collection:' || r.id::text and q.request_key=p.idempotency_key
                        and q.response->>'id'=p.id::text)
                    or ((p.reversed_at is null) is distinct from (p.reversed_by_transaction_id is null))
                    or (p.reversed_at is null and exists(select 1 from public.account_transactions z
                        where z.company_id=t.company_id and z.reversal_of_transaction_id=t.id))
                    or (p.reversed_at is not null and (rev.id is null or rev.reversal_of_transaction_id is distinct from t.id
                        or rev.source_type is distinct from 'reversal' or rev.source_id is distinct from t.id
                        or rev.amount is distinct from t.amount or rev.from_account_id is distinct from t.to_account_id
                        or rev.to_account_id is distinct from t.from_account_id or rev.transaction_date<t.transaction_date
                        or rv.id is null or rv.posted is distinct from true or rv.reversal_of is distinct from v.id))
                )
            ) then raise exception 'Collection requires its exact payment, cash transaction, voucher and retry link' using errcode='23514'; end if;
            select coalesce(sum(amount) filter (where reversed_at is null),0) into received
                from public.receivable_payments where company_id=tenant and receivable_id=r.id;
            expected_status := case when received<=0 then 'UNPAID'
                                    when received>=i.total then 'SETTLED' else 'PARTIAL' end;
            if received>i.total or r.amount_received is distinct from received or i.amount_received is distinct from received
               or (i.status='POSTED' and (r.status is distinct from expected_status
                   or i.collection_status is distinct from expected_status))
               or (i.status='CANCELLED' and (received<>0 or r.status<>'SETTLED')) then
                raise exception 'Collection totals and invoice status must match linked payments' using errcode='23514';
            end if;
        end $$;
        revoke all on function sales_collection_gl_assert_invoice(uuid,uuid) from public;

        create or replace function sales_gl_verify_invoice() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; p public.sales_gl_policies%rowtype; v public.gl_vouchers%rowtype;
        begin
            select * into i from public.invoices where id=new.id and company_id=new.company_id;
            if not found then return null; end if;
            select * into p from public.sales_gl_policies where company_id=i.company_id;
            if i.sales_gl_voucher_id is null then
                if TG_OP='INSERT' and coalesce(p.active,false) then raise exception 'Active sales ledger requires an invoice voucher'; end if;
                return null;
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Service sales ledger requires read committed isolation';
            end if;
            select * into v from public.gl_vouchers where company_id=i.company_id and id=i.sales_gl_voucher_id;
            if not coalesce(p.active,false) or i.sales_gl_service_attested is distinct from true
               or i.gst_total is distinct from 0
               or i.total is null or i.subtotal is null or i.total<=0 or i.total<>i.subtotal
               or i.document_data is null or jsonb_typeof(i.document_data->'lines') is distinct from 'array'
               or jsonb_array_length(coalesce(i.document_data->'lines','[]'::jsonb))=0
               or exists(select 1 from jsonb_array_elements(i.document_data->'lines') line
                    where nullif(line->>'product_id','') is not null or nullif(line->>'variant_id','') is not null
                       or coalesce((line->>'taxable')::numeric,-1)<0
                       or coalesce((line->>'cgst')::numeric,-1)<>0
                       or coalesce((line->>'sgst')::numeric,-1)<>0
                       or coalesce((line->>'igst')::numeric,-1)<>0)
               or coalesce((select sum((line->>'taxable')::numeric) from jsonb_array_elements(i.document_data->'lines') line),-1)<>i.subtotal
               or exists(select 1 from public.account_transactions t where t.company_id=i.company_id
                         and t.source_type='invoice' and t.source_id=i.id)
               or exists(select 1 from public.stock_movements m where m.company_id=i.company_id
                         and m.reference_type in ('invoice','invoice_cancellation') and m.reference_id=i.id)
               or v.posted is distinct from true or v.source_type is distinct from 'sales_invoice'
               or v.source_id is distinct from i.id::text
               or v.voucher_date is distinct from i.invoice_date or v.reversal_of is not null
               or (select count(*) from public.gl_lines where company_id=i.company_id and voucher_id=v.id)<>2
               or not exists(select 1 from public.gl_lines where company_id=i.company_id and voucher_id=v.id
                   and account_id=p.receivable_account_id and debit=i.total and credit=0)
               or not exists(select 1 from public.gl_lines where company_id=i.company_id and voucher_id=v.id
                   and account_id=p.revenue_account_id and credit=i.total and debit=0) then
                raise exception 'Invalid service invoice ledger linkage';
            end if;
            perform public.sales_collection_gl_assert_invoice(i.company_id,i.id);
            return null;
        end $$;

        create function sales_collection_gl_verify_row() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; invoice_id uuid; payment_id uuid;
        begin
            tenant := NEW.company_id;
            if TG_TABLE_NAME='sales_collection_gl_links' then
                payment_id := NEW.payment_id;
            elsif TG_TABLE_NAME='receivable_payments' then
                payment_id := NEW.id;
            elsif TG_TABLE_NAME='receivables' then
                invoice_id := NEW.invoice_id;
            elsif TG_TABLE_NAME='account_transactions' then
                if NEW.source_type='receivable_payment' then
                    payment_id := NEW.source_id;
                elsif NEW.source_type='reversal' then
                    select source_id into payment_id from public.account_transactions
                        where company_id=tenant and id=NEW.reversal_of_transaction_id
                          and source_type='receivable_payment';
                end if;
            end if;
            if payment_id is not null then
                select r.invoice_id into invoice_id from public.receivable_payments p
                    join public.receivables r on r.company_id=p.company_id and r.id=p.receivable_id
                    where p.company_id=tenant and p.id=payment_id;
            end if;
            if TG_TABLE_NAME='sales_collection_gl_links' and not exists(
                select 1 from public.invoices where company_id=tenant and id=invoice_id and sales_gl_voucher_id is not null
            ) then raise exception 'Collection link requires a ledger-linked invoice' using errcode='23514'; end if;
            if invoice_id is not null then
                perform public.sales_collection_gl_assert_invoice(tenant,invoice_id);
            end if;
            return null;
        end $$;
        create constraint trigger sales_collection_gl_verify_link after insert on sales_collection_gl_links
            deferrable initially deferred for each row execute function sales_collection_gl_verify_row();
        create constraint trigger sales_collection_gl_verify_payment after insert or update on receivable_payments
            deferrable initially deferred for each row execute function sales_collection_gl_verify_row();
        create constraint trigger sales_collection_gl_verify_receivable after update on receivables
            deferrable initially deferred for each row execute function sales_collection_gl_verify_row();
        create constraint trigger sales_collection_gl_verify_transaction after insert or update on account_transactions
            deferrable initially deferred for each row execute function sales_collection_gl_verify_row();

        create function sales_collection_gl_retry_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP <> 'INSERT' and exists(
                select 1 from public.sales_collection_gl_links l
                where l.company_id=OLD.company_id and l.payment_id::text=OLD.response->>'id'
                  and OLD.operation like 'receivable_collection:%'
            ) then raise exception 'Linked collection retry history is immutable' using errcode='23514'; end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger sales_collection_gl_retry_guard before insert or update or delete on posting_requests
            for each row execute function sales_collection_gl_retry_guard();
    """)


def downgrade():
    raise NotImplementedError("Collection ledger links and reversals must be preserved")
